"""Shared helpers: polite HTTP client with retries, JSON I/O, dates."""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import random
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

import requests

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "docs" / "data"      # published to GitHub Pages
CACHE_DIR = ROOT / "data" / "cache"    # committed, not published
CONFIG_DIR = ROOT / "config"

# The SEC asks automated clients to identify themselves, ideally with a contact
# e-mail: https://www.sec.gov/os/accessing-edgar-data . Set SEC_USER_AGENT as a
# GitHub Actions variable, e.g. "Jane Doe jane@example.com".
# www.sec.gov rejects (HTTP 403) agents without an e-mail-style contact.
SEC_USER_AGENT = os.environ.get("SEC_USER_AGENT") or "TraderDashboard personal-research contact@example.com"
BROWSER_USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) TraderDashboard/1.0"

log = logging.getLogger("dashboard")


class HttpError(RuntimeError):
    pass


class Http:
    """requests.Session with per-host rate limiting and retry/backoff.

    Retries on network errors, 429, 5xx and SEC's 403 rate-limit response.
    404 is returned immediately (callers decide what "missing" means).
    """

    def __init__(self, user_agent: str, min_interval: float = 0.0, timeout: float = 45,
                 retries: int = 5, max_backoff: float = 90):
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": user_agent, "Accept-Encoding": "gzip, deflate"})
        self.min_interval = min_interval
        self.timeout = timeout
        self.retries = retries
        self.max_backoff = max_backoff
        self._last: dict[str, float] = {}
        self._lock = threading.Lock()
        self.request_count = 0

    def _throttle(self, host: str) -> None:
        if not self.min_interval:
            return
        with self._lock:
            wait = self._last.get(host, 0) + self.min_interval - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last[host] = time.monotonic()

    def request(self, method: str, url: str, *, allow_404: bool = False, **kw) -> requests.Response:
        host = urlparse(url).netloc
        last_err: Exception | str = "unknown error"
        for attempt in range(self.retries):
            self._throttle(host)
            self.request_count += 1
            try:
                r = self.session.request(method, url, timeout=self.timeout, **kw)
            except requests.RequestException as e:
                last_err = e
            else:
                if r.status_code < 400:
                    return r
                if r.status_code == 404 and allow_404:
                    return r
                if r.status_code in (403, 429, 500, 502, 503, 504):
                    last_err = f"HTTP {r.status_code}"
                else:
                    raise HttpError(f"{method} {url} -> HTTP {r.status_code}")
            backoff = min(self.max_backoff, (2 ** attempt) * 2 + random.random() * 2)
            log.warning("retry %d/%d for %s (%s); sleeping %.1fs", attempt + 1, self.retries, url, last_err, backoff)
            time.sleep(backoff)
        raise HttpError(f"{method} {url} failed after {self.retries} attempts: {last_err}")

    def get(self, url: str, **kw) -> requests.Response:
        return self.request("GET", url, **kw)

    def post(self, url: str, **kw) -> requests.Response:
        return self.request("POST", url, **kw)


def sec_http() -> Http:
    # SEC fair-access limit is 10 requests/second; stay well under it.
    return Http(SEC_USER_AGENT, min_interval=0.13)


def read_json(path: Path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def write_json(path: Path, obj, indent: int | None = 1) -> None:
    """Atomic write so a crash never leaves a half-written file behind."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, indent=indent, ensure_ascii=False, sort_keys=False)
            f.write("\n")
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


def today() -> dt.date:
    return utcnow().date()


def iso(d) -> str | None:
    return d.isoformat() if d else None


def parse_date(s: str | None) -> dt.date | None:
    if not s:
        return None
    s = s.strip()
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%Y%m%d"):
        try:
            return dt.datetime.strptime(s[:10] if fmt == "%Y-%m-%d" else s, fmt).date()
        except ValueError:
            continue
    return None


def setup_logging() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
