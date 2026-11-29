"""CUSIP -> ticker mapping via OpenFIGI (free; optional API key raises limits), cached on disk."""
from __future__ import annotations

import datetime as dt
import logging
import os
import time

from common import CACHE_DIR, Http, HttpError, read_json, today, write_json

log = logging.getLogger("tickers")
CACHE_FILE = CACHE_DIR / "cusip_tickers.json"
URL = "https://api.openfigi.com/v3/mapping"
RETRY_MISSING_AFTER_DAYS = 30


class TickerMap:
    def __init__(self):
        self.cache: dict[str, dict] = read_json(CACHE_FILE, {}) or {}
        self.key = os.environ.get("OPENFIGI_API_KEY", "").strip()
        # Without a key: 25 requests/minute, 10 jobs/request. With a key: 25 per 6 s, 100 jobs.
        self.batch = 100 if self.key else 10
        self.pause = 0.3 if self.key else 2.6
        headers = {"Content-Type": "application/json"}
        if self.key:
            headers["X-OPENFIGI-APIKEY"] = self.key
        self.http = Http("TraderDashboard/1.0", retries=4)
        self.http.session.headers.update(headers)
        self.dirty = False
        self.disabled = False

    def _fresh(self, cusip: str) -> bool:
        e = self.cache.get(cusip)
        if not e:
            return False
        if e.get("t"):
            return "st" in e          # older entries lack the security type; refresh once
        at = dt.date.fromisoformat(e.get("at", "2000-01-01"))
        return (today() - at).days < RETRY_MISSING_AFTER_DAYS

    def resolve(self, cusips) -> None:
        todo = sorted({c for c in cusips if c and not self._fresh(c)})
        for i in range(0, len(todo), self.batch):
            if self.disabled:
                return
            chunk = todo[i:i + self.batch]
            jobs = [{"idType": "ID_CUSIP", "idValue": c, "exchCode": "US"} for c in chunk]
            try:
                resp = self.http.post(URL, json=jobs).json()
            except (HttpError, ValueError) as e:
                log.warning("OpenFIGI unavailable, continuing without tickers: %s", e)
                self.disabled = True
                return
            for c, item in zip(chunk, resp):
                ticker, stype = None, None
                for d in item.get("data") or []:
                    if d.get("ticker") and d.get("marketSector") == "Equity":
                        ticker = d["ticker"].replace("/", ".")
                        stype = d.get("securityType2") or d.get("securityType")
                        break
                self.cache[c] = {"t": ticker, "st": stype, "at": today().isoformat()}
                self.dirty = True
            time.sleep(self.pause)

    def get(self, cusip: str) -> str | None:
        e = self.cache.get(cusip)
        return e.get("t") if e else None

    def security_type(self, cusip: str) -> str | None:
        e = self.cache.get(cusip)
        return e.get("st") if e else None

    def save(self) -> None:
        if self.dirty:
            write_json(CACHE_FILE, dict(sorted(self.cache.items())), indent=0)
            self.dirty = False
