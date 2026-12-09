#!/usr/bin/env python3
"""Morning day-trade shortlist as a beginner-friendly HTML email.
Suggestions only: never calls trader-broker."""
import argparse, html, json, os, smtplib, subprocess, tempfile, time, traceback
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor
from email.message import EmailMessage
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
    NY, UK = ZoneInfo("America/New_York"), ZoneInfo("Europe/London")
except Exception:
    NY = UK = None

# Code lives where this file is (~/apps/day-trader on the Pi); data in ~/data/day-trader
REPO = Path(__file__).resolve().parent
DATA = Path(os.environ.get("DAY_TRADER_DATA") or (Path.home() / "data" / "day-trader"))
REPORTS = DATA / "reports"
PLANS = Path(os.environ.get("TRADER_PLANS_DIR") or (DATA / "plans"))
PLAN_SCHEMA = 2   # 2 adds level, triggered_at, minutes_since, vs_level_pct and buy
MAX_PICKS, MAX_TRIES, MAX_AGE_MIN = 3, 12, 30
SCAN_WORKERS = 4                # Yahoo requests at once in the scan (tested clean at 4 on 2026-12-09)
CHART_WORKERS = 3               # breakout charts fetched at once from Yahoo
SCORE_WORKERS = 4               # ideas scored at once: the time machine uses one core each
IDEAS_TO_SCORE = 8              # score this many, then keep the best MAX_PICKS after fees
FX_FEE_PCT = 0.15               # Trading 212 currency conversion, charged on the buy AND the sell
MAX_FEE_SHARE_OF_GAIN = 0.25    # skip an idea when fees would eat more than this share of its gain

C = dict(bg="#f4f5f7", card="#ffffff", ink="#1f2933", muted="#6b7785",
         green="#1a7f4b", greenbg="#e7f5ee", red="#b42318", redbg="#fdecea",
         amber="#8a5a00", amberbg="#fff6df", line="#e4e7eb", head="#14213d")
FONT = "-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif"


def home_rel(path):
    """Show a path as ~/... when it is under the home folder."""
    s, home = str(path), str(Path.home())
    return "~" + s[len(home):] if s == home or s.startswith(home + os.sep) else s


# ---------- running the tools ----------
def run(args, timeout=1800):
    try:
        p = subprocess.run(["python3"] + args, cwd=REPO, capture_output=True,
                           text=True, timeout=timeout)
        return p.returncode, p.stdout.strip(), p.stderr.strip()
    except subprocess.TimeoutExpired:
        return 124, "", "timed out"


def txt(o, e):
    return (o + ("\n" + e if e else "")).strip()


def last_line(o, e):
    lines = txt(o, e).splitlines()
    return (lines[-1] if lines else "no output")[:110]


# ---------- reading JSON defensively ----------
def load(path):
    try:
        return json.loads(Path(path).read_text())
    except Exception:
        return None


def walk(o):
    if isinstance(o, dict):
        for k, v in o.items():
            yield k, v
            yield from walk(v)
    elif isinstance(o, list):
        for v in o:
            yield from walk(v)


def as_num(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        try:
            return float(v)
        except ValueError:
            return None
    return None


def exact(o, *names):
    for k, v in walk(o):
        if str(k).lower() in names and as_num(v) is not None:
            return as_num(v)
    return None


def fuzzy(o, *parts):
    for k, v in walk(o):
        if all(p in str(k).lower() for p in parts) and as_num(v) is not None:
            return as_num(v)
    return None


def text_of(o, part):
    for k, v in walk(o):
        if part in str(k).lower():
            if isinstance(v, str) and v.strip():
                return v.strip()
            if isinstance(v, list) and v and all(isinstance(x, str) for x in v):
                return "; ".join(v)
    return None


def block(o, key):
    for k, v in walk(o):
        if k == key and isinstance(v, dict):
            return v
    return {}


def pct(v):
    if v is None:
        return None
    return v * 100 if abs(v) <= 1 else v


def odds_of(tm):
    tf = pct(fuzzy(tm, "target", "first"))
    sf = pct(fuzzy(tm, "stop", "first"))
    nei = max(0.0, 100 - tf - sf) if tf is not None and sf is not None else None
    return dict(tf=tf, sf=sf, nei=nei, verdict=text_of(tm, "verdict"))


def risk_of(vd, raw):
    status = None
    for k, v in walk(vd):
        if isinstance(v, str) and v.strip().upper() in ("PASS", "BLOCK", "BLOCKED"):
            status = "BLOCK" if v.strip().upper().startswith("BLOCK") else "PASS"
            break
    if status is None:
        up = (raw or "").upper()
        status = "BLOCK" if "BLOCK" in up else ("PASS" if "PASS" in up else None)
    return dict(status=status, reason=text_of(vd, "reason"))


def parse_news(raw, symbols):
    out = {s: [] for s in symbols}
    try:
        data = json.loads(raw)
    except Exception:
        return out, False

    def rec(o, tick):
        if isinstance(o, dict):
            t = o.get("ticker") or o.get("symbol") or tick
            title = o.get("title") or o.get("headline")
            if isinstance(title, str) and isinstance(t, str) and t in out:
                tags = o.get("tags") or o.get("tag") or []
                if isinstance(tags, str):
                    tags = [tags]
                if title not in [x["title"] for x in out[t]]:
                    out[t].append(dict(title=title, tags=[x for x in tags if isinstance(x, str)]))
                return
            for k, v in o.items():
                rec(v, k if k in out else t)
        elif isinstance(o, list):
            for v in o:
                rec(v, tick)
    rec(data, None)
    return out, True


# ---------- formatting ----------
def esc(s):
    return html.escape(str(s), quote=True)


def usd(x, d=2):
    return ("-" if x < 0 else "") + ("${:,.%df}" % d).format(abs(x))


def tfmt(date_str, text):
    """'9:50 AM' or '15:55' -> '9:50 AM New York (2:50 PM UK)'"""
    try:
        t = None
        for fmt in ("%I:%M %p", "%H:%M"):
            try:
                t = datetime.strptime(str(text).strip(), fmt).time()
                break
            except ValueError:
                continue
        if t is None or NY is None:
            return str(text)
        ny = datetime.combine(datetime.strptime(date_str, "%Y-%m-%d").date(), t, tzinfo=NY)
        uk = ny.astimezone(UK)

        def f(d):
            return d.strftime("%I:%M %p").lstrip("0")
        return "%s New York (%s UK)" % (f(ny), f(uk))
    except Exception:
        return str(text)


# ---------- HTML pieces ----------
def badge(text, fg, bg):
    return (f'<span style="display:inline-block;padding:3px 10px;border-radius:12px;'
            f'font-size:12px;font-weight:700;color:{fg};background:{bg};">{esc(text)}</span>')


def plan_row(label, color, main, sub):
    return (f'<tr><td width="84" valign="top" style="padding:9px 0;border-top:1px solid {C["line"]};'
            f'font-size:12px;font-weight:700;letter-spacing:.6px;color:{color};">{esc(label)}</td>'
            f'<td style="padding:9px 0;border-top:1px solid {C["line"]};font-size:15px;color:{C["ink"]};">'
            f'<b>{esc(main)}</b><div style="font-size:13px;color:{C["muted"]};margin-top:2px;">{esc(sub)}</div></td></tr>')


def odds_block(o):
    if o["tf"] is None or o["sf"] is None:
        return f'<div style="font-size:13px;color:{C["muted"]};">Simulation odds unavailable.</div>'
    segs = [(o["tf"], C["green"]), (o["sf"], C["red"]), (o["nei"], "#c5ccd3")]
    cells = "".join(
        f'<td width="{max(1, round(v))}%" style="background:{col};height:10px;line-height:10px;font-size:0;">&nbsp;</td>'
        for v, col in segs if v and v > 0.5)
    return (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
            f'style="border-radius:5px;overflow:hidden;"><tr>{cells}</tr></table>'
            f'<div style="font-size:13px;margin-top:6px;color:{C["ink"]};">'
            f'<span style="color:{C["green"]};font-weight:700;">{round(o["tf"])}% hit target first</span> &nbsp;&middot;&nbsp; '
            f'<span style="color:{C["red"]};font-weight:700;">{round(o["sf"])}% hit stop first</span> &nbsp;&middot;&nbsp; '
            f'<span style="color:{C["muted"]};">{round(o["nei"])}% neither by the close</span></div>')


def bot_row(o):
    """The BOT line on a card: what the t212-bot did with this idea."""
    col = C.get(o["color"], C["muted"])
    return plan_row("BOT", col, o["label"], o["detail"])


def card(i, p, bot=None):
    r = p["r"]
    t, rng, last = r["trigger"], r["opening_range"], r.get("last") or {}
    date = r.get("date", "")
    rk = p["risk"]
    if rk["status"] == "PASS":
        b = badge("Passed your risk rules", C["green"], C["greenbg"])
    elif rk["status"] == "BLOCK":
        b = badge("Blocked by your risk rules", C["red"], C["redbg"])
    else:
        b = badge("Risk check unclear", C["amber"], C["amberbg"])

    why = ("Broke above the high of its first 15 minutes (%s) at %s, %s min ago, on %.1fx the opening volume."
           % (usd(rng["high"]), tfmt(date, t["time"]), r.get("minutes_since"), t.get("volume_x") or 0))
    lv, lc = last.get("vs_level_pct"), last.get("close")
    now_line = ""
    if lv is not None and lc is not None:
        now_line = "Latest 5-minute close: %s (%.1f%% %s the breakout level)." % (
            usd(lc), abs(lv), "above" if lv >= 0 else "below")

    entry, qty, stop, target = p["entry"], p["qty"], p["stop"], p["target"]
    rows = []
    o = (bot or {}).get(r["symbol"].upper())
    if o:
        rows.append(bot_row(o))
    if qty:
        rows.append(plan_row("BUY", C["ink"], "%d shares at about %s" % (qty, usd(entry)),
                             "Costs about %s" % usd(qty * entry, 0)))
    else:
        rows.append(plan_row("BUY", C["ink"], "Around %s" % usd(entry), "Share count not available"))
    if stop is not None:
        loss = qty * (entry - stop) if qty else None
        rows.append(plan_row("STOP", C["red"], "Sell if it drops to %s" % usd(stop),
                             ("Caps your loss at about %s" % usd(loss, 0)) if loss is not None else "Your bail-out price"))
    if target is not None:
        gain = qty * (target - entry) if qty else None
        sub = ("Gain of about %s if it gets there" % usd(gain, 0)) if gain is not None else "Your take-profit price"
        if gain and stop is not None and qty * (entry - stop) > 0:
            sub += " (%.1f to 1 reward vs risk)" % (gain / (qty * (entry - stop)))
        rows.append(plan_row("TARGET", C["green"], "Sell at %s" % usd(target), sub))
    rows.append(plan_row("EXIT BY", C["muted"], tfmt(date, p["flat_by"]),
                         "Sell whatever is still open, win or lose"))
    rows += fee_rows(p)

    news = ""
    items = p["news"]
    if items:
        lis = "".join(
            f'<div style="margin-top:4px;">&bull; {esc(x["title"])}'
            + (f' <span style="color:{C["muted"]};">({esc(", ".join(x["tags"]))})</span>' if x["tags"] else "")
            + '</div>' for x in items[:2])
        news = (f'<div style="margin-top:14px;font-size:13px;color:{C["ink"]};">'
                f'<b>Fresh news</b>{lis}</div>')
    elif p["news_ok"]:
        news = (f'<div style="margin-top:14px;font-size:13px;color:{C["muted"]};">'
                f'No new headlines since the last check.</div>')

    reason = ""
    if rk["status"] == "BLOCK" and rk["reason"]:
        reason = f'<div style="margin-top:8px;font-size:13px;color:{C["red"]};">Why: {esc(rk["reason"])}</div>'
    verdict = ""
    if p["odds"]["verdict"]:
        verdict = (f'<div style="margin-top:8px;font-size:13px;font-style:italic;color:{C["muted"]};">'
                   f'Time Machine verdict: {esc(p["odds"]["verdict"])}</div>')

    return (f'<tr><td style="padding:0 0 16px 0;"><table role="presentation" width="100%" cellpadding="0" '
            f'cellspacing="0" style="background:{C["card"]};border:1px solid {C["line"]};border-radius:10px;">'
            f'<tr><td style="padding:18px 20px;font-family:{FONT};">'
            f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>'
            f'<td style="font-size:22px;font-weight:800;color:{C["ink"]};">{i}. {esc(r["symbol"])}'
            f'<span style="font-size:14px;font-weight:400;color:{C["muted"]};"> &nbsp;buy near {usd(entry)}</span></td>'
            f'<td align="right">{b}</td></tr></table>'
            f'<div style="margin-top:8px;font-size:14px;color:{C["ink"]};line-height:1.45;">{esc(why)}</div>'
            f'<div style="margin-top:2px;font-size:13px;color:{C["muted"]};">{esc(now_line)}</div>'
            f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin-top:12px;">'
            f'{"".join(rows)}</table>'
            f'<div style="margin-top:14px;font-size:12px;font-weight:700;letter-spacing:.6px;color:{C["muted"]};">'
            f'ODDS FROM 10,000 SIMULATED DAYS</div><div style="margin-top:6px;">{odds_block(p["odds"])}</div>'
            f'{verdict}{reason}{news}</td></tr></table></td></tr>')


def stat(label, value):
    return (f'<td align="center" style="padding:12px 4px;"><div style="font-size:22px;font-weight:800;'
            f'color:{C["ink"]};">{esc(value)}</div><div style="font-size:12px;color:{C["muted"]};">{esc(label)}</div></td>')


def render_html(x):
    bot = x.get("bot")
    cards = "".join(card(i, p, bot) for i, p in enumerate(x["picks"], 1))
    n_fee = x.get("n_fee") or 0
    fee_note = ("%d more had targets too close for the currency fees to leave a worthwhile profit. "
                % n_fee) if n_fee else ""
    if not x["picks"]:
        cards = (f'<tr><td style="padding:0 0 16px 0;"><table role="presentation" width="100%" cellpadding="0" '
                 f'cellspacing="0" style="background:{C["card"]};border:1px solid {C["line"]};border-radius:10px;">'
                 f'<tr><td style="padding:22px 20px;font-family:{FONT};"><div style="font-size:18px;font-weight:800;'
                 f'color:{C["ink"]};">No clean setups right now</div><div style="margin-top:8px;font-size:14px;'
                 f'color:{C["ink"]};line-height:1.5;">{x["n_hits"]} charts broke out, but {x["n_hits"] - x["n_aff"]} '
                 f'were too expensive for your budget and {x["n_aff"] - x["n_fresh"]} had already faded or gone stale. '
                 f'{fee_note}Sitting out is a perfectly good trade.</div></td></tr></table></td></tr>')
    skipped = ""
    if x["skipped"]:
        skipped = (f'<div style="font-size:12px;color:{C["muted"]};margin:0 0 14px 0;">Skipped: '
                   + esc(" | ".join(x["skipped"])) + '</div>')
    gaps = ""
    if x["gaps"]:
        gaps = (f'<div style="font-size:12px;color:{C["muted"]};margin:0 0 14px 0;">Some figures could not be read. '
                f'Full tool output is saved on the Pi in {esc(x["folder"])}.</div>')
    gl = [("Opening range", "the highest and lowest prices in the first 15 minutes after the market opens."),
          ("Breakout", "price closing above that range, a sign buyers are in control."),
          ("Stop", "a price where you sell to limit a loss if the idea fails."),
          ("Target", "a price where you sell to lock in profit."),
          ("Simulated days", "10,000 replays built from this stock's own recent trading. A reality check, not a prediction.")]
    timeline_html = (f'<div style="font-size:12px;color:{C["muted"]};margin:0 0 14px 0;">{esc(timeline(x))}</div>'
                     if timeline(x) else "")
    glossary = "".join(f'<div style="margin-top:5px;"><b>{esc(a)}:</b> {esc(b)}</div>' for a, b in gl)
    return f'''<!doctype html><html><body style="margin:0;padding:0;background:{C["bg"]};">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:{C["bg"]};"><tr><td align="center" style="padding:16px 10px;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:600px;font-family:{FONT};">
<tr><td style="background:{C["head"]};border-radius:10px;padding:20px;color:#fff;">
<div style="font-size:12px;letter-spacing:1px;opacity:.75;">PAPER TRADING &middot; {esc(x["date"])}</div>
<div style="font-size:24px;font-weight:800;margin-top:4px;">{"This morning's trades" if bot is not None else "Today's trade ideas"}</div>
<div style="font-size:13px;opacity:.85;margin-top:4px;">Prices as of {esc(x["as_of"])}</div></td></tr>
<tr><td style="height:12px;font-size:0;">&nbsp;</td></tr>
<tr><td style="background:{C["card"]};border:1px solid {C["line"]};border-radius:10px;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>
{stat("charts scanned", x["scanned"])}{stat("breakouts found", x["n_hits"])}{stat("ideas for you", len(x["picks"]))}{bot_stat(bot)}
</tr></table></td></tr>
<tr><td style="height:12px;font-size:0;">&nbsp;</td></tr>
<tr><td style="background:{C["amberbg"]};border-radius:10px;padding:12px 16px;font-size:13px;color:{C["amber"]};line-height:1.45;">
{read_first(x)}</td></tr>
<tr><td style="height:16px;font-size:0;">&nbsp;</td></tr>
{cards}
<tr><td>{skipped}{gaps}{timeline_html}</td></tr>
<tr><td style="font-size:12px;color:{C["muted"]};line-height:1.5;padding:4px 4px 0 4px;"><b style="color:{C["ink"]};">Plain-English guide</b>{glossary}
<div style="margin-top:12px;">Ideas are ranked by their average result after Trading 212's currency fees ({esc(x.get("fee_pct", FX_FEE_PCT))}% on the buy and again on the sell). Ideas where fees would eat more than {esc(x.get("fee_cap", round(MAX_FEE_SHARE_OF_GAIN * 100)))}% of the gain are skipped.</div>
<div style="margin-top:8px;">Dollar figures use the breakout price, and real fills can differ. {esc(ordered_note(x))}</div></td></tr>
</table></td></tr></table></body></html>'''


def bot_stat(bot):
    if bot is None:
        return ""
    n = len([o for o in bot.values() if o["status"] in ("bought", "would")])
    return stat("would buy" if any(o["status"] == "would" for o in bot.values()) else "bought", n)


def clock_now():
    return datetime.now(NY) if NY else datetime.now()


def hms(t):
    return t.strftime("%H:%M:%S") if t is not None else "?"


def first_order_at(recs, syms):
    """When the bot sent (or, in log mode, would have sent) its first buy for these picks."""
    out = []
    for s in syms:
        at = ((recs.get(s) or {}).get("entry_attempt") or {}).get("at")
        try:
            t = datetime.fromisoformat(at)
            out.append(t.astimezone(NY) if NY and t.tzinfo else t)
        except (TypeError, ValueError):
            pass
    return min(out) if out else None


def timeline(x):
    """One line: how long each step took this morning (New York time), and Yahoo's 429s."""
    t = x.get("times")
    if not t:
        return ""
    mins = lambda a, b: "%.1f min" % ((b - a).total_seconds() / 60.0)
    parts = ["scan %s to %s (%s, %s at once)" % (hms(t["start"]), hms(t["scan"]), mins(t["start"], t["scan"]),
                                                  x.get("scan_workers", "?")),
             "breakouts checked %s" % hms(t.get("charts")), "ideas scored %s" % hms(t.get("scored")),
             "plan to the bot %s" % hms(t.get("plan"))]
    if x.get("first_order") is not None:
        parts.append("first order %s, %s after the start" % (hms(x["first_order"]), mins(t["start"], x["first_order"])))
    n = x.get("yahoo_429")
    tail = ("Yahoo said 429 (too many requests) %d time%s: if this keeps happening, lower scan_workers in "
            "trader/config.json." % (n, "" if n == 1 else "s")) if n else "Yahoo said no 429s."
    return "Timeline (New York): " + "; ".join(parts) + ". " + tail


def read_first(x):
    if x.get("bot") is not None:
        return ("<b>Read this first:</b> the bot has already acted on these: each card's BOT line says what it "
                "bought or why it did not. It manages only what it bought; anything else is yours to take or leave. "
                "These are ideas, not advice. Most day traders lose money.")
    extra = (" (The bot's results could not be read: %s.)" % esc(x["bot_error"])) if x.get("bot_error") else ""
    return ("<b>Read this first:</b> these are ideas, not advice. Prices move fast, so a setup may already have "
            "failed by the time you read this. Check the live price before acting. Most day traders lose money." + extra)


def ordered_note(x):
    if x.get("bot") is not None:
        return ("Buys are placed by the Trading 212 bot (limit orders paying up to a fifth of the way from the entry "
                "to the target); this email waits for its results before sending.")
    return "Nothing was ordered: this job never places trades."


def render_text(x):
    L = ["%s - %s (paper trading)" % ("THIS MORNING'S TRADES" if x.get("bot") is not None else "TODAY'S TRADE IDEAS",
                                      x["date"]), "Prices as of %s" % x["as_of"],
         "Ideas, not advice. Prices move fast; check live prices first. Most day traders lose money.", ""]
    L.append("%s charts scanned, %s breakouts, %d idea(s)." % (x["scanned"], x["n_hits"], len(x["picks"])))
    if not x["picks"]:
        if x.get("n_fee"):
            L.append("%d idea(s) skipped: targets too close for the fees to leave a worthwhile profit." % x["n_fee"])
        L.append("No clean setups right now. Sitting out is a perfectly good trade.")
    for i, p in enumerate(x["picks"], 1):
        r = p["r"]
        L += ["", "%d. %s - buy near %s [%s]" % (i, r["symbol"], usd(p["entry"]), p["risk"]["status"] or "risk check unclear")]
        o = (x.get("bot") or {}).get(r["symbol"].upper())
        if o:
            L.append("   BOT    %s: %s" % (o["label"].upper(), o["detail"]))
        if p["qty"]:
            L.append("   BUY    %d shares, about %s" % (p["qty"], usd(p["qty"] * p["entry"], 0)))
        if p["stop"] is not None:
            L.append("   STOP   %s" % usd(p["stop"]))
        if p["target"] is not None:
            L.append("   TARGET %s" % usd(p["target"]))
        L.append("   EXIT BY %s" % tfmt(r.get("date", ""), p["flat_by"]))
        o = p["odds"]
        if o["tf"] is not None and o["sf"] is not None:
            L.append("   Odds (10,000 simulated days): %d%% target first, %d%% stop first, %d%% neither"
                     % (round(o["tf"]), round(o["sf"]), round(o["nei"])))
        if o["verdict"]:
            L.append("   Verdict: %s" % o["verdict"])
        f = p.get("fees")
        if f:
            L.append("   FEES   about %s (%.2f%% each way): win %s, loss %s after fees"
                     % (usd(f["fee_win"]), f["fee_pct"], usd(f["net_gain"]), usd(-f["net_loss"])))
            if f["ev"] is not None:
                L.append("   AVERAGE %s per trade after fees (simulated days)" % usd(f["ev"]))
        for n in p["news"][:2]:
            L.append("   News: %s" % n["title"])
    L += ["", ordered_note(x)]
    if timeline(x):
        L += ["", timeline(x)]
    return "\n".join(L)


# ---------- fees ----------
def fee_math(p, fee_pct=FX_FEE_PCT):
    """Currency fees in USD for one round trip, and what is left after them.

    Fees are a percentage of the money converted, so they are charged on the buy and again on the sell.
    ev is the average result per trade after fees, weighted by the simulated odds
    (target first, stop first, or neither and sold near the entry at the close)."""
    qty, entry, stop, target, o = p["qty"], p["entry"], p["stop"], p["target"], p["odds"]
    if not qty or stop is None or target is None:
        return None
    rate = fee_pct / 100.0
    fee_win = qty * (entry + target) * rate
    fee_loss = qty * (entry + stop) * rate
    fee_flat = qty * 2 * entry * rate
    gross_gain, gross_loss = qty * (target - entry), qty * (entry - stop)
    f = dict(fee_pct=fee_pct, fee_win=fee_win, fee_loss=fee_loss, fee_flat=fee_flat,
             gross_gain=gross_gain, gross_loss=gross_loss,
             net_gain=gross_gain - fee_win, net_loss=gross_loss + fee_loss,
             fee_share=(fee_win / gross_gain) if gross_gain > 0 else None, ev=None)
    if o.get("tf") is not None and o.get("sf") is not None:
        f["ev"] = (o["tf"] * f["net_gain"] - o["sf"] * f["net_loss"] - (o["nei"] or 0) * fee_flat) / 100.0
    return f


def rank_key(p):
    """Ideas that passed the risk rules first, then the best average result after fees."""
    f = p.get("fees") or {}
    return (p["risk"]["status"] != "PASS", f.get("ev") is None, -(f.get("ev") or 0))


def fee_rows(p):
    f = p.get("fees")
    if not f:
        return []
    main = "About %s in currency fees" % usd(f["fee_win"])
    sub = ("%.2f%% each way. Win after fees: %s. Loss after fees: %s."
           % (f["fee_pct"], usd(f["net_gain"]), usd(-f["net_loss"])))
    rows = [plan_row("FEES", C["amber"], main, sub)]
    if f["ev"] is not None:
        col = C["green"] if f["ev"] > 0 else C["red"]
        rows.append(plan_row("AVERAGE", col, "%s per trade after fees" % usd(f["ev"]),
                             "What this setup made on average across the simulated days"))
    return rows


# ---------- plan file for the Trading 212 exit manager (t212-bot) ----------
def plan_entry(p):
    """One position for the bot. buy is true only for a fresh breakout the risk rules passed with a
    complete plan: the bot never buys anything else (docs/plans/trading212-daytrade-bot-plan-v3.md)."""
    r = p["r"]
    last, trig, rng = r.get("last") or {}, r.get("trigger") or {}, r.get("opening_range") or {}
    out = dict(symbol=r["symbol"], qty=p["qty"], entry=p["entry"], stop=p["stop"], target=p["target"],
               flat_by=p["flat_by"], risk_status=p["risk"]["status"], level=rng.get("high"),
               triggered_at=trig.get("time"), minutes_since=r.get("minutes_since"),
               vs_level_pct=last.get("vs_level_pct"))
    complete = None not in (out["qty"], out["stop"], out["target"], out["level"], out["minutes_since"])
    out["buy"] = bool(complete and out["risk_status"] == "PASS" and (out["vs_level_pct"] or 0) > 0
                      and out["minutes_since"] <= MAX_AGE_MIN)
    return out


def plan_doc(picks, profile, now):
    return dict(schema_version=PLAN_SCHEMA, profile=profile, date=now.strftime("%Y-%m-%d"),
                generated_at=now.isoformat(timespec="seconds"),
                positions=[plan_entry(p) for p in picks])


def write_plan_files(picks, profiles, now, base=None):
    """<base>/<profile>/YYYY-MM-DD.json, written atomically (temp file + rename)."""
    paths = []
    for prof in profiles:
        d = Path(base or PLANS) / prof
        d.mkdir(parents=True, exist_ok=True)
        path = d / ("%s.json" % now.strftime("%Y-%m-%d"))
        fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=str(d))
        try:
            with os.fdopen(fd, "w") as fh:
                json.dump(plan_doc(picks, prof, now), fh, indent=2)
            os.replace(tmp, path)
        except Exception:
            Path(tmp).unlink(missing_ok=True)
            raise
        paths.append(path)
    return paths


# ---------- the job ----------
def send(subject, text, htm):
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = os.environ["SMTP_USER"]
    msg["To"] = os.environ["MAIL_TO"]
    msg.set_content(text)
    if htm:
        msg.add_alternative(htm, subtype="html")
    with smtplib.SMTP_SSL(os.environ.get("SMTP_HOST", "smtp.gmail.com"), 465) as s:
        s.login(os.environ["SMTP_USER"], os.environ["SMTP_PASS"])
        s.send_message(msg)


def score_one(r, folder, flat_by, fee_pct, fee_cap):
    """Exit plan, size, time machine and risk check for one breakout.
    -> ("pick", idea) | ("skip", reason) | ("fee", reason)."""
    sym, t, rng = r["symbol"], r["trigger"], r["opening_range"]
    d = folder / sym
    d.mkdir(exist_ok=True)
    for f in ("plan.json", "orders.json", "timemachine.json", "verdict.json"):
        (d / f).unlink(missing_ok=True)

    rc, o1, e1 = run(["trader-exit/exit.py", "plan", "--symbol", sym, "--entry", str(t["price"]),
                      "--or-high", str(rng["high"]), "--or-low", str(rng["low"]), "--setup", "orb",
                      "--date", r["date"], "--time", t["time"], "--write", str(d / "plan.json")])
    if rc != 0 or not (d / "plan.json").exists():
        return "skip", "%s (exit plan: %s)" % (sym, last_line(o1, e1))
    rc, o2, e2 = run(["trader-budget/size.py", "--plan", str(d / "plan.json"),
                      "--write", str(d / "orders.json")])
    if rc != 0 or not (d / "orders.json").exists():
        return "skip", "%s (too big for your budget or limits)" % sym
    _, o3, e3 = run(["trader-timemachine/timemachine.py", "run", "--plan", str(d / "plan.json"),
                     "--write", str(d / "timemachine.json")])
    _, o4, e4 = run(["trader-risk/check.py", "--orders", str(d / "orders.json"),
                     "--out", str(d / "verdict.json")])

    plan, orders = load(d / "plan.json"), load(d / "orders.json")
    qty = exact(orders, "qty", "quantity")
    stop = as_num(block(orders, "stop_loss").get("stop_price"))
    target = as_num(block(orders, "take_profit").get("limit_price"))
    if stop is None:
        stop = exact(plan, "stop", "stop_price")
    if target is None:
        target = exact(plan, "target", "target_price")
    odds = odds_of(load(d / "timemachine.json"))
    risk = risk_of(load(d / "verdict.json"), txt(o4, e4))
    p = dict(r=r, entry=t["price"], qty=int(qty) if qty else None, stop=stop,
             target=target, odds=odds, risk=risk, flat_by=flat_by, news=[], news_ok=False)
    p["fees"] = fee_math(p, fee_pct)
    share = (p["fees"] or {}).get("fee_share")
    if share is not None and share > fee_cap:
        return "fee", "%s (fees would eat %d%% of the gain)" % (sym, round(share * 100))
    return "pick", p


def score_all(cands, to_score, workers, score):
    """Score breakouts a few at once (one per core) until to_score have passed. Results are taken
    in the scan's order, so the picks match scoring one by one; an extra score or two may be
    thrown away. -> (picks, skipped reasons, how many were dropped for fees)"""
    picks, skipped, n_fee = [], [], 0
    queue = list(cands)
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        while queue and len(picks) < to_score:
            batch, queue = queue[:workers], queue[workers:]
            for kind, out in pool.map(score, batch):
                if len(picks) >= to_score:
                    break
                if kind == "pick":
                    picks.append(out)
                else:
                    skipped.append(out)
                    n_fee += kind == "fee"
    return picks, skipped, n_fee


def build(test):
    now = datetime.now(NY) if NY else datetime.now()
    date = now.strftime("%Y-%m-%d")
    folder = REPORTS / date
    folder.mkdir(parents=True, exist_ok=True)

    if not test:
        _, o, e = run(["trader-alerts/alerts.py", "clock"])
        if "NYSE OPEN," not in txt(o, e):
            (folder / "skipped.txt").write_text(txt(o, e) + "\n")
            return None

    cfg_path = REPO / "trader" / "config.json"
    cfg = json.loads(cfg_path.read_text()) if cfg_path.exists() else {}   # none yet on a fresh install
    scan_workers = max(1, int(cfg.get("scan_workers", SCAN_WORKERS)))
    rc, o, e = run(["trader-scanner/scan.py", "orb", "--workers", str(scan_workers)])
    times = dict(start=now, scan=clock_now())
    (folder / "scan.txt").write_text(txt(o, e))
    wl_path = REPO / "trader" / "watchlist.json"
    wl = json.loads(wl_path.read_text()) if wl_path.exists() else {}   # none yet on a fresh install
    if rc != 0 or not wl.get("created_at", "").startswith(datetime.now(timezone.utc).strftime("%Y-%m-%d")):
        raise RuntimeError("scan failed:\n" + txt(o, e))

    flat_by = cfg.get("flat_by", "15:55")
    hits = [h for h in wl["hits"] if h["price"] <= cfg.get("max_order_usd", 10 ** 9)]
    (REPO / "trader" / "watchlist_affordable.json").write_text(json.dumps(dict(wl, hits=hits)))
    _, o, e = run(["trader-entry/entry.py", "watchlist", "--setup", "orb", "--json",
                   "--watchlist", "trader/watchlist_affordable.json",
                   "--workers", str(int(cfg.get("chart_workers", CHART_WORKERS)))])
    rows = json.loads(o)
    times["charts"] = clock_now()

    cands = []
    for row in rows:
        r = row.get("result")
        if not r or row.get("error") or r.get("status") != "triggered":
            continue
        if not test:
            age = r.get("minutes_since")
            above = (r.get("last") or {}).get("vs_level_pct") or 0
            if age is None or age > MAX_AGE_MIN or above <= 0:
                continue
        cands.append(r)
    cands.sort(key=lambda r: r["trigger"].get("volume_x") or 0, reverse=True)

    fee_pct = float(cfg.get("fx_fee_pct", FX_FEE_PCT))
    fee_cap = float(cfg.get("max_fee_share_of_gain", MAX_FEE_SHARE_OF_GAIN))
    to_score = max(MAX_PICKS, int(cfg.get("ideas_to_score", IDEAS_TO_SCORE)))
    workers = max(1, int(cfg.get("score_workers", SCORE_WORKERS)))
    picks, skipped, n_fee = score_all(cands[:max(MAX_TRIES, to_score)], to_score, workers,
                                      lambda r: score_one(r, folder, flat_by, fee_pct, fee_cap))
    times["scored"] = clock_now()
    gaps = any(None in (p["qty"], p["stop"], p["target"], p["odds"]["tf"], p["risk"]["status"]) for p in picks)

    picks.sort(key=rank_key)
    for p in picks[MAX_PICKS:]:
        f = p.get("fees") or {}
        skipped.append("%s (ranked lower%s)" % (
            p["r"]["symbol"], (": %s per trade after fees" % usd(f["ev"])) if f.get("ev") is not None else ""))
    picks = picks[:MAX_PICKS]

    if picks:
        syms = [p["r"]["symbol"] for p in picks]
        args = ["trader-news/news.py", "--tickers"] + syms + ["--hours", "12", "--json"]
        if test:
            args.append("--dry-run")
        _, o, e = run(args)
        found, ok = parse_news(o, syms)
        for p in picks:
            p["news"], p["news_ok"] = found[p["r"]["symbol"]], ok

    profiles = cfg.get("plan_profiles") or ["default"]
    if test:   # test runs use loose filters: never hand them to the bot
        write_plan_files(picks, profiles, now, base=folder / "test-plans")
    else:
        write_plan_files(picks, profiles, now)
    times["plan"] = clock_now()

    scanned = wl.get("scanned")
    x = dict(date=now.strftime("%a %d %b %Y"),
             as_of=tfmt(date, now.strftime("%H:%M")),
             scanned="{:,}".format(scanned) if isinstance(scanned, int) else "?",
             n_hits=len(wl["hits"]), n_aff=len(hits), n_fresh=len(cands),
             picks=picks, skipped=skipped, gaps=gaps, folder="%s/" % home_rel(REPORTS / date),
             n_fee=n_fee, fee_pct="%g" % fee_pct, fee_cap="%g" % round(fee_cap * 100))
    x["day"], x["subject_date"] = date, now.strftime("%a %d %b")
    x["times"], x["scan_workers"], x["yahoo_429"] = times, scan_workers, wl.get("yahoo_429")
    return x


def subject_of(x):
    n = len(x["picks"])
    s = "Trade ideas %s: %d setup%s" % (x["subject_date"], n, "" if n == 1 else "s")
    bot = x.get("bot")
    if bot:
        bought = len([o for o in bot.values() if o["status"] == "bought"])
        would = len([o for o in bot.values() if o["status"] == "would"])
        s += ", %d bought" % bought if not would else ", %d would buy (log mode)" % would
    return s


# ---------- what the t212-bot did with each pick (one email a day: wait, then report) ----------
BOT_FINAL = ("FILLED", "SKIPPED", "EXPIRED", "REJECTED", "UNKNOWN", "WOULD_BUY")
BOT_POLL_SECONDS = 20
BOT_EXTRA_MINUTES = 5     # on top of the bot's entry_fill_minutes


def bot_config(path=None):
    """The bot's settings (entry_mode, state_dir, entry_fill_minutes), or None if there is no bot here."""
    try:
        with open(str(path or (REPO / "t212-bot" / "config.json"))) as fh:
            cfg = json.load(fh)
    except (OSError, ValueError):
        return None
    if str(cfg.get("entry_mode") or "off").lower() not in ("log", "live"):
        return None
    cfg["state_dir"] = os.path.expanduser(cfg.get("state_dir") or "~/data/day-trader/state/default")
    return cfg


def bot_records(state_dir, day):
    """{symbol: ticker record} from the bot's day state file."""
    try:
        with open(os.path.join(state_dir, "state-%s.json" % day)) as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    if data.get("date") != day:
        return {}
    out = {}
    for key, rec in (data.get("tickers") or {}).items():
        out[str(rec.get("symbol") or key).upper()] = rec
    return out


def bot_final(rec):
    return rec is not None and (rec.get("entry_state") in BOT_FINAL
                                or (not rec.get("entry_state") and rec.get("state") in ("SKIPPED", "ERROR")))


def friendly_reason(why):
    why = why or ""
    if why.startswith("too old"):
        return "Breakout too old by the time the bot could buy (%s)" % why[len("too old: "):]
    if why.startswith("already held"):
        return "You already hold it: left to you"
    return why[:1].upper() + why[1:] if why else "No reason recorded"


def bot_outcome(rec, timed_out=False):
    """dict(status, label, detail, color) for one pick."""
    if rec is None:
        return dict(status="none", label="No answer from the bot", color="amber",
                    detail="The bot had not picked up this idea. Check the bot is running.")
    es, a = rec.get("entry_state"), rec.get("entry_attempt") or {}
    lim = ("limit %s" % usd(a["limit"])) if isinstance(a.get("limit"), (int, float)) else "limit unknown"
    if es == "FILLED":
        return dict(status="bought", label="Bought", color="green",
                    detail="%g shares (%s). The bot now handles the stop, the target and the close."
                    % (rec.get("bought_qty") or a.get("qty") or 0, lim))
    if es == "WOULD_BUY":
        return dict(status="would", label="Would buy (log mode)", color="amber",
                    detail="%s shares, %s. Log mode: nothing was bought." % (a.get("qty"), lim))
    if es == "EXPIRED":
        return dict(status="not_filled", label="Not filled", color="muted",
                    detail="The price had already moved past the %s; the order was cancelled." % lim)
    if es == "REJECTED":
        return dict(status="rejected", label="Rejected", color="red", detail=friendly_reason(rec.get("entry_reason")))
    if es in ("UNKNOWN", "SENDING", "CHECKING"):
        return dict(status="unclear", label="Check the app", color="red",
                    detail="The buy result was unclear. The bot will not retry.")
    if es == "PENDING":
        return dict(status="open", label="Order still open", color="amber",
                    detail="%s shares, %s. Still waiting to fill when this email was sent." % (a.get("qty"), lim))
    if es == "SKIPPED" or rec.get("state") in ("SKIPPED", "ERROR"):
        return dict(status="skipped", label="Not bought", color="muted",
                    detail=friendly_reason(rec.get("entry_reason") or rec.get("reason")))
    return dict(status="none", label="No answer from the bot", color="amber",
                detail="Still waiting when this email was sent." if timed_out else "No result recorded.")


def wait_for_bot(picks, day, cfg, sleep=time.sleep, clock=time.monotonic):
    """Wait until the bot has a final result for every pick (or time runs out). {symbol: outcome}."""
    syms = [p["r"]["symbol"].upper() for p in picks]
    deadline = clock() + 60 * (float(cfg.get("entry_fill_minutes", 10)) + BOT_EXTRA_MINUTES)
    while True:
        recs = bot_records(cfg["state_dir"], day)
        done = all(bot_final(recs.get(s)) for s in syms)
        if done or clock() >= deadline:
            return {s: bot_outcome(recs.get(s), timed_out=not done) for s in syms}
        sleep(BOT_POLL_SECONDS)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", action="store_true",
                    help="loose filters, no market-open check, prints instead of emailing")
    ap.add_argument("--send", action="store_true", help="with --test: also send the email")
    a = ap.parse_args()
    try:
        x = build(a.test)
        if x is None:
            return   # market closed: skipped.txt written, no email
        cfg = None if a.test else bot_config()
        if cfg and x["picks"]:
            try:
                x["bot"] = wait_for_bot(x["picks"], x["day"], cfg)
                x["first_order"] = first_order_at(bot_records(cfg["state_dir"], x["day"]),
                                                  [p["r"]["symbol"].upper() for p in x["picks"]])
            except Exception:
                x["bot_error"] = traceback.format_exc().strip().splitlines()[-1]
        elif cfg:
            x["bot"] = {}
        subject, text, htm = subject_of(x), render_text(x), render_html(x)
    except Exception:
        subject, text, htm = "Day-trade job FAILED", traceback.format_exc(), None
    folder = REPORTS / datetime.now().strftime("%Y-%m-%d")
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "report.txt").write_text(text)
    if htm:
        (folder / "report.html").write_text(htm)
    if a.test:
        print(text)
    if not a.test or a.send:
        send(subject, text, htm)


if __name__ == "__main__":
    main()
