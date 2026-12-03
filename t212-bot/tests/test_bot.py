import json
import logging
import os
import shutil
import tempfile
import unittest
from datetime import date

from fake_api import FakeClock, FakeT212, RecordingNotifier, make_client, ny
from notifier import Notifier

import bot as botmod
import exchange_clock as clock
import plan_loader
import state as st
from t212_client import (AmbiguousOrderResult, BuyOrderRefused, RateLimiter, T212Client,
                         auth_header)

DAY = date(2026, 11, 25)   # a normal Wednesday
logging.getLogger().addHandler(logging.NullHandler())   # keep test output quiet


def plan_entry(symbol="AAL", qty=22, entry=13.28, stop=13.14, target=13.56, risk="PASS", flat_by="15:55"):
    return dict(symbol=symbol, qty=qty, entry=entry, stop=stop, target=target, flat_by=flat_by,
                risk_status=risk)


class Harness(object):
    def __init__(self, entries=None, start=None, dry_run=False, cfg=None):
        self.tmp = tempfile.mkdtemp()
        self.clk = FakeClock(start or ny(2026, 11, 25, 10, 0))
        self.api = FakeT212(self.clk)
        self.client = make_client(self.api, self.clk, dry_run=dry_run)
        self.notes = RecordingNotifier(self.clk)
        c = dict(botmod.DEFAULT_CONFIG)
        c.update(plan_dir=os.path.join(self.tmp, "plans"), state_dir=os.path.join(self.tmp, "state"),
                 heartbeat_email=False)
        c.update(cfg or {})
        self.cfg = c
        os.makedirs(c["plan_dir"])
        if entries is not None:
            self.write_plan(entries)
        self.bot = botmod.Bot(self.client, self.notes, c, now_fn=self.clk.now, sleep=self.clk.sleep,
                              mono=self.clk.mono)

    def write_plan(self, entries, day=None, schema=1):
        day = day or self.clk.now().date()
        with open(os.path.join(self.cfg["plan_dir"], "%s.json" % day), "w") as fh:
            json.dump(dict(schema_version=schema, profile="default", date=str(day), positions=entries), fh)

    def tick(self):
        return self.bot.tick()

    def tstate(self, ticker="AAL_US_EQ"):
        return self.bot.state.ticker(ticker)["state"]

    def close(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


class Base(unittest.TestCase):
    def harness(self, *a, **kw):
        h = Harness(*a, **kw)
        self.addCleanup(h.close)
        return h


# ---------------- client ----------------
class ClientTests(Base):
    def test_auth_header_is_basic_key_secret(self):
        self.assertEqual(auth_header("KEY", "SECRET"), "Basic S0VZOlNFQ1JFVA==")

    def test_auth_header_sent_and_never_logged(self):
        h = self.harness()
        with self.assertLogs("t212.requests", level="INFO") as logs:
            h.client.get_positions()
        self.assertNotIn("S0VZOlNFQ1JFVA", "\n".join(logs.output))
        self.assertNotIn("SECRET", "\n".join(logs.output))

    def test_base_url_from_env(self):
        self.assertIn("demo.trading212.com", T212Client("demo", "k", "s").base)
        self.assertIn("live.trading212.com", T212Client("live", "k", "s").base)
        with self.assertRaises(ValueError):
            T212Client("paper", "k", "s")
        with self.assertRaises(ValueError):
            T212Client("demo", "", "s")

    def test_rate_limiter_spaces_calls_per_endpoint(self):
        clk = FakeClock(ny(2026, 11, 25, 10, 0))
        lim = RateLimiter(clock=clk.mono, sleep=clk.sleep, wall=clk.wall)
        lim.wait("stop")
        lim.wait("stop")
        self.assertAlmostEqual(clk.t, 2.0)
        lim.wait("positions")          # other endpoint: no wait
        self.assertAlmostEqual(clk.t, 2.0)
        lim.wait("orders")
        lim.wait("orders")
        self.assertAlmostEqual(clk.t, 7.0)

    def test_429_on_get_waits_for_reset_then_retries(self):
        h = self.harness()
        h.api.fail[("GET", "/equity/positions")] = [429]
        h.api.hold("AAL_US_EQ", 5, 13.3)
        out = h.client.get_positions()
        self.assertEqual(len(out), 1)
        self.assertGreaterEqual(h.clk.t, 3.0)     # waited until x-ratelimit-reset
        self.assertEqual(len([c for c in h.api.calls if c[1] == "/equity/positions"]), 2)

    def test_get_retries_5xx_then_gives_up(self):
        h = self.harness()
        h.api.fail[("GET", "/equity/orders")] = [500, 502, "timeout", 503]
        with self.assertRaises(Exception):
            h.client.get_orders()
        self.assertEqual(len([c for c in h.api.calls if c[1] == "/equity/orders"]), 4)

    def test_order_post_never_retried_on_timeout(self):
        h = self.harness()
        h.api.fail[("POST", "/equity/orders/stop")] = ["timeout"]
        with self.assertRaises(AmbiguousOrderResult):
            h.client.place_stop_sell("AAL_US_EQ", -5, 13.0)
        self.assertEqual(len(h.api.posts("stop")), 1)

    def test_order_post_5xx_and_429_are_ambiguous(self):
        h = self.harness()
        h.api.fail[("POST", "/equity/orders/market")] = [503, 429]
        for _ in range(2):
            with self.assertRaises(AmbiguousOrderResult):
                h.client.place_market_sell("AAL_US_EQ", -5)
        self.assertEqual(len(h.api.posts("market")), 2)

    def test_no_buy_orders_possible(self):
        h = self.harness()
        for fn in (lambda: h.client.place_stop_sell("AAL_US_EQ", 5, 13.0),
                   lambda: h.client.place_market_sell("AAL_US_EQ", 5),
                   lambda: h.client.place_market_sell("AAL_US_EQ", 0)):
            with self.assertRaises(BuyOrderRefused):
                fn()
        self.assertEqual(h.api.posts(), [])
        # and no buy-capable method exists at all
        names = [n for n in dir(T212Client) if "buy" in n.lower() or "limit" in n.lower()]
        self.assertEqual(names, [])

    def test_dry_run_client_never_sends_orders(self):
        h = self.harness(dry_run=True)
        r = h.client.place_stop_sell("AAL_US_EQ", -5, 13.0)
        h.client.place_market_sell("AAL_US_EQ", -5)
        h.client.cancel_order(123)
        self.assertLess(r["id"], 0)
        self.assertEqual([c for c in h.api.calls if c[0] != "GET"], [])


# ---------------- plan ----------------
class PlanTests(Base):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)

    def write(self, data, day="2026-11-25"):
        with open(os.path.join(self.dir, day + ".json"), "w") as fh:
            json.dump(data, fh)

    def test_missing_plan_is_none(self):
        self.assertIsNone(plan_loader.load_plan(self.dir, "2026-11-25"))

    def test_schema_and_date_mismatch_refused(self):
        self.write(dict(schema_version=3, date="2026-11-25", positions=[]))
        with self.assertRaises(plan_loader.PlanError):
            plan_loader.load_plan(self.dir, "2026-11-25")
        self.write(dict(schema_version=1, date="2026-11-24", positions=[]))
        with self.assertRaises(plan_loader.PlanError):
            plan_loader.load_plan(self.dir, "2026-11-25")
        with open(os.path.join(self.dir, "2026-11-25.json"), "w") as fh:
            fh.write("{not json")
        with self.assertRaises(plan_loader.PlanError):
            plan_loader.load_plan(self.dir, "2026-11-25")

    def test_entry_validation(self):
        self.write(dict(schema_version=1, date="2026-11-25", positions=[
            plan_entry("AAL"),
            plan_entry("BAD1", stop=14.0),                 # stop above entry
            plan_entry("BAD2", qty=0),
            plan_entry("BAD3", qty=None),
            plan_entry("BLK", risk="BLOCK"),
            plan_entry("BAD4", flat_by="25:99"),
            plan_entry("DUP"), plan_entry("DUP"),
        ]))
        p = plan_loader.load_plan(self.dir, "2026-11-25")
        self.assertEqual([e["symbol"] for e in p.managed], ["AAL"])
        self.assertEqual(sorted(s for s, _ in p.rejected), ["BAD1", "BAD2", "BAD3", "BAD4", "BLK", "DUP"])


# ---------------- clock ----------------
class ClockTests(unittest.TestCase):
    def test_fallback_weekday_weekend_holiday_early_close(self):
        s = clock.fallback_session(date(2026, 11, 25))
        self.assertEqual((s.open.hour, s.open.minute, s.close.hour), (9, 30, 16))
        self.assertFalse(clock.fallback_session(date(2026, 11, 28)).is_trading_day)   # Saturday
        self.assertFalse(clock.fallback_session(date(2026, 11, 26)).is_trading_day)   # Thanksgiving
        self.assertEqual(clock.fallback_session(date(2026, 11, 27)).close.hour, 13)   # early close

    def test_flatten_time_is_min_of_flat_by_and_close_minus_n(self):
        s = clock.fallback_session(date(2026, 11, 25))
        self.assertEqual(s.flatten_time("15:55", 15).strftime("%H:%M"), "15:45")
        self.assertEqual(s.flatten_time("15:30", 15).strftime("%H:%M"), "15:30")
        early = clock.fallback_session(date(2026, 11, 27))
        self.assertEqual(early.flatten_time("15:55", 15).strftime("%H:%M"), "12:45")

    def test_schedule_from_t212_events(self):
        sched = dict(id=71, timeEvents=[
            dict(date="2026-11-25T14:30:00.000Z", type="OPEN"),
            dict(date="2026-11-25T21:00:00.000Z", type="CLOSE"),
            dict(date="2026-11-27T14:30:00Z", type="OPEN"),
            dict(date="2026-11-27T18:00:00Z", type="CLOSE"),
        ])
        ex = [dict(id=1, workingSchedules=[sched])]
        s = clock.today_session(date(2026, 11, 25), ex, 71)
        self.assertEqual((s.source, s.open.strftime("%H:%M"), s.close.strftime("%H:%M")), ("t212", "09:30", "16:00"))
        self.assertFalse(clock.today_session(date(2026, 11, 26), ex, 71).is_trading_day)
        self.assertEqual(clock.today_session(date(2026, 11, 27), ex, 71).close.strftime("%H:%M"), "13:00")
        # outside the schedule's range -> fallback
        self.assertEqual(clock.today_session(date(2026, 12, 2), ex, 71).source, "fallback")

    REAL = dict(id=71, timeEvents=[   # shape copied from the demo account, 2026-11-24
        dict(date="2026-11-24T09:00:00.000Z", type="PRE_MARKET_OPEN"),
        dict(date="2026-11-24T14:30:00.000Z", type="OPEN"),
        dict(date="2026-11-24T21:00:00.000Z", type="AFTER_HOURS_OPEN"),
        dict(date="2026-11-25T01:00:00.000Z", type="OVERNIGHT_OPEN"),
        dict(date="2026-11-25T09:00:00.000Z", type="PRE_MARKET_OPEN"),
        dict(date="2026-11-25T14:30:00.000Z", type="OPEN"),
        dict(date="2026-11-25T21:00:00.000Z", type="AFTER_HOURS_OPEN"),
        dict(date="2026-11-26T01:00:00.000Z", type="OVERNIGHT_OPEN"),
        # 26th Thanksgiving: no OPEN
        dict(date="2026-11-27T09:00:00.000Z", type="PRE_MARKET_OPEN"),
        dict(date="2026-11-27T14:30:00.000Z", type="OPEN"),
        dict(date="2026-11-27T18:00:00.000Z", type="AFTER_HOURS_OPEN"),
        dict(date="2026-11-27T22:00:00.000Z", type="AFTER_HOURS_CLOSE"),
        dict(date="2026-11-30T09:00:00.000Z", type="PRE_MARKET_OPEN"),
        dict(date="2026-11-30T14:30:00.000Z", type="OPEN"),
        dict(date="2026-12-01T09:00:00.000Z", type="PRE_MARKET_OPEN"),
    ])

    def test_real_t212_schedule_format(self):
        ex = [dict(id=1, workingSchedules=[self.REAL])]
        s = clock.today_session(date(2026, 11, 24), ex, 71)
        self.assertEqual((s.source, s.open.strftime("%H:%M"), s.close.strftime("%H:%M")), ("t212", "09:30", "16:00"))
        self.assertFalse(clock.today_session(date(2026, 11, 26), ex, 71).is_trading_day)     # holiday
        early = clock.today_session(date(2026, 11, 27), ex, 71)
        self.assertEqual(early.close.strftime("%H:%M"), "13:00")                               # early close
        self.assertEqual(early.flatten_time("15:55", 15).strftime("%H:%M"), "12:45")
        self.assertFalse(clock.today_session(date(2026, 11, 28), ex, 71).is_trading_day)     # Saturday
        # open listed, close not yet in the data -> calendar close
        self.assertEqual(clock.today_session(date(2026, 11, 30), ex, 71).close.strftime("%H:%M"), "16:00")

    def test_t212_closed_on_a_calendar_trading_day_is_trusted_and_flagged(self):
        sched = dict(id=71, timeEvents=[dict(date="2026-11-23T14:30:00Z", type="OPEN"),
                                        dict(date="2026-11-23T21:00:00Z", type="AFTER_HOURS_OPEN"),
                                        dict(date="2026-11-25T14:30:00Z", type="OPEN")])
        s = clock.today_session(date(2026, 11, 24), [dict(workingSchedules=[sched])], 71)
        self.assertFalse(s.is_trading_day)
        self.assertTrue(s.disagrees)

    def test_known_holiday_never_trades_even_if_schedule_says_open(self):
        sched = dict(id=71, timeEvents=[dict(date="2026-11-26T14:30:00Z", type="OPEN"),
                                        dict(date="2026-11-26T21:00:00Z", type="CLOSE")])
        s = clock.today_session(date(2026, 11, 26), [dict(workingSchedules=[sched])], 71)
        self.assertFalse(s.is_trading_day)

    def test_dst_mismatch_week_uses_ny_time(self):
        # 2026-03-09: US already on EDT, UK still on GMT -> open is 13:30 UK, not 14:30
        s = clock.fallback_session(date(2026, 3, 9))
        self.assertEqual(clock.both_times(s.open), "09:30 NY / 13:30 UK")


# ---------------- bot behaviour ----------------
class BotTests(Base):
    def test_places_stop_for_held_qty(self):
        h = self.harness([plan_entry()])
        h.api.hold("AAL_US_EQ", 22, 13.30)
        h.tick()
        posts = h.api.posts("stop")
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0][2], dict(ticker="AAL_US_EQ", quantity=-22.0, stopPrice=13.14, timeValidity="DAY"))
        self.assertEqual(h.tstate(), st.PROTECTED)

    def test_no_position_no_action(self):
        h = self.harness([plan_entry()])
        h.tick()
        self.assertEqual(h.api.posts(), [])
        self.assertEqual(h.tstate(), st.PLANNED)

    def test_duplicate_stop_prevention(self):
        h = self.harness([plan_entry()])
        h.api.hold("AAL_US_EQ", 22, 13.30)
        h.api.add_order("AAL_US_EQ", -22, "STOP", 13.14)
        for _ in range(3):
            h.tick()
            h.clk.sleep(15)
        self.assertEqual(h.api.posts(), [])
        self.assertEqual(h.tstate(), st.PROTECTED)

    def test_repeated_cycles_place_only_one_stop(self):
        h = self.harness([plan_entry()])
        h.api.hold("AAL_US_EQ", 22, 13.30)
        for _ in range(5):
            h.tick()
            h.clk.sleep(15)
        self.assertEqual(len(h.api.posts("stop")), 1)

    def test_partial_fill_then_more_shares_replaces_stop(self):
        h = self.harness([plan_entry()])
        h.api.hold("AAL_US_EQ", 10, 13.30)          # partial fill
        h.tick()
        self.assertEqual(h.api.posts("stop")[0][2]["quantity"], -10.0)
        h.api.positions["AAL_US_EQ"]["quantity"] = 22   # rest filled
        h.clk.sleep(15)
        h.tick()
        self.assertEqual(len(h.api.deletes()), 1)
        self.assertEqual(h.api.posts("stop")[-1][2]["quantity"], -22.0)
        active = [o for o in h.api.orders.values() if o["status"] == "NEW"]
        self.assertEqual(len(active), 1)

    def test_take_profit_cancels_stop_then_market_sells(self):
        h = self.harness([plan_entry()])
        h.api.hold("AAL_US_EQ", 22, 13.30)
        h.tick()
        h.api.positions["AAL_US_EQ"]["currentPrice"] = 13.60
        h.clk.sleep(15)
        h.tick()
        kinds = [(c[0], c[1].split("/")[-1]) for c in h.api.calls if c[0] in ("POST", "DELETE")]
        self.assertEqual(kinds[0], ("POST", "stop"))
        self.assertEqual(kinds[1][0], "DELETE")
        self.assertEqual(kinds[2], ("POST", "market"))
        self.assertEqual(h.api.posts("market")[0][2]["quantity"], -22.0)
        self.assertEqual(h.tstate(), st.CLOSED)

    def test_take_profit_when_stop_fills_during_cancel(self):
        h = self.harness([plan_entry()])
        h.api.hold("AAL_US_EQ", 22, 13.30)
        h.tick()
        h.api.stop_fills_on_cancel.add("AAL_US_EQ")
        h.api.positions["AAL_US_EQ"]["currentPrice"] = 13.60
        h.clk.sleep(15)
        h.tick()
        self.assertEqual(h.api.posts("market"), [])
        self.assertEqual(h.tstate(), st.STOPPED_OUT)

    def test_failed_take_profit_sell_reprotects(self):
        h = self.harness([plan_entry()])
        h.api.hold("AAL_US_EQ", 22, 13.30)
        h.tick()
        h.api.positions["AAL_US_EQ"]["currentPrice"] = 13.60
        h.api.fail[("POST", "/equity/orders/market")] = [400]
        h.clk.sleep(15)
        h.tick()
        self.assertEqual(len(h.api.posts("stop")), 2)     # original + re-placed
        self.assertTrue(any("URGENT" in s for s in h.notes.subjects()))
        active = [o for o in h.api.orders.values() if o["status"] == "NEW" and o["type"] == "STOP"]
        self.assertEqual(len(active), 1)

    def test_price_already_below_stop_market_sells(self):
        h = self.harness([plan_entry()])
        h.api.hold("AAL_US_EQ", 22, 13.00)
        h.tick()
        self.assertEqual(h.api.posts("stop"), [])
        self.assertEqual(h.api.posts("market")[0][2]["quantity"], -22.0)
        self.assertEqual(h.tstate(), st.STOPPED_OUT)

    def test_stop_fills_on_server_marks_stopped_out(self):
        h = self.harness([plan_entry()])
        h.api.hold("AAL_US_EQ", 22, 13.30)
        h.tick()
        oid = h.bot.state.ticker("AAL_US_EQ")["stop_order_id"]
        h.api.orders[oid]["status"] = "FILLED"
        h.api.positions["AAL_US_EQ"]["quantity"] = 0
        h.clk.sleep(15)
        h.tick()
        self.assertEqual(h.tstate(), st.STOPPED_OUT)

    def test_unmanaged_positions_are_never_touched(self):
        h = self.harness([plan_entry()])
        h.api.hold("TSLA_US_EQ", 3, 250.0)
        h.api.add_order("TSLA_US_EQ", -3, "STOP", 200.0)
        h.api.hold("AAL_US_EQ", 22, 13.30)
        h.tick()
        h.clk.t = (ny(2026, 11, 25, 15, 46) - h.clk.start).total_seconds()
        h.tick()   # flatten
        touched = set(c[2]["ticker"] for c in h.api.posts())
        self.assertEqual(touched, {"AAL_US_EQ"})
        tsla_order = [o for o in h.api.orders.values() if o["ticker"] == "TSLA_US_EQ"][0]
        self.assertEqual(tsla_order["status"], "NEW")
        self.assertEqual(h.api.positions["TSLA_US_EQ"]["quantity"], 3)

    def test_old_holding_in_plan_is_refused(self):
        h = self.harness([plan_entry()])
        h.api.hold("AAL_US_EQ", 22, 13.30, created="2026-10-01T15:00:00Z")
        h.tick()
        self.assertEqual(h.api.posts(), [])
        self.assertEqual(h.tstate(), st.ERROR)
        self.assertTrue(any("URGENT" in s for s in h.notes.subjects()))

    def test_implausible_price_refused(self):
        h = self.harness([plan_entry()])
        h.api.hold("AAL_US_EQ", 22, 1330.0)    # e.g. pence vs dollars
        h.tick()
        self.assertEqual(h.api.posts(), [])
        self.assertEqual(h.tstate(), st.ERROR)

    def test_order_value_cap(self):
        h = self.harness([plan_entry()], cfg=dict(max_order_value=100.0))
        h.api.hold("AAL_US_EQ", 22, 13.30)     # ~292 > 100
        h.tick()
        self.assertEqual(h.api.posts(), [])
        self.assertEqual(h.tstate(), st.ERROR)

    def test_ambiguous_stop_waits_and_reconciles(self):
        h = self.harness([plan_entry()])
        h.api.hold("AAL_US_EQ", 22, 13.30)
        h.api.fail[("POST", "/equity/orders/stop")] = ["timeout-after"]   # it DID get placed
        h.tick()
        h.clk.sleep(15)
        h.tick()
        h.clk.sleep(40)
        h.tick()
        self.assertEqual(len(h.api.posts("stop")), 1)   # never duplicated
        self.assertEqual(h.tstate(), st.PROTECTED)

    def test_flatten_sells_planned_and_verifies(self):
        h = self.harness([plan_entry(), plan_entry("SPY", qty=1, entry=200, stop=190, target=220)],
                         cfg=dict(max_order_value=1000))
        h.api.hold("AAL_US_EQ", 22, 13.30)
        h.api.hold("SPY_US_EQ", 1, 201.0)
        h.tick()
        h.clk.t = (ny(2026, 11, 25, 15, 45) - h.clk.start).total_seconds()
        h.tick()
        self.assertEqual(h.api.positions["AAL_US_EQ"]["quantity"], 0)
        self.assertEqual(h.api.positions["SPY_US_EQ"]["quantity"], 0)
        self.assertEqual(h.tstate(), st.CLOSED)
        self.assertTrue(h.bot.state.flag("flatten_done"))
        self.assertTrue(any("summary" in s for s in h.notes.subjects()))
        n = len(h.api.posts())
        h.clk.sleep(15)
        h.tick()     # nothing more after flatten
        self.assertEqual(len(h.api.posts()), n)

    def test_flatten_incomplete_sends_urgent(self):
        h = self.harness([plan_entry()])
        h.api.hold("AAL_US_EQ", 22, 13.30)
        h.tick()
        h.api.market_fills = False
        h.clk.t = (ny(2026, 11, 25, 15, 45) - h.clk.start).total_seconds()
        h.tick()
        self.assertTrue(any(s.startswith("URGENT") and "INCOMPLETE" in s for s in h.notes.subjects()))
        # one market sell only: the pending one is not duplicated on retries
        self.assertEqual(len(h.api.posts("market")), 1)

    def test_stop_kill_switch(self):
        h = self.harness([plan_entry()])
        h.api.hold("AAL_US_EQ", 22, 13.30)
        os.makedirs(h.cfg["state_dir"], exist_ok=True)
        open(os.path.join(h.cfg["state_dir"], "STOP"), "w").close()
        h.tick()
        h.clk.sleep(15)
        h.tick()
        self.assertEqual(h.api.posts(), [])
        self.assertEqual(sum("STOP kill switch" in s for s in h.notes.subjects()), 1)

    def test_flatten_now_kill_switch_is_consumed(self):
        h = self.harness([plan_entry()])
        h.api.hold("AAL_US_EQ", 22, 13.30)
        h.tick()
        open(os.path.join(h.cfg["state_dir"], "FLATTEN_NOW"), "w").close()
        h.clk.sleep(15)
        h.tick()
        self.assertEqual(h.api.positions["AAL_US_EQ"]["quantity"], 0)
        self.assertFalse(os.path.exists(os.path.join(h.cfg["state_dir"], "FLATTEN_NOW")))

    def test_circuit_breaker_flattens_and_halts(self):
        h = self.harness([plan_entry()])
        h.api.hold("AAL_US_EQ", 22, 13.30, upl=-31.0)
        h.tick()
        self.assertEqual(h.api.positions["AAL_US_EQ"]["quantity"], 0)
        self.assertTrue(h.bot.state.flag("halted"))

    def test_dry_run_sends_no_orders_and_logs_once(self):
        h = self.harness([plan_entry()], dry_run=True)
        h.api.hold("AAL_US_EQ", 22, 13.30)
        for _ in range(4):
            h.tick()
            h.clk.sleep(15)
        h.api.positions["AAL_US_EQ"]["currentPrice"] = 13.60
        h.tick()
        h.clk.t = (ny(2026, 11, 25, 15, 45) - h.clk.start).total_seconds()
        h.tick()
        self.assertEqual([c for c in h.api.calls if c[0] != "GET"], [])
        ev = [e["text"] for e in h.bot.state.data["events"]]
        self.assertEqual(sum("stop sell placed" in e for e in ev), 1)
        self.assertEqual(sum("market sell" in e for e in ev), 1)   # take-profit; flatten skips it

    def test_dry_run_summary_shows_cancel_before_sell(self):
        h = self.harness([plan_entry()], dry_run=True)
        h.api.hold("AAL_US_EQ", 4, 13.30)
        h.api.add_order("AAL_US_EQ", -4, "STOP", 13.20)    # your own stop
        h.tick()
        h.clk.t = (ny(2026, 11, 25, 15, 45) - h.clk.start).total_seconds()
        h.tick()
        import flatten
        text = flatten.summary_text(h.bot)
        self.assertIn("nothing below was sent", text)
        i_cancel, i_sell = text.index("WOULD cancel AAL_US_EQ STOP"), text.index("WOULD send market sell AAL_US_EQ x 4")
        self.assertLess(i_cancel, i_sell)
        self.assertEqual([c for c in h.api.calls if c[0] != "GET"], [])

    def test_summary_and_alerts_are_html_with_text_fallback(self):
        h = self.harness([plan_entry()])
        h.api.hold("AAL_US_EQ", 22, 13.30, created="2026-10-01T15:00:00Z")   # -> URGENT needs you
        h.tick()
        h.clk.t = (ny(2026, 11, 25, 15, 45) - h.clk.start).total_seconds()
        h.tick()
        self.assertEqual(len(h.notes.sent), 2)
        urgent_html, summary_html = h.notes.html
        self.assertIn("<!doctype html>", urgent_html)
        self.assertIn("Open the Trading 212 app", urgent_html)
        self.assertIn("AAL", summary_html)
        self.assertIn("Needs you", summary_html)
        self.assertTrue(all(body for _, body in h.notes.sent))    # plain text always there

    def test_summary_shows_currency_fees_and_result_after_fees(self):
        h = self.harness([plan_entry()])
        h.api.hold("AAL_US_EQ", 22, 13.30, upl=2.00, cost=200.0)    # value 202 -> fees 0.15% x (200 + 202)
        h.tick()
        h.clk.t = (ny(2026, 11, 25, 15, 45) - h.clk.start).total_seconds()
        h.tick()
        import flatten
        fees, net = flatten.fee_totals(h.bot)
        self.assertAlmostEqual(fees, 0.60, places=2)
        self.assertAlmostEqual(net, 1.40, places=2)
        text = flatten.summary_text(h.bot)
        self.assertIn("Estimated currency fees (0.15% on each buy and sell): 0.60", text)
        self.assertIn("Approximate P&L after fees: 1.40", text)
        html = h.notes.html[-1]
        self.assertIn("after fees", html)
        self.assertIn("est. fees", html)

    def test_fee_rate_comes_from_config(self):
        h = self.harness([plan_entry()])
        h.bot.cfg["fx_fee_pct"] = 0.5
        h.api.hold("AAL_US_EQ", 22, 13.30, upl=0.0, cost=100.0)
        h.tick()
        import flatten
        self.assertAlmostEqual(flatten.fee_totals(h.bot)[0], 1.00, places=2)

    def test_no_fee_line_without_cost_data(self):
        h = self.harness([plan_entry()])
        h.api.hold("AAL_US_EQ", 22, 13.30, upl=1.0)    # older API reply: no totalCost
        h.tick()
        import flatten
        self.assertEqual(flatten.fee_totals(h.bot), (None, None))
        self.assertNotIn("currency fees", flatten.summary_text(h.bot))

    def test_restart_reconciles_from_api(self):
        h = self.harness([plan_entry()])
        h.api.hold("AAL_US_EQ", 22, 13.30)
        h.tick()
        # new process, same state dir
        h.bot = botmod.Bot(h.client, h.notes, h.cfg, now_fn=h.clk.now, sleep=h.clk.sleep, mono=h.clk.mono)
        h.clk.sleep(15)
        h.tick()
        self.assertEqual(len(h.api.posts("stop")), 1)

    def test_stop_removed_by_hand_hands_ticker_over(self):
        h = self.harness([plan_entry()])
        h.api.hold("AAL_US_EQ", 22, 13.30)
        h.tick()
        for o in h.api.orders.values():       # you cancel the stop in the app
            o["status"] = "CANCELLED"
        for _ in range(3):
            h.clk.sleep(60)
            h.tick()
        self.assertEqual(len(h.api.posts("stop")), 1)    # not re-placed
        self.assertEqual(h.tstate(), st.MANUAL)
        self.assertEqual(sum("handed it to you" in s for s in h.notes.subjects()), 1)
        h.clk.t = (ny(2026, 11, 25, 15, 46) - h.clk.start).total_seconds()
        h.tick()                                # flatten leaves it alone
        self.assertEqual(h.api.posts("market"), [])
        self.assertEqual(h.api.positions["AAL_US_EQ"]["quantity"], 22)

    def test_bot_replacing_its_own_stop_is_not_a_hand_over(self):
        h = self.harness([plan_entry()])
        h.api.hold("AAL_US_EQ", 10, 13.30)
        h.tick()
        h.api.positions["AAL_US_EQ"]["quantity"] = 22
        h.clk.sleep(60)
        h.tick()
        h.clk.sleep(60)
        h.tick()
        self.assertEqual(h.tstate(), st.PROTECTED)

    def test_no_per_trade_emails(self):
        h = self.harness([plan_entry()])
        h.api.hold("AAL_US_EQ", 22, 13.30)
        h.tick()                                # stop placed
        h.api.positions["AAL_US_EQ"]["currentPrice"] = 13.60
        h.clk.sleep(60)
        h.tick()                                # take profit, sold
        self.assertEqual(h.tstate(), st.CLOSED)
        self.assertEqual(h.notes.subjects(), [])
        h.clk.t = (ny(2026, 11, 25, 15, 46) - h.clk.start).total_seconds()
        h.tick()
        self.assertEqual(len(h.notes.subjects()), 1)
        self.assertIn("daily summary", h.notes.subjects()[0])

    def test_repeated_errors_email_once_per_day(self):
        h = self.harness([plan_entry()])
        h.api.hold("AAL_US_EQ", 22, 13.30)
        h.api.fail[("POST", "/equity/orders/stop")] = [503] * 50
        for _ in range(40):                     # 40 minutes of failures
            h.tick()
            h.clk.sleep(60)
        self.assertEqual(sum("unclear" in s for s in h.notes.subjects()), 1)


    def test_untradable_symbol_skipped(self):
        h = self.harness([plan_entry("ZZZZ")])
        h.tick()
        self.assertEqual(h.bot.state.ticker("ZZZZ")["state"], st.SKIPPED)

    def test_max_positions(self):
        h = self.harness([plan_entry("AAL"), plan_entry("SPY", entry=200, stop=190, target=220)],
                         cfg=dict(max_positions=1))
        h.tick()
        self.assertEqual(sorted(h.bot.managed), ["AAL_US_EQ"])

    def test_bad_plan_alerts_once(self):
        h = self.harness()
        h.write_plan([plan_entry()], schema=9)
        h.tick()
        h.clk.sleep(60)
        h.tick()
        self.assertEqual(sum("plan file refused" in s for s in h.notes.subjects()), 1)

    def test_t212_says_closed_bot_idles_and_emails_once(self):
        h = self.harness([plan_entry()])
        h.api.exchanges = [dict(id=1, workingSchedules=[dict(id=71, timeEvents=[
            dict(date="2026-11-24T14:30:00Z", type="OPEN"),
            dict(date="2026-11-26T14:30:00Z", type="OPEN")])])]
        h.api.hold("AAL_US_EQ", 22, 13.30)
        for _ in range(3):
            h.tick()
            h.clk.sleep(600)
        self.assertEqual(h.api.posts(), [])
        self.assertEqual(sum("market closed" in s for s in h.notes.subjects()), 1)

    def test_holiday_does_nothing(self):
        h = self.harness([plan_entry()], start=ny(2026, 11, 26, 10, 0))
        h.api.hold("AAL_US_EQ", 22, 13.30)
        self.assertEqual(h.tick(), 600)
        self.assertEqual(h.api.posts(), [])

    def test_outside_hours_does_nothing(self):
        h = self.harness([plan_entry()], start=ny(2026, 11, 25, 8, 0))
        h.api.hold("AAL_US_EQ", 22, 13.30)
        h.tick()
        self.assertEqual(h.api.posts(), [])


class PruneTests(unittest.TestCase):
    def test_prunes_only_dated_files_older_than_30_days(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        state_dir, plan_dir = os.path.join(d, "state"), os.path.join(d, "plans")
        os.makedirs(state_dir)
        os.makedirs(plan_dir)
        old = ["state-2026-10-01.json", "notified-2026-10-01.json", "discovery-20261001-155640.json",
               "FLATTEN_NOW.done-2026-10-01", "trades.log.2026-10-01", "requests.log.2026-10-01"]
        keep = ["state-2026-11-20.json", "notified-2026-11-24.json", "trades.log", "requests.log",
                "instruments.json", "STOP", "trades.log.2026-11-23"]
        for n in old + keep:
            open(os.path.join(state_dir, n), "w").close()
        for n in ("2026-10-01.json", "2026-11-24.json"):
            open(os.path.join(plan_dir, n), "w").close()
        stale = os.path.join(state_dir, "trades.log.3")        # old size-based rotation
        open(stale, "w").close()
        os.utime(stale, (0, 0))
        removed = botmod.prune_old_files(state_dir, plan_dir, date(2026, 11, 25), 30)
        self.assertEqual(sorted(os.path.basename(p) for p in removed),
                         sorted(old + ["2026-10-01.json", "trades.log.3"]))
        self.assertEqual(sorted(os.listdir(state_dir)), sorted(keep))
        self.assertEqual(os.listdir(plan_dir), ["2026-11-24.json"])

    def test_new_day_prunes(self):
        h = Harness([plan_entry()])
        self.addCleanup(h.close)
        os.makedirs(h.cfg["state_dir"], exist_ok=True)
        open(os.path.join(h.cfg["state_dir"], "state-2026-09-01.json"), "w").close()
        h.tick()
        self.assertFalse(os.path.exists(os.path.join(h.cfg["state_dir"], "state-2026-09-01.json")))


class NotifierTests(unittest.TestCase):
    def test_once_per_key_per_day_survives_restart(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        clk = FakeClock(ny(2026, 11, 25, 10, 0))
        sent = []
        env = dict(SMTP_USER="u", SMTP_PASS="p", MAIL_TO="t")
        mk = lambda: Notifier(env, sender=lambda s, b, h=None: sent.append(s), clock=clk.wall, store_dir=d)
        n = mk()
        self.assertTrue(n.urgent("x", "boom"))
        self.assertFalse(n.urgent("x", "boom"))
        self.assertTrue(n.urgent("y", "other"))
        n2 = mk()                               # process restart
        self.assertFalse(n2.urgent("x", "boom"))
        clk.sleep(24 * 3600)                    # next day
        self.assertTrue(n2.urgent("x", "boom"))
        self.assertEqual(len(sent), 3)
        self.assertTrue(sent[0].startswith("URGENT [T212 DEMO/default]"))


# ---------------- mode / env ----------------
class ConfigPathTests(unittest.TestCase):
    def test_default_dirs_live_in_the_home_folder(self):
        cfg = botmod.load_config(None)
        home = os.path.expanduser("~")
        self.assertEqual(cfg["plan_dir"], os.path.join(home, "data", "day-trader", "plans", "default"))
        self.assertEqual(cfg["state_dir"], os.path.join(home, "data", "day-trader", "state", "default"))


class ModeTests(unittest.TestCase):
    def test_live_needs_all_latches(self):
        cfg = dict(dry_run=False)
        self.assertEqual(botmod.decide_mode(dict(T212_ENV="demo"), cfg, False)[:2], ("demo", False))
        self.assertTrue(botmod.decide_mode(dict(T212_ENV="live"), cfg, True)[1])
        self.assertTrue(botmod.decide_mode(dict(T212_ENV="live", ALLOW_LIVE="true"), cfg, False)[1])
        self.assertEqual(botmod.decide_mode(dict(T212_ENV="live", ALLOW_LIVE="true"), cfg, True)[:2],
                         ("live", False))
        self.assertTrue(botmod.decide_mode(dict(T212_ENV="live", ALLOW_LIVE="true"), dict(dry_run=True), True)[1])
        self.assertTrue(botmod.decide_mode(dict(T212_ENV="demo"), dict(), False)[1])   # default dry-run

    def test_env_file_parsing(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        p = os.path.join(d, ".env")
        with open(p, "w") as fh:
            fh.write("# c\nT212_ENV=demo\nT212_API_KEY='abc'\nexport X=\"y z\"\nA=1 # note\n\nBAD\n")
        self.assertEqual(botmod.read_env_file(p), dict(T212_ENV="demo", T212_API_KEY="abc", X="y z", A="1"))

    def test_example_files_are_safe(self):
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        env = botmod.read_env_file(os.path.join(here, ".env.example"))
        self.assertEqual(env["T212_ENV"], "demo")
        self.assertEqual(env["ALLOW_LIVE"], "false")
        with open(os.path.join(here, "config.example.json")) as fh:
            self.assertTrue(json.load(fh)["dry_run"])


if __name__ == "__main__":
    unittest.main()
