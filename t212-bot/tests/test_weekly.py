"""Weekly digest and review email: offline, invented figures, fake Claude client."""
import contextlib
import io
import json
import os
import shutil
import tempfile
import types
import unittest
from datetime import date, datetime

import exchange_clock as clock
import weekly_digest as W
import weekly_review as R

WEEK = "2026-W49"   # Mon 30 Nov to Fri 4 Dec 2026


def write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        if isinstance(data, str):
            fh.write(data)
        else:
            json.dump(data, fh)


class Files(object):
    """A fake ~/data/day-trader/reports and bot state folder."""

    def __init__(self):
        self.tmp = tempfile.mkdtemp()
        self.reports = os.path.join(self.tmp, "reports")
        self.state = os.path.join(self.tmp, "state")
        self.weekly = os.path.join(self.reports, "weekly")

    def idea(self, day, sym, qty, entry, stop, target, verdict="Leans toward the stop: x", pt=0.3, ps=0.4):
        d = os.path.join(self.reports, day, sym)
        write(os.path.join(self.reports, day, "report.txt"), "ideas")
        write(os.path.join(d, "plan.json"), dict(symbol=sym, entry=entry, stop=stop, target=target))
        write(os.path.join(d, "orders.json"), dict(orders=[dict(symbol=sym, qty=str(qty))]))
        write(os.path.join(d, "timemachine.json"), dict(verdict=verdict, mc=dict(p_target=pt, p_stop=ps,
                                                                                   p_neither=1 - pt - ps)))
        write(os.path.join(d, "verdict.json"), dict(results=[dict(verdict="PASS")]))

    def bot_day(self, day, tickers, notified=()):
        write(os.path.join(self.state, "state-%s.json" % day), dict(date=day, tickers=tickers, flags={}, events=[]))
        write(os.path.join(self.state, "notified-%s.json" % day), list(notified))

    def close(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


def rec(sym, state, upl, cost=None, exit_reason=None, qty=10, price=20.0, reason=None):
    r = dict(symbol=sym, state=state, last_upl=upl, last_qty=qty, last_price=price, upl_ccy="GBP")
    if cost is not None:
        r.update(last_cost=cost, last_value=cost + upl)
    if exit_reason:
        r["exit_reason"] = exit_reason
    if reason:
        r["reason"] = reason
    return r


def normal_week(f):
    f.idea("2026-11-30", "AAA", 10, 20.0, 19.5, 20.6)
    f.idea("2026-11-30", "BBB", 5, 50.0, 49.0, 53.0, verdict="Strongly toward the stop: y")
    f.idea("2026-12-01", "CCC", 20, 10.0, 9.8, 10.2)
    f.bot_day("2026-11-30", {
        "AAA_US_EQ": rec("AAA", "CLOSED", 4.0, cost=200.0, exit_reason="take profit"),
        "BBB_US_EQ": rec("BBB", "STOPPED_OUT", -3.0, cost=250.0),
    })
    f.bot_day("2026-12-01", {
        "CCC_US_EQ": rec("CCC", "CLOSED", 1.0, cost=200.0, exit_reason="scheduled pre-close flatten"),
        "XYZ_US_EQ": rec("XYZ", "ERROR", 2.0, reason="position value 350.00 > max_order_value 300.0"),
    }, notified=["summary", "urgent:needs:XYZ_US_EQ"])
    write(os.path.join(f.reports, "2026-12-02", "skipped.txt"), "closed")


class DigestTests(unittest.TestCase):
    def setUp(self):
        self.f = Files()
        self.addCleanup(self.f.close)
        normal_week(self.f)

    def digest(self):
        return W.build_digest(WEEK, self.f.reports, self.f.state, self.f.weekly, 0.15, "demo")

    def test_weeks(self):
        self.assertEqual(W.week_days(WEEK)[0], date(2026, 11, 30))
        self.assertEqual(W.week_days(WEEK)[-1], date(2026, 12, 4))
        self.assertEqual(W.finished_week(date(2026, 12, 5)), WEEK)          # Saturday: this week
        self.assertEqual(W.finished_week(date(2026, 12, 7)), WEEK)          # Monday: last week
        self.assertEqual(W.week_days("2027-W01")[0], date(2027, 1, 4))      # across the year boundary
        self.assertEqual(W.week_days("2026-W53")[0], date(2026, 12, 28))

    def test_totals_and_fees_match_hand_figures(self):
        d = self.digest()
        t = d["totals"]
        self.assertEqual((t["trades"], t["targets"], t["stops"], t["closed_at_bell"]), (3, 1, 1, 1))
        self.assertEqual(t["pnl"], 2.0)
        # fees, 0.15% x (cost + value), rounded per trade so the total matches the table:
        # (200+204) -> 0.61, (250+247) -> 0.75, (200+201) -> 0.60
        self.assertEqual(t["est_fees"], 1.96)
        self.assertEqual(t["pnl_after_fees"], 0.04)
        self.assertEqual(t["fee_basis"], "cost")

    def test_outcomes_and_not_managed(self):
        d = self.digest()
        by = {x["symbol"]: x["outcome"] for x in d["trades"]}
        self.assertEqual(by, dict(AAA="target", BBB="stop", CCC="close", XYZ="not_managed"))
        self.assertEqual(d["not_managed"][0]["symbol"], "XYZ")
        self.assertIsNone([x for x in d["trades"] if x["symbol"] == "XYZ"][0]["pnl"])
        self.assertEqual(W.outcome(None), "not_bought")
        self.assertEqual(W.outcome(dict(state="MANUAL")), "manual")
        self.assertEqual(W.outcome(dict(state="PLANNED", entry_state="EXPIRED")), "not_filled")
        self.assertEqual(W.outcome(dict(state="PLANNED", entry_state="WOULD_BUY")), "not_bought")

    def test_days_holiday_and_urgent(self):
        days = {x["date"]: x for x in self.digest()["days"]}
        self.assertEqual(days["2026-12-02"]["morning"], "closed")
        self.assertEqual(days["2026-12-03"]["morning"], "missing")
        self.assertEqual(days["2026-12-01"]["urgent"], ["needs:XYZ_US_EQ"])
        self.assertEqual(self.digest()["totals"]["trading_days"], 2)

    def test_groups(self):
        g = self.digest()["by_group"]
        self.assertEqual(g["verdict"]["Strongly toward the stop"]["trades"], 1)
        self.assertEqual(g["target_pct"]["2% to 5%"], dict(trades=2, pnl_after_fees=3.79))   # AAA 3%, CCC 2%
        self.assertEqual(g["target_pct"]["5% or more"]["trades"], 1)                          # BBB 6%

    def test_idea_fee_share_comes_from_the_morning_maths(self):
        a = [x for x in self.digest()["trades"] if x["symbol"] == "AAA"][0]
        # fee_win = 10 x (20 + 20.6) x 0.0015 = 0.609; gain = 6.0 -> 0.10
        self.assertEqual(a["fee_share"], 0.1)
        self.assertEqual(a["target_pct"], 3.0)

    def test_older_days_estimate_fees_from_price(self):
        self.f.bot_day("2026-12-03", {"DDD_US_EQ": rec("DDD", "CLOSED", 1.0, qty=10, price=20.0)})
        d = [x for x in self.digest()["trades"] if x["symbol"] == "DDD"][0]
        self.assertEqual(d["fee_basis"], "price")
        self.assertEqual(d["est_fees"], round(10 * 20.0 * 2 * 0.0015 * 0.78, 2))

    def test_previous_weeks_read_saved_digests(self):
        W.save_digest(dict(week="2026-W47", totals=dict(trades=4, pnl_after_fees=-1.5)), self.f.weekly)
        prev = self.digest()["previous_weeks"]
        self.assertEqual(prev, [dict(week="2026-W47", trades=4, pnl_after_fees=-1.5)])

    def test_no_secrets_in_the_digest(self):
        text = json.dumps(self.digest())
        for secret in ("KEY-123", "SECRET-456", "smtp-pass", "owner@example.com", self.f.tmp):
            self.assertNotIn(secret, text)


# ---------------- the scorecard email ----------------
class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.f = Files()
        self.addCleanup(self.f.close)
        normal_week(self.f)
        self.sent = []
        self.cfg = dict(R.DEFAULTS, reports_dir=self.f.reports, state_dir=self.f.state, fx_fee_pct=0.15)
        self.env = dict(T212_ENV="demo", SMTP_USER="u", SMTP_PASS="p", MAIL_TO="t")

    def run_review(self, when=datetime(2026, 12, 5, 9, 2, tzinfo=clock.UK), **flags):
        a = dict(week=None, dry_run=False, scheduled=False)
        a.update(flags)
        return R.run(types.SimpleNamespace(**a), self.env, self.cfg, when,
                     sender=lambda s, b, h=None: self.sent.append((s, b, h)))

    def test_sends_the_scorecard_once(self):
        self.assertEqual(self.run_review(), 0)
        self.assertEqual(len(self.sent), 1)
        subject, body, html = self.sent[0]
        self.assertIn("weekly review 2026-W49", subject)
        self.assertIn("EVERY IDEA", body)
        self.assertIn("WEEKLY REVIEW", html)
        self.assertTrue(os.path.exists(R.marker_path(self.f.weekly, WEEK)))
        self.assertTrue(os.path.exists(os.path.join(self.f.weekly, WEEK + ".json")))

    def test_free_no_paid_api(self):
        # The tool must stay free: no Claude API call, key or package anywhere in the weekly review
        src = open(R.__file__).read().lower()
        for word in ("anthropic", "claude", "api_key"):
            self.assertNotIn(word, src)
        self.run_review()
        _, body, html = self.sent[0]
        self.assertNotIn("Claude", body + html)
        self.assertNotIn("No written review", body + html)

    def test_dry_run_sends_nothing(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.run_review(dry_run=True)
        self.assertIn("EVERY IDEA", out.getvalue())
        self.assertEqual(self.sent, [])
        self.assertFalse(os.path.exists(R.marker_path(self.f.weekly, WEEK)))
        self.assertTrue(os.path.exists(os.path.join(self.f.weekly, WEEK + ".preview.html")))

    def test_scheduled_only_at_nine_uk_and_once(self):
        self.run_review(scheduled=True, when=datetime(2026, 12, 5, 8, 0, tzinfo=clock.UK))
        self.assertEqual(self.sent, [])
        self.run_review(scheduled=True, when=datetime(2026, 12, 5, 9, 0, tzinfo=clock.UK))
        self.run_review(scheduled=True, when=datetime(2026, 12, 5, 9, 59, tzinfo=clock.UK))
        self.assertEqual(len(self.sent), 1)

    def test_cron_hours_cover_nine_uk_all_year(self):
        # cron fires 03:00, 04:00 and 05:00 New York on Saturdays; one of them must be 09:xx UK
        for d in (date(2026, 1, 10), date(2026, 3, 14), date(2026, 3, 28), date(2026, 7, 4),
                  date(2026, 10, 31), date(2026, 11, 7), date(2026, 12, 5)):
            uk = [datetime(d.year, d.month, d.day, h, 0, tzinfo=clock.NY).astimezone(clock.UK).hour
                  for h in (3, 4, 5)]
            self.assertEqual(uk.count(9), 1, (d, uk))

    def test_send_failure_leaves_no_marker(self):
        self.env["SMTP_PASS"] = ""
        self.assertEqual(self.run_review(), 1)
        self.assertFalse(os.path.exists(R.marker_path(self.f.weekly, WEEK)))


if __name__ == "__main__":
    unittest.main()
