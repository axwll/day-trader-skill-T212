"""Weekly review email: a scorecard of the week from weekly_digest.py. Free: no paid API.

Read-only: never places, cancels or changes an order, and never edits a plan, config or state.
Runs on the Pi from cron on Saturdays (see docs/plans/weekly-review-plan.md section 7):

  python3 weekly_review.py                    review the week that has just ended, email it
  python3 weekly_review.py --week 2026-W49    any past week
  python3 weekly_review.py --dry-run          print it and save an HTML preview, send nothing
  python3 weekly_review.py --scheduled        cron mode: only at 09:xx UK time, once per week
"""
import argparse
import logging
import os
import sys
from datetime import datetime

import email_html as E
import exchange_clock as clock
import weekly_digest as W
from bot import load_config, profile_paths, read_env_file
from notifier import Notifier

log = logging.getLogger("t212.weekly")

DEFAULTS = dict(weekly_review=True, weekly_review_weeks_back=4, reports_dir="~/data/day-trader/reports", fx_usd_to_gbp_estimate=0.78)
SCHEDULED_UK_HOUR = 9

OUTCOME_BADGE = {
    "target": ("Target", "green", "greenbg"),
    "stop": ("Stopped", "red", "redbg"),
    "close": ("Sold at close", "grey", "greybg"),
    "manual": ("Yours", "amber", "amberbg"),
    "not_bought": ("Not bought", "grey", "greybg"),
    "not_filled": ("Not filled", "grey", "greybg"),
    "not_managed": ("Not managed", "red", "redbg"),
}


# ---------- the email ----------
def gbp(v, signed=True):
    return E.money(v, "GBP", signed=signed) if v is not None else "-"


def tone(v):
    return E.C["green"] if (v or 0) > 0 else E.C["red"] if (v or 0) < 0 else E.C["ink"]


def stats_row(cells):
    return (f'<tr><td style="background:{E.C["card"]};border:1px solid {E.C["line"]};border-radius:10px;">'
            f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>'
            + "".join(cells) + '</tr></table></td></tr><tr><td style="height:12px;font-size:0;">&nbsp;</td></tr>')


def heading(text):
    return (f'<div style="font-size:12px;font-weight:700;letter-spacing:.6px;color:{E.C["muted"]};">'
            f'{E.esc(text.upper())}</div>')


def trend_text(digest):
    prev = [p for p in digest.get("previous_weeks") or [] if p.get("pnl_after_fees") is not None]
    if not prev:
        return None
    return "Earlier weeks after fees: " + ", ".join(
        "%s %s" % (p["week"].split("-")[1], gbp(p["pnl_after_fees"])) for p in reversed(prev))


def trades_table(digest):
    rows = ""
    for t in digest["trades"]:
        label, fg, bg = OUTCOME_BADGE.get(t["outcome"], (t["outcome"], "grey", "greybg"))
        day = datetime.strptime(t["date"], "%Y-%m-%d").strftime("%a")
        sub = []
        if t.get("target_pct") is not None:
            sub.append("target +%g%%" % t["target_pct"])
        if t.get("verdict"):
            sub.append(t["verdict"].lower())
        val = t.get("pnl_after_fees")
        rows += (f'<tr><td width="38" style="padding:8px 6px 8px 0;border-top:1px solid {E.C["line"]};font-size:12px;'
                 f'color:{E.C["muted"]};">{E.esc(day)}</td>'
                 f'<td style="padding:8px 0;border-top:1px solid {E.C["line"]};font-size:14px;color:{E.C["ink"]};">'
                 f'<b>{E.esc(t["symbol"])}</b> &nbsp;{E.badge(label, fg, bg)}'
                 f'<div style="font-size:12px;color:{E.C["muted"]};margin-top:2px;">{E.esc(", ".join(sub))}</div></td>'
                 f'<td align="right" style="padding:8px 0;border-top:1px solid {E.C["line"]};font-size:14px;'
                 f'font-weight:700;color:{tone(val)};">{E.esc(gbp(val)) if val is not None else ""}</td></tr>')
    if not rows:
        return ""
    return E.card(heading("Every idea this week (P&L after fees)")
                  + f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
                    f'style="margin-top:8px;">{rows}</table>')


def review_html(digest, note=None):
    t = digest["totals"]
    rows = stats_row([E.stat("trades", t["trades"]), E.stat("targets hit", t["targets"]),
                      E.stat("stopped out", t["stops"])])
    rows += stats_row([E.stat("before fees", gbp(t["pnl"])),
                       E.stat("est. fees", gbp(-t["est_fees"]) if t["est_fees"] is not None else "-"),
                       E.stat("after fees", gbp(t["pnl_after_fees"]), tone(t["pnl_after_fees"]))])
    trend = trend_text(digest)
    if trend:
        rows += E.banner(E.esc(trend), "grey", "greybg")
    if note:
        rows += E.banner(E.esc(note))
    rows += trades_table(digest)
    if digest.get("not_managed"):
        items = "".join(f'<div style="margin-top:4px;">&bull; <b>{E.esc(x["symbol"])}</b> '
                        f'({E.esc(x["date"])}): {E.esc(x["reason"])}</div>' for x in digest["not_managed"])
        rows += E.card(heading("Not managed by the bot")
                       + f'<div style="font-size:13px;color:{E.C["ink"]};">{items}</div>')
    basis = ("Older days estimate fees from share prices at a fixed exchange rate. "
             if "price" in (t.get("fee_basis") or "") else "")
    foot = ("P&amp;L is Trading 212's unrealised figure at the bot's last check, in GBP. Fees are estimated "
            "at %g%% of the money converted on each buy and each sell. %sEstimates from the bot's records, "
            "not Trading 212's statement." % (digest.get("fee_pct", 0.15), basis))
    kicker = "WEEKLY REVIEW · %s" % digest["week"]
    sub = "%s, Trading 212 %s account" % (pretty_dates(digest), digest.get("account", "demo"))
    return E.page(kicker, "Your week in trades", sub, rows, footer=foot)


def pretty_dates(digest):
    days = [datetime.strptime(d["date"], "%Y-%m-%d") for d in digest["days"]]
    return "%s to %s" % (days[0].strftime("%a %d %b"), days[-1].strftime("%a %d %b %Y"))


def review_text(digest, note=None):
    t = digest["totals"]
    L = ["Weekly review %s (%s, %s account)" % (digest["week"], pretty_dates(digest), digest.get("account")), "",
         "Trades %s | targets %s | stopped out %s | sold at close %s" % (t["trades"], t["targets"], t["stops"],
                                                                          t["closed_at_bell"]),
         "Before fees %s | est. fees %s | after fees %s" % (gbp(t["pnl"]), gbp(-t["est_fees"]) if t["est_fees"]
                                                            is not None else "-", gbp(t["pnl_after_fees"]))]
    trend = trend_text(digest)
    if trend:
        L.append(trend)
    if note:
        L += ["", note]
    L += ["", "EVERY IDEA"]
    for x in digest["trades"]:
        L.append("  %s %-6s %-12s %s" % (x["date"], x["symbol"], x["outcome"],
                                          gbp(x["pnl_after_fees"]) if x.get("pnl_after_fees") is not None else ""))
    L += ["", "Estimates from the bot's records, not Trading 212's statement. Not financial advice."]
    return "\n".join(L)


# ---------- running it ----------
def marker_path(weekly_dir, week):
    return os.path.join(weekly_dir, "%s.sent" % week)


def run(args, env, cfg, now_uk, sender=None):
    """Returns 0 on success or a quiet skip, 1 if the email could not be sent."""
    if not cfg.get("weekly_review", True) and not args.week:
        log.info("weekly_review is off in config.json")
        return 0
    reports = os.path.expanduser(cfg["reports_dir"])
    weekly_dir = os.path.join(reports, "weekly")
    week = args.week or W.finished_week(now_uk.astimezone(clock.NY).date())
    if args.scheduled:
        if now_uk.hour != SCHEDULED_UK_HOUR:
            log.info("scheduled run at %s UK: not 09:xx, nothing to do", now_uk.strftime("%H:%M"))
            return 0
        if os.path.exists(marker_path(weekly_dir, week)):
            log.info("%s already emailed", week)
            return 0
    t212_env = (env.get("T212_ENV") or "demo").lower()
    digest = W.build_digest(week, reports, cfg["state_dir"], weekly_dir, float(cfg.get("fx_fee_pct", 0.15)),
                            t212_env, float(cfg["fx_usd_to_gbp_estimate"]))
    digest["previous_weeks"] = W.previous_weeks(week, weekly_dir, int(cfg["weekly_review_weeks_back"]))
    W.save_digest(digest, weekly_dir)

    note = "No trading days on record this week." if digest["totals"]["trading_days"] == 0 else None
    html = review_html(digest, note)
    body = review_text(digest, note)
    t = digest["totals"]
    subject = "weekly review %s: %s after fees" % (week, gbp(t["pnl_after_fees"]))
    if args.dry_run:
        preview = os.path.join(weekly_dir, "%s.preview.html" % week)
        with open(preview, "w") as fh:
            fh.write(html)
        print(subject + "\n\n" + body + "\n\nHTML preview: " + preview)
        return 0
    notifier = Notifier(env, cfg.get("profile", "default"), sender=sender)
    if not notifier.send("weekly:" + week, subject, body, html=html):
        log.error("weekly review email for %s was not sent", week)
        return 1
    with open(marker_path(weekly_dir, week), "w") as fh:
        fh.write(now_uk.isoformat() + "\n")
    log.info("weekly review for %s sent", week)
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--profile", default="default")
    ap.add_argument("--config", help="override config.json path")
    ap.add_argument("--env-file", help="override .env path")
    ap.add_argument("--week", help="ISO week such as 2026-W49 (default: the week that has just ended)")
    ap.add_argument("--dry-run", action="store_true", help="print and save a preview, send nothing")
    ap.add_argument("--scheduled", action="store_true", help="cron mode: 09:xx UK only, once per week")
    args = ap.parse_args(argv)
    if args.week:
        W.parse_week(args.week)   # fail early on a typo
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg_path, env_path = profile_paths(args.profile)
    env = dict(os.environ)
    env.update(read_env_file(args.env_file or env_path))
    cfg = dict(DEFAULTS)
    cfg.update(load_config(args.config or cfg_path))
    cfg["profile"] = args.profile
    return run(args, env, cfg, datetime.now(clock.UK))


if __name__ == "__main__":
    sys.exit(main())
