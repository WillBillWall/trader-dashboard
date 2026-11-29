"""Daily adjusted close prices from Yahoo Finance's public chart endpoint.

Used only to *estimate* performance; every caller must tolerate missing data.
"""
from __future__ import annotations

import bisect
import datetime as dt
import logging
import re

from common import BROWSER_USER_AGENT, Http, HttpError

log = logging.getLogger("prices")

HOSTS = ("https://query1.finance.yahoo.com", "https://query2.finance.yahoo.com")
_VALID = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")


def yahoo_symbol(ticker: str) -> str | None:
    t = (ticker or "").strip().upper()
    if not _VALID.match(t):
        return None
    return t.replace(".", "-")  # BRK.B -> BRK-B


class Prices:
    def __init__(self, http: Http | None = None, range_: str = "2y"):
        self.http = http or Http(BROWSER_USER_AGENT, min_interval=0.35, retries=4)
        self.range = range_
        self._cache: dict[str, tuple[list[dt.date], list[float]] | None] = {}
        self.failures = 0
        self.lookups = 0

    def history(self, ticker: str):
        sym = yahoo_symbol(ticker)
        if not sym:
            return None
        if sym in self._cache:
            return self._cache[sym]
        self.lookups += 1
        result = None
        for host in HOSTS:
            url = f"{host}/v8/finance/chart/{sym}?range={self.range}&interval=1d&events=div%2Csplits"
            try:
                r = self.http.get(url, allow_404=True)
            except HttpError as e:
                log.warning("price fetch failed for %s via %s: %s", sym, host, e)
                continue
            if r.status_code == 404:
                break
            try:
                result = self._parse(r.json())
            except (ValueError, KeyError, TypeError, IndexError) as e:
                log.warning("bad price payload for %s: %s", sym, e)
            break
        if result is None:
            self.failures += 1
        self._cache[sym] = result
        return result

    @staticmethod
    def _parse(payload):
        res = payload["chart"]["result"][0]
        ts = res.get("timestamp") or []
        offset = res.get("meta", {}).get("gmtoffset", 0) or 0
        ind = res["indicators"]
        closes = (ind.get("adjclose") or [{}])[0].get("adjclose") or ind["quote"][0]["close"]
        dates, vals = [], []
        for t, c in zip(ts, closes):
            if c is None:
                continue
            d = dt.datetime.fromtimestamp(t + offset, dt.timezone.utc).date()
            if dates and d == dates[-1]:
                vals[-1] = float(c)
            else:
                dates.append(d)
                vals.append(float(c))
        return (dates, vals) if dates else None

    def close_on_or_after(self, ticker: str, day: dt.date, max_gap_days: int = 7):
        h = self.history(ticker)
        if not h:
            return None
        dates, vals = h
        i = bisect.bisect_left(dates, day)
        if i >= len(dates) or (dates[i] - day).days > max_gap_days:
            return None
        return dates[i], vals[i]

    def close_on_or_before(self, ticker: str, day: dt.date):
        h = self.history(ticker)
        if not h:
            return None
        dates, vals = h
        i = bisect.bisect_right(dates, day) - 1
        if i < 0:
            return None
        return dates[i], vals[i]

    def latest(self, ticker: str):
        h = self.history(ticker)
        if not h:
            return None
        return h[0][-1], h[1][-1]

    def window_return(self, ticker: str, start: dt.date, end: dt.date):
        """Return (start_date, end_date, pct) from first close >= start to last close <= end."""
        a = self.close_on_or_after(ticker, start)
        b = self.close_on_or_before(ticker, end)
        if not a or not b or b[0] <= a[0] or a[1] <= 0:
            return None
        return a[0], b[0], b[1] / a[1] - 1
