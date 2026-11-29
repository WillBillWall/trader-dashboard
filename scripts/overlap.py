"""Overlap: companies that several tracked people bought (or sold) in the same window.

Inputs are the buy/sell "actions" each source writes to data/cache/actions_<source>.json:
  hedge-fund 13F changes (dated to their quarter), Congress stock trades, insider trades.
Companies are matched by SEC CIK, so share classes (GOOG/GOOGL) count as one company.
"""
from __future__ import annotations

import datetime as dt
import logging
import re
from collections import Counter, defaultdict

from common import CACHE_DIR, DATA_DIR, Http, HttpError, iso, parse_date, read_json, sec_http, today, utcnow, write_json

log = logging.getLogger("overlap")

SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
COMPANIES_FILE = CACHE_DIR / "company_tickers.json"
REFRESH_DAYS = 7
SOURCES = ("funds", "congress", "insiders")
WINDOWS = (30, 90, 180)
MIN_ACTORS = 3            # same-direction overlap: 3+ people from any group ...
MIN_GROUPS = 2            # ... or 2+ people from different groups
MAX_ROWS = 30
MAX_PEOPLE = 30
NOT_A_COMPANY = re.compile(r"\b(ETF|SPDR|ISHARES|PROSHARES|DIREXION|INDEX FUND|SELECT SECTOR)\b", re.I)
TOP_COMBO = "Congress + the company's CEO, CFO or President buying"
_TOP_TITLE = re.compile(r"\b(CEO|CFO|Chief Executive|Chief Financial)\b", re.I)
_PRESIDENT = re.compile(r"\bPresident\b", re.I)
_VICE = re.compile(r"Vice|\bVP\b|EVP|SVP", re.I)


def is_top_exec(title: str) -> bool:
    """CEO, CFO or President (not vice presidents)."""
    t = title or ""
    return bool(_TOP_TITLE.search(t) or (_PRESIDENT.search(t) and not _VICE.search(t)))


def is_top_combo(groups, insider_titles) -> bool:
    """The combination that held up best in the backtest: a member of Congress and a
    top executive of the same company both buying within the window."""
    return bool(groups.get("congress")) and any(is_top_exec(t) for t in insider_titles)


NAME_NOISE = re.compile(r"\s*-\s*(Common Stock|Ordinary Shares|Class [A-C].*|American Depositary.*)$", re.I)


def norm_ticker(t: str) -> str:
    return (t or "").strip().upper().replace("/", ".").replace("-", ".")


# ---------------------------------------------------------------- company map

def load_companies(http: Http | None = None) -> dict[str, list]:
    """ticker -> [cik, name]; refreshed weekly, falls back to the cached copy."""
    cached = read_json(COMPANIES_FILE, {}) or {}
    fetched = parse_date(cached.get("fetched"))
    if cached.get("map") and fetched and (today() - fetched).days < REFRESH_DAYS:
        return cached["map"]
    try:
        raw = (http or sec_http()).get(SEC_TICKERS_URL).json()
        cmap = {norm_ticker(r["ticker"]): [int(r["cik_str"]), r["title"]] for r in raw.values()}
        write_json(COMPANIES_FILE, {"fetched": iso(today()), "map": cmap}, indent=None)
        return cmap
    except (HttpError, ValueError, KeyError) as e:
        log.warning("SEC ticker list unavailable (%s); using cached copy", e)
        return cached.get("map", {})


def company_of(ticker: str, fallback_name: str, cmap: dict) -> tuple[str, str]:
    t = norm_ticker(ticker)
    if t in cmap:
        cik, title = cmap[t]
        return f"cik:{cik}", title
    return f"t:{t}", NAME_NOISE.sub("", fallback_name or t).strip()


# ---------------------------------------------------------------- core

def _actor_rows(actions: list[dict]) -> list[dict]:
    """Collapse one person's several trades in a company into one row."""
    by_actor: dict[str, list[dict]] = defaultdict(list)
    for a in actions:
        by_actor[a["id"]].append(a)
    rows = []
    for acts in by_actor.values():
        acts.sort(key=lambda a: a["end"])
        last = acts[-1]
        rows.append({
            "g": last["g"], "who": last["who"], "sub": last["sub"], "dir": last["dir"],
            "start": min(a["start"] for a in acts), "end": last["end"],
            "value": sum(a.get("value") or 0 for a in acts), "trades": len(acts),
            "detail": last["detail"] if len(acts) == 1 else f"{len(acts)} trades; latest: {last['detail']}",
            "url": last.get("url"),
        })
    order = {"fund": 0, "congress": 1, "insider": 2}
    rows.sort(key=lambda r: (order.get(r["g"], 9), -r["value"]))
    return rows


def _groups(rows: list[dict]) -> dict[str, int]:
    return dict(Counter(r["g"] for r in rows))


def compute(actions: list[dict], cmap: dict, asof: dt.date, window: int) -> dict:
    w_start = (asof - dt.timedelta(days=window)).isoformat()
    w_end = asof.isoformat()
    buckets: dict[str, dict] = {}
    for a in actions:
        if not a.get("ticker") or a["end"] < w_start or a["start"] > w_end:
            continue
        key, name = company_of(a["ticker"], a.get("name", ""), cmap)
        if NOT_A_COMPANY.search(name):
            continue
        b = buckets.setdefault(key, {"company": name, "tickers": Counter(), "buy": [], "sell": []})
        b["tickers"][norm_ticker(a["ticker"])] += 1
        b[a["dir"]].append(a)

    same, conflicts = [], []
    for key, b in buckets.items():
        ticker = b["tickers"].most_common(1)[0][0]
        sides = {d: _actor_rows(b[d]) for d in ("buy", "sell") if b[d]}
        for d, rows in sides.items():
            groups = _groups(rows)
            if len(rows) >= MIN_ACTORS or len(groups) >= MIN_GROUPS:
                top = d == "buy" and is_top_combo(groups, [r["sub"] for r in rows if r["g"] == "insider"])
                same.append({
                    "key": key, "ticker": ticker, "company": b["company"], "dir": d, "top": top,
                    "actors": len(rows), "groups": groups,
                    "start": min(r["start"] for r in rows), "end": max(r["end"] for r in rows),
                    "value": round(sum(r["value"] for r in rows)), "people": rows[:MAX_PEOPLE],
                })
        if len(sides) == 2:
            buyers, sellers = sides["buy"], sides["sell"]
            b_ids = {(r["g"], r["who"]) for r in buyers}
            s_ids = {(r["g"], r["who"]) for r in sellers}
            if not (b_ids - s_ids) or not (s_ids - b_ids):
                continue  # only one person trading both ways is not a disagreement
            all_groups = set(_groups(buyers)) | set(_groups(sellers))
            if len(b_ids | s_ids) >= MIN_ACTORS or len(all_groups) >= MIN_GROUPS:
                people = buyers + sellers
                conflicts.append({
                    "key": key, "ticker": ticker, "company": b["company"],
                    "buyers": len(buyers), "sellers": len(sellers),
                    "buy_groups": _groups(buyers), "sell_groups": _groups(sellers),
                    "start": min(r["start"] for r in people), "end": max(r["end"] for r in people),
                    "buy_value": round(sum(r["value"] for r in buyers)),
                    "sell_value": round(sum(r["value"] for r in sellers)),
                    "people": buyers[:MAX_PEOPLE // 2] + sellers[:MAX_PEOPLE // 2],
                })

    # cross-group overlaps first, then more people, then more money
    same.sort(key=lambda o: (len(o["groups"]), o["actors"], o["value"]), reverse=True)
    conflicts.sort(key=lambda c: (len(set(c["buy_groups"]) | set(c["sell_groups"])),
                                  c["buyers"] + c["sellers"], c["buy_value"] + c["sell_value"]), reverse=True)
    return {
        "from": w_start, "to": w_end,
        "stats": {"same": len(same), "cross_group": sum(1 for o in same if len(o["groups"]) >= 2),
                  "conflicts": len(conflicts), "top_combo": sum(1 for o in same if o["top"])},
        "same": same[:MAX_ROWS], "conflicts": conflicts[:MAX_ROWS],
    }


def run(previous: dict | None = None) -> dict:
    asof = today()
    actions, missing = [], []
    for src in SOURCES:
        acts = read_json(CACHE_DIR / f"actions_{src}.json")
        if acts is None:
            missing.append(src)
        else:
            actions += acts
    if len(missing) == len(SOURCES):
        raise RuntimeError("no source has produced overlap data yet")
    cmap = load_companies()
    funds = read_json(DATA_DIR / "funds.json", {}) or {}
    insiders = read_json(DATA_DIR / "insiders.json", {}) or {}
    periods = sorted({f["period"] for f in funds.get("funds", [])})
    return {
        "generated_at": iso(utcnow()), "asof": iso(asof),
        "rules": {"min_actors": MIN_ACTORS, "min_groups": MIN_GROUPS, "top_combo": TOP_COMBO},
        "coverage": {"fund_quarter": periods[-1] if periods else None,
                     "insiders_from": insiders.get("history_from")},
        "windows": {str(w): compute(actions, cmap, asof, w) for w in WINDOWS},
        "actions_count": len(actions),
        "errors": [f"no overlap data from {m} yet" for m in missing],
    }


if __name__ == "__main__":
    import json
    from common import setup_logging
    setup_logging()
    out = run()
    print(json.dumps({w: v["stats"] for w, v in out["windows"].items()}, indent=1))
