"""Load and validate today's plan file written by trader_morning.py.

<plan_dir>/YYYY-MM-DD.json. schema_version 1 is exits only (v2 plan, section 4); schema_version 2
adds the fields the bot needs to buy (v3 plan, section 4). A schema 1 plan never buys.
"""
import json
import os

SCHEMA_VERSIONS = (1, 2)


class PlanError(Exception):
    """The plan file is unusable (refuse and alert)."""


def _pos_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0


def validate_entry(e):
    """Returns a list of problems (empty if OK)."""
    probs = []
    if not isinstance(e, dict):
        return ["entry is not an object"]
    sym = e.get("symbol")
    if not isinstance(sym, str) or not sym.strip():
        probs.append("missing symbol")
    for k in ("qty", "entry", "stop", "target"):
        if not _pos_num(e.get(k)):
            probs.append("%s must be a positive number (got %r)" % (k, e.get(k)))
    if not probs and not (e["stop"] < e["entry"] < e["target"]):
        probs.append("need stop < entry < target (got %s / %s / %s)" % (e["stop"], e["entry"], e["target"]))
    fb = e.get("flat_by")
    if fb is not None:
        try:
            hh, mm = [int(x) for x in str(fb).split(":")[:2]]
            if not (0 <= hh < 24 and 0 <= mm < 60):
                raise ValueError
        except ValueError:
            probs.append("bad flat_by %r" % fb)
    return probs


def buy_problem(e, schema):
    """Why the bot must not buy this entry, or None if the buy fields check out."""
    if schema < 2:
        return "plan schema 1 (exits only)"
    if e.get("buy") is not True:
        return "not marked to buy by the morning job"
    level, ms = e.get("level"), e.get("minutes_since")
    if not _pos_num(level):
        return "missing breakout level"
    if not (e["stop"] < level <= e["entry"] < e["target"]):
        return "need stop < level <= entry < target"
    if not isinstance(ms, (int, float)) or isinstance(ms, bool) or ms < 0:
        return "missing minutes_since"
    if not float(e["qty"]).is_integer():
        return "quantity is not a whole number"
    return None


class Plan(object):
    def __init__(self, data, path):
        self.data, self.path = data, path
        self.date = data.get("date")
        self.profile = data.get("profile")
        self.schema = data.get("schema_version")
        self.generated_at = data.get("generated_at")
        self.managed = []    # valid entries with risk_status PASS
        self.rejected = []   # (symbol, reason)
        for e in data.get("positions") or []:
            sym = (e.get("symbol") if isinstance(e, dict) else None) or "?"
            probs = validate_entry(e)
            if probs:
                self.rejected.append((sym, "; ".join(probs)))
            elif (e.get("risk_status") or "").upper() != "PASS":
                self.rejected.append((sym, "risk_status is %r, not PASS" % e.get("risk_status")))
            else:
                e = dict(e, symbol=sym.upper().strip())
                e["buy_problem"] = buy_problem(e, self.schema)
                self.managed.append(e)
        # the same symbol twice is ambiguous: keep neither
        seen = {}
        for e in self.managed:
            seen[e["symbol"]] = seen.get(e["symbol"], 0) + 1
        dups = [s for s, n in seen.items() if n > 1]
        if dups:
            self.managed = [e for e in self.managed if e["symbol"] not in dups]
            for s in dups:
                self.rejected.append((s, "listed more than once"))


def plan_path(plan_dir, day):
    return os.path.join(plan_dir, "%s.json" % day)


def load_plan(plan_dir, day, profile=None):
    """Returns Plan, or None if no file exists yet. Raises PlanError if unusable."""
    path = plan_path(plan_dir, day)
    if not os.path.exists(path):
        return None
    try:
        with open(path) as fh:
            data = json.load(fh)
    except (OSError, ValueError) as e:
        raise PlanError("cannot read %s: %s" % (path, e))
    if not isinstance(data, dict):
        raise PlanError("%s is not a JSON object" % path)
    if data.get("schema_version") not in SCHEMA_VERSIONS:
        raise PlanError("%s has schema_version %r, expected one of %s" % (path, data.get("schema_version"),
                                                                           SCHEMA_VERSIONS))
    if data.get("date") != str(day):
        raise PlanError("%s is dated %r, not today (%s)" % (path, data.get("date"), day))
    if profile and data.get("profile") not in (None, profile):
        raise PlanError("%s is for profile %r, not %r" % (path, data.get("profile"), profile))
    if not isinstance(data.get("positions"), list):
        raise PlanError("%s has no positions list" % path)
    return Plan(data, path)
