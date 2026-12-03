"""Weekly digest: one JSON summary of a trading week, built from files the Pi already writes.

Read-only and standard library only. Python works out every number here; the weekly review
(weekly_review.py) only interprets them. See docs/plans/weekly-review-plan.md section 4.

Inputs, per New York date of the week (Monday to Friday):
  <reports_dir>/<date>/report.txt | skipped.txt      did the morning job run, skip or fail
  <reports_dir>/<date>/<SYM>/plan.json, orders.json   entry, stop, target, quantity
  <reports_dir>/<date>/<SYM>/timemachine.json         simulated odds and the verdict text
  <reports_dir>/<date>/<SYM>/verdict.json             risk check PASS or BLOCK
  <state_dir>/state-<date>.json                       what the bot did, P&L, cost and value
  <state_dir>/notified-<date>.json                    which urgent emails went out
"""
import json
import os
import sys
from datetime import date, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))   # trader_morning.py lives one folder up

import flatten  # noqa: E402
import state as st  # noqa: E402
from trader_morning import fee_math  # noqa: E402

SCHEMA_VERSION = 1
WEEKS_BACK = 4
TARGET_BUCKETS = (("under 2%", 0, 2), ("2% to 5%", 2, 5), ("5% or more", 5, None))

# outcome of one idea, from the bot's final state for it
TRADED = ("target", "stop", "close")
USD_TO_GBP_ESTIMATE = 0.78   # only for days saved before the bot recorded the buy cost in GBP


# ---------- weeks ----------
def parse_week(s):
    """'2026-W49' -> (2026, 49)."""
    y, w = str(s).upper().split("-W")
    return int(y), int(w)


def week_name(d):
    y, w, _ = d.isocalendar()
    return "%d-W%02d" % (y, w)


def week_days(week):
    y, w = parse_week(week)
    return [date.fromisocalendar(y, w, i) for i in range(1, 6)]


def finished_week(today):
    """The week a review covers: this ISO week from Saturday on, otherwise the one before."""
    if today.weekday() >= 5:
        return week_name(today)
    return week_name(today - timedelta(days=7))


def previous_week_names(week, n):
    monday = week_days(week)[0]
    return [week_name(monday - timedelta(days=7 * i)) for i in range(1, n + 1)]


# ---------- reading files (every reader returns None when a file is missing or unreadable) ----------
def read_json(path):
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def r2(v):
    return None if v is None else round(v, 2)


def morning_status(folder):
    if os.path.exists(os.path.join(folder, "skipped.txt")):
        return "closed"
    if os.path.exists(os.path.join(folder, "report.txt")):
        return "sent"
    return "missing"


def picks(folder):
    """The ideas the morning email showed: one sub-folder per symbol with a plan.json."""
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return []
    return [n for n in names if os.path.exists(os.path.join(folder, n, "plan.json"))]


def idea(folder, sym, fee_pct):
    d = os.path.join(folder, sym)
    plan = read_json(os.path.join(d, "plan.json")) or {}
    orders = (read_json(os.path.join(d, "orders.json")) or {}).get("orders") or [{}]
    tm = read_json(os.path.join(d, "timemachine.json")) or {}
    vd = ((read_json(os.path.join(d, "verdict.json")) or {}).get("results") or [{}])[0]
    entry, stop, target = num(plan.get("entry")), num(plan.get("stop")), num(plan.get("target"))
    qty = num(orders[0].get("qty"))
    mc = tm.get("mc") or {}
    tf = None if mc.get("p_target") is None else mc["p_target"] * 100
    sf = None if mc.get("p_stop") is None else mc["p_stop"] * 100
    nei = None if mc.get("p_neither") is None else mc["p_neither"] * 100
    out = dict(symbol=sym, qty=qty, entry=entry, stop=stop, target=target,
               target_pct=None, stop_pct=None, verdict=(tm.get("verdict") or "").split(":")[0].strip() or None,
               odds_target=r2(tf), odds_stop=r2(sf), fee_share=None, avg_after_fees_usd=None,
               risk=vd.get("verdict"))
    if entry and target and stop:
        out["target_pct"] = r2((target - entry) / entry * 100)
        out["stop_pct"] = r2((entry - stop) / entry * 100)
        if qty:
            f = fee_math(dict(qty=qty, entry=entry, stop=stop, target=target,
                              odds=dict(tf=tf, sf=sf, nei=nei)), fee_pct)
            if f:
                out["fee_share"] = r2(f["fee_share"])
                out["avg_after_fees_usd"] = r2(f["ev"])
    return out


def outcome(rec):
    if rec is None:
        return "not_bought"
    s = rec.get("state")
    if s == st.PLANNED and rec.get("entry_state") and not rec.get("bought"):
        return "not_filled" if rec["entry_state"] == "EXPIRED" else "not_bought"
    if s == st.STOPPED_OUT:
        return "stop"
    if s == st.CLOSED:
        return "target" if rec.get("exit_reason") == "take profit" else "close"
    if s == st.MANUAL:
        return "manual"
    if s == st.ERROR:
        return "not_managed"
    return "not_bought"   # PLANNED or SKIPPED


# ---------- one day ----------
def fee_for(rec, fee_pct, usd_to_gbp):
    """(fee in GBP, basis). Basis "cost" uses Trading 212's own cost and value; "price" (older days)
    estimates both sides from shares x last price in USD at a fixed USD to GBP rate."""
    fee = flatten.est_fees(rec, fee_pct)
    if fee is not None:
        return fee, "cost"
    qty, price = num(rec.get("last_qty")), num(rec.get("last_price"))
    if qty and price:
        return qty * price * 2 * fee_pct / 100.0 * usd_to_gbp, "price"
    return None, None


def build_day(day, reports_dir, state_dir, fee_pct, usd_to_gbp=USD_TO_GBP_ESTIMATE):
    ds = day.isoformat()
    folder = os.path.join(reports_dir, ds)
    state = read_json(os.path.join(state_dir, "state-%s.json" % ds)) or {}
    if state.get("date") != ds:
        state = {}
    notified = read_json(os.path.join(state_dir, "notified-%s.json" % ds)) or []
    recs = state.get("tickers") or {}
    by_symbol = {}
    for ticker, rec in recs.items():
        sym = (rec.get("symbol") or ticker.split("_")[0]).upper()
        by_symbol[sym] = dict(rec, ticker=ticker)

    trades, not_managed = [], []
    syms = picks(folder)
    for sym in syms + sorted(s for s in by_symbol if s not in syms):
        t = idea(folder, sym, fee_pct) if sym in syms else dict(symbol=sym)
        rec = by_symbol.get(sym.upper())
        t.update(date=ds, outcome=outcome(rec), pnl=None, est_fees=None, pnl_after_fees=None)
        if rec is not None and t["outcome"] in TRADED and isinstance(rec.get("last_upl"), (int, float)):
            fee, t["fee_basis"] = fee_for(rec, fee_pct, usd_to_gbp)
            t["pnl"] = r2(rec["last_upl"])
            t["est_fees"] = r2(fee)
            t["pnl_after_fees"] = r2(rec["last_upl"] - (fee or 0))
        if rec is not None and t["outcome"] == "not_managed":
            not_managed.append(dict(date=ds, symbol=sym, reason=rec.get("reason") or rec.get("state")))
        trades.append(t)

    traded = [t for t in trades if t["pnl"] is not None]
    fees = [t["est_fees"] for t in traded if t["est_fees"] is not None]
    day_out = dict(date=ds, morning=morning_status(folder), ideas=len(syms), bot_ran=bool(state),
                   est_pnl=r2(sum(t["pnl"] for t in traded)) if traded else None,
                   est_fees=r2(sum(fees)) if fees else None,
                   urgent=sorted(k.split(":", 1)[1] for k in notified if k.startswith("urgent:")))
    return day_out, trades, not_managed


# ---------- the week ----------
def group(trades, key_fn):
    out = {}
    for t in trades:
        k = key_fn(t)
        if k is None:
            continue
        g = out.setdefault(k, dict(trades=0, pnl_after_fees=0.0))
        g["trades"] += 1
        g["pnl_after_fees"] = r2(g["pnl_after_fees"] + t["pnl_after_fees"])
    return out


def target_bucket(t):
    p = t.get("target_pct")
    if p is None:
        return None
    for name, lo, hi in TARGET_BUCKETS:
        if p >= lo and (hi is None or p < hi):
            return name
    return None


def previous_weeks(week, weekly_dir, n=WEEKS_BACK):
    out = []
    for w in previous_week_names(week, n):
        d = read_json(os.path.join(weekly_dir, "%s.json" % w))
        if isinstance(d, dict) and d.get("totals"):
            tt = d["totals"]
            out.append(dict(week=w, trades=tt.get("trades"), pnl_after_fees=tt.get("pnl_after_fees")))
    return out


def build_digest(week, reports_dir, state_dir, weekly_dir, fee_pct=0.15, env_label="demo",
                 usd_to_gbp=USD_TO_GBP_ESTIMATE):
    days, trades, not_managed = [], [], []
    for d in week_days(week):
        day, t, nm = build_day(d, reports_dir, state_dir, fee_pct, usd_to_gbp)
        days.append(day)
        trades += t
        not_managed += nm
    traded = [t for t in trades if t["pnl"] is not None]
    fees = [t["est_fees"] for t in traded if t["est_fees"] is not None]
    pnl = r2(sum(t["pnl"] for t in traded)) if traded else None
    fee_total = r2(sum(fees)) if fees else None
    totals = dict(
        trading_days=len([d for d in days if d["morning"] == "sent" or d["bot_ran"]]),
        closed_days=len([d for d in days if d["morning"] == "closed"]),
        ideas=len([t for t in trades if t.get("entry") is not None]),
        trades=len([t for t in trades if t["outcome"] in TRADED + ("manual",)]),
        targets=len([t for t in trades if t["outcome"] == "target"]),
        stops=len([t for t in trades if t["outcome"] == "stop"]),
        closed_at_bell=len([t for t in trades if t["outcome"] == "close"]),
        pnl=pnl, est_fees=fee_total,
        pnl_after_fees=r2(pnl - (fee_total or 0)) if pnl is not None else None,
        fee_basis="/".join(sorted(set(t.get("fee_basis") for t in traded if t.get("fee_basis")))) or None,
        ccy="GBP")
    return dict(schema_version=SCHEMA_VERSION, week=week, account=env_label, fee_pct=fee_pct,
                dates="%s to %s" % (days[0]["date"], days[-1]["date"]),
                days=days, trades=trades, not_managed=not_managed, totals=totals,
                by_group=dict(verdict=group(traded, lambda t: t.get("verdict")),
                              target_pct=group(traded, target_bucket)),
                previous_weeks=previous_weeks(week, weekly_dir))


def save_digest(digest, weekly_dir):
    path = os.path.join(weekly_dir, "%s.json" % digest["week"])
    st.atomic_write_json(path, digest)
    return path
