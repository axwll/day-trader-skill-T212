#!/usr/bin/env python3
"""How hard can the morning scan push Yahoo before it says 429 (too many requests)?

Yahoo publishes no limits for its free chart endpoints, so this measures them from this
machine's IP. It sends the same kind of requests as the morning scan (spark batches of 20
symbols and single v8 charts, in the scan's 3:2 mix) in rounds of 1, 2, 3, 4 and 6 at once.
Each worker pauses 0.3 s between its own requests, as the scan does. There are no retries
and only one Yahoo host, so every 429 shows. It stops going faster at the first 429.

About 325 requests in all: fewer than one morning scan. It refuses to run from 10:05 to
10:40 New York time on weekdays so that it cannot get in the way of the morning run.

    python3 scripts/yahoo_burst_test.py                    # rounds of 1, 2, 3, 4, 6 at once
    python3 scripts/yahoo_burst_test.py --workers 1,3,4 --spark 60 --charts 40
"""
import argparse
import importlib.util
import json
import os
import statistics
import sys
import threading
import time
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCAN_SPARK, SCAN_CHARTS = 297, 200     # what a morning scan sends (5,929 symbols, 200 confirms)


def load_scan():
    spec = importlib.util.spec_from_file_location("scan", os.path.join(ROOT, "trader-scanner", "scan.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def ny_now():
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("America/New_York"))
    except Exception:
        return None


def one(scan, path):
    """-> (status, seconds). status: 200, an HTTP code, or 'net'."""
    started = time.monotonic()
    try:
        scan.http_get(scan.YAHOO_HOSTS[0] + path, timeout=20)
        code = 200
    except urllib.error.HTTPError as e:
        code = e.code
        e.close()
    except (urllib.error.URLError, OSError):
        code = "net"
    return code, time.monotonic() - started


def run_round(scan, paths, workers, pause):
    jobs = list(paths)
    lock = threading.Lock()
    out = []

    def worker():
        first = True
        while True:
            with lock:
                if not jobs:
                    return
                path = jobs.pop(0)
            if not first:
                time.sleep(pause)
            first = False
            code, secs = one(scan, path)
            with lock:
                out.append((time.monotonic(), code, secs))

    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for _ in range(workers):
            pool.submit(worker)
    wall = time.monotonic() - started
    lat = sorted(s for _, c, s in out if c == 200) or [0.0]
    r = dict(workers=workers, requests=len(out), ok=sum(1 for _, c, _ in out if c == 200),
             too_many=sum(1 for _, c, _ in out if c == 429),
             other=sorted(set(str(c) for _, c, _ in out if c not in (200, 429))),
             n_other=sum(1 for _, c, _ in out if c not in (200, 429)),
             wall=round(wall, 1), per_sec=round(len(out) / wall, 2) if wall else 0,
             median=round(statistics.median(lat), 2), p90=round(lat[int(0.9 * (len(lat) - 1))], 2))
    first_429 = [i for i, (_, c, _) in enumerate(sorted(out)) if c == 429]
    r["first_429_at_request"] = first_429[0] + 1 if first_429 else None
    r["scan_minutes"] = round((SCAN_SPARK + SCAN_CHARTS) / r["per_sec"] / 60, 1) if r["per_sec"] else None
    return r


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--workers", default="1,2,3,4,6", help="rounds to try, slowest first (1,2,3,4,6)")
    ap.add_argument("--spark", type=int, default=39, help="spark requests a round (39)")
    ap.add_argument("--charts", type=int, default=26, help="v8 chart requests a round (26)")
    ap.add_argument("--pause", type=float, default=0.3, help="each worker's pause between its requests (0.3)")
    ap.add_argument("--rest", type=float, default=30, help="seconds between rounds (30)")
    ap.add_argument("--universe", default=os.path.join(ROOT, "trader", "universe.txt"))
    ap.add_argument("--out", default=os.path.expanduser("~/data/day-trader/reports/yahoo-burst-%s.json"
                                                        % datetime.now().strftime("%Y-%m-%d-%H%M")))
    ap.add_argument("--force", action="store_true", help="run even close to the morning run")
    a = ap.parse_args(argv)

    now = ny_now()
    if now is not None and now.weekday() < 5 and "10:05" <= now.strftime("%H:%M") < "10:40" and not a.force:
        print("It is %s in New York: the morning run is due or running. Try after 10:40." % now.strftime("%H:%M"))
        return 2

    scan = load_scan()
    syms = scan.symbols_from_file(a.universe)
    rounds = [int(w) for w in a.workers.split(",")]
    need_s, need_c = a.spark * len(rounds), a.charts * len(rounds)
    if len(syms) < scan.SPARK_MAX * need_s:   # wrap round the universe if it is small
        syms = (syms * (scan.SPARK_MAX * need_s // max(1, len(syms)) + 1))
    batches = [syms[i:i + scan.SPARK_MAX] for i in range(0, scan.SPARK_MAX * need_s, scan.SPARK_MAX)]
    charts = [syms[(i * 37) % len(syms)] for i in range(need_c)]   # spread out, no repeats in a round

    print("Yahoo burst test from this machine, %s. %d rounds of %d requests (%d spark + %d charts),"
          " %.1fs pause per worker, %ds rest between rounds." % (
              datetime.now().strftime("%Y-%m-%d %H:%M"), len(rounds), a.spark + a.charts, a.spark, a.charts,
              a.pause, a.rest))
    results = []
    for k, w in enumerate(rounds):
        if k:
            time.sleep(a.rest)
        sp = [scan.spark_path(b, "1d", "5m") for b in batches[k * a.spark:(k + 1) * a.spark]]
        ch = [scan.chart_path(s, "1d", "5m") for s in charts[k * a.charts:(k + 1) * a.charts]]
        paths = []   # interleave 3 spark : 2 charts, like the scan's overall mix
        while sp or ch:
            paths += sp[:3] + ch[:2]
            sp, ch = sp[3:], ch[2:]
        r = run_round(scan, paths, w, a.pause)
        results.append(r)
        print("  %d at once: %d/%d ok, %d x 429%s, %.1fs (%.2f a second), median %.2fs, p90 %.2fs"
              " -> a full scan would take about %s min" % (
                  w, r["ok"], r["requests"], r["too_many"],
                  (", other: %s" % ",".join(r["other"])) if r["other"] else "", r["wall"], r["per_sec"],
                  r["median"], r["p90"], r["scan_minutes"]))
        if r["too_many"] or r["n_other"] > 2:
            print("  Stopping: Yahoo pushed back at %d at once%s." % (
                w, (" (first 429 at request %d)" % r["first_429_at_request"]) if r["first_429_at_request"] else ""))
            break

    safe = [r for r in results if not r["too_many"] and r["n_other"] <= 2]
    if safe:
        best = safe[-1]
        print("\nFastest clean round: %d at once, about %s min for a full scan%s." % (
            best["workers"], best["scan_minutes"],
            (" (about %s min at 1)" % results[0]["scan_minutes"]) if results[0]["workers"] == 1 else ""))
    else:
        print("\nEven 1 at once was pushed back: leave the scan as it is.")
    try:
        os.makedirs(os.path.dirname(a.out), exist_ok=True)
        with open(a.out, "w") as fh:
            json.dump(dict(at=datetime.now().isoformat(timespec="seconds"), pause=a.pause, rest=a.rest,
                           rounds=results), fh, indent=1)
        print("Saved: %s" % a.out)
    except OSError as e:
        print("Could not save the results: %s" % e)
    return 0


if __name__ == "__main__":
    sys.exit(main())
