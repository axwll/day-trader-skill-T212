"""Per-day, per-ticker state, persisted as JSON with atomic writes.

The API is the source of truth. This file only remembers intent (which stop order we
placed, whether flatten ran, alerts already sent) so a restart can reconcile.
"""
import json
import os
import tempfile

# Ticker states
PLANNED = "PLANNED"
PROTECTED = "PROTECTED"
TAKING_PROFIT = "TAKING_PROFIT"
FLATTENING = "FLATTENING"
CLOSED = "CLOSED"
STOPPED_OUT = "STOPPED_OUT"
SKIPPED = "SKIPPED"
ERROR = "ERROR"
MANUAL = "MANUAL"     # you removed our stop in the app: hands off for the day

DONE = (CLOSED, STOPPED_OUT, SKIPPED, ERROR, MANUAL)


def atomic_write_json(path, data):
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=d)
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class DayState(object):
    def __init__(self, path, date):
        self.path = path
        self.data = dict(date=date, tickers={}, flags={}, events=[])
        if os.path.exists(path):
            try:
                with open(path) as fh:
                    loaded = json.load(fh)
                if loaded.get("date") == date:
                    self.data = loaded
                    self.data.setdefault("tickers", {})
                    self.data.setdefault("flags", {})
                    self.data.setdefault("events", [])
            except Exception:
                pass

    @classmethod
    def for_day(cls, state_dir, date):
        return cls(os.path.join(state_dir, "state-%s.json" % date), date)

    @property
    def date(self):
        return self.data["date"]

    def ticker(self, t):
        return self.data["tickers"].setdefault(t, dict(state=PLANNED, stop_order_id=None,
                                                       last_qty=None, updated_at=None))

    def set(self, t, now_iso=None, **kw):
        rec = self.ticker(t)
        rec.update(kw)
        rec["updated_at"] = now_iso
        self.save()
        return rec

    def flag(self, name, value=None):
        if value is None:
            return self.data["flags"].get(name)
        self.data["flags"][name] = value
        self.save()
        return value

    def event(self, text, now_iso=None):
        self.data["events"].append(dict(at=now_iso, text=text))
        self.save()

    def save(self):
        atomic_write_json(self.path, self.data)
