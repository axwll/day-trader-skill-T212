"""HTML emails in the same style as the morning trade-ideas email (trader_morning.py).

Table-based layout with inline styles so it renders in Gmail, Outlook and phone clients.
"""
import html

# same palette and font as trader_morning.py
C = dict(bg="#f4f5f7", card="#ffffff", ink="#1f2933", muted="#6b7785",
         green="#1a7f4b", greenbg="#e7f5ee", red="#b42318", redbg="#fdecea",
         amber="#8a5a00", amberbg="#fff6df", line="#e4e7eb", head="#14213d",
         grey="#4b5563", greybg="#eef0f3")
FONT = "-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif"

CCY = {"GBP": "£", "USD": "$", "EUR": "€"}

# per-ticker state -> (label, fg, bg)
STATE_BADGE = {
    "CLOSED": ("Closed", "green", "greenbg"),
    "STOPPED_OUT": ("Stopped out", "red", "redbg"),
    "MANUAL": ("Handed to you", "amber", "amberbg"),
    "ERROR": ("Needs you", "red", "redbg"),
    "SKIPPED": ("Skipped", "grey", "greybg"),
    "PLANNED": ("Not bought", "grey", "greybg"),
    "PROTECTED": ("Still open", "amber", "amberbg"),
    "TAKING_PROFIT": ("Still open", "amber", "amberbg"),
    "FLATTENING": ("Still open", "red", "redbg"),
}


def esc(s):
    return html.escape(str(s), quote=True)


def money(v, ccy="USD", d=2, signed=False):
    if v is None:
        return "-"
    sym = CCY.get(ccy or "", "")
    sign = ("+" if v > 0 else "-" if v < 0 else "") if signed else ("-" if v < 0 else "")
    return "%s%s%s" % (sign, sym, ("{:,.%df}" % d).format(abs(v)))


def badge(text, fg, bg):
    return (f'<span style="display:inline-block;padding:3px 10px;border-radius:12px;'
            f'font-size:12px;font-weight:700;color:{C[fg]};background:{C[bg]};">{esc(text)}</span>')


def stat(label, value, color=None):
    return (f'<td align="center" style="padding:12px 4px;"><div style="font-size:22px;font-weight:800;'
            f'color:{color or C["ink"]};">{esc(value)}</div>'
            f'<div style="font-size:12px;color:{C["muted"]};">{esc(label)}</div></td>')


def row(label, color, main, sub=""):
    return (f'<tr><td width="84" valign="top" style="padding:9px 0;border-top:1px solid {C["line"]};'
            f'font-size:12px;font-weight:700;letter-spacing:.6px;color:{color};">{esc(label)}</td>'
            f'<td style="padding:9px 0;border-top:1px solid {C["line"]};font-size:15px;color:{C["ink"]};">'
            f'<b>{esc(main)}</b>'
            + (f'<div style="font-size:13px;color:{C["muted"]};margin-top:2px;">{esc(sub)}</div>' if sub else "")
            + '</td></tr>')


def card(inner, pad="18px 20px"):
    return (f'<tr><td style="padding:0 0 16px 0;"><table role="presentation" width="100%" cellpadding="0" '
            f'cellspacing="0" style="background:{C["card"]};border:1px solid {C["line"]};border-radius:10px;">'
            f'<tr><td style="padding:{pad};font-family:{FONT};">{inner}</td></tr></table></td></tr>')


def banner(text, fg="amber", bg="amberbg"):
    return (f'<tr><td style="background:{C[bg]};border-radius:10px;padding:12px 16px;font-size:13px;'
            f'color:{C[fg]};line-height:1.45;font-family:{FONT};">{text}</td></tr>'
            f'<tr><td style="height:16px;font-size:0;">&nbsp;</td></tr>')


def page(kicker, title, subtitle, body_rows, head=None, footer=""):
    return f'''<!doctype html><html><body style="margin:0;padding:0;background:{C["bg"]};">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:{C["bg"]};"><tr><td align="center" style="padding:16px 10px;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:600px;font-family:{FONT};">
<tr><td style="background:{head or C["head"]};border-radius:10px;padding:20px;color:#fff;">
<div style="font-size:12px;letter-spacing:1px;opacity:.75;">{esc(kicker)}</div>
<div style="font-size:24px;font-weight:800;margin-top:4px;">{esc(title)}</div>
<div style="font-size:13px;opacity:.85;margin-top:4px;">{esc(subtitle)}</div></td></tr>
<tr><td style="height:12px;font-size:0;">&nbsp;</td></tr>
{body_rows}
<tr><td style="font-size:12px;color:{C["muted"]};line-height:1.5;padding:4px 4px 0 4px;">{footer}
<div style="margin-top:8px;">Not financial advice. Day trading frequently loses money.</div></td></tr>
</table></td></tr></table></body></html>'''


def alert_page(env_label, subject, body, urgent):
    """Wrapper for URGENT and ERROR emails: a coloured header plus the message."""
    head = C["red"] if urgent else C["amber"]
    kicker = "%s %s" % ("URGENT" if urgent else "HEADS UP", env_label)
    paras = "".join(f'<div style="margin-top:{0 if i == 0 else 10}px;">{esc(p)}</div>'
                    for i, p in enumerate([p for p in (body or "").split("\n") if p.strip()]))
    action = ("Open the Trading 212 app and check this position now." if urgent
              else "No action needed unless this keeps happening. The bot carries on.")
    inner = (f'<div style="font-size:15px;color:{C["ink"]};line-height:1.5;">{paras or esc(subject)}</div>'
             f'<div style="margin-top:14px;font-size:13px;font-weight:700;color:{C["red" if urgent else "amber"]};">'
             f'{esc(action)}</div>')
    return page(kicker, subject, "Trading 212 exit manager", card(inner), head=head,
                footer="Server-side stops already placed stay in place even if the bot stops.")
