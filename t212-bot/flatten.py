"""Pre-close flatten routine and the end-of-day summary.

Touches PLANNED tickers only:
1. mark FLATTENING (no new stops from here on),
2. cancel their active orders and confirm each is gone,
3. re-fetch positions and market sell what is still held (rate-limited),
4. poll until flat; retry failed sells up to 3 times; URGENT email if anything remains,
5. email the summary and mark the day done.
"""
import logging

import email_html as E
import exchange_clock as clock
import state as st
from t212_client import (AmbiguousOrderResult, OrderRejected, is_active, is_sell, order_ticker,
                         position_ticker)

log = logging.getLogger("t212.flatten")

SELL_RETRIES = 3
VERIFY_SECONDS = 30


def run(bot, reason="scheduled pre-close flatten"):
    if bot.state.flag("flatten_done"):
        return True
    # live entries: cancel the bot's pending buys first, so nothing can fill after the close-out
    buy_cancel_failed = bot.entries.close_out()
    # ERROR / MANUAL tickers are yours (e.g. a position that predates today): never sell those here.
    # In live entry mode only what the bot bought is the bot's (bot.is_mine).
    tickers = sorted(t for t in bot.managed if bot.is_mine(t)
                     and bot.state.ticker(t)["state"] not in (st.SKIPPED, st.ERROR, st.MANUAL))
    bot.event("FLATTEN (%s): %s" % (reason, ", ".join(tickers) or "nothing to do"))
    for t in tickers:
        if bot.state.ticker(t)["state"] not in st.DONE:
            bot.mark(t, st.FLATTENING, exit_reason=reason, pending_final=st.CLOSED)

    # 2. cancel active orders for planned tickers only
    cancel_failed = list(buy_cancel_failed)
    for o in bot.client.get_orders():
        t = order_ticker(o)
        if t in tickers and is_active(o):
            bot.event("flatten: %s %s %s order %s (%s x %s)" % (
                "WOULD cancel" if bot.dry else "cancel", t, o.get("type"), o.get("id"),
                o.get("side") or "", abs(o.get("quantity") or 0)))
            if not bot.cancel_and_confirm(o.get("id")):
                cancel_failed.append("%s order %s" % (t, o.get("id")))
    for t in tickers:
        bot.state.ticker(t)["dry_stop"] = None
    bot.state.save()

    # 3./4. sell what is still held, verify, retry
    remaining = held_map(bot, tickers)
    if bot.dry:   # dry-run never really sold earlier exits, so do not "sell" them twice
        remaining = {t: q for t, q in remaining.items()
                     if bot.state.ticker(t)["state"] not in (st.CLOSED, st.STOPPED_OUT)}
    for attempt in range(1, SELL_RETRIES + 1):
        if not remaining:
            break
        pending = set() if bot.dry else set(
            order_ticker(o) for o in bot.client.get_orders() if is_active(o) and is_sell(o))
        for t, qty in sorted(remaining.items()):
            if t in pending:
                bot.event("flatten: %s already has a pending sell, not sending another" % t)
                continue
            try:
                resp = bot.client.place_market_sell(t, -qty)
                bot.event("flatten: %s market sell %s x %s (attempt %d, id %s)"
                          % ("WOULD send" if bot.dry else "sent", t, qty, attempt, (resp or {}).get("id")))
            except (AmbiguousOrderResult, OrderRejected) as e:
                bot.event("flatten: market sell %s failed (attempt %d): %s" % (t, attempt, e))
        if bot.dry:
            remaining = {}
            break
        remaining = wait_until_flat(bot, tickers)

    for t in tickers:
        if t not in remaining and bot.state.ticker(t)["state"] == st.FLATTENING:
            bot.mark(t, st.CLOSED, pending_final=None)
    if remaining or cancel_failed:
        bot.notify.urgent("flatten-incomplete", "flatten INCOMPLETE: positions still open",
                          "Still held: %s\nCancel not confirmed: %s\nCheck the Trading 212 app now."
                          % (remaining or "-", cancel_failed or "-"))
    bot.state.flag("flatten_done", bot.iso())
    bot.notify.send("summary", "daily summary %s (flatten complete)" % bot.day, summary_text(bot),
                    html=safe_summary_html(bot))
    bot.state.flag("summary_sent", bot.iso())
    return not remaining


def held_map(bot, tickers):
    out = {}
    for p in bot.client.get_positions():
        t = position_ticker(p)
        q = float(p.get("quantity") or 0)
        if t in tickers and q > 0:
            out[t] = q
    return out


def wait_until_flat(bot, tickers):
    deadline = bot.mono() + VERIFY_SECONDS
    while True:
        remaining = held_map(bot, tickers)
        if not remaining or bot.mono() >= deadline:
            return remaining
        bot.sleep(2)


def est_fees(rec, fee_pct):
    """Estimated currency fees for one position, in account currency: fee_pct on the buy
    (Trading 212's totalCost) and again on the sell (the last currentValue). None if unknown."""
    cost, value = rec.get("last_cost"), rec.get("last_value")
    if not isinstance(cost, (int, float)) or rec.get("state") in (st.PLANNED, st.SKIPPED):
        return None
    if not isinstance(value, (int, float)):
        value = cost + (rec.get("last_upl") or 0)
    return (abs(cost) + abs(value)) * fee_pct / 100.0


def fee_totals(bot):
    """(total fees, P&L after fees) over the positions that count toward est_pnl, or (None, None)."""
    pct = float(bot.cfg.get("fx_fee_pct", 0.15))
    fees = [est_fees(r, pct) for r in bot.state.data["tickers"].values()
            if isinstance(r.get("last_upl"), (int, float)) and r.get("state") not in (st.ERROR, st.MANUAL)]
    fees = [f for f in fees if f is not None]
    est = bot.state.flag("est_pnl")
    if not fees or est is None:
        return None, None
    total = round(sum(fees), 2)
    return total, round(est - total, 2)


def summary_text(bot):
    L = ["Trading 212 exit manager: %s (%s, %s)" % (bot.day, bot.client.env,
                                                    "DRY-RUN" if bot.dry else "orders sent")]
    if bot.dry:
        L.append("DRY-RUN: nothing below was sent to Trading 212. It shows what the bot WOULD have done.")
    L.append("")
    tick = bot.state.data["tickers"]
    if not tick:
        L.append("Nothing was planned or managed today.")
    for t in sorted(tick):
        r = tick[t]
        line = "%-12s %-12s" % (t, r.get("state"))
        if r.get("exit_reason"):
            line += " exit: %s" % r["exit_reason"]
        if isinstance(r.get("last_upl"), (int, float)):
            line += " | last unrealised P&L %.2f" % r["last_upl"]
            fee = est_fees(r, float(bot.cfg.get("fx_fee_pct", 0.15)))
            if fee is not None:
                line += " | est. fees %.2f" % fee
        if r.get("reason"):
            line += " | %s" % r["reason"]
        entry = bot.entries.describe(r)
        if entry:
            line += " | entry: %s" % entry
        L.append(line)
    est = bot.state.flag("est_pnl")
    if est is not None:
        L += ["", "Approximate P&L (account currency, from walletImpact): %.2f" % est]
        fees, net = fee_totals(bot)
        if fees is not None:
            L.append("Estimated currency fees (%.2f%% on each buy and sell): %.2f" % (float(bot.cfg.get("fx_fee_pct", 0.15)), fees))
            L.append("Approximate P&L after fees: %.2f" % net)
    if bot.plan is not None and bot.plan.rejected:
        L += ["", "Not managed from the plan:"] + ["  %s: %s" % x for x in bot.plan.rejected]
    unmanaged = sorted(k.split(":", 1)[1] for k in bot.state.data["flags"] if k.startswith("unmanaged:"))
    if unmanaged and not bot.entries.live:
        L += ["", "Unmanaged positions seen (ignored): " + ", ".join(unmanaged)]
    ev = bot.state.data.get("events") or []
    if ev:
        L += ["", "Log:"] + ["  %s %s" % (clock.both_times(clock.parse_ts(e["at"])) if e.get("at") else "",
                                          e["text"]) for e in ev[-60:]]
    L += ["", "Not financial advice. Day trading frequently loses money."]
    return "\n".join(L)


EXIT_WORDS = {
    "scheduled pre-close flatten": "Sold before the close",
    "take profit": "Sold at the target",
    "price below stop, no stop order": "Sold: price was under the stop",
    "daily loss circuit breaker": "Sold: daily loss limit hit",
    "FLATTEN_NOW kill switch": "Sold: FLATTEN_NOW switch",
    "stop filled during take-profit cancel": "Stop filled while taking profit",
}


def exit_words(rec, dry):
    st_ = rec.get("state")
    if st_ == st.PLANNED and rec.get("entry_state") and not rec.get("bought"):
        return "No position"
    if st_ == st.STOPPED_OUT and not rec.get("exit_reason"):
        return "Stop filled, or you sold it"
    if st_ == st.MANUAL:
        return "You removed the stop: yours for the day"
    if st_ in (st.ERROR, st.SKIPPED):
        return rec.get("reason") or "Not managed"
    if st_ == st.PLANNED:
        return "You did not buy it today"
    w = EXIT_WORDS.get(rec.get("exit_reason"), rec.get("exit_reason") or "Still open")
    return ("Would have: " + w[0].lower() + w[1:]) if dry and st_ == st.CLOSED else w


def safe_summary_html(bot):
    """HTML is a nicety: if it fails, the plain-text summary still goes out."""
    try:
        return summary_html(bot)
    except Exception:
        log.exception("HTML summary failed; sending plain text only")
        return None


def summary_html(bot):
    tick = bot.state.data["tickers"]
    ccy = next((r.get("upl_ccy") for r in tick.values() if r.get("upl_ccy")), "GBP")
    est = bot.state.flag("est_pnl")
    fees, net = fee_totals(bot)
    pct = float(bot.cfg.get("fx_fee_pct", 0.15))
    shown = net if net is not None else est
    pnl_color = E.C["green"] if (shown or 0) > 0 else E.C["red"] if (shown or 0) < 0 else E.C["ink"]
    managed = [t for t in sorted(tick) if tick[t].get("state") not in (st.SKIPPED,)]
    rows = (f'<tr><td style="background:{E.C["card"]};border:1px solid {E.C["line"]};border-radius:10px;">'
            f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>'
            + E.stat("positions", len([t for t in managed if tick[t].get("state") != st.PLANNED]))
            + E.stat("before fees", E.money(est, ccy, signed=True) if est is not None else "-")
            + E.stat("est. fees", E.money(-fees, ccy, signed=True) if fees is not None else "-")
            + E.stat("after fees", E.money(shown, ccy, signed=True) if shown is not None else "-", pnl_color)
            + '</tr></table></td></tr><tr><td style="height:12px;font-size:0;">&nbsp;</td></tr>')
    if bot.dry:
        rows += E.banner("<b>Dry run:</b> nothing was sent to Trading 212. This shows what the bot "
                         "<b>would</b> have done. You traded by hand.")
    for t in sorted(tick):
        r = tick[t]
        label, fg, bg = E.STATE_BADGE.get(r.get("state"), (r.get("state"), "grey", "greybg"))
        if bot.dry and r.get("state") == st.CLOSED:
            label, fg, bg = "Would sell", "amber", "amberbg"
        if r.get("state") == st.PLANNED and r.get("entry_state") == "WOULD_BUY":
            label, fg, bg = "Would buy", "amber", "amberbg"
        e = bot.managed.get(t) or {}
        upl = r.get("last_upl")
        upl_html = ""
        if isinstance(upl, (int, float)):
            col = E.C["green"] if upl > 0 else E.C["red"] if upl < 0 else E.C["muted"]
            fee = est_fees(r, pct)
            sub_ = ("%s fees" % E.money(-fee, ccy, signed=True)) if fee is not None else "last unrealised"
            upl_html = (f'<div style="font-size:18px;font-weight:800;color:{col};">{E.esc(E.money(upl, ccy, signed=True))}</div>'
                        f'<div style="font-size:11px;color:{E.C["muted"]};">{E.esc(sub_)}</div>')
        lines = []
        entry_words = bot.entries.describe(r)
        if entry_words:
            lines.append(E.row("ENTRY", E.C["green"] if r.get("bought") else E.C["muted"], entry_words))
        lines.append(E.row("EXIT", E.C["ink"], exit_words(r, bot.dry)))
        if e:
            lines.append(E.row("PLAN", E.C["muted"], "Stop %s  ·  Target %s" % (E.money(e["stop"]), E.money(e["target"])),
                               "Entry %s, %s shares planned" % (E.money(e["entry"]), e.get("qty"))))
        if r.get("last_qty"):
            lines.append(E.row("HELD", E.C["muted"], "%g shares" % r["last_qty"],
                               ("last price %s" % E.money(r["last_price"])) if r.get("last_price") else ""))
        name = t.replace("_US_EQ", "")
        inner = (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>'
                 f'<td style="font-size:22px;font-weight:800;color:{E.C["ink"]};">{E.esc(name)} '
                 f'&nbsp;{E.badge(label, fg, bg)}</td><td align="right" valign="top">{upl_html}</td></tr></table>'
                 f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin-top:10px;">'
                 f'{"".join(lines)}</table>')
        rows += E.card(inner)
    if not tick:
        rows += E.card(f'<div style="font-size:18px;font-weight:800;color:{E.C["ink"]};">Quiet day</div>'
                       f'<div style="margin-top:6px;font-size:14px;color:{E.C["ink"]};">Nothing was planned or managed today.</div>')
    skipped = list(bot.plan.rejected) if bot.plan is not None else []
    unmanaged = sorted(k.split(":", 1)[1] for k in bot.state.data["flags"] if k.startswith("unmanaged:"))
    if bot.entries.live:
        unmanaged = []   # your own trades: not the bot's business, not even a note
    if skipped or unmanaged:
        items = "".join(f'<div style="margin-top:4px;">&bull; <b>{E.esc(sym)}</b>: {E.esc(friendly(why))}</div>'
                        for sym, why in skipped)
        if unmanaged:
            items += (f'<div style="margin-top:4px;">&bull; Left alone (not in today\'s plan): '
                      f'{E.esc(", ".join(u.replace("_US_EQ", "") for u in unmanaged))}</div>')
        rows += E.card(f'<div style="font-size:12px;font-weight:700;letter-spacing:.6px;color:{E.C["muted"]};">'
                       f'NOT MANAGED</div><div style="font-size:13px;color:{E.C["ink"]};">{items}</div>')
    ev = (bot.state.data.get("events") or [])[-60:]
    if ev:
        trs = "".join(
            f'<tr><td valign="top" width="70" style="padding:4px 8px 4px 0;font-size:12px;color:{E.C["muted"]};'
            f'white-space:nowrap;">{E.esc(_uk(e.get("at")))}</td>'
            f'<td style="padding:4px 0;font-size:12px;color:{E.C["ink"]};border-top:1px solid {E.C["line"]};">'
            f'{E.esc(e["text"])}</td></tr>' for e in ev)
        rows += E.card(f'<div style="font-size:12px;font-weight:700;letter-spacing:.6px;color:{E.C["muted"]};">'
                       f'WHAT THE BOT DID (UK TIME)</div><table role="presentation" width="100%" cellpadding="0" '
                       f'cellspacing="0" style="margin-top:8px;">{trs}</table>')
    title = "Today's trades" if bot.entries.mode != "off" else "Today's exits"
    if bot.dry:
        title += " (dry run)"
    sub = "%s, Trading 212 %s account" % (bot.day.strftime("%a %d %b %Y"), bot.client.env)
    mode = "Dry run: nothing was sent." if bot.dry else "Orders were sent to Trading 212."
    if bot.entries.live:
        mode += " Automatic buys are on: the bot manages only what it bought."
    elif bot.entries.mode == "log":
        mode += " Automatic buys are in log mode: nothing was bought by the bot."
    foot = ("%s P&amp;L is Trading 212's unrealised figure at the last check, in your account currency. "
            "Fees are estimated at %g%% of the money converted on each buy and each sell. "
            "Real fills can differ. Full logs on the Pi in ~/data/day-trader/state/." % (mode, pct))
    kicker = "%s · %s" % ("DRY RUN" if bot.dry else "EXIT MANAGER", bot.day.isoformat())
    return E.page(kicker, title, sub, rows, footer=foot)


def friendly(why):
    if "risk_status is 'BLOCK'" in why:
        return "blocked by your risk rules"
    if "risk_status is None" in why:
        return "risk check unclear"
    return why


def _uk(iso):
    ts = clock.parse_ts(iso)
    return ts.astimezone(clock.UK).strftime("%H:%M") if ts else ""
