"""Plain-text email alerts over SMTP SSL (port 465), using SMTP_* env vars.

Every email carries a key and is sent AT MOST ONCE PER KEY PER DAY (New York date).
The sent keys are stored in <store_dir>/notified-YYYY-MM-DD.json, so restarts and
crash loops never resend. If SMTP is not configured, alerts are only logged.
"""
import json
import logging
import os
import smtplib
import time
from datetime import datetime
from email.message import EmailMessage
from zoneinfo import ZoneInfo

import email_html

log = logging.getLogger("t212.notify")
NY = ZoneInfo("America/New_York")


class Notifier(object):
    def __init__(self, env, profile="default", sender=None, clock=time.time, store_dir=None):
        self.host = env.get("SMTP_HOST") or "smtp.gmail.com"
        self.user = env.get("SMTP_USER") or ""
        self.password = env.get("SMTP_PASS") or ""
        self.to = env.get("MAIL_TO") or ""
        self.profile = profile
        self.tag = "[T212 %s/%s]" % ((env.get("T212_ENV") or "demo").upper(), profile)
        self.sender = sender or self._smtp_send
        self.clock = clock
        self.store_dir = store_dir
        self._day = None
        self._sent = set()

    @property
    def configured(self):
        return bool(self.user and self.password and self.to)

    def _smtp_send(self, subject, body, html=None):
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = self.user
        msg["To"] = self.to
        msg.set_content(body)
        if html:
            msg.add_alternative(html, subtype="html")
        with smtplib.SMTP_SSL(self.host, 465, timeout=30) as s:
            s.login(self.user, self.password)
            s.send_message(msg)

    # ----- once-per-day memory -----
    def _path(self, day):
        return os.path.join(self.store_dir, "notified-%s.json" % day) if self.store_dir else None

    def _load(self):
        day = datetime.fromtimestamp(self.clock(), NY).date().isoformat()
        if day != self._day:
            self._day, self._sent = day, set()
            p = self._path(day)
            if p and os.path.exists(p):
                try:
                    with open(p) as fh:
                        self._sent = set(json.load(fh))
                except Exception:
                    pass

    def _remember(self, key):
        self._sent.add(key)
        p = self._path(self._day)
        if p:
            try:
                os.makedirs(self.store_dir, exist_ok=True)
                tmp = p + ".tmp"
                with open(tmp, "w") as fh:
                    json.dump(sorted(self._sent), fh)
                os.replace(tmp, p)
            except Exception as e:
                log.warning("could not save sent-email memory: %s", e)

    # ----- sending -----
    def send(self, key, subject, body="", urgent=False, html=None, alert=False):
        """Send once per key per day (plain text + optional HTML). Returns True if sent."""
        self._load()
        if key in self._sent:
            log.info("already emailed today (%s), not resending: %s", key, subject)
            return False
        self._remember(key)
        full = "%s%s %s" % ("URGENT " if urgent else "", self.tag, subject)
        (log.error if urgent else log.info)("ALERT %s\n%s", full, body)
        if not self.configured:
            log.warning("SMTP not configured; email not sent")
            return False
        if html is None and (urgent or alert):
            env_label = self.tag.strip("[]")
            try:
                html = email_html.alert_page(env_label, subject, body, urgent)
            except Exception as e:
                log.warning("HTML alert failed (%s); sending plain text only", e)
        try:
            self.sender(full, body or subject, html)
            return True
        except Exception as e:   # an email failure must never stop the bot
            log.error("email failed: %s", e)
            return False

    def error(self, key, subject, body=""):
        return self.send("error:" + key, "ERROR: " + subject, body, alert=True)

    def urgent(self, key, subject, body=""):
        return self.send("urgent:" + key, subject, body, urgent=True)
