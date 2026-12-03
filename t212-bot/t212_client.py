"""Trading 212 Public API (v0) wrapper.

Standard library only (urllib), so the Pi needs no pip install.
- HTTP Basic auth: API key as username, API secret as password.
- Per-endpoint rate limiting plus the x-ratelimit-* response headers.
- GETs retry on 5xx / timeouts / connection errors (max 3).
- Order POST/DELETE requests are NEVER blind-retried: an unclear result raises
  AmbiguousOrderResult and the caller must reconcile from the API first.
- No BUY orders: every order method refuses a positive quantity.
"""
import base64
import json
import logging
import socket
import threading
import time
import urllib.error
import urllib.request

log = logging.getLogger("t212")

BASE_URLS = {
    "demo": "https://demo.trading212.com/api/v0",
    "live": "https://live.trading212.com/api/v0",
}

# Minimum seconds between calls, per endpoint (from the OpenAPI file, see docs/api-notes.md)
MIN_INTERVAL = {
    "positions": 1.0,          # 1 / 1s
    "orders": 5.0,             # GET /equity/orders: 1 / 5s
    "order": 1.0,              # GET /equity/orders/{id}: 1 / 1s
    "stop": 2.0,               # POST stop: 1 / 2s
    "market": 1.2,             # POST market: 50 / 1m
    "cancel": 1.2,             # DELETE: 50 / 1m
    "instruments": 50.0,       # 1 / 50s
    "exchanges": 30.0,         # 1 / 30s
    "summary": 5.0,            # 1 / 5s
}


class T212Error(Exception):
    def __init__(self, msg, status=None, body=None):
        Exception.__init__(self, msg)
        self.status = status
        self.body = body


class AuthError(T212Error):
    """401 bad key or 403 missing scope."""


class AmbiguousOrderResult(T212Error):
    """We do not know whether an order request took effect. Reconcile before retrying."""


class OrderRejected(T212Error):
    """The API clearly rejected the order (4xx other than auth / rate limit)."""


class BuyOrderRefused(Exception):
    """Raised if anything tries to send a positive (buy) quantity."""


def auth_header(key, secret):
    raw = ("%s:%s" % (key, secret)).encode("utf-8")
    return "Basic " + base64.b64encode(raw).decode("ascii")


class RateLimiter(object):
    def __init__(self, intervals=None, clock=time.monotonic, sleep=time.sleep, wall=time.time):
        self.intervals = dict(MIN_INTERVAL if intervals is None else intervals)
        self.clock, self.sleep, self.wall = clock, sleep, wall
        self.last = {}
        self.blocked_until = {}   # endpoint -> wall-clock unix time from x-ratelimit-reset
        self.lock = threading.Lock()

    def wait(self, endpoint):
        with self.lock:
            until = self.blocked_until.get(endpoint)
            if until:
                delay = until - self.wall()
                if delay > 0:
                    log.info("rate limit: waiting %.1fs for %s reset", delay, endpoint)
                    self.sleep(delay)
                self.blocked_until.pop(endpoint, None)
            gap = self.intervals.get(endpoint, 1.0)
            prev = self.last.get(endpoint)
            if prev is not None:
                delay = gap - (self.clock() - prev)
                if delay > 0:
                    self.sleep(delay)
            self.last[endpoint] = self.clock()

    def note_headers(self, endpoint, headers, status):
        remaining = _num(headers.get("x-ratelimit-remaining"))
        reset = _num(headers.get("x-ratelimit-reset"))
        if status == 429 or (remaining is not None and remaining <= 0):
            if reset is None:
                reset = self.wall() + self.intervals.get(endpoint, 1.0)
            self.blocked_until[endpoint] = reset


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


class Response(object):
    def __init__(self, status, headers, body):
        self.status, self.headers, self.body = status, headers, body

    def json(self):
        if not self.body:
            return None
        return json.loads(self.body)


def urllib_transport(method, url, headers, body, timeout):
    """Returns Response. Raises socket.timeout / urllib.error.URLError on network trouble."""
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            hdrs = {k.lower(): v for k, v in r.headers.items()}
            return Response(r.status, hdrs, r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        hdrs = {k.lower(): v for k, v in (e.headers or {}).items()}
        return Response(e.code, hdrs, e.read().decode("utf-8", "replace"))


class T212Client(object):
    def __init__(self, env, key, secret, dry_run=True, transport=None, limiter=None,
                 timeout=15, sleep=time.sleep, req_log=None):
        if env not in BASE_URLS:
            raise ValueError("T212_ENV must be 'demo' or 'live', got %r" % env)
        if not key or not secret:
            raise ValueError("T212_API_KEY and T212_API_SECRET must be set")
        self.env = env
        self.base = BASE_URLS[env]
        self._auth = auth_header(key, secret)
        self.dry_run = dry_run
        self.transport = transport or urllib_transport
        self.limiter = limiter or RateLimiter()
        self.timeout = timeout
        self.sleep = sleep
        self.req_log = req_log or logging.getLogger("t212.requests")
        self._fake_id = 0

    # ---------- plumbing ----------
    def _request(self, method, path, endpoint, body=None, query=None):
        url = self.base + path
        if query:
            url += "?" + "&".join("%s=%s" % (k, urllib.request.quote(str(v))) for k, v in query.items())
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Authorization": self._auth, "Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        self.limiter.wait(endpoint)
        self.req_log.info("-> %s %s %s", method, path, json.dumps(body) if body is not None else "")
        resp = self.transport(method, url, headers, data, self.timeout)
        self.limiter.note_headers(endpoint, resp.headers, resp.status)
        self.req_log.info("<- %s %s %s %s", resp.status, method, path, (resp.body or "")[:2000])
        return resp

    def _get(self, path, endpoint, query=None):
        last_err = None
        for attempt in range(4):   # first try + 3 retries
            try:
                resp = self._request("GET", path, endpoint, query=query)
            except (socket.timeout, urllib.error.URLError, ConnectionError, OSError) as e:
                last_err = T212Error("GET %s failed: %s" % (path, e))
                self.sleep(2 ** attempt)
                continue
            if resp.status in (401, 403):
                raise AuthError("GET %s: HTTP %s %s" % (path, resp.status, resp.body), resp.status, resp.body)
            if resp.status == 429:
                last_err = T212Error("GET %s rate limited" % path, 429, resp.body)
                continue   # limiter now waits until reset
            if resp.status >= 500 or resp.status == 408:
                last_err = T212Error("GET %s: HTTP %s" % (path, resp.status), resp.status, resp.body)
                self.sleep(2 ** attempt)
                continue
            if resp.status >= 400:
                raise T212Error("GET %s: HTTP %s %s" % (path, resp.status, resp.body), resp.status, resp.body)
            return resp.json()
        raise last_err

    def _send(self, method, path, endpoint, body=None):
        """Order-changing request. One attempt only."""
        try:
            resp = self._request(method, path, endpoint, body=body)
        except (socket.timeout, urllib.error.URLError, ConnectionError, OSError) as e:
            raise AmbiguousOrderResult("%s %s: no response (%s)" % (method, path, e))
        if resp.status in (401, 403):
            raise AuthError("%s %s: HTTP %s %s" % (method, path, resp.status, resp.body), resp.status, resp.body)
        if resp.status == 429:
            # The docs say 429 means the call was limited, i.e. not executed. Still treat it
            # as something to reconcile rather than assume.
            raise AmbiguousOrderResult("%s %s rate limited (429)" % (method, path), 429, resp.body)
        if resp.status >= 500 or resp.status == 408:
            raise AmbiguousOrderResult("%s %s: HTTP %s" % (method, path, resp.status), resp.status, resp.body)
        if resp.status >= 400:
            raise OrderRejected("%s %s: HTTP %s %s" % (method, path, resp.status, resp.body),
                                resp.status, resp.body)
        try:
            return resp.json()
        except ValueError:
            return None

    def _fake(self, kind, body):
        self._fake_id -= 1
        log.warning("DRY RUN: would send %s %s", kind, json.dumps(body))
        out = dict(body or {})
        out.update(id=self._fake_id, status="DRY_RUN", type=kind)
        return out

    # ---------- reads ----------
    def get_positions(self, ticker=None):
        return self._get("/equity/positions", "positions", {"ticker": ticker} if ticker else None) or []

    def get_orders(self):
        return self._get("/equity/orders", "orders") or []

    def get_order(self, order_id):
        try:
            return self._get("/equity/orders/%d" % int(order_id), "order")
        except T212Error as e:
            if e.status == 404:
                return None
            raise

    def get_instruments(self):
        return self._get("/equity/metadata/instruments", "instruments") or []

    def get_exchanges(self):
        return self._get("/equity/metadata/exchanges", "exchanges") or []

    def get_account_summary(self):
        return self._get("/equity/account/summary", "summary")

    # ---------- orders (sell side only) ----------
    @staticmethod
    def _sell_qty(qty):
        q = float(qty)
        if q >= 0:
            raise BuyOrderRefused("refusing non-negative quantity %r: this bot only sells" % qty)
        return q

    def place_stop_sell(self, ticker, qty, stop_price, time_validity="DAY"):
        body = dict(ticker=ticker, quantity=self._sell_qty(qty), stopPrice=round(float(stop_price), 4),
                    timeValidity=time_validity)
        if self.dry_run:
            return self._fake("STOP", body)
        return self._send("POST", "/equity/orders/stop", "stop", body)

    def place_market_sell(self, ticker, qty):
        body = dict(ticker=ticker, quantity=self._sell_qty(qty), extendedHours=False)
        if self.dry_run:
            return self._fake("MARKET", body)
        return self._send("POST", "/equity/orders/market", "market", body)

    def cancel_order(self, order_id):
        if self.dry_run or int(order_id) < 0:
            log.warning("DRY RUN: would cancel order %s", order_id)
            return None
        try:
            return self._send("DELETE", "/equity/orders/%d" % int(order_id), "cancel")
        except OrderRejected as e:
            if e.status == 404:
                return None   # already gone (filled, cancelled or expired)
            raise


# ---------- normalising responses ----------
# Positions carry the ticker inside "instrument"; orders carry it at the top level and
# inside "instrument". Prices in positions are in the INSTRUMENT currency.
def position_ticker(p):
    return p.get("ticker") or (p.get("instrument") or {}).get("ticker")


def order_ticker(o):
    return o.get("ticker") or (o.get("instrument") or {}).get("ticker")


def is_sell(o):
    side = (o.get("side") or "").upper()
    if side:
        return side == "SELL"
    q = _num(o.get("quantity"))
    return q is not None and q < 0


def is_active(o):
    return (o.get("status") or "").upper() not in ("CANCELLED", "FILLED", "REJECTED", "REPLACED")


def order_qty(o):
    """Absolute share quantity of an order."""
    q = _num(o.get("quantity"))
    return abs(q) if q is not None else None
