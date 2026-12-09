"""Automatic entries: the only code in this repo that can buy (docs/plans/trading212-daytrade-bot-plan-v3.md).

- BuyClient adds one method to the sell-only T212Client: place_limit_buy. It is only built when
  config.json has entry_mode "live" AND .env has AUTO_ENTRY=true AND the bot is not in dry-run.
- Entries runs once per bot cycle. It buys today's plan entries marked buy: true, at the engine's
  entry plus a small buffer, as a DAY limit order, after every rule in plan section 6 passes.
- An entry is attempted at most once per ticker per day. The attempt is saved (fsynced) BEFORE the
  order is sent, and an unclear result is reconciled from the API, never re-sent.
- entry_mode "log" runs the same rules and writes "WOULD buy" events, but never sends a buy.

Per-ticker fields in the day's state file: entry_state (see below), entry_reason, entry_attempt,
entry_order_id, entry_deadline, entry_checks, bought (True once the bot's own order filled) and
bought_qty.
"""
import logging
from datetime import timedelta

import exchange_clock as clock
from t212_client import (AmbiguousOrderResult, AuthError, OrderRejected, T212Client, T212Error,
                         is_active, is_sell, order_ticker, position_ticker)

log = logging.getLogger("t212.entry")

# entry_state values
WOULD_BUY = "WOULD_BUY"   # log mode: every rule passed
SENDING = "SENDING"       # attempt saved, result not known yet (a restart reconciles it)
CHECKING = "CHECKING"     # unclear result: looking for the order or the position
PENDING = "PENDING"       # limit buy is on Trading 212, not filled yet
FILLED = "FILLED"         # the bot's own buy filled: the position is the bot's to manage
SKIPPED = "SKIPPED"       # a rule failed (normal, no email)
EXPIRED = "EXPIRED"       # not filled in time: the bot cancelled it
REJECTED = "REJECTED"     # Trading 212 refused the order
UNKNOWN = "UNKNOWN"       # unclear and nothing showed up: needs you, never retried
ATTEMPTED = (WOULD_BUY, SENDING, CHECKING, PENDING, FILLED, EXPIRED, REJECTED, UNKNOWN)

MIN_GAIN_KEPT = 0.5       # a higher limit must keep at least half of the planned gain after fees
RECONCILE_CHECKS = 3
RECONCILE_GAP_SECONDS = 30
FLATTEN_MARGIN_MINUTES = 30

ENTRY_DEFAULTS = {
    "entry_mode": "off",
    "no_entries_before": "09:45",
    "no_entries_after": "15:30",
    "max_entry_age_minutes": 30,       # breakout age at the morning scan, as the email judges it
    "max_plan_delay_minutes": 15,      # how late after the scan the bot may still act on the plan
    "entry_limit_buffer_pct": 0.2,     # the least the limit sits above the engine's entry
    "entry_chase_share_of_gain": 0.2,  # pay up to this share of the planned gain (entry to target)
    "entry_fill_minutes": 10,
    "max_entries_per_day": 3,
    "fx_usd_to_gbp_max": 0.85,
    "near_target_pct": 0.5,
    "near_target_poll_seconds": 15,
}


class BuyClient(T212Client):
    """T212Client plus limit buys, for tickers in today's buy list only."""

    def __init__(self, *a, **kw):
        T212Client.__init__(self, *a, **kw)
        self.limiter.intervals.setdefault("limit", 2.0)   # POST limit: 1 / 2s
        self.allowed = set()

    def place_limit_buy(self, ticker, qty, limit_price, time_validity="DAY"):
        q, lp = float(qty), float(limit_price)
        if q <= 0 or not q.is_integer():
            raise ValueError("refusing buy quantity %r: must be a whole number above 0" % qty)
        if lp <= 0:
            raise ValueError("refusing limit price %r" % limit_price)
        if ticker not in self.allowed:
            raise ValueError("refusing to buy %s: not in today's buy list" % ticker)
        body = dict(ticker=ticker, quantity=q, limitPrice=round(lp, 2), timeValidity=time_validity)
        if self.dry_run:
            return self._fake("LIMIT", body)
        return self._send("POST", "/equity/orders/limit", "limit", body)


def hhmm(s):
    h, m = [int(x) for x in str(s).split(":")[:2]]
    return h, m


class Entries(object):
    def __init__(self, bot, mode, buy_client=None):
        if mode not in ("off", "log", "live"):
            raise ValueError("entry_mode must be off, log or live, got %r" % mode)
        if mode == "live" and buy_client is None:
            mode = "log"
        self.bot, self.mode, self.buyer = bot, mode, buy_client
        self.cfg = dict(ENTRY_DEFAULTS)
        self.cfg.update({k: v for k, v in bot.cfg.items() if k in ENTRY_DEFAULTS})
        self.cash_cache = None
        self._raw = None

    @property
    def live(self):
        return self.mode == "live"

    def rec(self, t):
        return self.bot.state.ticker(t)

    def set(self, t, **kw):
        self.bot.state.set(t, now_iso=self.bot.iso(), **kw)

    def skip(self, t, why):
        self.set(t, entry_state=SKIPPED, entry_reason=why)
        self.bot.event("entry: %s skipped (%s)" % (t, why))

    # ----- once per cycle -----
    def step(self, now):
        if self.mode == "off" or not self.bot.managed:
            return
        self.cash_cache, self._raw = None, None
        self.allow_today()
        for t in sorted(self.bot.managed):
            es = self.rec(t).get("entry_state")
            try:
                if es in (SENDING, CHECKING):
                    self.reconcile(t, now)
                elif es == PENDING:
                    self.check_pending(t, now)
            except AuthError:
                raise
            except T212Error as e:
                log.warning("%s: entry check failed, will retry: %s", t, e)
        for t, e in sorted(self.bot.managed.items(), key=lambda kv: kv[1].get("symbol")):
            if self.rec(t).get("entry_state") is not None:
                continue
            blocked = self.gate(now)   # again for each ticker: a refused key stops the rest at once
            if blocked:
                if blocked[1]:   # a final reason (window over, switch): record it once per ticker
                    self.skip(t, blocked[0])
                continue
            self.try_enter(t, e, now)

    def raw(self):
        """All positions and active orders, read once per cycle (GET orders is 1 call per 5 s)."""
        if self._raw is None:
            self._raw = (self.bot.client.get_positions(),
                         [o for o in self.bot.client.get_orders() if is_active(o)])
        return self._raw

    def allow_today(self):
        if self.buyer is not None:
            self.buyer.allowed = set(t for t, e in self.bot.managed.items() if e.get("buy_problem") is None)

    def gate(self, now):
        """(reason, final) if no new entry may start now, else None."""
        b = self.bot
        if b.kill_file("NO_ENTRIES"):
            return "NO_ENTRIES switch", True
        if b.halted or b.state.flag("flatten_done") or b.state.flag("entries_blocked"):
            return "entries stopped for today", True
        h, m = hhmm(self.cfg["no_entries_before"])
        if now < now.replace(hour=h, minute=m, second=0, microsecond=0):
            return "before %s" % self.cfg["no_entries_before"], False
        h, m = hhmm(self.cfg["no_entries_after"])
        if now >= now.replace(hour=h, minute=m, second=0, microsecond=0):
            return "entry window closed at %s" % self.cfg["no_entries_after"], True
        fat = b.flatten_at()
        if fat is not None and now >= fat - timedelta(minutes=FLATTEN_MARGIN_MINUTES):
            return "too close to the close-out", True
        return None

    # ----- one new entry (plan section 6) -----
    def try_enter(self, t, e, now):
        c, b = self.cfg, self.bot
        if e.get("buy_problem"):
            return self.skip(t, e["buy_problem"])
        age, delay = self.age_minutes(e, now)
        if age is None or age > float(c["max_entry_age_minutes"]):
            return self.skip(t, "too old: %s minutes since the breakout at the scan (max %s)" % (
                "?" if age is None else int(age), c["max_entry_age_minutes"]))
        if delay > float(c["max_plan_delay_minutes"]):
            return self.skip(t, "plan read too late: %d minutes after the scan (max %s)" % (
                delay, c["max_plan_delay_minutes"]))
        positions, orders = self.raw()
        if [p for p in positions if position_ticker(p) == t and float(p.get("quantity") or 0) > 0]:
            return self.skip(t, "already held (yours: the bot leaves it alone)" if self.live else "already held")
        if [o for o in orders if order_ticker(o) == t]:
            return self.skip(t, "an order for it already exists")
        recs = b.state.data["tickers"].values()
        attempts = len([r for r in recs if r.get("entry_state") in ATTEMPTED])
        if attempts >= int(c["max_entries_per_day"]):
            return self.skip(t, "max_entries_per_day (%s) reached" % c["max_entries_per_day"])
        open_now = len([r for r in recs if r.get("entry_state") in (WOULD_BUY, SENDING, CHECKING, PENDING, FILLED)
                        and r.get("state") not in ("CLOSED", "STOPPED_OUT")])
        if open_now >= int(b.cfg["max_positions"]):
            return self.skip(t, "max_positions (%s) reached" % b.cfg["max_positions"])
        qty = int(e["qty"])
        limit = self.limit_price(e, qty)
        if not (e["stop"] < limit < e["target"]):
            return self.skip(t, "limit %.2f is not between the stop and the target" % limit)
        if qty > float(b.cfg["max_qty_per_order"]):
            return self.skip(t, "qty %s > max_qty_per_order" % qty)
        if qty * limit > float(b.cfg["max_order_value"]):
            return self.skip(t, "order value $%.2f > max_order_value %s" % (qty * limit, b.cfg["max_order_value"]))
        cash = self.cash()
        need = qty * limit * float(c["fx_usd_to_gbp_max"])
        if cash is None or cash < need:
            return self.skip(t, "not enough cash: need about %.2f GBP, have %s" % (
                need, "unknown" if cash is None else "%.2f" % cash))
        if not self.live:
            self.set(t, entry_state=WOULD_BUY, entry_attempt=dict(at=b.iso(), qty=qty, limit=limit),
                     entry_reason=None)
            b.event("entry: WOULD buy %s x %s, limit $%.2f (plan entry $%.2f, breakout %d min old at the scan)"
                    % (t, qty, limit, e["entry"], age))
            return
        self.send(t, qty, limit, e, now)

    def limit_price(self, e, qty):
        """The most the bot will pay. By the time the bot buys, a breakout has often moved on from the engine's entry,
        so the limit sits up to entry_chase_share_of_gain of the way to the target. The stop and the
        target never change. Falls back to the plain buffer when paying more would leave under half of
        the planned gain after fees, or would break max_order_value."""
        c, entry, target = self.cfg, e["entry"], e["target"]
        base = round(entry * (1 + float(c["entry_limit_buffer_pct"]) / 100.0), 2)
        chase = round(entry + float(c["entry_chase_share_of_gain"]) * (target - entry), 2)
        cap = float(self.bot.cfg["max_order_value"]) / qty
        limit = min(chase, int(cap * 100) / 100.0)
        if limit <= base:
            return base
        rate = float(self.bot.cfg.get("fx_fee_pct", 0.15)) / 100.0

        def net(paid):   # gain at the target after the fee on the buy and the sell, per share
            return (target - paid) - (paid + target) * rate
        if net(entry) <= 0 or net(limit) < MIN_GAIN_KEPT * net(entry):
            return base
        return limit

    def age_minutes(self, e, now):
        """(breakout age at the morning scan, minutes since the scan). The age is judged at the scan,
        the same way the morning email judges it; the scan-to-buy delay has its own limit."""
        ms = e.get("minutes_since")
        gen = clock.parse_ts(self.bot.plan.generated_at) if self.bot.plan is not None else None
        if not isinstance(ms, (int, float)) or gen is None:
            return None, 0.0
        return float(ms), max(0.0, (now - gen).total_seconds() / 60.0)

    def cash(self):
        if self.cash_cache is None:
            try:
                s = self.bot.client.get_account_summary() or {}
                v = (s.get("cash") or {}).get("availableToTrade")
                self.cash_cache = float(v) if isinstance(v, (int, float)) else None
            except T212Error as e:
                log.warning("account summary failed: %s", e)
        return self.cash_cache

    # ----- sending, never twice (plan section 8) -----
    def send(self, t, qty, limit, e, now):
        b = self.bot
        # saved and fsynced before the request: a crash after this line never re-sends
        self.set(t, entry_state=SENDING, entry_attempt=dict(at=b.iso(), qty=qty, limit=limit), entry_reason=None)
        self._raw = None
        try:
            resp = self.buyer.place_limit_buy(t, qty, limit)
        except AmbiguousOrderResult as err:
            self.set(t, entry_state=CHECKING, entry_checks=0,
                     entry_next_check=(now + timedelta(seconds=RECONCILE_GAP_SECONDS)).isoformat())
            b.event("entry: %s buy result unclear (%s); checking, will NOT resend" % (t, err))
            return
        except AuthError as err:   # 401/403: not executed. Most likely the key's order permission was removed.
            self.set(t, entry_state=REJECTED, entry_reason="API key refused the buy (%s)" % err.status)
            b.state.flag("entries_blocked", b.iso())
            b.event("entry: %s refused by Trading 212 (auth %s): no more buys today" % (t, err.status))
            b.notify.error("entry-auth", "buy refused: the API key has no order permission",
                           "%s\n\nNo more automatic buys today. Exits carry on if the key still allows them." % err)
            return
        except OrderRejected as err:
            self.set(t, entry_state=REJECTED, entry_reason=str(err))
            b.event("entry: %s buy rejected: %s" % (t, err))
            b.notify.error("entry-rejected", "%s: buy order rejected by Trading 212" % t, str(err))
            return
        oid = (resp or {}).get("id")
        deadline = now + timedelta(minutes=float(self.cfg["entry_fill_minutes"]))
        self.set(t, entry_state=PENDING, entry_order_id=oid, entry_deadline=deadline.isoformat())
        b.event("entry: sent limit buy %s x %s @ $%.2f (id %s), cancel if unfilled by %s"
                % (t, qty, limit, oid, clock.both_times(deadline)))

    def reconcile(self, t, now):
        rec, b = self.rec(t), self.bot
        nxt = clock.parse_ts(rec.get("entry_next_check"))
        if nxt is not None and now < nxt:
            return
        order = next((o for o in self.raw()[1] if order_ticker(o) == t and not is_sell(o)), None)
        if order is not None:
            deadline = now + timedelta(minutes=float(self.cfg["entry_fill_minutes"]))
            self.set(t, entry_state=PENDING, entry_order_id=order.get("id"), entry_deadline=deadline.isoformat())
            b.event("entry: %s buy order found after an unclear result (id %s)" % (t, order.get("id")))
            return
        pos = next((p for p in self.raw()[0] if position_ticker(p) == t), None)
        if float((pos or {}).get("quantity") or 0) > 0:
            self.filled(t, pos, None)
            return
        n = int(rec.get("entry_checks") or 0) + 1
        if n < RECONCILE_CHECKS:
            self.set(t, entry_state=CHECKING, entry_checks=n,
                     entry_next_check=(now + timedelta(seconds=RECONCILE_GAP_SECONDS)).isoformat())
            return
        self.set(t, entry_state=UNKNOWN, entry_checks=n, entry_reason="buy result unclear; nothing showed up")
        b.event("entry: %s buy result still unclear after %d checks; the bot will not retry" % (t, n))
        b.notify.urgent("entry-unknown:" + t, "check %s in the app: buy result unclear" % t,
                        "The bot sent a buy for %s and never got a clear answer. Nothing showed up in the "
                        "orders or positions after %d checks.\nThe bot will NOT retry. If a %s order or "
                        "position appears in the app, it is not managed: handle it yourself." % (t, n, t))

    def check_pending(self, t, now):
        rec, b = self.rec(t), self.bot
        oid = rec.get("entry_order_id")
        order = b.client.get_order(oid) if oid is not None and int(oid) >= 0 else None
        if order is not None and is_active(order):
            deadline = clock.parse_ts(rec.get("entry_deadline"))
            if deadline is not None and now >= deadline:
                self.expire(t, oid, order)
            return
        pos = b.positions_for(t)
        if float((pos or {}).get("quantity") or 0) > 0:
            self.filled(t, pos, order)
            return
        if oid is not None and oid in (b.state.flag("bot_cancelled") or []):
            self.set(t, entry_state=EXPIRED, entry_reason="not filled in time")
            return
        self.set(t, entry_state=SKIPPED, entry_reason="buy order cancelled outside the bot")
        b.event("entry: %s buy order %s is gone with nothing bought: treated as declined, never re-bought" % (t, oid))

    def expire(self, t, oid, order):
        b = self.bot
        b.event("entry: %s limit buy %s not filled in %s min: cancelling" % (t, oid, self.cfg["entry_fill_minutes"]))
        if not b.cancel_and_confirm(oid):
            b.notify.error("entry-cancel:" + t, "%s: could not confirm the buy order was cancelled" % t,
                           "Order %s. The bot will try again next check." % oid)
            return
        pos = b.positions_for(t)   # it may have filled, in part or in full, while cancelling
        if float((pos or {}).get("quantity") or 0) > 0:
            self.filled(t, pos, None)   # the order read before the cancel may be out of date
        else:
            self.set(t, entry_state=EXPIRED, entry_reason="not filled in %s min" % self.cfg["entry_fill_minutes"])

    def filled(self, t, pos, order):
        """The bot's buy filled. Shares beyond what the bot ordered are someone else's: hand over."""
        rec, b = self.rec(t), self.bot
        held = float(pos.get("quantity") or 0)
        ordered = float((rec.get("entry_attempt") or {}).get("qty") or 0)
        filled = (order or {}).get("filledQuantity")
        mine = min(held, float(filled)) if isinstance(filled, (int, float)) and filled > 0 else min(held, ordered)
        self.set(t, entry_state=FILLED, bought=True, bought_qty=mine)
        b.event("entry: %s buy filled, %s shares (average $%s)" % (t, mine, pos.get("averagePricePaid")))
        if held > mine + 1e-9:
            b.hand_over_quietly(t, "you hold %s shares, the bot bought %s: handed to you" % (held, mine))

    # ----- close-out (plan section 9) -----
    def close_out(self):
        """Cancel the bot's pending buys first and confirm, so nothing can fill after the close-out."""
        if self.mode != "live":
            return []
        failed = []
        for t in sorted(self.bot.managed):
            rec = self.rec(t)
            if rec.get("entry_state") not in (PENDING, CHECKING, SENDING):
                continue
            oid = rec.get("entry_order_id")
            if oid is not None and not self.bot.cancel_and_confirm(oid):
                failed.append("%s buy %s" % (t, oid))
                continue
            pos = self.bot.positions_for(t)
            if float((pos or {}).get("quantity") or 0) > 0:
                self.filled(t, pos, None)
            else:
                self.set(t, entry_state=EXPIRED, entry_reason="cancelled at the close-out")
        return failed

    # ----- for the summary -----
    def describe(self, rec):
        es, a = rec.get("entry_state"), rec.get("entry_attempt") or {}
        if es is None:
            return None
        if es == WOULD_BUY:
            return "Would buy %s @ limit %s" % (a.get("qty"), _usd(a.get("limit")))
        if es == FILLED:
            return "Bought %g (limit %s)" % (rec.get("bought_qty") or 0, _usd(a.get("limit")))
        if es == PENDING:
            return "Buy order open: %s @ limit %s" % (a.get("qty"), _usd(a.get("limit")))
        words = {SKIPPED: "Not bought", EXPIRED: "Not filled", REJECTED: "Rejected",
                 UNKNOWN: "Unclear: check the app", SENDING: "Unclear: check the app",
                 CHECKING: "Unclear: check the app"}
        return "%s: %s" % (words.get(es, es), rec.get("entry_reason") or "")


def _usd(v):
    return "-" if v is None else "$%.2f" % v


def is_bot_owned(rec):
    return bool(rec.get("bought")) and rec.get("state") != "MANUAL"

