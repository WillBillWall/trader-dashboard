"""Backtest: "buy when the tracked crowd agrees" vs the S&P 500.

Point-in-time rules (no hindsight on timing):
  * A buy signal fires on day D when, using only filings public by D, a company has
    3+ tracked buyers, or buyers from 2+ groups, whose trades fall in [D-90d, D].
  * D is the filing date that completed the consensus; the simulated follower buys
    at the close of the next trading day. Same company can't re-signal for 90 days.
  * Each signal is held 1, 3, 6 and 12 months; its return is compared with SPY
    (dividends included) over exactly the same dates.
  * From the first run on, new signals are also written to an append-only live log,
    so a forward track record accumulates that hindsight cannot touch.
"""
from __future__ import annotations

import bisect
import datetime as dt
import logging
import os
import statistics
from collections import Counter, defaultdict

import history
from common import CACHE_DIR, iso, parse_date, read_json, today, utcnow, write_json
from overlap import NOT_A_COMPANY, TOP_COMBO, company_of, is_top_combo, load_companies, norm_ticker
from prices import Prices

log = logging.getLogger("backtest")

BACKTEST_DAYS = 730
WINDOW = 90
COOLDOWN = 90
MIN_ACTORS, MIN_GROUPS = 3, 2
HORIZONS = [("1m", 30, "1 month"), ("3m", 91, "3 months"), ("6m", 182, "6 months"), ("12m", 365, "12 months")]
LIVE_FILE = history.HIST_DIR / "live_signals.json"
FULL_EVERY_DAYS = 7          # full 2-year re-pricing weekly; live log + new signals daily
GROUP_NAMES = {"fund": "Hedge funds", "congress": "Congress", "insider": "Insiders"}
MAX_SIGNALS_OUT = 400


def _d(s: str) -> dt.date:
    return dt.date.fromisoformat(s)


# ---------------------------------------------------------------- signals

def detect_signals(actions: list[dict], cmap: dict, start: dt.date, end: dt.date) -> list[dict]:
    by_co: dict[str, dict] = {}
    for a in actions:
        if a.get("dir") != "buy" or not a.get("ticker") or not a.get("known"):
            continue
        key, name = company_of(a["ticker"], a.get("name", ""), cmap)
        if NOT_A_COMPANY.search(name):
            continue
        c = by_co.setdefault(key, {"name": name, "tickers": Counter(), "acts": []})
        c["tickers"][norm_ticker(a["ticker"])] += 1
        c["acts"].append(a)

    signals = []
    for key, c in by_co.items():
        acts = sorted(c["acts"], key=lambda a: a["known"])
        last = None
        for D in sorted({a["known"] for a in acts if start.isoformat() <= a["known"] <= end.isoformat()}):
            d = _d(D)
            if last and (d - last).days < COOLDOWN:
                continue
            w0 = (d - dt.timedelta(days=WINDOW)).isoformat()
            actors: dict[str, dict] = {}
            for a in acts:
                if a["known"] > D:
                    break
                if a["end"] >= w0 and a["start"] <= D:
                    actors[a["id"]] = a
            groups = Counter(a["g"] for a in actors.values())
            if len(actors) >= MIN_ACTORS or len(groups) >= MIN_GROUPS:
                last = d
                signals.append({
                    "key": key, "date": D, "ticker": c["tickers"].most_common(1)[0][0], "company": c["name"],
                    "actors": len(actors), "groups": dict(groups),
                    "type": "cross" if len(groups) >= 2 else "same", "mix": mix_label(groups),
                    "top": is_top_combo(groups, [a["sub"] for a in actors.values() if a["g"] == "insider"]),
                    "who": sorted({f"{a['who']} ({GROUP_NAMES[a['g']][:-1] if a['g'] != 'congress' else 'Congress'})"
                                   for a in actors.values()})[:10],
                })
    signals.sort(key=lambda s: (s["date"], s["ticker"]))
    return signals


def mix_label(groups) -> str:
    order = ["fund", "congress", "insider"]
    return " + ".join(GROUP_NAMES[g] for g in order if groups.get(g))


# ---------------------------------------------------------------- returns

class Book:
    """Price lookups on SPY's trading calendar."""

    def __init__(self, prices: Prices):
        self.p = prices
        spy = prices.history("SPY")
        if not spy:
            raise RuntimeError("no SPY price history; cannot benchmark")
        self.days, self.spy = spy
        self.last_day = self.days[-1]

    def next_trading_day(self, d: dt.date) -> dt.date | None:
        i = bisect.bisect_right(self.days, d)
        return self.days[i] if i < len(self.days) else None

    def price(self, ticker: str, d: dt.date, before: bool = False, tolerance: int = 6):
        got = self.p.close_on_or_before(ticker, d) if before else self.p.close_on_or_after(ticker, d, max_gap_days=tolerance)
        if not got or abs((got[0] - d).days) > tolerance:
            return None
        return got

    def spy_at(self, d: dt.date) -> float:
        return self.spy[bisect.bisect_right(self.days, d) - 1]


def score(sig: dict, book: Book) -> dict:
    entry_day = book.next_trading_day(_d(sig["date"]))
    out = {**sig, "entry": None, "r": {}}
    if not entry_day:
        out["status"] = "pending"           # signal fired after the last close
        return out
    e = book.price(sig["ticker"], entry_day)
    if not e or e[1] <= 0:
        out["status"] = "unpriced"
        return out
    out["entry"], out["entry_price"] = iso(e[0]), round(e[1], 4)
    spy0 = book.spy_at(e[0])
    out["status"] = "ok"
    for key, days, _ in HORIZONS:
        target = e[0] + dt.timedelta(days=days)
        done = target <= book.last_day
        x = book.price(sig["ticker"], min(target, book.last_day), before=True, tolerance=10)
        if not x:
            out["r"][key] = None                 # delisted / no price: excluded from stats
            continue
        ret = x[1] / e[1] - 1
        spy_ret = book.spy_at(x[0]) / spy0 - 1
        out["r"][key] = {"ret": round(ret * 100, 2), "spy": round(spy_ret * 100, 2),
                         "ex": round((ret - spy_ret) * 100, 2), "done": done, "exit": iso(x[0])}
    return out


def stats(scored: list[dict], h: str) -> dict:
    rows = [s["r"][h] for s in scored if s.get("r", {}).get(h) and s["r"][h]["done"]]
    if not rows:
        return {"n": 0}
    ex = [r["ex"] for r in rows]
    return {"n": len(rows), "win_rate": round(sum(1 for x in ex if x > 0) / len(ex) * 100, 1),
            "avg_excess": round(statistics.fmean(ex), 2), "median_excess": round(statistics.median(ex), 2),
            "avg_return": round(statistics.fmean(r["ret"] for r in rows), 2),
            "avg_spy": round(statistics.fmean(r["spy"] for r in rows), 2),
            "positive_rate": round(sum(1 for r in rows if r["ret"] > 0) / len(rows) * 100, 1)}


def curve(scored: list[dict], book: Book, days: int, start: dt.date) -> dict:
    """Growth of $10,000: equal weight across all open consensus buys (each held
    `days`), money not in a signal sits in SPY; vs 100% SPY."""
    cal = [d for d in book.days if d >= start]
    if len(cal) < 2:
        return {}
    pos = []
    for s in scored:
        if s.get("status") != "ok":
            continue
        e = _d(s["entry"])
        pos.append((s["ticker"], e, min(e + dt.timedelta(days=days), book.last_day)))
    series: dict[str, list[float | None]] = {}
    for t in {p[0] for p in pos}:
        col, last = [], None
        for d in cal:
            got = book.p.close_on_or_before(t, d)
            if got and (d - got[0]).days <= 10:
                last = got[1]
            else:
                last = None if not got else last
            col.append(last)
        series[t] = col
    strat, bench = [10000.0], [10000.0]
    invested = 0
    for i in range(1, len(cal)):
        d, prev = cal[i], cal[i - 1]
        spy_r = book.spy_at(d) / book.spy_at(prev) - 1
        rs = []
        for t, e, x in pos:
            if e < d <= x:
                a, b = series[t][i - 1], series[t][i]
                if a and b:
                    rs.append(b / a - 1)
        if rs:
            invested += 1
        strat.append(strat[-1] * (1 + (statistics.fmean(rs) if rs else spy_r)))
        bench.append(bench[-1] * (1 + spy_r))
    idx = list(range(0, len(cal), 5)) + ([len(cal) - 1] if (len(cal) - 1) % 5 else [])
    return {"dates": [iso(cal[i]) for i in idx], "strategy": [round(strat[i]) for i in idx],
            "spy": [round(bench[i]) for i in idx], "invested_pct": round(invested / (len(cal) - 1) * 100, 1)}


def with_top(c: dict, top: dict) -> dict:
    """Add the top-combo portfolio as a third line on the same dates."""
    if c and top and top.get("dates") == c.get("dates"):
        c = {**c, "top": top["strategy"], "top_invested_pct": top["invested_pct"]}
    return c


def summarize(scored: list[dict]) -> dict:
    out = {}
    for h, _, _ in HORIZONS:
        mixes = sorted({s["mix"] for s in scored})
        out[h] = {"all": stats(scored, h),
                  "top": stats([s for s in scored if s.get("top")], h),
                  "cross": stats([s for s in scored if s["type"] == "cross"], h),
                  "same": stats([s for s in scored if s["type"] == "same"], h),
                  "mix": sorted(({"label": m, **stats([s for s in scored if s["mix"] == m], h)} for m in mixes),
                                key=lambda x: -x.get("n", 0))}
    return out


# ---------------------------------------------------------------- main

def run(previous: dict | None = None) -> dict:
    asof = today()
    start = asof - dt.timedelta(days=BACKTEST_DAYS)
    actions, coverage = history.load_all(start - dt.timedelta(days=WINDOW + 10), asof)
    cmap = load_companies()
    sigs = detect_signals(actions, cmap, start, asof)
    log.info("%d buy signals from %d actions", len(sigs), len(actions))

    # append-only live log: signals first seen on or after the day tracking began
    live = read_json(LIVE_FILE) or {"started": iso(asof), "signals": []}
    seen = {(s["key"], s["date"]) for s in live["signals"]}
    for s in sigs:
        if s["date"] >= live["started"] and (s["key"], s["date"]) not in seen:
            live["signals"].append({**s, "logged": iso(asof)})
    write_json(LIVE_FILE, live, indent=None)

    last_full = parse_date((previous or {}).get("full_run"))
    rules = previous.get("rules", {}) if previous else {}
    full = (os.environ.get("BACKTEST_FULL") == "1" or not previous or not last_full
            or (asof - last_full).days >= FULL_EVERY_DAYS
            or rules.get("window_days") != WINDOW or rules.get("top_combo") != TOP_COMBO)
    prices = Prices(range_="5y")
    book = Book(prices)
    live_scored = [score(s, book) for s in live["signals"]]
    live_out = {"started": live["started"], "count": len(live_scored),
                "stats": summarize([s for s in live_scored if s["status"] == "ok"]),
                "signals": list(reversed(live_scored))[:100]}
    if not full:
        log.info("reusing backtest from %s; refreshed live log only", last_full)
        return {**previous, "generated_at": iso(utcnow()), "live": live_out, "errors": [],
                "price_lookups": prices.lookups, "price_failures": prices.failures}

    scored = [score(s, book) for s in sigs]
    ok = [s for s in scored if s["status"] == "ok"]
    first_entry = min((_d(s["entry"]) for s in ok), default=start)
    return {
        "generated_at": iso(utcnow()), "asof": iso(asof), "full_run": iso(asof),
        "period": {"from": iso(start), "to": iso(asof)},
        "rules": {"window_days": WINDOW, "cooldown_days": COOLDOWN, "min_actors": MIN_ACTORS,
                  "min_groups": MIN_GROUPS, "top_combo": TOP_COMBO,
                  "entry": "close of the next trading day after the signal",
                  "benchmark": "SPY (S&P 500 ETF), dividends included"},
        "horizons": [{"key": k, "days": d, "label": label} for k, d, label in HORIZONS],
        "coverage": coverage,
        "counts": {"signals": len(sigs), "priced": len(ok),
                   "unpriced": sum(1 for s in scored if s["status"] == "unpriced"),
                   "pending": sum(1 for s in scored if s["status"] == "pending")},
        "stats": summarize(ok),
        "curve": {k: with_top(curve(ok, book, d, first_entry),
                              curve([s for s in ok if s.get("top")], book, d, first_entry))
                  for k, d, _ in HORIZONS},
        "signals": list(reversed(scored))[:MAX_SIGNALS_OUT],
        "live": live_out,
        "price_failures": prices.failures, "price_lookups": prices.lookups,
        "errors": [] if prices.lookups < 20 or prices.failures / prices.lookups < 0.3
                  else [f"price data missing for {prices.failures}/{prices.lookups} tickers"],
    }


if __name__ == "__main__":
    import json
    from common import setup_logging
    setup_logging()
    out = run()
    print(json.dumps({"counts": out["counts"], "3m": out["stats"]["3m"]["all"]}, indent=1))
