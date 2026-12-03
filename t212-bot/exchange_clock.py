"""When is the exchange open today, and when must we flatten?

Uses Trading 212's working schedules (GET /equity/metadata/exchanges) for the
instrument's workingScheduleId. If that is unavailable, falls back to 09:30-16:00
New York on weekdays, minus a hard-coded NYSE holiday / early-close list, and logs a warning.
All market logic is in exchange time (America/New_York).
"""
import logging
from datetime import date as Date, datetime, time as Time, timedelta, timezone
from zoneinfo import ZoneInfo

log = logging.getLogger("t212.clock")

NY = ZoneInfo("America/New_York")
UK = ZoneInfo("Europe/London")

# NYSE full-day closures. Update every year (source: nyse.com/markets/hours-calendars).
HOLIDAYS = {
    "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25", "2026-06-19",
    "2026-07-03", "2026-09-07", "2026-11-26", "2026-12-25",
    "2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26", "2027-05-31", "2027-06-18",
    "2027-07-05", "2027-09-06", "2027-11-25", "2027-12-24",
}
# NYSE 1:00 PM early closes
EARLY_CLOSES = {"2026-11-27", "2026-12-24", "2027-11-26"}

REGULAR_OPEN = Time(9, 30)
REGULAR_CLOSE = Time(16, 0)
EARLY_CLOSE = Time(13, 0)


def parse_ts(s):
    if not s:
        return None
    s = str(s).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        # trim fractional seconds Python 3.9 cannot parse (e.g. 1 or 2 digits)
        try:
            head, _, tail = s.partition(".")
            tz = ""
            for sep in ("+", "-"):
                if sep in tail:
                    tz = tail[tail.index(sep):]
            dt = datetime.fromisoformat(head + tz)
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


class Session(object):
    """Today's regular session in exchange time. open_/close are aware datetimes or None (closed)."""

    def __init__(self, day, open_, close, source):
        self.day, self.open, self.close, self.source = day, open_, close, source
        self.disagrees = False   # T212 says closed, NYSE calendar says open

    @property
    def is_trading_day(self):
        return self.open is not None and self.close is not None

    def is_open(self, now):
        return self.is_trading_day and self.open <= now < self.close

    def flatten_time(self, flat_by, minutes_before_close):
        """min(plan flat_by, close - N minutes), in exchange time."""
        if not self.is_trading_day:
            return None
        t = self.close - timedelta(minutes=minutes_before_close)
        if flat_by:
            try:
                hh, mm = [int(x) for x in str(flat_by).split(":")[:2]]
                fb = datetime.combine(self.day, Time(hh, mm), tzinfo=NY)
                t = min(t, fb)
            except ValueError:
                log.warning("bad flat_by %r, using close - %d min", flat_by, minutes_before_close)
        return t

    def __repr__(self):
        return "Session(%s, %s-%s, %s)" % (self.day, self.open and self.open.strftime("%H:%M"),
                                          self.close and self.close.strftime("%H:%M"), self.source)


def fallback_session(day):
    key = day.isoformat()
    if day.weekday() >= 5 or key in HOLIDAYS:
        return Session(day, None, None, "fallback")
    close = EARLY_CLOSE if key in EARLY_CLOSES else REGULAR_CLOSE
    return Session(day, datetime.combine(day, REGULAR_OPEN, tzinfo=NY),
                   datetime.combine(day, close, tzinfo=NY), "fallback")


def session_from_schedule(day, schedule):
    """Build today's session from a WorkingSchedule's timeEvents.

    Trading 212's US schedule (id 71) has no CLOSE events. A trading day looks like:
      PRE_MARKET_OPEN 09:00Z, OPEN 14:30Z, AFTER_HOURS_OPEN 21:00Z, OVERNIGHT_OPEN 01:00Z
    so the regular close is the AFTER_HOURS_OPEN that follows OPEN (a CLOSE also counts).
    Holidays simply have no OPEN. The list covers past days too (seen 2026-11-24).

    Returns None if the schedule does not cover `day` (so we cannot tell).
    Returns a closed Session if it covers the day but there is no OPEN on it.
    """
    events = []
    for ev in (schedule or {}).get("timeEvents") or []:
        ts = parse_ts(ev.get("date"))
        if ts is not None:
            events.append((ts.astimezone(NY), (ev.get("type") or "").upper()))
    if not events:
        return None
    events.sort()
    first, last = events[0][0].date(), events[-1][0].date()
    if not (first <= day <= last):
        return None
    opens = [t for t, k in events if k == "OPEN" and t.date() == day]
    if not opens:
        return Session(day, None, None, "t212")
    o = min(opens)
    ends = [t for t, k in events if k in ("CLOSE", "AFTER_HOURS_OPEN") and t > o and t.date() == day]
    if ends:
        return Session(day, o, min(ends), "t212")
    # an OPEN but the schedule stops before the close: use the calendar close
    fb = fallback_session(day)
    close = fb.close or datetime.combine(day, REGULAR_CLOSE, tzinfo=NY)
    log.warning("T212 schedule has today's open but no close; using %s", close.strftime("%H:%M"))
    return Session(day, o, close, "t212+calendar-close")


def find_schedule(exchanges, schedule_id):
    for ex in exchanges or []:
        for ws in ex.get("workingSchedules") or []:
            if ws.get("id") == schedule_id:
                return ws
    return None


def today_session(day, exchanges=None, schedule_id=None):
    """Prefer the T212 schedule; otherwise fall back (and never trade a known holiday)."""
    fb = fallback_session(day)
    if exchanges and schedule_id is not None:
        s = session_from_schedule(day, find_schedule(exchanges, schedule_id))
        if s is not None:
            if day.isoformat() in HOLIDAYS and s.is_trading_day:
                log.warning("T212 schedule says %s is open but it is on the NYSE holiday list; "
                            "treating as closed", day)
                return fb
            if not s.is_trading_day and fb.is_trading_day:
                # Trust Trading 212 (an unlisted closure is possible), but flag it so the
                # bot can email you once: orders on a closed day would queue for the next open.
                log.warning("T212 schedule shows no session on %s although the NYSE calendar "
                            "says open; staying idle", day)
                s.disagrees = True
            return s
    log.warning("exchange schedule unavailable for %s; using fallback 09:30-16:00 NY", day)
    return fb


def ny_now():
    return datetime.now(NY)


def ny_today():
    return ny_now().date()


def both_times(dt):
    """'10:15 NY / 15:15 UK' for logs and emails."""
    if dt is None:
        return "-"
    return "%s NY / %s UK" % (dt.astimezone(NY).strftime("%H:%M"), dt.astimezone(UK).strftime("%H:%M"))


def parse_date(s):
    return Date.fromisoformat(s)
