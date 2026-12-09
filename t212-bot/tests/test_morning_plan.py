"""trader_morning.py writes the plan file the bot reads (section 4 of the plan)."""
import importlib.util
import json
import os
import shutil
import tempfile
import time
import unittest
from datetime import datetime

import plan_loader
from exchange_clock import NY

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def load_morning():
    spec = importlib.util.spec_from_file_location("trader_morning", os.path.join(ROOT, "trader_morning.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def pick(sym, qty, entry, stop, target, status, level=None, minutes=12, above=0.4):
    r = dict(symbol=sym, minutes_since=minutes, trigger=dict(time="10:04", price=entry),
             opening_range=dict(high=level if level is not None else round(entry - 0.02, 2), low=stop),
             last=dict(vs_level_pct=above))
    return dict(r=r, qty=qty, entry=entry, stop=stop, target=target, flat_by="15:55",
                risk=dict(status=status, reason=None))


class MorningPlanFile(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.m = load_morning()

    def test_round_trip_through_the_bot_loader(self):
        now = datetime(2026, 11, 25, 10, 16, 4, tzinfo=NY)
        picks = [pick("AAL", 22, 13.28, 13.14, 13.56, "PASS"), pick("XYZ", 5, 10.0, 9.5, 11.0, "BLOCK")]
        paths = self.m.write_plan_files(picks, ["default", "alt"], now, base=self.dir)
        self.assertEqual([os.path.relpath(str(p), self.dir) for p in paths],
                         ["default/2026-11-25.json", "alt/2026-11-25.json"])
        with open(str(paths[0])) as fh:
            doc = json.load(fh)
        self.assertEqual(doc["schema_version"], 2)
        self.assertEqual(doc["generated_at"], "2026-11-25T10:16:04-05:00")
        self.assertEqual(doc["positions"][0], dict(symbol="AAL", qty=22, entry=13.28, stop=13.14,
                                                   target=13.56, flat_by="15:55", risk_status="PASS",
                                                   level=13.26, triggered_at="10:04", minutes_since=12,
                                                   vs_level_pct=0.4, buy=True))
        self.assertFalse(doc["positions"][1]["buy"])   # BLOCK never buys
        plan = plan_loader.load_plan(os.path.join(self.dir, "default"), "2026-11-25", "default")
        self.assertEqual([e["symbol"] for e in plan.managed], ["AAL"])
        self.assertIsNone(plan.managed[0]["buy_problem"])
        self.assertEqual(plan_loader.load_plan(os.path.join(self.dir, "alt"), "2026-11-25", "alt").profile, "alt")
        self.assertEqual([f for f in os.listdir(os.path.join(self.dir, "default")) if f.startswith(".tmp")], [])

    def test_buy_only_for_complete_fresh_passing_picks(self):
        m = self.m
        self.assertTrue(m.plan_entry(pick("A", 5, 10.0, 9.5, 11.0, "PASS"))["buy"])
        self.assertFalse(m.plan_entry(pick("A", 5, 10.0, 9.5, 11.0, "PASS", minutes=31))["buy"])
        self.assertFalse(m.plan_entry(pick("A", 5, 10.0, 9.5, 11.0, "PASS", above=-0.1))["buy"])
        self.assertFalse(m.plan_entry(pick("A", None, 10.0, 9.5, 11.0, "PASS"))["buy"])
        self.assertFalse(m.plan_entry(pick("A", 5, 10.0, 9.5, 11.0, "BLOCK"))["buy"])

    def test_loader_flags_bad_buy_fields_but_still_manages_exits(self):
        now = datetime(2026, 11, 25, 10, 16, tzinfo=NY)
        bad = pick("AAA", 5, 10.0, 9.5, 11.0, "PASS", level=9.4)    # level under the stop
        self.m.write_plan_files([bad], ["default"], now, base=self.dir)
        plan = plan_loader.load_plan(os.path.join(self.dir, "default"), "2026-11-25")
        self.assertEqual(plan.managed[0]["buy_problem"], "need stop < level <= entry < target")

    def test_empty_day_still_writes_a_plan(self):
        now = datetime(2026, 11, 25, 10, 16, tzinfo=NY)
        self.m.write_plan_files([], ["default"], now, base=self.dir)
        plan = plan_loader.load_plan(os.path.join(self.dir, "default"), "2026-11-25")
        self.assertEqual(plan.managed, [])


if __name__ == "__main__":
    unittest.main()


class MorningFees(unittest.TestCase):
    """Currency fees (0.15% on the buy and again on the sell) decide which ideas make the email."""
    def setUp(self):
        self.m = load_morning()

    def idea(self, sym, qty, entry, stop, target, tf, sf, status="PASS"):
        p = pick(sym, qty, entry, stop, target, status)
        p["odds"] = dict(tf=tf, sf=sf, nei=100 - tf - sf, verdict=None)
        p["fees"] = self.m.fee_math(p)
        return p

    def test_fee_maths_matches_the_trading_212_app(self):
        # KDP 3 Dec: 8 shares, about $277 -> the app showed ~GBP 0.32 (= 0.15%) on one side
        f = self.m.fee_math(dict(qty=8, entry=34.89, stop=34.60, target=35.89,
                                 odds=dict(tf=30, sf=50, nei=20)))
        self.assertAlmostEqual(f["fee_win"], 8 * (34.89 + 35.89) * 0.0015, places=6)
        self.assertAlmostEqual(f["net_gain"], 8.0 - f["fee_win"], places=6)
        self.assertAlmostEqual(f["net_loss"], 8 * 0.29 + f["fee_loss"], places=6)
        self.assertAlmostEqual(f["ev"], (30 * f["net_gain"] - 50 * f["net_loss"] - 20 * f["fee_flat"]) / 100, places=6)

    def test_tight_setup_is_mostly_fees(self):
        # VRNS 18 Nov: target only 0.4% away; fees take about three quarters of the gain
        f = self.idea("VRNS", 6, 49.15, 49.05, 49.35, 31.8, 68.2)["fees"]
        self.assertGreater(f["fee_share"], self.m.MAX_FEE_SHARE_OF_GAIN)

    def test_ranking_puts_risk_passes_first_then_best_after_fees(self):
        a = self.idea("AAA", 10, 10.0, 9.9, 10.2, 20, 70)            # poor after fees
        b = self.idea("BBB", 10, 10.0, 9.7, 10.6, 45, 40)            # best after fees
        c = self.idea("CCC", 10, 10.0, 9.7, 10.6, 60, 30, "BLOCK")   # good, but blocked
        d = self.idea("DDD", 10, 10.0, 9.8, 10.4, 40, 50)
        ranked = sorted([a, b, c, d], key=self.m.rank_key)
        self.assertEqual([p["r"]["symbol"] for p in ranked], ["BBB", "DDD", "AAA", "CCC"])

    def test_card_and_text_show_fees(self):
        p = self.idea("BBB", 10, 10.0, 9.7, 10.6, 45, 40)
        rows = "".join(self.m.fee_rows(p))
        self.assertIn("FEES", rows)
        self.assertIn("per trade after fees", rows)

    def test_no_trade_day_explains_fee_skips(self):
        x = dict(date="Thu 03 Dec 2026", as_of="10:16", scanned="2,000", n_hits=10, n_aff=8, n_fresh=5,
                 picks=[], skipped=["VRNS (fees would eat 74% of the gain)"], gaps=False, folder="~/x/",
                 n_fee=1, fee_pct="0.15", fee_cap="25")
        self.assertIn("1 more had targets too close for the currency fees", self.m.render_html(x))
        self.assertIn("1 idea(s) skipped: targets too close", self.m.render_text(x))


class MorningScanFailure(unittest.TestCase):
    """A fresh install has no watchlist.json yet: a failed scan must say why, not FileNotFoundError."""

    def test_failed_scan_with_no_watchlist_reports_the_scanner_message(self):
        m = load_morning()
        repo = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, repo, True)
        os.makedirs(os.path.join(repo, "trader"))
        m.REPO = m.Path(repo)
        m.REPORTS = m.Path(repo) / "reports"
        m.run = lambda args, timeout=1800: (2, "", "scan.py: The market closed at 4:00 PM ET.")
        with self.assertRaises(RuntimeError) as cm:
            m.build(True)
        self.assertIn("The market closed", str(cm.exception))


class ScoringSeveralAtOnce(unittest.TestCase):
    def score(self, r):
        time.sleep(0.05 if r % 2 else 0)        # finish out of order on purpose
        return ("fee" if r == 2 else "skip" if r == 4 else "pick"), r

    def test_same_picks_and_order_as_one_by_one(self):
        one = load_morning().score_all(range(1, 12), 5, 1, self.score)
        four = load_morning().score_all(range(1, 12), 5, 4, self.score)
        self.assertEqual(four, one)
        self.assertEqual(four, ([1, 3, 5, 6, 7], [2, 4], 1))

    def test_runs_them_at_the_same_time(self):
        started = time.monotonic()
        load_morning().score_all([1, 3, 5, 7], 4, 4, self.score)
        self.assertLess(time.monotonic() - started, 0.15)   # one by one would take 0.2 s


class MorningWaitsForTheBot(unittest.TestCase):
    """One email a day: the morning email waits for the bot's result on each pick."""

    def setUp(self):
        self.m = load_morning()
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.cfg = dict(state_dir=self.dir, entry_fill_minutes=10)

    def state(self, tickers):
        with open(os.path.join(self.dir, "state-2026-12-04.json"), "w") as fh:
            json.dump(dict(date="2026-12-04", tickers=tickers), fh)

    def picks(self, *syms):
        return [dict(r=dict(symbol=s)) for s in syms]

    def test_no_bot_or_entries_off_means_no_wait(self):
        p = os.path.join(self.dir, "config.json")
        self.assertIsNone(self.m.bot_config(p))   # no file
        with open(p, "w") as fh:
            json.dump(dict(entry_mode="off"), fh)
        self.assertIsNone(self.m.bot_config(p))
        with open(p, "w") as fh:
            json.dump(dict(entry_mode="live", state_dir="~/x"), fh)
        self.assertEqual(self.m.bot_config(p)["state_dir"], os.path.expanduser("~/x"))

    def test_returns_as_soon_as_every_pick_has_a_result(self):
        self.state({"AAL_US_EQ": dict(symbol="AAL", entry_state="FILLED", bought_qty=2,
                                      entry_attempt=dict(qty=2, limit=13.31)),
                    "F_US_EQ": dict(symbol="F", entry_state="SKIPPED",
                                    entry_reason="too old: 32 minutes since the breakout (max 30)"),
                    "KR_US_EQ": dict(symbol="KR", entry_state="EXPIRED", entry_attempt=dict(qty=4, limit=70.24))})
        slept = []
        out = self.m.wait_for_bot(self.picks("AAL", "F", "KR"), "2026-12-04", self.cfg, sleep=slept.append)
        self.assertEqual(slept, [])
        self.assertEqual([out[s]["status"] for s in ("AAL", "F", "KR")], ["bought", "skipped", "not_filled"])
        self.assertIn("too old by the time the bot could buy", out["F"]["detail"])

    def test_waits_while_an_order_is_open_then_gives_up(self):
        self.state({"AAL_US_EQ": dict(symbol="AAL", entry_state="PENDING", entry_attempt=dict(qty=2, limit=13.31))})
        t = [0.0]
        out = self.m.wait_for_bot(self.picks("AAL", "F"), "2026-12-04", self.cfg,
                                  sleep=lambda s: t.__setitem__(0, t[0] + s), clock=lambda: t[0])
        self.assertGreaterEqual(t[0], 15 * 60)
        self.assertEqual(out["AAL"]["status"], "open")
        self.assertEqual(out["F"]["status"], "none")

    def test_timeline_shows_each_step_and_the_429s(self):
        t = lambda h, m, sec: datetime(2026, 12, 10, h, m, sec, tzinfo=NY)
        x = dict(times=dict(start=t(10, 16, 0), scan=t(10, 17, 3), charts=t(10, 17, 30), scored=t(10, 18, 2),
                            plan=t(10, 18, 20)), scan_workers=4, yahoo_429=0)
        recs = dict(AAL=dict(entry_attempt=dict(at="2026-12-10T10:18:24-05:00")),
                    F=dict(entry_attempt=dict(at="2026-12-10T10:18:29-05:00")), KR=dict(entry_state="SKIPPED"))
        x["first_order"] = self.m.first_order_at(recs, ["AAL", "F", "KR"])
        line = self.m.timeline(x)
        self.assertEqual(line, "Timeline (New York): scan 10:16:00 to 10:17:03 (1.1 min, 4 at once); breakouts "
                               "checked 10:17:30; ideas scored 10:18:02; plan to the bot 10:18:20; first order "
                               "10:18:24, 2.4 min after the start. Yahoo said no 429s.")
        x["yahoo_429"] = 3
        self.assertIn("Yahoo said 429 (too many requests) 3 times: if this keeps happening, lower scan_workers",
                      self.m.timeline(x))
        self.assertEqual(self.m.timeline({}), "")

    def test_subject_counts_what_was_bought(self):
        x = dict(picks=self.picks("AAL", "F"), subject_date="Fri 04 Dec",
                 bot=dict(AAL=dict(status="bought"), F=dict(status="skipped")))
        self.assertEqual(self.m.subject_of(x), "Trade ideas Fri 04 Dec: 2 setups, 1 bought")
        x["bot"] = None
        self.assertEqual(self.m.subject_of(x), "Trade ideas Fri 04 Dec: 2 setups")
