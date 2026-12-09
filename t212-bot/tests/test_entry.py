"""Automatic entries (entry_orders.py, plan v3): mocked API, fake clock, invented prices."""
import json
import os
import shutil
import tempfile
import unittest

from fake_api import FakeClock, FakeT212, RecordingNotifier, make_client, ny

import bot as botmod
import entry_orders as eo
import state as st
from t212_client import T212Client

T = "AAL_US_EQ"


def e2(symbol="AAL", qty=10, entry=13.28, stop=13.00, target=13.80, level=13.25, minutes=10, buy=True,
       risk="PASS"):
    return dict(symbol=symbol, qty=qty, entry=entry, stop=stop, target=target, flat_by="15:55",
                risk_status=risk, level=level, triggered_at="10:06", minutes_since=minutes,
                vs_level_pct=0.2, buy=buy)


class H(object):
    """Bot + fake API with a plan written at 10:16 and the clock at 10:20 New York."""

    def __init__(self, entries, mode="live", start=None, cfg=None, schema=2, generated=None):
        self.tmp = tempfile.mkdtemp()
        self.clk = FakeClock(start or ny(2026, 11, 25, 10, 20))
        self.api = FakeT212(self.clk)
        self.notes = RecordingNotifier(self.clk)
        c = dict(botmod.DEFAULT_CONFIG)
        c.update(plan_dir=os.path.join(self.tmp, "plans"), state_dir=os.path.join(self.tmp, "state"),
                 heartbeat_email=False, entry_mode=mode)
        c.update(cfg or {})
        self.cfg = c
        os.makedirs(c["plan_dir"])
        day = self.clk.now().date()
        gen = generated or ny(day.year, day.month, day.day, 10, 16)
        with open(os.path.join(c["plan_dir"], "%s.json" % day), "w") as fh:
            json.dump(dict(schema_version=schema, profile="default", date=str(day), generated_at=gen.isoformat(),
                           positions=entries), fh)
        self.new_bot()

    def new_bot(self):
        """A fresh process: same files, same fake API (what a restart looks like)."""
        client = make_client(self.api, self.clk)
        buyer = make_client(self.api, self.clk, cls=eo.BuyClient) if self.cfg["entry_mode"] == "live" else None
        self.bot = botmod.Bot(client, self.notes, self.cfg, now_fn=self.clk.now, sleep=self.clk.sleep,
                              mono=self.clk.mono, buy_client=buyer)
        return self.bot

    def tick(self):
        return self.bot.tick()

    def rec(self, t=T):
        return self.bot.state.ticker(t)

    def buys(self):
        return self.api.posts("limit")

    def stops(self):
        return self.api.posts("stop")

    def buy_id(self, t=T):
        return self.rec(t)["entry_order_id"]

    def touch(self, name):
        open(os.path.join(self.cfg["state_dir"], name), "w").close()

    def close(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


class Base(unittest.TestCase):
    def h(self, *a, **kw):
        h = H(*a, **kw)
        self.addCleanup(h.close)
        return h


# ---------------- switches and the no-buy rule ----------------
class Switches(Base):
    def test_off_never_buys(self):
        h = self.h([e2()], mode="off")
        h.tick()
        self.assertEqual(h.buys(), [])
        self.assertIsNone(h.rec().get("entry_state"))

    def test_log_writes_would_buy_and_sends_nothing(self):
        h = self.h([e2()], mode="log")
        h.tick()
        self.assertEqual(h.buys(), [])
        self.assertEqual(h.rec()["entry_state"], eo.WOULD_BUY)
        self.assertEqual(h.rec()["entry_attempt"]["limit"], 13.38)   # 13.28 + 20% of the way to 13.80
        self.assertTrue(any("WOULD buy AAL_US_EQ x 10, limit $13.38" in e["text"] for e in h.bot.state.data["events"]))
        h.tick()
        self.assertEqual(len([e for e in h.bot.state.data["events"] if "WOULD buy" in e["text"]]), 1)

    def test_log_mode_still_manages_your_own_buy(self):
        h = self.h([e2()], mode="log")
        h.api.hold(T, 10, 13.30)
        h.tick()
        self.assertEqual(h.rec()["entry_state"], eo.SKIPPED)
        self.assertEqual(len(h.stops()), 1)   # v2 behaviour: your planned trade is protected

    def test_live_without_a_buy_client_is_log(self):
        h = self.h([e2()], mode="live")
        h.cfg["entry_mode"] = "live"
        b = botmod.Bot(make_client(h.api, h.clk), h.notes, h.cfg, now_fn=h.clk.now, sleep=h.clk.sleep,
                       mono=h.clk.mono)
        self.assertEqual(b.entries.mode, "log")

    def test_decide_entry_mode(self):
        d = botmod.decide_entry_mode
        self.assertEqual(d({}, {"entry_mode": "off"}, False)[:2], ("off", False))
        self.assertEqual(d({}, {"entry_mode": "live"}, False)[:2], ("log", False))
        self.assertEqual(d({"AUTO_ENTRY": "true"}, {"entry_mode": "live"}, True)[:2], ("log", False))
        self.assertEqual(d({"AUTO_ENTRY": "true"}, {"entry_mode": "live"}, False), ("live", True, None))
        self.assertEqual(d({}, {"entry_mode": "yes"}, False)[:2], ("off", False))

    def test_sell_client_still_cannot_buy(self):
        self.assertFalse(hasattr(T212Client, "place_limit_buy"))

    def test_buy_client_refuses_bad_orders(self):
        h = self.h([e2()])
        b = make_client(h.api, h.clk, cls=eo.BuyClient)
        b.allowed = {T}
        for qty, price, t in ((0, 13.3, T), (-1, 13.3, T), (1.5, 13.3, T), (1, 0, T), (1, 13.3, "TSLA_US_EQ")):
            with self.assertRaises(ValueError):
                b.place_limit_buy(t, qty, price)
        self.assertEqual(h.buys(), [])


# ---------------- the rules in plan section 6 ----------------
class Rules(Base):
    def skipped(self, h, t=T):
        h.tick()
        self.assertEqual(h.buys(), [])
        return h.rec(t).get("entry_state"), h.rec(t).get("entry_reason")

    def test_buy_false(self):
        s, why = self.skipped(self.h([e2(buy=False)]))
        self.assertEqual((s, why), (eo.SKIPPED, "not marked to buy by the morning job"))

    def test_schema_1_never_buys(self):
        h = self.h([dict(symbol="AAL", qty=10, entry=13.28, stop=13.0, target=13.8, flat_by="15:55",
                         risk_status="PASS")], schema=1)
        self.assertEqual(self.skipped(h)[1], "plan schema 1 (exits only)")

    def test_stale_pick(self):
        s, why = self.skipped(self.h([e2(minutes=31)]))   # 31 minutes old at the scan > 30
        self.assertIn("too old", why)

    def test_age_is_judged_at_the_scan_not_after_the_scoring(self):
        # today's case: 25 and 30 minutes old at 10:16, plan read at 10:23. Both are bought.
        h = self.h([e2(minutes=25), e2(symbol="F", qty=10, entry=11.0, stop=10.8, target=11.5, level=10.95,
                                       minutes=30)], start=ny(2026, 11, 25, 10, 23))
        h.tick()
        self.assertEqual(len(h.buys()), 2)

    def test_plan_read_too_late(self):
        h = self.h([e2(minutes=5)], start=ny(2026, 11, 25, 10, 32))   # 16 minutes after the 10:16 scan
        self.assertIn("plan read too late", self.skipped(h)[1])

    def test_before_the_window_waits(self):
        h = self.h([e2()], start=ny(2026, 11, 25, 9, 40), generated=ny(2026, 11, 25, 9, 38))
        self.assertEqual(self.skipped(h), (None, None))

    def test_after_the_window(self):
        h = self.h([e2(minutes=0)], start=ny(2026, 11, 25, 15, 31), generated=ny(2026, 11, 25, 15, 30))
        self.assertEqual(self.skipped(h)[1], "entry window closed at 15:30")

    def test_over_max_order_value(self):
        self.assertIn("max_order_value", self.skipped(self.h([e2(qty=30)]))[1])

    def test_short_of_cash(self):
        h = self.h([e2()])
        h.api.cash = 100.0
        self.assertIn("not enough cash", self.skipped(h)[1])

    def test_limit_not_below_target(self):
        self.assertIn("not between", self.skipped(self.h([e2(target=13.30)]))[1])

    def test_max_entries_per_day(self):
        h = self.h([e2(), e2(symbol="F", qty=10, entry=11.0, stop=10.8, target=11.5, level=10.95)],
                   cfg=dict(max_entries_per_day=1))
        h.tick()
        self.assertEqual(len(h.buys()), 1)
        self.assertEqual(h.rec("F_US_EQ")["entry_reason"], "max_entries_per_day (1) reached")

    def test_no_entries_switch_blocks_buys_not_exits(self):
        h = self.h([e2()])
        h.touch("NO_ENTRIES")
        self.assertEqual(self.skipped(h)[1], "NO_ENTRIES switch")

    def test_stop_switch_blocks_everything(self):
        h = self.h([e2()])
        h.touch("STOP")
        h.tick()
        self.assertEqual(h.buys(), [])
        self.assertIsNone(h.rec().get("entry_state"))


# ---------------- how high the limit goes ----------------
class LimitPrice(Base):
    def limit(self, *picks, **kw):
        h = self.h(list(picks), mode="log", **kw)
        h.tick()
        return h.rec()["entry_attempt"]["limit"]

    def test_pays_up_to_a_fifth_of_the_planned_gain(self):
        self.assertEqual(self.limit(e2()), 13.38)

    def test_setting_it_to_zero_keeps_the_plain_buffer(self):
        self.assertEqual(self.limit(e2(), cfg=dict(entry_chase_share_of_gain=0)), 13.31)   # 13.28 + 0.2%

    def test_never_below_the_plain_buffer(self):
        self.assertEqual(self.limit(e2(target=13.32)), 13.31)

    def test_capped_by_max_order_value(self):
        self.assertEqual(self.limit(e2(qty=22, target=16.0)), 13.63)   # 300 / 22 = 13.636

    def test_falls_back_when_fees_would_eat_half_the_gain(self):
        # gain 0.10 a share, fees about 0.04: paying 0.025 more would leave under half after fees
        self.assertEqual(self.limit(e2(target=13.38), cfg=dict(entry_chase_share_of_gain=0.5)), 13.31)

    def test_stop_and_target_never_change(self):
        h = self.h([e2()])
        h.tick()
        h.api.fill_buy(h.buy_id())
        h.tick()
        self.assertEqual(h.buys()[0][2]["limitPrice"], 13.38)
        self.assertEqual(h.stops()[0][2]["stopPrice"], 13.00)   # the engine's stop, not moved up


# ---------------- buying, fills, never twice ----------------
class Buying(Base):
    def test_buys_once_at_the_engine_price(self):
        h = self.h([e2()])
        h.tick()
        self.assertEqual(len(h.buys()), 1)
        self.assertEqual(h.buys()[0][2], dict(ticker=T, quantity=10.0, limitPrice=13.38, timeValidity="DAY"))
        self.assertEqual(h.rec()["entry_state"], eo.PENDING)
        self.assertEqual(h.tick(), 15)   # a pending buy is checked every 15 s
        self.assertEqual(len(h.buys()), 1)

    def test_fill_gets_a_stop_in_the_same_check(self):
        h = self.h([e2()])
        h.tick()
        h.api.fill_buy(h.buy_id())
        h.tick()
        self.assertEqual(h.rec()["entry_state"], eo.FILLED)
        self.assertEqual(h.rec()["bought_qty"], 10)
        self.assertEqual(len(h.stops()), 1)
        self.assertEqual(h.stops()[0][2]["quantity"], -10.0)
        self.assertEqual(h.notes.sent, [])

    def test_unfilled_buy_expires_and_is_cancelled(self):
        h = self.h([e2()])
        h.tick()
        h.clk.t += 11 * 60
        h.tick()
        self.assertEqual(h.rec()["entry_state"], eo.EXPIRED)
        self.assertEqual([c[1] for c in h.api.deletes()], ["/equity/orders/%d" % h.buy_id()])
        self.assertEqual(h.stops(), [])

    def test_partial_fill_then_expiry_protects_what_is_held(self):
        h = self.h([e2()])
        h.tick()
        h.api.fill_buy(h.buy_id(), qty=4)
        h.clk.t += 11 * 60
        h.tick()
        self.assertEqual(h.rec()["entry_state"], eo.FILLED)
        self.assertEqual(h.rec()["bought_qty"], 4)
        self.assertEqual(h.stops()[0][2]["quantity"], -4.0)

    def test_unclear_result_then_order_found_never_resends(self):
        h = self.h([e2()])
        h.api.fail[("POST", "/equity/orders/limit")] = ["timeout-after"]
        h.tick()
        self.assertEqual(h.rec()["entry_state"], eo.CHECKING)
        h.clk.t += 31
        h.tick()
        self.assertEqual(h.rec()["entry_state"], eo.PENDING)
        self.assertEqual(len(h.buys()), 1)

    def test_unclear_result_and_nothing_shows_up(self):
        h = self.h([e2()])
        h.api.fail[("POST", "/equity/orders/limit")] = ["timeout"]
        h.tick()
        for _ in range(4):
            h.clk.t += 31
            h.tick()
        self.assertEqual(h.rec()["entry_state"], eo.UNKNOWN)
        self.assertEqual(len(h.buys()), 1)
        urgent = [s for s in h.notes.subjects() if s.startswith("URGENT")]
        self.assertEqual(len(urgent), 1)
        self.assertIn("check AAL_US_EQ in the app", urgent[0])

    def test_restart_mid_attempt_reconciles_and_never_resends(self):
        h = self.h([e2()], start=ny(2026, 11, 25, 9, 40), generated=ny(2026, 11, 25, 9, 38))
        h.tick()   # loads the plan; before 09:45 nothing is bought
        h.bot.state.set(T, entry_state=eo.SENDING, entry_attempt=dict(qty=10, limit=13.31))
        h.new_bot()   # the process died right after saving the attempt
        h.clk.t += 10 * 60
        for _ in range(4):
            h.tick()
            h.clk.t += 31
        self.assertEqual(h.buys(), [])
        self.assertEqual(h.rec()["entry_state"], eo.UNKNOWN)

    def test_rejected_once_never_retried(self):
        h = self.h([e2()])
        h.api.fail[("POST", "/equity/orders/limit")] = [400]
        h.tick()
        h.tick()
        self.assertEqual(h.rec()["entry_state"], eo.REJECTED)
        self.assertEqual(len(h.buys()), 1)
        self.assertEqual(len([s for s in h.notes.subjects() if "rejected" in s]), 1)

    def test_key_without_order_permission_stops_buying_for_the_day(self):
        h = self.h([e2(), e2(symbol="F", qty=10, entry=11.0, stop=10.8, target=11.5, level=10.95)])
        h.api.fail[("POST", "/equity/orders/limit")] = [403, 403]
        h.tick()
        self.assertEqual(len(h.buys()), 1)
        self.assertEqual(h.rec()["entry_state"], eo.REJECTED)
        self.assertEqual(h.rec("F_US_EQ")["entry_reason"], "entries stopped for today")

    def test_you_cancel_the_pending_buy(self):
        h = self.h([e2()])
        h.tick()
        h.api.orders[h.buy_id()]["status"] = "CANCELLED"
        h.tick()
        h.tick()
        self.assertEqual(h.rec()["entry_state"], eo.SKIPPED)
        self.assertEqual(len(h.buys()), 1)


# ---------------- ownership (plan section 7.1) ----------------
class Ownership(Base):
    def test_your_planned_position_is_left_alone(self):
        h = self.h([e2()])
        h.api.hold(T, 10, 13.30)
        h.tick()
        h.api.positions[T]["currentPrice"] = 13.90   # over the target
        h.tick()
        self.assertEqual(h.rec()["entry_state"], eo.SKIPPED)
        self.assertIn("yours", h.rec()["entry_reason"])
        self.assertEqual((h.buys(), h.stops(), h.api.posts("market")), ([], [], []))
        self.assertEqual(h.notes.sent, [])

    def test_your_unplanned_position_raises_nothing(self):
        h = self.h([e2()])
        h.api.hold("TSLA_US_EQ", 1, 250.0, created="2026-11-01T10:00:00-05:00")
        h.tick()
        self.assertFalse(any(k.startswith("unmanaged:") for k in h.bot.state.data["flags"]))
        self.assertEqual(h.notes.sent, [])

    def test_you_add_shares_to_a_bot_position(self):
        h = self.h([e2()])
        h.tick()
        h.api.fill_buy(h.buy_id())
        h.tick()
        n_deletes = len(h.api.deletes())
        h.api.positions[T]["quantity"] = 15
        h.tick()
        self.assertEqual(h.rec()["state"], st.MANUAL)
        self.assertEqual(len(h.api.deletes()), n_deletes)
        self.assertEqual(h.notes.sent, [])

    def test_you_remove_the_bots_stop(self):
        h = self.h([e2()])
        h.tick()
        h.api.fill_buy(h.buy_id())
        h.tick()
        stop_id = h.rec()["stop_order_id"]
        h.api.orders[stop_id]["status"] = "CANCELLED"
        h.tick()
        self.assertEqual(h.rec()["state"], st.MANUAL)
        self.assertEqual(h.notes.sent, [])

    def test_bot_position_sold_then_you_rebuy(self):
        h = self.h([e2()])
        h.tick()
        h.api.fill_buy(h.buy_id())
        h.tick()
        h.api.positions[T]["quantity"] = 0
        h.tick()
        self.assertEqual(h.rec()["state"], st.STOPPED_OUT)
        h.api.hold(T, 10, 13.2)
        h.tick()
        self.assertEqual(h.rec()["state"], st.STOPPED_OUT)
        self.assertEqual(len(h.stops()), 1)


# ---------------- close-out and faster checks ----------------
class CloseOut(Base):
    def test_close_out_cancels_the_pending_buy_first_then_sells(self):
        h = self.h([e2(), e2(symbol="F", qty=10, entry=11.0, stop=10.8, target=11.5, level=10.95)],
                   cfg=dict(entry_fill_minutes=600))   # AAL's buy is still open at the close-out
        h.tick()
        h.api.fill_buy(h.buy_id("F_US_EQ"))
        h.tick()
        buy_id, stop_id = h.buy_id(), h.rec("F_US_EQ")["stop_order_id"]
        h.clk.t = (ny(2026, 11, 25, 15, 46) - h.clk.start).total_seconds()
        h.tick()
        deleted = [int(c[1].rsplit("/", 1)[1]) for c in h.api.deletes()]
        self.assertEqual(deleted[:2], [buy_id, stop_id])
        self.assertEqual(h.rec()["entry_state"], eo.EXPIRED)
        self.assertEqual(h.rec("F_US_EQ")["state"], st.CLOSED)
        self.assertEqual(h.api.positions["F_US_EQ"]["quantity"], 0)
        summary = [b for s, b in h.notes.sent if "summary" in s][0]
        self.assertIn("entry: Bought 10 (limit $11.10)", summary)

    def test_close_out_never_sells_your_position(self):
        h = self.h([e2()])
        h.api.hold(T, 10, 13.30)
        h.tick()
        h.clk.t = (ny(2026, 11, 25, 15, 46) - h.clk.start).total_seconds()
        h.tick()
        self.assertTrue(h.bot.state.flag("flatten_done"))
        self.assertEqual(h.api.posts("market"), [])
        self.assertEqual(h.api.positions[T]["quantity"], 10)

    def test_near_target_checks_every_15_seconds(self):
        h = self.h([e2()])
        h.tick()
        h.api.fill_buy(h.buy_id(), price=13.30)
        self.assertEqual(h.tick(), 60)
        h.api.positions[T]["currentPrice"] = 13.75   # within 0.5% of 13.80
        self.assertEqual(h.tick(), 15)
        h.api.positions[T]["currentPrice"] = 13.40
        self.assertEqual(h.tick(), 60)


class WaitingForThePlan(Base):
    def no_plan_yet(self, start):
        h = self.h([e2()], start=start)
        path = os.path.join(h.cfg["plan_dir"], "2026-11-25.json")
        os.rename(path, path + ".later")
        h.new_bot()
        return h, path

    def test_checks_every_5_seconds_while_buys_are_allowed(self):
        h, path = self.no_plan_yet(ny(2026, 11, 25, 10, 17))
        self.assertEqual(h.tick(), 5)
        os.rename(path + ".later", path)
        h.tick()
        self.assertEqual(len(h.buys()), 1)   # bought on the next check, seconds after the plan landed

    def test_back_to_60_seconds_after_the_entry_window(self):
        h, _ = self.no_plan_yet(ny(2026, 11, 25, 15, 31))
        self.assertEqual(h.tick(), 60)

    def test_not_before_the_open(self):
        h, _ = self.no_plan_yet(ny(2026, 11, 25, 9, 0))
        self.assertEqual(h.tick(), 60)


if __name__ == "__main__":
    unittest.main()
