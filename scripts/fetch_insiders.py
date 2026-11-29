"""Corporate insiders' open-market trades from SEC Form 4 filings.

Each run reads the EDGAR daily form index for days not yet processed, fetches
every Form 4 filed that day, and keeps open-market purchases (code "P") and
sizeable discretionary sales (code "S", not under a 10b5-1 plan). Each filing
day is stored in its own small file, so daily commits stay small.
"""
from __future__ import annotations

import datetime as dt
import logging
import os
import re
import xml.etree.ElementTree as ET
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

from common import CACHE_DIR, Http, HttpError, iso, parse_date, read_json, sec_http, today, utcnow, write_json
from prices import Prices

log = logging.getLogger("insiders")

IDX_URL = "https://www.sec.gov/Archives/edgar/daily-index/{y}/QTR{q}/form.{ymd}.idx"
DAY_DIR = CACHE_DIR / "form4"            # one JSON file per filing day
INDEX_FILE = DAY_DIR / "index.json"
LEGACY_FILE = CACHE_DIR / "form4_purchases.json"
CACHE_VERSION = 2                        # v2 added sales; bumping it re-processes history
KEEP_DAYS = 185                          # overlap view looks back up to 180 days
# Daily files start at the current quarter (older quarters come from the SEC's bulk
# datasets, see history.py); at least 30 days for the "last 30 days" ranking.
BACKFILL_DAYS = int(os.environ.get("INSIDER_BACKFILL_DAYS", "0"))
SALE_MIN_VALUE = 100_000                 # per filing; smaller sales are routine noise
REQUEST_BUDGET = int(os.environ.get("INSIDER_REQUEST_BUDGET", "30000"))
WORKERS = 4
RANK_WINDOW_DAYS = 30
MIN_VALUE = 10_000
TOP_N = 10

IDX_LINE = re.compile(r"^(?P<form>\S+)\s+.*?\s(?P<date>\d{8})\s+(?P<path>edgar/data/\S+\.txt)\s*$")
XML_BLOCK = re.compile(r"<XML>\s*(.*?)\s*</XML>", re.S | re.I)
TICKER_OK = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")
NO_TICKER = {"NONE", "NA", "N/A", "NULL", "-", "NOTICKER"}


# ---------------------------------------------------------------- parsing

def parse_index(text: str, forms=("4",)) -> list[str]:
    """Unique filing paths. A Form 4 is listed once per filer (issuer and each
    reporting owner) under different CIK folders, so de-duplicate by accession."""
    paths, seen = [], set()
    for line in text.splitlines():
        m = IDX_LINE.match(line)
        if not m or m["form"] not in forms:
            continue
        acc = m["path"].rsplit("/", 1)[-1]
        if acc not in seen:
            seen.add(acc)
            paths.append(m["path"])
    return paths


def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _find(el, *path):
    for name in path:
        if el is None:
            return None
        el = next((c for c in el if _local(c.tag) == name), None)
    return el


def _val(el, *path) -> str:
    node = _find(el, *path)
    if node is None:
        return ""
    v = _find(node, "value")
    return ((v if v is not None else node).text or "").strip()


def _flag(s: str) -> bool:
    return s.strip().lower() in ("1", "true", "y", "yes")


def role_of(rel) -> tuple[str, bool]:
    """Human-readable role and whether the person is an officer/director."""
    if rel is None:
        return "Insider", False
    officer, director = _flag(_val(rel, "isOfficer")), _flag(_val(rel, "isDirector"))
    title = _val(rel, "officerTitle")
    if officer:
        return (title or "Officer") + (" & Director" if director and title and "director" not in title.lower() else ""), True
    if director:
        return "Director", True
    if _flag(_val(rel, "isTenPercentOwner")):
        return "10% Owner", False
    return _val(rel, "otherText") or "Other", False


def parse_form4(xml_text: str, accession: str = "", filed: str = "") -> list[dict]:
    root = ET.fromstring(xml_text)
    if _local(root.tag) != "ownershipDocument":
        return []
    issuer = _find(root, "issuer")
    ticker = _val(issuer, "issuerTradingSymbol").upper()
    if ticker in NO_TICKER:
        ticker = ""
    owners = [c for c in root if _local(c.tag) == "reportingOwner"]
    first = owners[0] if owners else None
    role, exec_ = role_of(_find(first, "reportingOwnerRelationship"))
    plan = _flag(_val(root, "aff10b5One"))
    buys, sells = [], []
    table = _find(root, "nonDerivativeTable")
    for tx in (table if table is not None else []):
        if _local(tx.tag) != "nonDerivativeTransaction":
            continue
        code = _val(tx, "transactionCoding", "transactionCode")
        acq = _val(tx, "transactionAmounts", "transactionAcquiredDisposedCode")
        if code == "P":
            if acq not in ("A", ""):
                continue
        elif code == "S":
            if acq not in ("D", "") or plan:      # pre-scheduled 10b5-1 sales carry no signal
                continue
        else:
            continue
        try:
            shares = float(_val(tx, "transactionAmounts", "transactionShares") or 0)
            price = float(_val(tx, "transactionAmounts", "transactionPricePerShare") or 0)
        except ValueError:
            continue
        if shares <= 0 or price <= 0:
            continue
        after = _val(tx, "postTransactionAmounts", "sharesOwnedFollowingTransaction")
        (buys if code == "P" else sells).append({
            "dir": "buy" if code == "P" else "sell",
            "accession": accession, "filed": filed,
            "issuer_cik": _val(issuer, "issuerCik").lstrip("0"), "issuer": _val(issuer, "issuerName"),
            "ticker": ticker if TICKER_OK.match(ticker) else None,
            "owner_cik": _val(first, "reportingOwnerId", "rptOwnerCik").lstrip("0") if first is not None else "",
            "owner": _val(first, "reportingOwnerId", "rptOwnerName") if first is not None else "",
            "co_filers": max(0, len(owners) - 1), "role": role, "is_exec": exec_,
            "security": _val(tx, "securityTitle"), "tx_date": _val(tx, "transactionDate")[:10],
            "shares": shares, "price": round(price, 4), "value": round(shares * price, 2),
            "owned_after": float(after) if re.match(r"^[\d.]+$", after or "") else None,
            "direct": _val(tx, "ownershipNature", "directOrIndirectOwnership") != "I",
            "plan_10b5_1": plan,
        })
    if sum(r["value"] for r in sells) < SALE_MIN_VALUE:
        sells = []
    return buys + sells


# ---------------------------------------------------------------- fetching

def day_index_url(d: dt.date) -> str:
    return IDX_URL.format(y=d.year, q=(d.month - 1) // 3 + 1, ymd=d.strftime("%Y%m%d"))


def fetch_filing(http: Http, path: str) -> list[dict]:
    text = http.get(f"https://www.sec.gov/Archives/{path}").text
    m = XML_BLOCK.search(text)
    if not m:
        return []
    acc = path.rsplit("/", 1)[-1].removesuffix(".txt")
    fm = re.search(r"FILED AS OF DATE:\s*(\d{8})", text)
    filed = iso(parse_date(fm.group(1))) if fm else ""
    try:
        return parse_form4(m.group(1), acc, filed)
    except ET.ParseError as e:
        log.warning("bad XML in %s: %s", path, e)
        return []


def available_days(http: Http, start: dt.date, end: dt.date) -> set[str]:
    """Days with a published form index. EDGAR answers 403 (not 404) for missing
    files, so read the quarter directory listings instead of probing each day."""
    days = set()
    quarters = sorted({(d.year, (d.month - 1) // 3 + 1) for d in
                       (start + dt.timedelta(days=i) for i in range((end - start).days + 1))})
    for y, q in quarters:
        r = http.get(f"https://www.sec.gov/Archives/edgar/daily-index/{y}/QTR{q}/index.json")
        for item in r.json()["directory"]["item"]:
            m = re.match(r"^form\.(\d{8})\.idx$", item["name"])
            if m:
                days.add(dt.datetime.strptime(m[1], "%Y%m%d").date().isoformat())
    return days


def process_day(http: Http, d: dt.date) -> list[dict]:
    """Open-market purchases in Form 4s filed on day d."""
    r = http.get(day_index_url(d))
    paths = parse_index(r.text)
    log.info("%s: %d Form 4 filings", d, len(paths))
    out, failed = [], 0
    with ThreadPoolExecutor(WORKERS) as pool:
        for res in pool.map(lambda p: _safe_fetch(http, p), paths):
            if res is None:
                failed += 1
            else:
                out += res
    if paths and failed / len(paths) > 0.05:
        raise HttpError(f"{failed}/{len(paths)} Form 4 downloads failed for {d}")
    return out


def _safe_fetch(http, path):
    try:
        return fetch_filing(http, path)
    except Exception as e:  # noqa: BLE001
        log.warning("filing %s failed: %s", path, e)
        return None


# ---------------------------------------------------------------- ranking

def aggregate(purchases: list[dict], since: dt.date) -> list[dict]:
    groups: dict[tuple, dict] = {}
    for p in purchases:
        if p.get("dir", "buy") != "buy":
            continue
        d = parse_date(p["tx_date"])
        # no ticker = not exchange-listed (private funds/BDCs): not something one can follow
        if not d or d < since or p["plan_10b5_1"] or not p["ticker"] or p["ticker"] in NO_TICKER:
            continue
        k = (p["owner_cik"] or p["owner"], p["issuer_cik"])
        g = groups.setdefault(k, {
            "owner": p["owner"], "owner_cik": p["owner_cik"], "role": p["role"], "is_exec": p["is_exec"],
            "co_filers": p["co_filers"], "issuer": p["issuer"], "issuer_cik": p["issuer_cik"],
            "ticker": p["ticker"], "value": 0.0, "shares": 0.0, "trades": 0,
            "first_date": p["tx_date"], "last_date": p["tx_date"], "owned_after": None, "accessions": set()})
        g["value"] += p["value"]
        g["shares"] += p["shares"]
        g["trades"] += 1
        g["first_date"] = min(g["first_date"], p["tx_date"])
        if p["tx_date"] >= g["last_date"]:
            g["last_date"], g["owned_after"] = p["tx_date"], p["owned_after"]
        g["accessions"].add(p["accession"])
    out, seen = [], set()
    for g in sorted(groups.values(), key=lambda g: (not g["is_exec"], g["owner"])):
        if g["value"] < MIN_VALUE:
            continue
        # Affiliated entities (fund + its GP + manager) each file a Form 4 for the
        # same purchase; keep one row per identical purchase. Officers/directors
        # are real people and are never merged.
        if not g["is_exec"]:
            sig = (g["issuer_cik"], round(g["value"]), g["first_date"], g["last_date"])
            if sig in seen:
                continue
            seen.add(sig)
        g["avg_price"] = round(g["value"] / g["shares"], 4) if g["shares"] else None
        g["display_name"] = person_name(g["owner"]) if g["is_exec"] else g["owner"]
        acc = sorted(g.pop("accessions"))[-1]
        g["url"] = f"https://www.sec.gov/Archives/edgar/data/{g['issuer_cik']}/{acc.replace('-', '')}/{acc}-index.htm"
        g["value"] = round(g["value"])
        out.append(g)
    out.sort(key=lambda g: g["value"], reverse=True)
    return out


SUFFIXES = {"JR", "JR.", "SR", "SR.", "II", "III", "IV"}
ENTITY_WORDS = re.compile(r"\b(L\.?P\.?|LLC|L\.?L\.?C\.?|INC|CORP|CO|LTD|FUND|TRUST|PARTNERS|CAPITAL|"
                          r"MANAGEMENT|HOLDINGS?|GROUP|ADVISORS?|INVESTMENTS?|VENTURES|FOUNDATION|PLC|N\.?A\.?)\b", re.I)
MAX_PLAUSIBLE_RETURN = 300.0   # % in under a month: almost surely a split or a bad price


def person_name(raw: str) -> str:
    """SEC lists people as 'LAST FIRST MIDDLE' or 'LAST, FIRST'; show 'First Middle Last'.
    Entity names (funds, companies) are returned unchanged."""
    raw = re.sub(r"\s+", " ", raw or "").strip()
    if ENTITY_WORDS.search(raw):
        return raw
    if "," in raw:
        last, rest = [s.strip() for s in raw.split(",", 1)]
        parts = rest.split()
    else:
        tokens = raw.split()
        if len(tokens) < 2:
            return raw.title() if raw.isupper() else raw
        last, parts = tokens[0], tokens[1:]
    suffix = [p for p in parts if p.upper() in SUFFIXES]
    parts = [p for p in parts if p.upper() not in SUFFIXES]
    name = " ".join(parts + [last] + suffix)
    return name.title() if name.isupper() else name


def clusters(groups: list[dict], min_insiders: int = 3) -> list[dict]:
    by_issuer: dict[str, list[dict]] = defaultdict(list)
    for g in groups:
        by_issuer[g["issuer_cik"]].append(g)
    out = []
    for gs in by_issuer.values():
        if len(gs) < min_insiders:
            continue
        out.append({"issuer": gs[0]["issuer"], "ticker": gs[0]["ticker"], "insiders": len(gs),
                    "value": sum(g["value"] for g in gs), "last_date": max(g["last_date"] for g in gs),
                    "names": [f"{g['display_name']} ({g['role']})" for g in sorted(gs, key=lambda g: -g["value"])][:6]})
    out.sort(key=lambda c: (c["insiders"], c["value"]), reverse=True)
    return out[:TOP_N]


def add_returns(rows: list[dict], prices: Prices) -> None:
    for g in rows:
        g["return_pct"] = None
        if g.get("ticker") and g.get("avg_price"):
            last = prices.latest(g["ticker"])
            if last and last[1] > 0:
                g["last_price"] = round(last[1], 2)
                r = round((last[1] / g["avg_price"] - 1) * 100, 1)
                if abs(r) > MAX_PLAUSIBLE_RETURN:
                    g["return_check"] = True   # show "check filing" instead of a misleading number
                else:
                    g["return_pct"] = r


# ---------------------------------------------------------------- storage

def load_index() -> dict[str, int]:
    idx = read_json(INDEX_FILE, {}) or {}
    if idx.get("version") != CACHE_VERSION:
        return {}
    return idx.get("days", {})


def save_index(days: dict[str, int]) -> None:
    write_json(INDEX_FILE, {"version": CACHE_VERSION, "days": dict(sorted(days.items()))}, indent=0)


def load_trades(days: dict[str, int]) -> list[dict]:
    out = []
    for day, n in sorted(days.items()):
        if n:
            out += read_json(DAY_DIR / f"{day}.json", []) or []
    return out


def insider_actions(trades: list[dict]) -> list[dict]:
    """Buy/sell actions for the overlap view (one per transaction)."""
    out, seen = [], set()
    for t in trades:
        if not t.get("ticker") or t["ticker"] in NO_TICKER:
            continue
        if t["dir"] == "buy" and (t["plan_10b5_1"] or t["value"] < MIN_VALUE):   # skip token/planned buys
            continue
        if not t["is_exec"]:   # affiliated fund entities report the same trade separately
            sig = (t["issuer_cik"], t["dir"], t["tx_date"], round(t["value"]))
            if sig in seen:
                continue
            seen.add(sig)
        acc = t["accession"]
        out.append({
            "g": "insider", "id": f"insider:{t['owner_cik'] or t['owner']}",
            "who": person_name(t["owner"]) if t["is_exec"] else t["owner"], "sub": t["role"],
            "ticker": t["ticker"], "name": t["issuer"], "dir": t["dir"],
            "start": t["tx_date"], "end": t["tx_date"], "value": round(t["value"]),
            "detail": f"{'Bought' if t['dir'] == 'buy' else 'Sold'} {t['shares']:,.0f} sh @ ${t['price']:,.2f}",
            "url": f"https://www.sec.gov/Archives/edgar/data/{t['issuer_cik']}/{acc.replace('-', '')}/{acc}-index.htm",
            "known": t.get("filed") or t["tx_date"],
        })
    return out


def backfill_start(asof: dt.date) -> dt.date:
    if BACKFILL_DAYS:
        return asof - dt.timedelta(days=BACKFILL_DAYS)
    q_start = dt.date(asof.year, 3 * ((asof.month - 1) // 3) + 1, 1)
    return min(q_start, asof - dt.timedelta(days=30))


# ---------------------------------------------------------------- main

def run(previous: dict | None = None) -> dict:
    asof = today()
    http = sec_http()
    days_done = load_index()
    if not days_done and DAY_DIR.exists():          # version change: start over
        for f in DAY_DIR.glob("*.json"):
            f.unlink()
    if LEGACY_FILE.exists():
        LEGACY_FILE.unlink()
    errors: list[str] = []
    notes: list[str] = []

    start = backfill_start(asof)
    published = available_days(http, start, asof)
    d = start
    while d < asof:
        key = d.isoformat()
        if key in days_done:
            d += dt.timedelta(days=1)
            continue
        if http.request_count >= REQUEST_BUDGET:
            notes.append(f"backfill in progress; resuming from {key} next run")
            break
        if key not in published:
            # weekends/holidays never get an index; a recent weekday may still be pending
            if d.weekday() >= 5 or (asof - d).days > 4:
                days_done[key] = 0
            d += dt.timedelta(days=1)
            continue
        try:
            got = process_day(http, d)
        except HttpError as e:
            errors.append(f"{key}: {e}")
            break  # keep order: do not skip a day, retry next run
        if got:
            write_json(DAY_DIR / f"{key}.json", got, indent=None)
        days_done[key] = len(got)
        save_index(days_done)
        d += dt.timedelta(days=1)

    # prune days that fell out of the window
    keep_from = (asof - dt.timedelta(days=KEEP_DAYS)).isoformat()
    for k in [k for k in days_done if k < keep_from]:
        days_done.pop(k)
        (DAY_DIR / f"{k}.json").unlink(missing_ok=True)
    save_index(days_done)

    seen, trades = set(), []
    for t in load_trades(days_done):
        t.setdefault("dir", "buy")
        k = (t["accession"], t["owner_cik"], t["dir"], t["tx_date"], t["shares"], t["price"])
        if k not in seen:
            seen.add(k)
            trades.append(t)

    since = asof - dt.timedelta(days=RANK_WINDOW_DAYS)
    covered = sorted(k for k in days_done if k >= since.isoformat())
    groups = aggregate(trades, since)
    top_all = groups[:TOP_N]
    top_exec = [g for g in groups if g["is_exec"]][:TOP_N]
    clus = clusters(groups)
    prices = Prices()
    add_returns(top_all + [g for g in top_exec if g not in top_all], prices)
    for c in clus:
        last = prices.latest(c["ticker"]) if c["ticker"] else None
        c["last_price"] = round(last[1], 2) if last else None

    all_days = sorted(days_done)
    return {
        "generated_at": iso(utcnow()), "asof": iso(asof), "window_days": RANK_WINDOW_DAYS,
        "coverage": {"from": covered[0] if covered else None, "to": covered[-1] if covered else None,
                     "days": len(covered)},
        "history_from": all_days[0] if all_days else None,
        "top_all": top_all, "top_exec": top_exec, "clusters": clus,
        "purchases_in_window": sum(1 for p in trades if p["dir"] == "buy"
                                   and (parse_date(p["tx_date"]) or dt.date.min) >= since),
        "sales_in_window": sum(1 for p in trades if p["dir"] == "sell"
                               and (parse_date(p["tx_date"]) or dt.date.min) >= since),
        "actions": insider_actions(trades),
        "errors": errors, "notes": notes, "requests": http.request_count,
    }


if __name__ == "__main__":
    import json
    from common import setup_logging
    setup_logging()
    print(json.dumps(run(), indent=1, default=str)[:5000])
