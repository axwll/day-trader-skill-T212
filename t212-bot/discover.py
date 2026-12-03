#!/usr/bin/env python3
"""Phase 0: API discovery against the DEMO account. Read-only unless --probe-stop is given.

Prints (and saves to <state_dir>/discovery-<timestamp>.json) the raw responses needed to
answer the [VERIFY] items in docs/api-notes.md:
  account summary (account currency), positions (field names, price currency),
  active orders (how a stop sell looks), instrument lookups, the US exchange schedule.

  python3 discover.py                          # read-only
  python3 discover.py --symbols AAL BRK-B SPY  # also test symbol -> ticker mapping
  python3 discover.py --probe-stop AAL_US_EQ   # DEMO ONLY: needs an open position in that ticker.
      Places a stop sell for the smallest quantity far below the price (50% of current),
      prints the order, tries a second sell to see if shares are reserved, then cancels both.
"""
import argparse
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import bot as botmod  # noqa: E402
import exchange_clock as clock  # noqa: E402
import instruments as instruments_mod  # noqa: E402
from t212_client import T212Client, T212Error, position_ticker  # noqa: E402


def show(title, data, limit=4000):
    print("\n=== %s ===" % title)
    text = json.dumps(data, indent=2, sort_keys=True, default=str)
    print(text if len(text) <= limit else text[:limit] + "\n... (truncated; full copy in the saved file)")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--profile", default="default")
    ap.add_argument("--symbols", nargs="*", default=["AAL", "AAPL", "SPY", "BRK-B"])
    ap.add_argument("--probe-stop", metavar="TICKER")
    a = ap.parse_args()

    cfg_path, env_path = botmod.profile_paths(a.profile)
    env = dict(os.environ)
    env.update(botmod.read_env_file(env_path))
    cfg = botmod.load_config(cfg_path)
    t212_env = (env.get("T212_ENV") or "demo").lower()
    if a.probe_stop and t212_env != "demo":
        raise SystemExit("--probe-stop is DEMO only (T212_ENV=%s)" % t212_env)
    c = T212Client(t212_env, env.get("T212_API_KEY"), env.get("T212_API_SECRET"),
                   dry_run=not a.probe_stop)
    out = dict(env=t212_env, at=clock.ny_now().isoformat())

    for name, fn in (("account_summary", c.get_account_summary), ("positions", c.get_positions),
                     ("orders", c.get_orders)):
        try:
            out[name] = fn()
        except T212Error as e:
            out[name] = "ERROR: %s" % e
        show(name, out[name])

    os.makedirs(cfg["state_dir"], exist_ok=True)
    try:
        ins = instruments_mod.load(c, cfg["state_dir"])
        out["instrument_count"] = len(ins.items)
        out["lookups"] = {}
        for s in a.symbols:
            t = ins.resolve(s)
            out["lookups"][s] = dict(ticker=t, instrument=ins.get(t) if t else None)
        show("symbol -> ticker", out["lookups"])
        sched_id = None
        for s in ("AAPL", "SPY"):
            t = ins.resolve(s)
            if t and ins.get(t).get("workingScheduleId") is not None:
                sched_id = ins.get(t)["workingScheduleId"]
                break
        exchanges = c.get_exchanges()
        sched = clock.find_schedule(exchanges, sched_id)
        out["us_schedule_id"] = sched_id
        out["us_schedule"] = sched
        show("US working schedule (id %s)" % sched_id, sched, 3000)
        today = clock.ny_today()
        out["session_today"] = repr(clock.today_session(today, exchanges, sched_id))
        print("\nSession today:", out["session_today"])
    except T212Error as e:
        out["instruments_error"] = str(e)
        print("instruments/exchanges failed:", e)

    if a.probe_stop:
        out["probe"] = probe_stop(c, a.probe_stop)

    path = os.path.join(cfg["state_dir"], "discovery-%s.json" % time.strftime("%Y%m%d-%H%M%S"))
    with open(path, "w") as fh:
        json.dump(out, fh, indent=2, sort_keys=True, default=str)
    print("\nSaved full output to", path)
    print("Fill in docs/api-notes.md with what you see (field names, currencies, ticker format).")


def probe_stop(c, ticker):
    res = {}
    pos = [p for p in c.get_positions() if position_ticker(p) == ticker]
    if not pos:
        raise SystemExit("no open position in %s on demo; buy 1 share in the app first" % ticker)
    p = pos[0]
    res["position"] = p
    qty = min(float(p.get("quantity") or 0), 1.0)
    price = float(p["currentPrice"])
    stop_price = round(price * 0.5, 2)
    print("\nProbe: stop sell %s x %s @ %s (current %s, instrument currency)" % (ticker, qty, stop_price, price))
    try:
        res["stop_response"] = c.place_stop_sell(ticker, -qty, stop_price, "DAY")
    except T212Error as e:
        res["stop_error"] = "%s (HTTP %s) %s" % (e, e.status, e.body)
        show("probe", res)
        return res
    show("stop order response", res["stop_response"])
    time.sleep(6)
    res["orders_after_stop"] = c.get_orders()
    show("orders after stop", res["orders_after_stop"])
    res["position_after_stop"] = [x for x in c.get_positions() if position_ticker(x) == ticker]
    show("position after stop (look at quantityAvailableForTrading)", res["position_after_stop"])
    # Is the position's quantity reserved? Try a second stop for the same quantity.
    try:
        res["second_stop_response"] = c.place_stop_sell(ticker, -qty, round(price * 0.45, 2), "DAY")
        show("second stop ACCEPTED (shares NOT reserved)", res["second_stop_response"])
    except T212Error as e:
        res["second_stop_error"] = "%s (HTTP %s) %s" % (e, e.status, e.body)
        print("\nSecond stop rejected (shares reserved):", res["second_stop_error"])
    for key in ("stop_response", "second_stop_response"):
        oid = (res.get(key) or {}).get("id")
        if oid:
            try:
                c.cancel_order(oid)
                print("cancelled", oid)
            except T212Error as e:
                print("CANCEL FAILED for %s: %s  -> cancel it in the app!" % (oid, e))
    time.sleep(6)
    res["orders_after_cancel"] = c.get_orders()
    show("orders after cancel (should not include the probe orders)", res["orders_after_cancel"])
    return res


if __name__ == "__main__":
    main()
