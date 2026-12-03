"""A small in-memory Trading 212 API, plugged into T212Client as its transport."""
import json
import os
import re
import socket
import sys
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import exchange_clock as clock  # noqa: E402
from t212_client import RateLimiter, Response, T212Client  # noqa: E402
from notifier import Notifier  # noqa: E402

INSTRUMENTS = [
    dict(ticker="AAL_US_EQ", shortName="AAL", currencyCode="USD", type="STOCK", workingScheduleId=71),
    dict(ticker="TSLA_US_EQ", shortName="TSLA", currencyCode="USD", type="STOCK", workingScheduleId=71),
    dict(ticker="SPY_US_EQ", shortName="SPY", currencyCode="USD", type="ETF", workingScheduleId=71),
    dict(ticker="AAPL_US_EQ", shortName="AAPL", currencyCode="USD", type="STOCK", workingScheduleId=71),
    dict(ticker="CVS_US_EQ", shortName="CVS", currencyCode="USD", type="STOCK", workingScheduleId=71),
    dict(ticker="F_US_EQ", shortName="F", currencyCode="USD", type="STOCK", workingScheduleId=71),
    dict(ticker="KR_US_EQ", shortName="KR", currencyCode="USD", type="STOCK", workingScheduleId=71),
    dict(ticker="BRKB_US_EQ", shortName="BRK.B", currencyCode="USD", type="STOCK", workingScheduleId=71),
]


class FakeClock(object):
    """Shared fake time: monotonic seconds plus a NY wall clock that advances with it."""

    def __init__(self, start):
        self.start = start
        self.t = 0.0

    def mono(self):
        return self.t

    def wall(self):
        return self.start.timestamp() + self.t

    def now(self):
        from datetime import timedelta
        return self.start + timedelta(seconds=self.t)

    def sleep(self, s):
        self.t += max(0.0, s)


class FakeT212(object):
    def __init__(self, clk=None):
        self.clk = clk
        self.positions = {}      # ticker -> dict(quantity, currentPrice, createdAt, upl)
        self.orders = {}         # id -> order dict
        self.next_id = 1000
        self.calls = []          # (method, path, body)
        self.fail = {}           # (method, path_prefix) -> list of actions: "timeout", int status
        self.stop_fills_on_cancel = set()   # tickers whose stop fills instead of cancelling
        self.market_fills = True
        self.cash = 1000.0
        self.exchanges = [dict(id=1, name="NYSE", workingSchedules=[dict(id=71, timeEvents=[])])]

    # ----- set-up helpers -----
    def hold(self, ticker, qty, price, created="today", upl=0.0, cost=None):
        """cost: buy cost in account currency (walletImpact.totalCost); omitted from the fake if None."""
        if created == "today":
            created = (self.clk.now() if self.clk else clock.ny_now()).isoformat()
        self.positions[ticker] = dict(quantity=qty, currentPrice=price, createdAt=created, upl=upl, cost=cost)

    def add_order(self, ticker, qty, type_="STOP", stop=None, status="NEW", side=None):
        oid = self.next_id
        self.next_id += 1
        self.orders[oid] = dict(id=oid, ticker=ticker, quantity=qty, type=type_, stopPrice=stop,
                                status=status, side=side or ("SELL" if qty < 0 else "BUY"),
                                instrument=dict(ticker=ticker, currency="USD"))
        return oid

    def fill_buy(self, oid, qty=None, price=None):
        """Fill a pending limit buy (all of it, or qty shares). The position appears."""
        o = self.orders[oid]
        q = o["quantity"] if qty is None else qty
        o["filledQuantity"] = q
        o["status"] = "FILLED" if q >= o["quantity"] else "PARTIALLY_FILLED"
        p = self.positions.get(o["ticker"])
        if p and p["quantity"] > 0:
            p["quantity"] += q
        else:
            self.hold(o["ticker"], q, price or o["limitPrice"])

    def posts(self, kind=None):
        return [c for c in self.calls if c[0] == "POST" and (kind is None or c[1].endswith("/" + kind))]

    def deletes(self):
        return [c for c in self.calls if c[0] == "DELETE"]

    # ----- transport -----
    def __call__(self, method, url, headers, body, timeout):
        path = url.split("/api/v0", 1)[1]
        path, _, query = path.partition("?")
        data = json.loads(body.decode()) if body else None
        self.calls.append((method, path, data))
        for (m, prefix), actions in list(self.fail.items()):
            if m == method and path.startswith(prefix) and actions:
                act = actions.pop(0)
                if act == "timeout":
                    raise socket.timeout("timed out")
                if act == "timeout-after":   # the request DID take effect, but we never hear back
                    self._handle(method, path, data)
                    raise socket.timeout("timed out")
                return Response(act, {"x-ratelimit-remaining": "0" if act == 429 else "5",
                                      "x-ratelimit-reset": str(int(self._wall()) + 3)}, '{"error":"x"}')
        status, payload = self._handle(method, path, data)
        return Response(status, {"x-ratelimit-remaining": "5"},
                        json.dumps(payload) if payload is not None else "")

    def _wall(self):
        return self.clk.wall() if self.clk else 0

    def _handle(self, method, path, data):
        if method == "GET" and path == "/equity/positions":
            return 200, [dict(instrument=dict(ticker=t, currency="USD"), quantity=p["quantity"],
                              quantityAvailableForTrading=p["quantity"], currentPrice=p["currentPrice"],
                              averagePricePaid=p["currentPrice"], createdAt=p["createdAt"],
                              walletImpact=dict(currency="GBP", unrealizedProfitLoss=p["upl"],
                                                **({} if p.get("cost") is None else
                                                   dict(totalCost=p["cost"], currentValue=p["cost"] + p["upl"]))))
                         for t, p in self.positions.items() if p["quantity"] > 0]
        if method == "GET" and path == "/equity/orders":
            return 200, [o for o in self.orders.values() if o["status"] in ("NEW", "CONFIRMED", "PARTIALLY_FILLED")]
        m = re.match(r"^/equity/orders/(\d+)$", path)
        if m:
            oid = int(m.group(1))
            o = self.orders.get(oid)
            if method == "GET":
                if not o or o["status"] not in ("NEW", "CONFIRMED", "PARTIALLY_FILLED"):
                    return 404, None
                return 200, o
            if method == "DELETE":
                if not o or o["status"] not in ("NEW", "CONFIRMED", "PARTIALLY_FILLED"):
                    return 404, None
                if o["ticker"] in self.stop_fills_on_cancel and o["type"] == "STOP":
                    o["status"] = "FILLED"
                    self.positions[o["ticker"]]["quantity"] = 0
                else:
                    o["status"] = "CANCELLED"
                return 200, None
        if method == "POST" and path == "/equity/orders/stop":
            if data["quantity"] > 0:
                raise AssertionError("BUY stop reached the API")
            oid = self.add_order(data["ticker"], data["quantity"], "STOP", data["stopPrice"])
            return 200, self.orders[oid]
        if method == "POST" and path == "/equity/orders/limit":
            if data["quantity"] <= 0:
                raise AssertionError("limit SELL reached the API")
            oid = self.add_order(data["ticker"], data["quantity"], "LIMIT", side="BUY")
            self.orders[oid].update(limitPrice=data["limitPrice"], filledQuantity=0,
                                    timeValidity=data.get("timeValidity"))
            return 200, self.orders[oid]
        if method == "POST" and path == "/equity/orders/market":
            if data["quantity"] > 0:
                raise AssertionError("BUY market order reached the API")
            oid = self.add_order(data["ticker"], data["quantity"], "MARKET")
            if self.market_fills:
                self.orders[oid]["status"] = "FILLED"
                p = self.positions.get(data["ticker"])
                if p:
                    p["quantity"] = max(0, p["quantity"] + data["quantity"])
            return 200, self.orders[oid]
        if method == "GET" and path == "/equity/metadata/instruments":
            return 200, INSTRUMENTS
        if method == "GET" and path == "/equity/metadata/exchanges":
            return 200, self.exchanges
        if method == "GET" and path == "/equity/account/summary":
            return 200, dict(currency="GBP", id=1, cash=dict(availableToTrade=self.cash))
        return 404, None


class RecordingNotifier(Notifier):
    def __init__(self, clk=None):
        Notifier.__init__(self, dict(SMTP_USER="u", SMTP_PASS="p", MAIL_TO="t"),
                          sender=self._record, clock=(clk.wall if clk else (lambda: 0)))
        self.sent = []
        self.html = []

    def _record(self, subject, body, html=None):
        self.sent.append((subject, body))
        self.html.append(html)

    def subjects(self):
        return [s for s, _ in self.sent]


def make_client(api, clk, dry_run=False, cls=T212Client):
    lim = RateLimiter(clock=clk.mono, sleep=clk.sleep, wall=clk.wall)
    return cls("demo", "KEY", "SECRET", dry_run=dry_run, transport=api, limiter=lim, sleep=clk.sleep)


def ny(y, mo, d, h, mi):
    return datetime(y, mo, d, h, mi, tzinfo=clock.NY)
