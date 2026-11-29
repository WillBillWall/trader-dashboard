"""Daily entry point. Runs each data source independently.

Reliability rules:
  * a failing source never blocks the others;
  * output is validated before it replaces the previous file (last good data stays up);
  * docs/data/status.json records every attempt so the page can show freshness;
  * exit code 1 if anything failed, so GitHub Actions e-mails the repo owner.

Usage: python scripts/run_all.py [funds] [congress] [insiders]
"""
from __future__ import annotations

import logging
import sys
import time

import backtest
import fetch_13f
import fetch_congress
import fetch_insiders
import overlap
import watchlist
from common import CACHE_DIR, DATA_DIR, iso, read_json, setup_logging, utcnow, write_json

log = logging.getLogger("run_all")

SOURCES = {
    "funds": fetch_13f.run,
    "congress": fetch_congress.run,
    "insiders": fetch_insiders.run,
    "overlap": overlap.run,          # combines the others' actions
    "backtest": backtest.run,        # replays 2 years of signals vs the S&P 500
    "watchlist": watchlist.run,      # forward-only tracking of chosen people/pairs
}


def validate(name: str, d: dict, prev: dict | None) -> str | None:
    """Return a reason string if the new payload looks wrong."""
    if name == "funds":
        if len(d.get("funds", [])) < 5:
            return "fewer than 5 funds"
    elif name == "congress":
        n = len(d.get("latest_trades", []))
        if n < 20:
            return f"only {n} recent trades parsed"
        if not d.get("leaderboard"):
            return "empty leaderboard"
    elif name == "insiders":
        if not d.get("coverage", {}).get("days"):
            return "no days of Form 4 data"
        if prev and prev.get("top_all") and not d.get("top_all"):
            return "insider list unexpectedly empty"
    elif name == "overlap":
        if not d.get("windows") or not d.get("actions_count"):
            return "no overlap data"
    elif name == "backtest":
        if not d.get("counts", {}).get("priced"):
            return "no priced signals"
    elif name == "watchlist":
        if not d.get("entries"):
            return "no watchlist entries"
    return None


def main(argv: list[str]) -> int:
    setup_logging()
    names = argv or list(SOURCES)
    status_path = DATA_DIR / "status.json"
    status = read_json(status_path, {}) or {}
    status.setdefault("sources", {})
    failed = False
    for name in names:
        prev = read_json(DATA_DIR / f"{name}.json")
        st = status["sources"].setdefault(name, {})
        st["last_attempt"] = iso(utcnow())
        t0 = time.time()
        try:
            data = SOURCES[name](prev)
            reason = validate(name, data, prev)
            if reason:
                raise ValueError(f"validation failed: {reason}")
            actions = data.pop("actions", None)   # inputs for the overlap view, kept out of the page data
            if actions is not None:
                write_json(CACHE_DIR / f"actions_{name}.json", actions, indent=None)
            write_json(DATA_DIR / f"{name}.json", data)
            st.update(ok=True, last_success=st["last_attempt"], error=None,
                      warnings=data.get("errors") or [], notes=data.get("notes") or [])
            if data.get("errors"):
                failed = True
                log.warning("%s finished with warnings: %s", name, data["errors"])
        except Exception as e:  # noqa: BLE001 - isolate sources from each other
            log.exception("%s failed", name)
            st.update(ok=False, error=f"{type(e).__name__}: {e}"[:600])
            failed = True
        st["seconds"] = round(time.time() - t0)
        status["generated_at"] = iso(utcnow())
        write_json(status_path, status)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
