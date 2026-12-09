#!/usr/bin/env python3
"""Trading 212 day-trade bot: exits for today's plan, and optionally automatic entries.

Exits (always):
- keeps a server-side stop sell order on each managed position,
- takes profit (cancel stop, then market sell) when price reaches the plan target,
- flattens managed positions shortly before the close.

Entries (entry_mode in config.json, see entry_orders.py):
- "off": never buys. Manages planned tickers that you bought by hand (v2 behaviour).
- "log": as "off", plus "WOULD buy" lines in the log and the summary.
- "live" (also needs AUTO_ENTRY=true in .env): buys today's picks with limit orders and manages
  ONLY what it bought. Anything you buy yourself is left alone, with no alerts.
It never touches a position that is not in today's plan.

Dry-run is the default: reads are real, orders are only logged.
Live account orders need T212_ENV=live AND ALLOW_LIVE=true AND --live AND dry_run=false.

Usage:
  python3 bot.py --profile default            # run the service loop
  python3 bot.py --profile default --once     # one cycle, then exit (testing)
"""
import argparse
import json
import logging
import logging.handlers
import os
import re
import sys
import time
from datetime import date as Date, datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import exchange_clock as clock  # noqa: E402
import instruments as instruments_mod  # noqa: E402
import plan_loader  # noqa: E402
from entry_orders import ENTRY_DEFAULTS, BuyClient, Entries, is_bot_owned  # noqa: E402
import state as st  # noqa: E402
from notifier import Notifier  # noqa: E402
from t212_client import (AmbiguousOrderResult, AuthError, OrderRejected, T212Client,  # noqa: E402
                         T212Error, is_active, is_sell, order_qty, order_ticker, position_ticker)

log = logging.getLogger("t212.bot")

DEFAULT_CONFIG = {
    "profile": "default",
    "dry_run": True,
    "plan_dir": "~/data/day-trader/plans/default",
    "state_dir": "~/data/day-trader/state/default",
    "poll_interval_seconds": 60,
    "plan_poll_seconds": 5,          # while the market is open and no plan has arrived yet (until no_entries_after)
    "stop_time_validity": "DAY",
    "flatten_minutes_before_close": 15,
    "max_daily_loss": 30.0,
    "fx_fee_pct": 0.15,
    "max_positions": 3,
    "max_order_value": 300.0,
    "max_qty_per_order": 1000,
    "heartbeat_email": False,
    "log_timezone": "Europe/London",
    "log_retention_days": 30,
    "exchange_timezone": "America/New_York",
}
DEFAULT_CONFIG.update(ENTRY_DEFAULTS)

CANCEL_CONFIRM_SECONDS = 10
SELL_CONFIRM_SECONDS = 30
STALE_PRICE_ALERT_CYCLES = 20
AMBIGUOUS_GRACE_SECONDS = 30
PRICE_SANITY_FACTOR = 2.0     # price vs plan entry beyond x2 / /2 => probably a currency mismatch


# ---------- config and env ----------
def read_env_file(path):
    """KEY=VALUE lines; '#' starts a comment line. Quotes around values are stripped."""
    out = {}
    if not path or not os.path.exists(path):
        return out
    with open(path) as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            if k.startswith("export "):
                k = k[7:].strip()
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
                v = v[1:-1]
            elif " #" in v:
                v = v.split(" #", 1)[0].strip()
            out[k] = v
    return out


def profile_paths(profile):
    if profile == "default":
        return os.path.join(HERE, "config.json"), os.path.join(HERE, ".env")
    d = os.path.join(HERE, "profiles", profile)
    return os.path.join(d, "config.json"), os.path.join(d, ".env")


def load_config(path):
    cfg = dict(DEFAULT_CONFIG)
    if path and os.path.exists(path):
        with open(path) as fh:
            cfg.update(json.load(fh))
    for key in ("plan_dir", "state_dir"):
        cfg[key] = os.path.expanduser(cfg[key])
    return cfg


def truthy(v):
    return str(v or "").strip().lower() in ("1", "true", "yes", "on")


def decide_mode(env, cfg, live_flag):
    """Returns (t212_env, dry_run, reason). Fails safe to dry-run."""
    t212_env = (env.get("T212_ENV") or env.get("ENV") or "demo").strip().lower()
    if t212_env not in ("demo", "live"):
        raise SystemExit("T212_ENV must be demo or live, got %r" % t212_env)
    dry = bool(cfg.get("dry_run", True))
    if t212_env == "live" and not dry:
        missing = []
        if not truthy(env.get("ALLOW_LIVE")):
            missing.append("ALLOW_LIVE=true in .env")
        if not live_flag:
            missing.append("--live on the command line")
        if missing:
            return t212_env, True, "LIVE account but %s missing: forcing dry-run" % " and ".join(missing)
    if live_flag and t212_env != "live":
        log.warning("--live given but T212_ENV=%s; ignoring --live", t212_env)
    return t212_env, dry, None


def setup_logging(state_dir, tz_name="Europe/London", keep_days=30):
    os.makedirs(state_dir, exist_ok=True)
    from zoneinfo import ZoneInfo
    tz = ZoneInfo(tz_name)

    class Fmt(logging.Formatter):
        def formatTime(self, record, datefmt=None):
            return datetime.fromtimestamp(record.created, tz).strftime("%Y-%m-%d %H:%M:%S %Z")

    fmt = Fmt("%(asctime)s %(levelname)s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for h in list(root.handlers):
        root.removeHandler(h)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    root.addHandler(sh)
    # one file per day (trades.log.YYYY-MM-DD), the oldest beyond keep_days deleted automatically
    fh = logging.handlers.TimedRotatingFileHandler(os.path.join(state_dir, "trades.log"),
                                                   when="midnight", backupCount=keep_days)
    fh.setFormatter(fmt)
    root.addHandler(fh)
    # raw request/response log to its own rotating file (no secrets are ever logged)
    rq = logging.getLogger("t212.requests")
    rq.propagate = False
    rh = logging.handlers.TimedRotatingFileHandler(os.path.join(state_dir, "requests.log"),
                                                   when="midnight", backupCount=keep_days)
    rh.setFormatter(fmt)
    rq.addHandler(rh)


# ---------- housekeeping ----------
DATED = re.compile(r"(\d{4})-?(\d{2})-?(\d{2})")
OLD_ROTATED = re.compile(r"^(trades|requests)\.log\.\d+$")   # from the old size-based rotation
KEEP = {"instruments.json", "STOP", "FLATTEN_NOW", "trades.log", "requests.log"}


def prune_old_files(state_dir, plan_dir, today, keep_days=30):
    """Delete dated files older than keep_days: day state, email memory, discovery dumps,
    used FLATTEN_NOW switches, rotated logs, and old plan files. Returns the paths removed."""
    cutoff = today - timedelta(days=keep_days)
    removed = []
    for d in (state_dir, plan_dir):
        if not d or not os.path.isdir(d):
            continue
        for name in os.listdir(d):
            path = os.path.join(d, name)
            if name in KEEP or not os.path.isfile(path):
                continue
            old = False
            m = DATED.search(name)
            if m:
                try:
                    old = Date(int(m.group(1)), int(m.group(2)), int(m.group(3))) < cutoff
                except ValueError:
                    old = False
            elif d == state_dir and OLD_ROTATED.match(name):
                old = datetime.fromtimestamp(os.path.getmtime(path)).date() < cutoff
            if old:
                os.remove(path)
                removed.append(path)
    if removed:
        log.info("pruned %d file(s) older than %d days", len(removed), keep_days)
    return removed


# ---------- the bot ----------
class Bot(object):
    def __init__(self, client, notifier, cfg, now_fn=clock.ny_now, sleep=time.sleep, mono=time.monotonic,
                 buy_client=None):
        self.client = client
        self.notify = notifier
        self.cfg = cfg
        self.now = now_fn
        self.sleep = sleep
        self.mono = mono
        self.dry = client.dry_run
        self.state_dir = cfg["state_dir"]
        self.profile = cfg.get("profile", "default")
        self.day = None
        self.state = None
        self.plan = None
        self.plan_error = None
        self.instruments = None
        self.exchanges = None
        self.session = None
        self.managed = {}          # ticker -> plan entry
        self.stale = {}            # ticker -> cycles without a usable price
        self.ambiguous = {}        # ticker -> monotonic time of an ambiguous order result
        self.started_at = None
        self.halted = False
        self.fast = False          # a held ticker is near its target: check more often
        self.entries = Entries(self, cfg.get("entry_mode", "off"), buy_client)
        os.makedirs(self.state_dir, exist_ok=True)

    # ----- helpers -----
    def iso(self):
        return self.now().isoformat(timespec="seconds")

    def kill_file(self, name):
        return os.path.exists(os.path.join(self.state_dir, name))

    def entry_for(self, ticker):
        return self.managed.get(ticker)

    def is_mine(self, ticker):
        """In live entry mode the bot manages only what it bought itself; otherwise every planned ticker."""
        if ticker not in self.managed:
            return False
        return is_bot_owned(self.state.ticker(ticker)) if self.entries.live else True

    def mark(self, ticker, state, **kw):
        prev = self.state.ticker(ticker).get("state")
        self.state.set(ticker, now_iso=self.iso(), state=state, **kw)
        if prev != state:
            log.info("%s: %s -> %s %s", ticker, prev, state, kw or "")

    def event(self, text):
        log.info(text)
        self.state.event(text, self.iso())

    # ----- day setup -----
    def new_day(self, day):
        self.day = day
        self.state = st.DayState.for_day(self.state_dir, day.isoformat())
        self.plan, self.plan_error, self.managed = None, None, {}
        self.stale, self.ambiguous = {}, {}
        self.halted = bool(self.state.flag("halted"))
        self.session = None
        self.exchanges = None
        log.info("=== new trading day %s (%s, %s) ===", day, self.client.env,
                 "DRY-RUN" if self.dry else "SENDING ORDERS")
        try:
            prune_old_files(self.state_dir, self.cfg["plan_dir"], day,
                            int(self.cfg.get("log_retention_days", 30)))
        except Exception as e:   # housekeeping must never stop the bot
            log.warning("pruning old files failed: %s", e)

    def ensure_instruments(self):
        if self.instruments is None or self.state.flag("instruments_day") != self.day.isoformat():
            self.instruments = instruments_mod.load(self.client, self.state_dir)
            self.state.flag("instruments_day", self.day.isoformat())

    def ensure_session(self):
        if self.session is not None:
            return self.session
        schedule_id = None
        try:
            self.ensure_instruments()
            for sym in ("AAPL", "SPY"):   # SPY is not on Trading 212; AAPL uses US schedule 71
                t = self.instruments.resolve(sym)
                it = self.instruments.get(t) if t else None
                if it and it.get("workingScheduleId") is not None:
                    schedule_id = it["workingScheduleId"]
                    break
            self.exchanges = self.client.get_exchanges()
        except AuthError:
            raise
        except Exception as e:
            log.warning("could not load exchange schedule: %s", e)
        self.session = clock.today_session(self.day, self.exchanges, schedule_id)
        log.info("session today: %r", self.session)
        if self.session.disagrees:
            self.notify.error("schedule-closed", "Trading 212 shows the US market closed today",
                              "Trading 212's schedule has no session on %s, but the NYSE calendar says it is "
                              "a normal trading day.\nThe bot is staying idle today: no stops, take-profits "
                              "or close-out sells. Manage any trades yourself in the app." % self.day)
        return self.session

    def ensure_plan(self):
        """Loads the plan once it appears. Returns True if there is a usable plan."""
        if self.plan is not None:
            return True
        try:
            plan = plan_loader.load_plan(self.cfg["plan_dir"], self.day.isoformat(), self.profile)
        except plan_loader.PlanError as e:
            if self.plan_error != str(e):
                self.plan_error = str(e)
                self.notify.error("plan", "plan file refused", str(e))
            return False
        if plan is None:
            return False
        self.ensure_instruments()
        self.plan = plan
        managed = {}
        for sym, why in plan.rejected:
            self.event("plan: %s not managed (%s)" % (sym, why))
        for e in plan.managed:
            ticker = self.instruments.resolve(e["symbol"])
            if not ticker:
                self.mark(e["symbol"], st.SKIPPED, reason="not tradable on Trading 212")
                self.event("plan: %s is not tradable on Trading 212" % e["symbol"])
                continue
            if len(managed) >= int(self.cfg["max_positions"]):
                self.mark(ticker, st.SKIPPED, reason="over max_positions")
                self.event("plan: %s skipped, over max_positions=%s" % (ticker, self.cfg["max_positions"]))
                continue
            managed[ticker] = dict(e, ticker=ticker)
            rec = self.state.ticker(ticker)
            rec.setdefault("symbol", e["symbol"])
        self.state.save()
        self.managed = managed
        self.event("plan loaded: managing %s" % (", ".join(sorted(managed)) or "nothing"))
        return True

    # ----- main loop -----
    def run_forever(self):
        self.started_at = self.now()
        while True:
            try:
                wait = self.tick()
            except AuthError as e:
                self.notify.error("auth", "Trading 212 rejected the API key", str(e))
                wait = 300
            except Exception as e:
                log.exception("cycle failed")
                self.notify.error("cycle:%s" % type(e).__name__, "bot cycle failed: %s" % e, repr(e))
                wait = 60
            self.sleep(wait)

    def tick(self):
        """One loop iteration. Returns seconds to sleep."""
        now = self.now()
        if self.day != now.date():
            self.new_day(now.date())
        session = self.ensure_session()
        if not session.is_trading_day:
            return 600
        if now < session.open - timedelta(minutes=5) or now >= session.close:
            if now >= session.close and not self.state.flag("summary_sent") and self.state.data["tickers"]:
                self.send_summary()
            return 60
        if not self.ensure_plan():
            if self.waiting_for_plan(now, session):
                return int(self.cfg["plan_poll_seconds"])   # pick the plan up within seconds of it landing
            return min(60, self.cfg["poll_interval_seconds"] * 2)
        self.heartbeat()
        if now < session.open:
            return 30
        self.fast = False
        self.cycle(now)
        busy = [r for r in self.state.data["tickers"].values() if r.get("entry_state") in ("PENDING", "CHECKING")]
        if self.fast or busy:
            return min(self.cfg["poll_interval_seconds"], self.cfg["near_target_poll_seconds"])
        return self.cfg["poll_interval_seconds"]

    def waiting_for_plan(self, now, session):
        """The market is open and buys are still allowed: the morning plan could land any second."""
        if now < session.open:
            return False
        h, m = (int(x) for x in str(self.cfg["no_entries_after"]).split(":"))
        return now < now.replace(hour=h, minute=m, second=0, microsecond=0)

    def heartbeat(self):
        if not self.cfg.get("heartbeat_email", True):
            return
        if not self.state.flag("session_started"):
            self.state.flag("session_started", self.iso())
            self.notify.send("started", "bot started for %s" % self.day,
                             "Managing: %s\nMode: %s on %s\nFlatten at: %s" % (
                                 ", ".join(sorted(self.managed)) or "nothing",
                                 "DRY-RUN" if self.dry else "SENDING ORDERS", self.client.env,
                                 clock.both_times(self.flatten_at())))
            self.started_at = None
        elif self.started_at is not None:
            self.notify.send("restarted", "bot restarted mid-session",
                             "The process restarted at %s. Reconciling from the API." % self.iso())
            self.started_at = None

    def flatten_at(self):
        fbs = [e.get("flat_by") for e in self.managed.values() if e.get("flat_by")]
        fb = min(fbs) if fbs else None
        return self.session.flatten_time(fb, int(self.cfg["flatten_minutes_before_close"]))

    def cycle(self, now):
        if self.kill_file("STOP"):
            if not self.state.flag("stop_alerted"):
                self.state.flag("stop_alerted", self.iso())
                self.notify.urgent("stop-switch", "STOP kill switch active",
                                   "STOP file present in %s: no orders will be placed or cancelled."
                                   % self.state_dir)
            log.warning("STOP file present: observing only")
            self.observe()
            return
        if self.halted or self.state.flag("flatten_done"):
            self.observe()
            return
        if self.kill_file("FLATTEN_NOW"):
            self.event("FLATTEN_NOW file found: flattening")
            src = os.path.join(self.state_dir, "FLATTEN_NOW")
            try:   # consume the switch so it cannot fire again tomorrow
                os.replace(src, src + ".done-" + self.day.isoformat())
            except OSError:
                pass
            import flatten
            flatten.run(self, reason="FLATTEN_NOW kill switch")
            return
        fat = self.flatten_at()
        if fat is not None and now >= fat:
            import flatten
            flatten.run(self, reason="scheduled pre-close flatten")
            return
        if not self.managed:
            return
        self.entries.step(now)
        positions, orders = self.fetch()
        if self.check_circuit_breaker(positions):
            return
        for ticker, entry in sorted(self.managed.items()):
            rec = self.state.ticker(ticker)
            if rec["state"] in (st.ERROR, st.SKIPPED, st.MANUAL) or not self.is_mine(ticker):
                continue
            try:
                self.manage(ticker, entry, positions.get(ticker), orders.get(ticker, []))
            except AuthError:
                raise
            except Exception as e:
                log.exception("%s: manage failed", ticker)
                self.notify.error("manage:%s" % ticker, "%s: %s" % (ticker, e), repr(e))

    def fetch(self):
        """Returns ({ticker: position}, {ticker: [active orders]}) for the tickers the bot manages."""
        raw_pos = self.client.get_positions()
        raw_orders = self.client.get_orders()
        positions, orders = {}, {}
        for p in raw_pos:
            t = position_ticker(p)
            if self.is_mine(t):
                positions[t] = p
            elif t and not self.entries.live and t not in self.managed and not self.state.flag("unmanaged:" + t):
                self.state.flag("unmanaged:" + t, True)
                log.info("unmanaged position %s ignored", t)
        for o in raw_orders:
            t = order_ticker(o)
            if self.is_mine(t) and is_active(o):
                orders.setdefault(t, []).append(o)
        return positions, orders

    def observe(self):
        try:
            positions, _ = self.fetch()
            for t, p in positions.items():
                log.info("%s: held %s @ %s", t, p.get("quantity"), p.get("currentPrice"))
        except T212Error as e:
            log.warning("observe failed: %s", e)

    # ----- per-ticker state machine -----
    def manage(self, ticker, entry, pos, orders):
        rec = self.state.ticker(ticker)
        held = float((pos or {}).get("quantity") or 0)
        stops = [o for o in orders if (o.get("type") or "").upper() == "STOP" and is_sell(o)]
        other_sells = [o for o in orders if is_sell(o) and o not in stops]

        if held <= 0:
            self.on_flat(ticker, rec, stops)
            return
        if rec["state"] in (st.CLOSED, st.STOPPED_OUT):
            if self.dry or self.entries.live:
                return   # dry-run never really sold; in live entry mode a re-buy would be yours
            self.event("%s re-opened after it was closed (held %s); managing it again" % (ticker, held))
            self.mark(ticker, st.PLANNED, seen_stop_ids=None)

        if self.entries.live and held > float(rec.get("bought_qty") or 0) + 1e-9:
            self.hand_over_quietly(ticker, "you hold %s shares, the bot bought %s: handed to you"
                                   % (held, rec.get("bought_qty")))
            return
        if self.handed_over(ticker, rec, stops, other_sells, held):
            return

        price = (pos or {}).get("currentPrice")
        if not isinstance(price, (int, float)) or price <= 0:
            n = self.stale.get(ticker, 0) + 1
            self.stale[ticker] = n
            log.warning("%s: no usable price (%r), skipping this cycle", ticker, price)
            if n == STALE_PRICE_ALERT_CYCLES:
                self.notify.error("stale:" + ticker, "%s has had no usable price for %d cycles"
                                  % (ticker, n), "Server-side stop (if placed) is still in place.")
            if not stops and not other_sells and self.guard(ticker, entry, held, entry["entry"], pos):
                self.place_stop(ticker, entry, held, stops)
            return
        self.stale[ticker] = 0
        if not self.guard(ticker, entry, held, price, pos):
            return

        if rec.get("last_qty") != held:
            self.state.set(ticker, now_iso=self.iso(), last_qty=held)
        if price >= entry["target"] * (1 - float(self.cfg["near_target_pct"]) / 100.0):
            self.fast = True
        log.info("%s: held %s @ %.4f | stop %.4f target %.4f | %d stop order(s) %s",
                 ticker, held, price, entry["stop"], entry["target"], len(stops),
                 "(dry stop recorded)" if rec.get("dry_stop") else "")

        if other_sells:
            log.info("%s: a %s sell order is already pending (%s); waiting", ticker,
                     other_sells[0].get("type"), other_sells[0].get("status"))
            return
        if price >= entry["target"]:
            self.take_profit(ticker, entry, held, price, stops)
            return
        if price <= entry["stop"] and not stops and not rec.get("dry_stop"):
            self.event("%s: price %.4f is at/below stop %.4f with no stop order: market selling %s"
                       % (ticker, price, entry["stop"], held))
            self.market_sell(ticker, held, st.STOPPED_OUT, "price below stop, no stop order")
            return
        self.ensure_protection(ticker, entry, held, price, stops)

    def guard(self, ticker, entry, held, price, pos):
        """Refuse anything that looks wrong. Returns True if it is safe to act."""
        problems = []
        if price > entry["entry"] * PRICE_SANITY_FACTOR or price < entry["entry"] / PRICE_SANITY_FACTOR:
            problems.append("price %.4f is implausible vs plan entry %.4f (currency mismatch?)"
                            % (price, entry["entry"]))
        if held > float(self.cfg["max_qty_per_order"]):
            problems.append("held %s > max_qty_per_order %s" % (held, self.cfg["max_qty_per_order"]))
        if held * price > float(self.cfg["max_order_value"]) * 1.05:
            problems.append("position value %.2f > max_order_value %s" % (held * price, self.cfg["max_order_value"]))
        created = clock.parse_ts((pos or {}).get("createdAt"))
        if created is not None and created.astimezone(clock.NY).date() < self.day:
            problems.append("position was opened %s, before today: not a day trade" % created.date())
        if held > float(entry["qty"]) and not self.state.flag("overqty:" + ticker):
            self.state.flag("overqty:" + ticker, True)
            self.event("%s: holding %s, plan said %s; managing the held quantity" % (ticker, held, entry["qty"]))
        if problems:
            self.mark(ticker, st.ERROR, reason="; ".join(problems))
            self.notify.urgent("needs:" + ticker, "%s needs you: the bot is NOT managing it" % ticker,
                               "\n".join(problems) + "\n\nManage this position yourself in the Trading 212 app.")
            return False
        return True

    def on_flat(self, ticker, rec, stops):
        s = rec["state"]
        if s in (st.PROTECTED, st.TAKING_PROFIT, st.FLATTENING) or (s == st.PLANNED and rec.get("pending_final")):
            new = rec.get("pending_final") or st.STOPPED_OUT
            self.mark(ticker, new, pending_final=None)
            self.event("%s: position closed (%s)" % (ticker, rec.get("exit_reason") or "stop filled or sold by you"))
        # cancel a stop we placed that now has no shares behind it
        for o in stops:
            if o.get("id") == rec.get("stop_order_id"):
                self.event("%s: cancelling orphan stop %s (no position)" % (ticker, o.get("id")))
                self.safe_cancel(o.get("id"))

    def ensure_protection(self, ticker, entry, held, price, stops):
        rec = self.state.ticker(ticker)
        if self.dry and rec.get("dry_stop"):
            ds = rec["dry_stop"]
            if abs(ds["qty"] - held) > 1e-9:
                self.event("%s: DRY RUN would replace stop for %s with %s" % (ticker, ds["qty"], held))
                rec["dry_stop"] = None
            else:
                return
        good = [o for o in stops if abs((order_qty(o) or 0) - held) < 1e-9]
        if good and len(stops) == 1:
            o = good[0]
            if rec.get("stop_order_id") != o.get("id") or rec["state"] != st.PROTECTED:
                self.mark(ticker, st.PROTECTED, stop_order_id=o.get("id"))
            sp = o.get("stopPrice")
            if isinstance(sp, (int, float)) and abs(sp - entry["stop"]) > 1e-6 and \
                    not self.state.flag("stopdiff:%s:%s" % (ticker, sp)):
                self.state.flag("stopdiff:%s:%s" % (ticker, sp), True)
                log.info("%s: existing stop at %s differs from plan %s; leaving it (moved by hand?)",
                         ticker, sp, entry["stop"])
            return
        if stops:
            self.event("%s: %d stop order(s) do not match held qty %s; replacing" % (ticker, len(stops), held))
            for o in stops:
                if not self.cancel_and_confirm(o.get("id")):
                    self.notify.error("cancel:" + ticker, "%s: could not confirm stop %s cancelled"
                                      % (ticker, o.get("id")), "Will retry next cycle.")
                    return
            # re-read: the stop may have filled while we cancelled
            pos = self.positions_for(ticker)
            held = float((pos or {}).get("quantity") or 0)
            if held <= 0:
                self.on_flat(ticker, rec, [])
                return
            stops = []
        self.place_stop(ticker, entry, held, stops)

    def place_stop(self, ticker, entry, held, stops):
        since = self.ambiguous.get(ticker)
        if since is not None and self.mono() - since < AMBIGUOUS_GRACE_SECONDS:
            log.warning("%s: waiting for an earlier ambiguous order to show up before placing a stop", ticker)
            return
        # duplicate protection: re-read the orders list right before the POST
        if not self.dry:
            fresh = [o for o in self.client.get_orders()
                     if order_ticker(o) == ticker and is_active(o) and is_sell(o)]
            if fresh:
                log.info("%s: a sell order already exists (%s), not placing another", ticker,
                         [o.get("id") for o in fresh])
                return
        self.ambiguous.pop(ticker, None)
        try:
            resp = self.client.place_stop_sell(ticker, -held, entry["stop"], self.cfg["stop_time_validity"])
        except AmbiguousOrderResult as e:
            self.ambiguous[ticker] = self.mono()
            self.notify.error("ambiguous:" + ticker, "%s: stop order result unclear" % ticker,
                              "%s\nWill reconcile from the API before trying again." % e)
            return
        except OrderRejected as e:
            self.mark(ticker, st.ERROR, reason="stop rejected: %s" % e)
            self.notify.urgent("stop-rejected:" + ticker, "%s: stop order REJECTED, position unprotected" % ticker,
                               "%s\n\nPlace a stop or sell %s yourself in the Trading 212 app." % (e, ticker))
            return
        oid = (resp or {}).get("id")
        kw = dict(stop_order_id=oid, last_qty=held)
        if not self.dry and oid is not None:
            kw["seen_stop_ids"] = [oid]
        if self.dry:
            kw["dry_stop"] = dict(qty=held, price=entry["stop"])
        self.mark(ticker, st.PROTECTED, **kw)
        self.event("%s: stop sell placed for %s @ %s (id %s)%s" % (ticker, held, entry["stop"], oid,
                                                                    " [DRY RUN]" if self.dry else ""))

    def take_profit(self, ticker, entry, held, price, stops):
        rec = self.state.ticker(ticker)
        self.mark(ticker, st.TAKING_PROFIT, exit_reason="take profit")
        self.event("%s: price %.4f >= target %.4f: taking profit" % (ticker, price, entry["target"]))
        # 1. cancel the stop(s) and confirm
        for o in stops:
            self.event("%s: %s stop %s before selling" % (ticker, "WOULD cancel" if self.dry else "cancel", o.get("id")))
            if not self.cancel_and_confirm(o.get("id")):
                self.notify.error("tp-cancel:" + ticker, "%s: stop cancel not confirmed; will retry" % ticker)
                return
        rec["dry_stop"] = None
        # 2. real held quantity now
        pos = self.positions_for(ticker)
        held_now = float((pos or {}).get("quantity") or 0)
        if held_now <= 0:
            self.mark(ticker, st.STOPPED_OUT, exit_reason="stop filled during take-profit cancel")
            self.event("%s: stop filled during cancel; nothing to sell" % ticker)
            return
        # 3./4. market sell and confirm, re-protect on failure
        self.market_sell(ticker, held_now, st.CLOSED, "take profit", reprotect=entry)

    def market_sell(self, ticker, qty, final_state, why, reprotect=None):
        self.state.set(ticker, now_iso=self.iso(), pending_final=final_state, exit_reason=why)
        try:
            resp = self.client.place_market_sell(ticker, -qty)
        except (AmbiguousOrderResult, OrderRejected) as e:
            self.notify.urgent("sell-failed:" + ticker, "%s: market sell (%s) failed" % (ticker, why),
                               "%s\n\nThe bot will try to put the stop back. Check %s in the app." % (e, ticker))
            self.after_failed_sell(ticker, reprotect)
            return False
        self.event("%s: %s market sell %s (%s), id %s" % (ticker, "WOULD send" if self.dry else "sent", qty, why,
                                                         (resp or {}).get("id")))
        if self.dry:
            self.mark(ticker, final_state, exit_reason=why)
            return True
        deadline = self.mono() + SELL_CONFIRM_SECONDS
        while self.mono() < deadline:
            pos = self.positions_for(ticker)
            if float((pos or {}).get("quantity") or 0) <= 0:
                self.mark(ticker, final_state, exit_reason=why)
                self.event("%s: market sell of %s filled (%s)" % (ticker, qty, why))
                return True
            self.sleep(2)
        self.notify.error("sell-unconfirmed:" + ticker, "%s: market sell not confirmed after %ds"
                          % (ticker, SELL_CONFIRM_SECONDS), "Will check again next cycle.")
        return False

    def after_failed_sell(self, ticker, entry):
        """Protection must never be left off: re-place the stop if shares remain and no sell is pending."""
        pos = self.positions_for(ticker)
        held = float((pos or {}).get("quantity") or 0)
        if held <= 0:
            self.mark(ticker, st.CLOSED)
            return
        if entry is None:
            entry = self.entry_for(ticker)
        pending = [o for o in self.client.get_orders()
                   if order_ticker(o) == ticker and is_active(o) and is_sell(o)]
        if pending:
            log.info("%s: sell order pending after failure (%s); not re-placing stop", ticker,
                     [o.get("id") for o in pending])
            return
        self.mark(ticker, st.PLANNED, exit_reason=None, pending_final=None)
        self.ambiguous.pop(ticker, None)
        self.place_stop(ticker, entry, held, [])

    # ----- primitives -----
    def positions_for(self, ticker):
        for p in self.client.get_positions():
            if position_ticker(p) == ticker:
                return p
        return None

    def note_bot_cancel(self, order_id):
        """Remember orders WE cancelled, so a missing stop is not mistaken for your hand."""
        done = self.state.data["flags"].setdefault("bot_cancelled", [])
        if order_id not in done:
            done.append(order_id)
            self.state.save()

    def handed_over(self, ticker, rec, stops, other_sells, held):
        """If a stop we had seen vanished while shares are still held, and we did not cancel
        it, you removed it in the app: hand the ticker to you for the rest of the day."""
        if stops:
            ids = sorted(o.get("id") for o in stops)
            if rec.get("seen_stop_ids") != ids:
                self.state.set(ticker, now_iso=self.iso(), seen_stop_ids=ids)
            return False
        seen = rec.get("seen_stop_ids")
        if other_sells or not seen:
            return False
        if set(seen) <= set(self.state.flag("bot_cancelled") or []):
            return False
        self.mark(ticker, st.MANUAL, reason="stop removed in the app: handed to you")
        self.event("%s: stop %s was removed by hand with %s shares still held; hands off for today"
                   % (ticker, seen, held))
        if self.dry or self.entries.live:   # dry-run: you trade by hand; live entries: your choice, no alarm
            return True
        self.notify.urgent("manual:" + ticker, "%s: you removed the stop, the bot has handed it to you" % ticker,
                           "Stop order %s disappeared while %s shares are still held, and the bot did not cancel it.\n"
                           "The bot will not place a stop, take profit or sell %s at the close today.\n"
                           "%s is now unprotected unless you set a new stop." % (seen, held, ticker, ticker))
        return True

    def hand_over_quietly(self, ticker, why):
        """Live entry mode: you have clearly taken over (for example you added shares). Leave it to you:
        no cancel, no sell, no email. One line in the summary."""
        self.mark(ticker, st.MANUAL, reason=why)
        self.event("%s: %s" % (ticker, why))

    def safe_cancel(self, order_id):
        if order_id is not None and not self.dry:
            self.note_bot_cancel(order_id)
        try:
            self.client.cancel_order(order_id)
            return True
        except T212Error as e:
            log.warning("cancel %s failed: %s", order_id, e)
            return False

    def cancel_and_confirm(self, order_id):
        """Cancel, then poll the order until it is gone (up to ~10 s)."""
        if order_id is None:
            return True
        if self.dry or int(order_id) < 0:
            log.warning("DRY RUN: would cancel order %s", order_id)
            return True
        self.note_bot_cancel(order_id)
        try:
            self.client.cancel_order(order_id)
        except AmbiguousOrderResult as e:
            log.warning("cancel %s ambiguous: %s; checking", order_id, e)
        except OrderRejected as e:
            log.warning("cancel %s rejected: %s; checking", order_id, e)
        deadline = self.mono() + CANCEL_CONFIRM_SECONDS
        while True:
            o = self.client.get_order(order_id)
            if o is None or not is_active(o):
                return True
            if self.mono() >= deadline:
                return False
            self.sleep(1)

    # ----- circuit breaker -----
    def check_circuit_breaker(self, positions):
        """Estimated loss in ACCOUNT currency: unrealised from walletImpact + realised recorded so far."""
        unreal = 0.0
        for t, p in positions.items():
            wi = p.get("walletImpact") or {}
            v = wi.get("unrealizedProfitLoss")
            if isinstance(v, (int, float)):
                unreal += v
                self.state.ticker(t)["last_upl"] = v
                if wi.get("currency"):
                    self.state.ticker(t)["upl_ccy"] = wi["currency"]
            # buy cost and current value in account currency, for the currency-fee estimate
            for src, dst in (("totalCost", "last_cost"), ("currentValue", "last_value")):
                if isinstance(wi.get(src), (int, float)):
                    self.state.ticker(t)[dst] = wi[src]
            if isinstance(p.get("currentPrice"), (int, float)):
                self.state.ticker(t)["last_price"] = p["currentPrice"]
        realised = 0.0
        for t, rec in self.state.data["tickers"].items():
            if t not in positions and rec.get("state") in (st.CLOSED, st.STOPPED_OUT) and \
                    isinstance(rec.get("last_upl"), (int, float)):
                realised += rec["last_upl"]
        total = unreal + realised
        self.state.flag("est_pnl", round(total, 2))
        limit = float(self.cfg["max_daily_loss"])
        if total <= -limit:
            self.event("circuit breaker: estimated P&L %.2f <= -%.2f" % (total, limit))
            self.notify.urgent("circuit", "circuit breaker tripped (est. P&L %.2f)" % total,
                               "Flattening planned positions and halting for the day.")
            import flatten
            flatten.run(self, reason="daily loss circuit breaker")
            self.halted = True
            self.state.flag("halted", True)
            return True
        return False

    # ----- summary -----
    def send_summary(self):
        import flatten
        body = flatten.summary_text(self)
        self.notify.send("summary", "daily summary %s" % self.day, body, html=flatten.safe_summary_html(self))
        self.state.flag("summary_sent", self.iso())


def build(args):
    cfg_path, env_path = profile_paths(args.profile)
    if args.config:
        cfg_path = args.config
    if args.env_file:
        env_path = args.env_file
    env = dict(os.environ)
    env.update(read_env_file(env_path))
    cfg = load_config(cfg_path)
    cfg["profile"] = args.profile
    setup_logging(cfg["state_dir"], cfg.get("log_timezone", "Europe/London"),
                  int(cfg.get("log_retention_days", 30)))
    t212_env, dry, reason = decide_mode(env, cfg, args.live)
    if reason:
        log.error(reason)
    entry_mode, buyer, entry_reason = decide_entry_mode(env, cfg, dry)
    cfg["entry_mode"] = entry_mode
    if entry_reason:
        log.error(entry_reason)
    log.info("profile=%s env=%s mode=%s entries=%s config=%s", args.profile, t212_env,
             "DRY-RUN" if dry else "SENDING ORDERS", entry_mode, cfg_path)
    client = T212Client(t212_env, env.get("T212_API_KEY"), env.get("T212_API_SECRET"), dry_run=dry)
    if buyer:
        buyer = BuyClient(t212_env, env.get("T212_API_KEY"), env.get("T212_API_SECRET"), dry_run=False)
    notifier = Notifier(env, args.profile, store_dir=cfg["state_dir"])
    if reason:
        notifier.error("mode", reason)
    if entry_reason:
        notifier.error("entry-mode", entry_reason)
    return Bot(client, notifier, cfg, buy_client=buyer or None)


def decide_entry_mode(env, cfg, dry):
    """Returns (entry_mode, may_buy, reason). Real buys need entry_mode "live", AUTO_ENTRY=true and no dry-run."""
    mode = str(cfg.get("entry_mode") or "off").strip().lower()
    if mode not in ("off", "log", "live"):
        return "off", False, "entry_mode must be off, log or live (got %r): entries are off" % mode
    if mode != "live":
        return mode, False, None
    if dry:
        return "log", False, "entry_mode is live but the bot is in dry-run: entries in log mode only"
    if not truthy(env.get("AUTO_ENTRY")):
        return "log", False, "entry_mode is live but AUTO_ENTRY=true is missing from .env: log mode only"
    return "live", True, None


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--profile", default="default")
    ap.add_argument("--config", help="override config.json path")
    ap.add_argument("--env-file", help="override .env path")
    ap.add_argument("--live", action="store_true", help="required (with ALLOW_LIVE=true) for LIVE orders")
    ap.add_argument("--once", action="store_true", help="run a single cycle and exit")
    args = ap.parse_args(argv)
    bot = build(args)
    if args.once:
        log.info("--once: sleeping would be %ss", bot.tick())
        return
    bot.run_forever()


if __name__ == "__main__":
    main()
