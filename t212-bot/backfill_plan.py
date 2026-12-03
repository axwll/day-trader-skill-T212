#!/usr/bin/env python3
"""Build a day's bot plan file from an existing ~/data/day-trader/reports/<date>/ folder.

For days when trader_morning.py ran before it learned to write plan files.
Reads each <SYMBOL>/plan.json, orders.json and verdict.json exactly the way
trader_morning.py does, then writes ~/data/day-trader/plans/<profile>/<date>.json atomically.

  python3 backfill_plan.py                      # today (New York date)
  python3 backfill_plan.py --date 2026-11-24 --print
"""
import argparse
import importlib.util
import json
import os
import sys
from datetime import datetime
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)


def load_morning():
    spec = importlib.util.spec_from_file_location("trader_morning", os.path.join(ROOT, "trader_morning.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def picks_from_report(m, folder, flat_by):
    picks, notes = [], []
    for d in sorted(p for p in Path(folder).iterdir() if p.is_dir() and not p.name.startswith(".")):
        plan, orders = m.load(d / "plan.json"), m.load(d / "orders.json")
        if not plan or not orders:
            notes.append("%s: no %s, skipped" % (d.name, "plan.json" if not plan else "orders.json"))
            continue
        qty = m.exact(orders, "qty", "quantity")
        stop = m.as_num(m.block(orders, "stop_loss").get("stop_price"))
        target = m.as_num(m.block(orders, "take_profit").get("limit_price"))
        if stop is None:
            stop = m.exact(plan, "stop", "stop_price")
        if target is None:
            target = m.exact(plan, "target", "target_price")
        entry = m.as_num(plan.get("entry"))
        risk = m.risk_of(m.load(d / "verdict.json"), "")
        sym = str(plan.get("symbol") or d.name).upper()
        picks.append(dict(r=dict(symbol=sym), qty=int(qty) if qty else None, entry=entry, stop=stop,
                          target=target, flat_by=flat_by, risk=risk))
    return picks, notes


def main():
    m = load_morning()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--date", help="YYYY-MM-DD (default: today in New York)")
    ap.add_argument("--reports", default=str(m.REPORTS))
    ap.add_argument("--plans", default=str(m.PLANS))
    ap.add_argument("--print", action="store_true", help="show the plan, write nothing")
    a = ap.parse_args()

    now = datetime.now(m.NY)
    if a.date:
        d = datetime.strptime(a.date, "%Y-%m-%d").date()
        now = datetime.combine(d, now.timetz())
    folder = Path(a.reports) / now.strftime("%Y-%m-%d")
    if not folder.is_dir():
        sys.exit("no report folder %s" % folder)
    cfg = json.loads((m.REPO / "trader" / "config.json").read_text())
    picks, notes = picks_from_report(m, folder, cfg.get("flat_by", "15:55"))
    for n in notes:
        print("note:", n)
    profiles = cfg.get("plan_profiles") or ["default"]
    print(json.dumps(m.plan_doc(picks, profiles[0], now), indent=2))
    if a.print:
        return
    for p in m.write_plan_files(picks, profiles, now, base=a.plans):
        print("wrote", p)


if __name__ == "__main__":
    main()
