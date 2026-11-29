"""Forward watchlist: people and pairs chosen in advance, scored only on what they
buy after their 'since' date (config/watchlist.json). Because the picks are logged
the day they become public and never revised, this is a test without hindsight.
"""
from __future__ import annotations

import datetime as dt
import logging
from collections import defaultdict

import backtest
import history
from common import CONFIG_DIR, iso, read_json, today, utcnow, write_json
from overlap import NOT_A_COMPANY, company_of, is_top_exec, load_companies

log = logging.getLogger("watchlist")

LOG_FILE = history.HIST_DIR / "watchlist_log.json"
WINDOW = 90      # the two buys in a combo must be within 90 days of each other
COOLDOWN = 90    # one pick per company per entry per 90 days


def _d(s: str) -> dt.date:
    return dt.date.fromisoformat(s)


def prepare(actions: list[dict], cmap: dict) -> list[dict]:
    rows = []
    for a in actions:
        if a.get("dir") != "buy" or not a.get("ticker") or not a.get("known"):
            continue
        key, name = company_of(a["ticker"], a.get("name", ""), cmap)
        if not NOT_A_COMPANY.search(name):
            rows.append({**a, "key": key, "co": name})
    return rows


def near(a: dict, b: dict) -> bool:
    """Trade periods within WINDOW days (13F moves span a quarter)."""
    w = dt.timedelta(days=WINDOW)
    return _d(a["start"]) - w <= _d(b["end"]) and _d(b["start"]) - w <= _d(a["end"])


def _event(a: dict, date: str, parts: list[dict]) -> dict:
    return {"key": a["key"], "company": a["co"], "ticker": a["ticker"], "date": date,
            "who": sorted({f"{p['who']} ({p['sub']})" for p in parts})}


def candidate_events(entry: dict, rows: list[dict]) -> list[dict]:
    by_person, execs, congress = defaultdict(list), defaultdict(list), defaultdict(list)
    for r in rows:
        if r["g"] in ("fund", "congress"):
            by_person[r["who"]].append(r)
        if r["g"] == "congress":
            congress[r["key"]].append(r)
        if r["g"] == "insider" and is_top_exec(r.get("sub") or ""):
            execs[r["key"]].append(r)
    t, out = entry["type"], []
    if t == "person":
        out = [_event(a, a["known"], [a]) for a in by_person.get(entry["who"], [])]
    elif t == "person_exec":
        out = [_event(a, max(a["known"], e["known"]), [a, e])
               for a in by_person.get(entry["who"], []) for e in execs.get(a["key"], []) if near(a, e)]
    elif t == "pair":
        out = [_event(a, max(a["known"], b["known"]), [a, b])
               for a in by_person.get(entry["a"], []) for b in by_person.get(entry["b"], [])
               if a["key"] == b["key"] and near(a, b)]
    elif t == "top_combo":
        out = [_event(c, max(c["known"], e["known"]), [c, e])
               for key, cs in congress.items() for c in cs for e in execs.get(key, []) if near(c, e)]
    else:
        raise ValueError(f"unknown watchlist type {t!r}")
    return out


def new_events(entry: dict, rows: list[dict], logged: list[dict]) -> list[dict]:
    """Events public on/after the entry's start date, one per company per cooldown."""
    last: dict[str, dt.date] = {}
    for e in logged:
        last[e["key"]] = max(last.get(e["key"], dt.date.min), _d(e["date"]))
    out = []
    for e in sorted(candidate_events(entry, rows), key=lambda e: e["date"]):
        if e["date"] < entry["since"]:
            continue
        prev = last.get(e["key"])
        if prev and (_d(e["date"]) - prev).days < COOLDOWN:
            continue
        last[e["key"]] = _d(e["date"])
        out.append(e)
    return out


def run(previous: dict | None = None) -> dict:
    asof = today()
    entries = read_json(CONFIG_DIR / "watchlist.json")["entries"]
    earliest = min(_d(e["since"]) for e in entries)
    actions, _ = history.load_all(earliest - dt.timedelta(days=WINDOW + 100), asof)
    rows = prepare(actions, load_companies())

    book_log = read_json(LOG_FILE, {}) or {}
    for entry in entries:
        logged = book_log.setdefault(entry["id"], [])
        for e in new_events(entry, rows, logged):
            logged.append({**e, "logged": iso(asof)})
    write_json(LOG_FILE, book_log, indent=None)

    book = backtest.Book(backtest.Prices(range_="2y"))
    out = []
    for entry in entries:
        scored = [backtest.score({**e, "actors": len(e["who"]), "groups": {}, "type": "", "mix": ""}, book)
                  for e in book_log.get(entry["id"], [])]
        ok = [s for s in scored if s["status"] == "ok"]
        open_ex = [s["r"]["12m"]["ex"] for s in ok if s["r"].get("12m") and not s["r"]["12m"]["done"]]
        out.append({
            **{k: entry.get(k) for k in ("id", "type", "label", "why", "since")},
            "picks": len(scored),
            "stats": {h: backtest.stats(ok, h) for h, _, _ in backtest.HORIZONS},
            "so_far": {"n": len(open_ex), "avg": round(sum(open_ex) / len(open_ex), 2) if open_ex else None,
                       "beating": sum(1 for x in open_ex if x > 0)},
            "events": list(reversed(scored))[:50],
        })
    return {"generated_at": iso(utcnow()), "asof": iso(asof),
            "horizons": [{"key": k, "days": d, "label": label} for k, d, label in backtest.HORIZONS],
            "entries": out, "errors": []}


if __name__ == "__main__":
    import json
    from common import setup_logging
    setup_logging()
    print(json.dumps([(e["id"], e["picks"]) for e in run()["entries"]]))
