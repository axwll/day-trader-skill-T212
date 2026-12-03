"""Instrument list cache and scanner-symbol -> Trading 212 ticker mapping.

The instruments endpoint allows 1 request / 50 s, so the list is cached to disk and
refreshed at most once a day.
"""
import json
import logging
import os
import time

from state import atomic_write_json

log = logging.getLogger("t212.instruments")

MAX_AGE_SECONDS = 24 * 3600


class Instruments(object):
    def __init__(self, items):
        self.items = items or []
        self.by_ticker = {}
        self.by_short = {}
        for it in self.items:
            t = it.get("ticker")
            if not t:
                continue
            self.by_ticker[t] = it
            short = (it.get("shortName") or "").upper()
            if short:
                self.by_short.setdefault(short, []).append(it)

    def resolve(self, symbol, currency="USD"):
        """'AAL' -> 'AAL_US_EQ'. Returns None if Trading 212 does not offer it.

        Order of preference:
        1. <SYMBOL>_US_EQ exists (the documented format for US stocks).
        2. A US listing (ticker ends _US_EQ) whose shortName == symbol, currency matches and type is STOCK/ETF
        """
        sym = (symbol or "").upper().strip()
        if not sym:
            return None
        # Scanner symbols use '-' for share classes (BRK-B); T212 tends to drop it. [VERIFY] 6
        candidates = [sym + "_US_EQ", sym.replace("-", "") + "_US_EQ", sym.replace("-", ".") + "_US_EQ"]
        for c in candidates:
            if c in self.by_ticker:
                return c
        matches = [it for it in self.by_short.get(sym, [])
                   if (it.get("currencyCode") or it.get("currency")) == currency
                   and (it.get("type") in (None, "STOCK", "ETF"))
                   and it.get("ticker", "").endswith("_US_EQ")]
        if len(matches) == 1:
            return matches[0]["ticker"]
        if len(matches) > 1:
            log.warning("symbol %s is ambiguous on Trading 212: %s", sym, [m["ticker"] for m in matches])
        return None

    def get(self, ticker):
        return self.by_ticker.get(ticker)

    def max_open_quantity(self, ticker):
        it = self.by_ticker.get(ticker) or {}
        return it.get("maxOpenQuantity")


def load(client, state_dir, now=time.time):
    """Load from cache if fresh, otherwise fetch (and fall back to a stale cache on error)."""
    path = os.path.join(state_dir, "instruments.json")
    cached = None
    if os.path.exists(path):
        try:
            with open(path) as fh:
                cached = json.load(fh)
        except Exception:
            cached = None
    if cached and now() - cached.get("fetched_at", 0) < MAX_AGE_SECONDS:
        return Instruments(cached.get("items"))
    try:
        items = client.get_instruments()
        atomic_write_json(path, dict(fetched_at=now(), items=items))
        log.info("instrument list refreshed: %d instruments", len(items))
        return Instruments(items)
    except Exception as e:
        if cached:
            log.warning("instrument refresh failed (%s); using cache from %s", e,
                        time.strftime("%Y-%m-%d %H:%M", time.localtime(cached.get("fetched_at", 0))))
            return Instruments(cached.get("items"))
        raise
