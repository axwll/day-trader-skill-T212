#!/usr/bin/env python3
"""Phase 0: API discovery against the DEMO account. Read-only unless --probe-stop or --probe-limit is given.

Prints (and saves to <state_dir>/discovery-<timestamp>.json) the raw responses needed to
answer the [VERIFY] items in docs/api-notes.md:
  account summary (account currency), positions (field names, price currency),
  active orders (how a stop sell looks), instrument lookups, the US exchange schedule.

  python3 discover.py                          # read-only
  python3 discover.py --symbols AAL BRK-B SPY  # also test symbol -> ticker mapping
  python3 discover.py --probe-stop AAL_US_EQ   # DEMO ONLY: needs an open position in that ticker.
      Places a stop sell for the smallest quantity far below the price (50% of current),
      prints the order, tries a second sell to see if shares are reserved, then cancels both.
  python3 discover.py --probe-limit AAL_US_EQ --price 13.20   # DEMO ONLY, market hours.
      --price is the current price in USD from the app. Places a 1-share limit BUY at half of it
      (far too low to fill), shows the order, waits for you to check it in the app, then cancels it.
      Answers: is limitPrice read in USD (the app shows $6.60) or in GBP (the app shows 6.60 GBP)?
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
from entry_orders import BuyClient  # noqa: E402
from t212_client import T212Client, T212Error, is_active, position_ticker  # noqa: E402


def show(title, data, limit=4000):
    print("\n=== %s ===" % title)
    text = json.dumps(data, indent=2, sort_keys=True, default=str)
    print(text if len(text) <= limit else text[:limit] + "\n... (truncated; full copy in the saved file)")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--profile", default="default")
    ap.add_argument("--symbols", nargs="*", default=["AAL", "AAPL", "SPY", "BRK-B"])
    ap.add_argument("--probe-stop", metavar="TICKER")
    ap.add_argument("--probe-limit", metavar="TICKER")
    ap.add_argument("--price", type=float, help="current USD price, for --probe-limit")
    a = ap.parse_args()
    if a.probe_limit and not (a.price and a.price > 0):
        raise SystemExit("--probe-limit needs --price (the current price in USD, from the app)")

    cfg_path, env_path = botmod.profile_paths(a.profile)
    env = dict(os.environ)
    env.update(botmod.read_env_file(env_path))
    cfg = botmod.load_config(cfg_path)
    t212_env = (env.get("T212_ENV") or "demo").lower()
    if (a.probe_stop or a.probe_limit) and t212_env != "demo":
        raise SystemExit("--probe-stop and --probe-limit are DEMO only (T212_ENV=%s)" % t212_env)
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
    if a.probe_limit:
        out["probe_limit"] = probe_limit(env, a.probe_limit, a.price)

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


def probe_limit(env, ticker, price):
    """One 1-share limit buy at half the price, read back, then cancelled (and the cancel confirmed)."""
    b = BuyClient("demo", env.get("T212_API_KEY"), env.get("T212_API_SECRET"), dry_run=False)
    b.allowed = {ticker}
    limit = round(price * 0.5, 2)
    res = dict(ticker=ticker, price_given=price, limit_sent=limit)
    print("\nProbe: limit BUY %s x 1 @ %s (half of %s). It should not fill." % (ticker, limit, price))
    try:
        res["limit_response"] = b.place_limit_buy(ticker, 1, limit)
    except T212Error as e:
        res["limit_error"] = "%s (HTTP %s) %s" % (e, e.status, e.body)
        show("probe limit FAILED (nothing to cancel unless the app shows an order)", res)
        return res
    show("limit order response", res["limit_response"])
    oid = (res["limit_response"] or {}).get("id")
    try:
        time.sleep(6)
        res["orders_after_limit"] = [o for o in b.get_orders() if o.get("id") == oid]
        show("the order as Trading 212 lists it", res["orders_after_limit"])
        try:
            input("\nOpen the Trading 212 app (demo) and look at this pending order. Is its limit price "
                  "%s in USD ($) or in GBP? Write it down, then press Enter to cancel it... " % limit)
        except EOFError:
            pass
    finally:
        if oid:
            try:
                b.cancel_order(oid)
            except T212Error as e:
                print("CANCEL FAILED for %s: %s  -> cancel it in the app!" % (oid, e))
            time.sleep(3)
            still = b.get_order(oid)
            res["cancelled"] = still is None or not is_active(still)
            print("cancelled %s: %s" % (oid, "confirmed" if res["cancelled"] else "NOT CONFIRMED: cancel it in the app!"))
    return res


if __name__ == "__main__":
    main()
