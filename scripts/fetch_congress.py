"""US House members' stock trades (STOCK Act Periodic Transaction Reports).

Source: the House Clerk's official disclosure index + electronically filed PTR PDFs.
Ranking: money-weighted excess return vs SPY of each member's disclosed stock
purchases over the last 12 months (estimated; amounts are disclosed as ranges).
"""
from __future__ import annotations

import csv
import html
import datetime as dt
import io
import logging
import re
import zipfile
from collections import defaultdict

import pdfplumber

from common import (BROWSER_USER_AGENT, CACHE_DIR, Http, HttpError, iso, parse_date,
                    read_json, today, utcnow, write_json)
from prices import Prices

log = logging.getLogger("congress")

INDEX_URL = "https://disclosures-clerk.house.gov/public_disc/financial-pdfs/{year}FD.zip"
PDF_URL = "https://disclosures-clerk.house.gov/public_disc/ptr-pdfs/{year}/{doc}.pdf"
LEGISLATORS_URL = "https://raw.githubusercontent.com/unitedstates/congress-legislators/gh-pages/legislators-current.json"
CACHE_FILE = CACHE_DIR / "house_ptrs.json"

PARSER_VERSION = 1
WINDOW_DAYS = 365          # trades scored if made within this window
MIN_HOLD_DAYS = 30         # a purchase must be at least this old to be scored
MAX_HOLD_DAYS = 365        # returns measured over at most one year
MIN_SCORED = 5             # minimum scored purchases to enter the leaderboard
MAX_NEW_PDFS_PER_RUN = 800 # bounds runtime; remaining filings are picked up next run
TOP_N = 10
HISTORY_DAYS = 850         # ~2 years of backtest signals + a 90-day look-back + filing lag

TYPE_NAMES = {"P": "Purchase", "S": "Sale", "S (partial)": "Sale (partial)", "E": "Exchange"}
TX_RE = re.compile(
    r"^(?:(?P<acct>\d{5,})\s+)?(?:(?P<owner>SP|JT|DC)\s+)?(?P<asset>.*?)\s+"
    r"(?P<type>P|S \(partial\)|S|E)\s+(?P<d1>\d{1,2}/\d{1,2}/\d{4})\s+(?P<d2>\d{1,2}/\d{1,2}/\d{4})\s*(?P<amt>.*)$")
HEADER_LINES = ("ID Owner Asset Transaction", "Type Date Gains", "$200?")
FOOTER_PREFIXES = ("*", "I CERTIFY", "Digitally Signed", "Filing ID")
TICKER_RE = re.compile(r"\(([A-Z][A-Z0-9.\-/]{0,9})\)")
ATYPE_RE = re.compile(r"\[([A-Z]{2})\]")
MONEY_RE = re.compile(r"\$\s?([\d,]+(?:\.\d+)?)")
TRAILING_MONEY_RE = re.compile(r"\$[\d,]+(?:\.\d+)?\s*$")
OWNER_NAMES = {"SP": "Spouse", "JT": "Joint", "DC": "Child", "": "Self"}


# ---------------------------------------------------------------- PDF parsing

def parse_amount(text: str) -> tuple[float | None, float | None]:
    vals = [float(v.replace(",", "")) for v in MONEY_RE.findall(text or "")]
    if not vals:
        return None, None
    if "over" in text.lower():
        return vals[0], None
    if len(vals) == 1:
        return vals[0], vals[0]
    return vals[0], vals[1]


def _amount_complete(amt: str) -> bool:
    a = amt.strip()
    return bool(a) and not a.endswith("-")


def parse_ptr_text(text: str) -> list[dict]:
    trades: list[dict] = []
    cur = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(HEADER_LINES):
            continue
        m = TX_RE.match(line) if "\x00" not in line else None
        if m and parse_date(m["d1"]) and parse_date(m["d2"]):
            cur = {"owner": m["owner"] or "", "asset": m["asset"].strip(), "type_code": m["type"],
                   "tx_date": parse_date(m["d1"]), "notified": parse_date(m["d2"]),
                   "amount_text": m["amt"].strip(), "_open": True}
            trades.append(cur)
            if ATYPE_RE.search(cur["asset"]) and _amount_complete(cur["amount_text"]):
                cur["_open"] = False
            continue
        if cur is None or not cur["_open"]:
            continue
        if "\x00" in line or line.startswith(FOOTER_PREFIXES):
            cur["_open"] = False
            continue
        if not _amount_complete(cur["amount_text"]):
            mm = TRAILING_MONEY_RE.search(line)
            if mm:
                cur["amount_text"] = f"{cur['amount_text']} {mm.group(0).strip()}"
                line = line[:mm.start()].strip()
        if line:
            cur["asset"] = f"{cur['asset']} {line}".strip()
        if ATYPE_RE.search(cur["asset"]) and _amount_complete(cur["amount_text"]):
            cur["_open"] = False

    out = []
    for t in trades:
        asset = t["asset"]
        tick = TICKER_RE.findall(asset)
        atype = ATYPE_RE.findall(asset)
        name = ATYPE_RE.sub("", TICKER_RE.sub("", asset))
        name = re.sub(r"\s+", " ", name).strip(" -")
        low, high = parse_amount(t["amount_text"])
        out.append({
            "owner": OWNER_NAMES.get(t["owner"], t["owner"]),
            "asset": name, "ticker": tick[-1].replace("/", ".") if tick else None,
            "asset_type": atype[-1] if atype else None,
            "type": TYPE_NAMES.get(t["type_code"], t["type_code"]),
            "tx_date": iso(t["tx_date"]), "notified": iso(t["notified"]),
            "amount_low": low, "amount_high": high, "amount_text": t["amount_text"],
        })
    return out


def parse_ptr_pdf(content: bytes) -> tuple[str, list[dict]]:
    with pdfplumber.open(io.BytesIO(content)) as pdf:
        text = "\n".join((p.extract_text() or "") for p in pdf.pages)
    if len(text.strip()) < 50:
        return "scanned", []
    trades = parse_ptr_text(text)
    if not trades and "Transaction" in text:
        return "unparsed", []
    return "ok", trades


# ---------------------------------------------------------------- index + people

def house_index(http: Http, year: int) -> list[dict]:
    r = http.get(INDEX_URL.format(year=year), allow_404=True)
    if r.status_code == 404:
        return []
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        name = next(n for n in z.namelist() if n.lower().endswith(".txt"))
        text = z.read(name).decode("utf-8-sig", errors="replace")
    rows = []
    for row in csv.DictReader(io.StringIO(text), delimiter="\t"):
        row = {k.strip(): (v or "").strip() for k, v in row.items() if k}
        if row.get("FilingType") != "P" or not row.get("DocID"):
            continue
        filed = parse_date(row.get("FilingDate"))
        rows.append({
            "doc_id": row["DocID"], "year": int(row.get("Year") or year),
            "first": row.get("First", ""), "last": row.get("Last", ""),
            "state_dst": row.get("StateDst", ""), "filed": iso(filed),
        })
    return rows


def load_legislators(http: Http) -> list[dict]:
    """Current members: chamber, state, district, party, names."""
    try:
        people = http.get(LEGISLATORS_URL).json()
    except (HttpError, ValueError) as e:
        log.warning("legislator list unavailable (%s); parties will be blank", e)
        return []
    out = []
    for p in people:
        term = p["terms"][-1]
        if term.get("type") in ("rep", "sen"):
            n = p["name"]
            out.append({
                "chamber": "House" if term["type"] == "rep" else "Senate",
                "state": term["state"], "district": int(term.get("district") or 0),
                "party": (term.get("party") or "")[:1], "last": n.get("last", ""),
                "first": n.get("first", ""), "nickname": n.get("nickname", ""),
                "name": n.get("official_full") or f"{n.get('first', '')} {n.get('last', '')}",
            })
    return out


def match_senator(legislators: list[dict], first: str, last: str) -> dict | None:
    cands = [p for p in legislators if p["chamber"] == "Senate" and _norm(p["last"]) == _norm(last)]
    if len(cands) > 1:
        f = _norm(first)
        cands = [p for p in cands if f and (_norm(p["first"]).startswith(f[:3]) or _norm(p["nickname"]).startswith(f[:3]))]
    return cands[0] if len(cands) == 1 else None


# ---------------------------------------------------------------- Senate (eFD)
# The Senate site requires accepting its terms on each visit: the data may not be
# used for commercial purposes, credit ratings or soliciting money. The owner of
# this dashboard confirmed it is for personal, non-commercial use.

SENATE = "https://efdsearch.senate.gov"
SENATE_CACHE_FILE = CACHE_DIR / "senate_ptrs.json"
SENATE_TYPES = {"Purchase": "Purchase", "Sale (Full)": "Sale", "Sale (Partial)": "Sale (partial)",
                "Sale": "Sale", "Exchange": "Exchange"}
SENATE_ASSET_TYPES = {"Stock": "ST", "Stock Option": "OP", "Corporate Bond": "CS", "Municipal Security": "GS",
                      "Mutual Fund": "MF", "Other Securities": "OT", "Cryptocurrency": "CT", "Non-Public Stock": "OT"}


def _cell(s: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s))).strip()


def parse_senate_ptr(page: str) -> list[dict]:
    body = re.search(r"<tbody>(.*?)</tbody>", page, re.S)
    if not body:
        return []
    out = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", body.group(1), re.S):
        cells = [_cell(td) for td in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
        if len(cells) < 8:
            continue
        _, tx_date, owner, ticker, asset, atype, ttype, amount = cells[:8]
        low, high = parse_amount(amount)
        ticker = ticker.strip().upper()
        out.append({
            "owner": owner or "Self", "asset": asset,
            "ticker": ticker.replace("/", ".") if re.match(r"^[A-Z][A-Z0-9./\-]{0,9}$", ticker) else None,
            "asset_type": SENATE_ASSET_TYPES.get(atype, "OT"),
            "type": SENATE_TYPES.get(ttype, ttype), "tx_date": iso(parse_date(tx_date)), "notified": None,
            "amount_low": low, "amount_high": high, "amount_text": amount,
        })
    return out


class SenateClient:
    def __init__(self):
        self.http = Http(BROWSER_USER_AGENT, min_interval=0.5)
        self.ready = False

    def _agree(self):
        r = self.http.get(f"{SENATE}/search/home/")
        tok = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', r.text)
        if not tok:
            raise HttpError("Senate eFD: agreement form not found")
        self.http.post(f"{SENATE}/search/home/", data={"prohibition_agreement": "1", "csrfmiddlewaretoken": tok[1]},
                       headers={"Referer": f"{SENATE}/search/home/"})
        self.ready = True

    def search_ptrs(self, since: dt.date) -> list[dict]:
        if not self.ready:
            self._agree()
        rows, start = [], 0
        while True:
            csrf = self.http.session.cookies.get("csrftoken", "")
            data = {"start": str(start), "length": "100", "report_types": "[11]", "filer_types": "[]",
                    "submitted_start_date": since.strftime("%m/%d/%Y 00:00:00"), "submitted_end_date": "",
                    "candidate_state": "", "senator_state": "", "office_id": "", "first_name": "",
                    "last_name": "", "csrfmiddlewaretoken": csrf}
            j = self.http.post(f"{SENATE}/search/report/data/", data=data,
                               headers={"Referer": f"{SENATE}/search/", "X-CSRFToken": csrf}).json()
            for first, last, office, link, filed in j.get("data", []):
                m = re.search(r'href="([^"]+)"', link)
                if not m:
                    continue
                rows.append({"first": first.strip(), "last": last.strip(), "office": office,
                             "path": m[1], "filed": iso(parse_date(filed)),
                             "doc_id": m[1].rstrip("/").rsplit("/", 1)[-1],
                             "paper": "/paper/" in m[1], "title": _cell(link)})
            start += 100
            if start >= int(j.get("recordsTotal", 0)) or not j.get("data"):
                return rows

    def report(self, path: str) -> str:
        r = self.http.get(f"{SENATE}{path}")
        if "prohibition_agreement" in r.text:          # session expired: agree again once
            self._agree()
            r = self.http.get(f"{SENATE}{path}")
        return r.text


def senate_trades(asof: dt.date, cutoff: dt.date) -> tuple[list[dict], list[dict]]:
    """Returns (index rows, cache) for Senate PTRs filed since cutoff."""
    client = SenateClient()
    index = client.search_ptrs(cutoff)
    cache = read_json(SENATE_CACHE_FILE, {}) or {}
    for r in index:
        meta = {"first": r["first"], "last": r["last"], "filed": r["filed"], "path": r["path"], "title": r["title"]}
        if cache.get(r["doc_id"], {}).get("v") == PARSER_VERSION:
            cache[r["doc_id"]].update(meta)
            continue
        if r["paper"]:
            cache[r["doc_id"]] = {"v": PARSER_VERSION, "status": "scanned", "trades": [], **meta}
            continue
        try:
            trades = parse_senate_ptr(client.report(r["path"]))
        except Exception as e:  # noqa: BLE001
            log.warning("Senate PTR %s failed: %s", r["doc_id"], e)
            continue
        cache[r["doc_id"]] = {"v": PARSER_VERSION, "status": "ok" if trades else "unparsed", "trades": trades, **meta}
    keep = {r["doc_id"] for r in index}
    cache = {k: v for k, v in cache.items() if k in keep}
    write_json(SENATE_CACHE_FILE, cache, indent=None)
    return index, cache


def _norm(s: str) -> str:
    return re.sub(r"[^a-z]", "", (s or "").lower())


def clean_name(first: str, last: str) -> str:
    words = [w for w in first.split() if w.rstrip(".").lower() not in ("dr", "hon", "mr", "mrs", "ms")]
    dedup = [w for i, w in enumerate(words) if i == 0 or w != words[i - 1]]
    return " ".join(dedup + [last]).strip()


def match_legislator(legislators: list[dict], state_dst: str, last: str) -> dict | None:
    """Match on state + district + last name; fall back to state + last name
    (districts get renumbered after redistricting)."""
    m = re.match(r"^([A-Z]{2})(\d{1,2})$", state_dst or "")
    if not m:
        return None
    state, dist, ln = m[1], int(m[2]), _norm(last)
    same_state = [p for p in legislators if p.get("chamber", "House") == "House"
                  and p["state"] == state and _norm(p["last"]) == ln]
    exact = [p for p in same_state if p["district"] == dist]
    if exact:
        return exact[0]
    return same_state[0] if len(same_state) == 1 else None


# ---------------------------------------------------------------- scoring

def midpoint(t: dict) -> float:
    lo, hi = t.get("amount_low") or 0, t.get("amount_high")
    return (lo + hi) / 2 if hi else lo


def score_member(trades: list[dict], prices: Prices, asof: dt.date) -> dict | None:
    rows = []
    for t in trades:
        start = parse_date(t["tx_date"])
        end = min(start + dt.timedelta(days=MAX_HOLD_DAYS), asof)
        if (end - start).days < MIN_HOLD_DAYS:
            continue
        r = prices.window_return(t["ticker"], start, end)
        b = prices.window_return("SPY", start, end)
        if not r or not b:
            continue
        rows.append((max(midpoint(t), 1.0), r[2], r[2] - b[2]))
    if len(rows) < MIN_SCORED:
        return None
    w = sum(x[0] for x in rows)
    return {
        "excess_return_pct": round(sum(x[0] * x[2] for x in rows) / w * 100, 1),
        "avg_return_pct": round(sum(x[0] * x[1] for x in rows) / w * 100, 1),
        "win_rate_pct": round(sum(1 for x in rows if x[2] > 0) / len(rows) * 100),
        "scored_trades": len(rows),
    }


def is_scorable(t: dict, since: dt.date) -> bool:
    return (t["type"] == "Purchase" and t.get("asset_type") == "ST" and t.get("ticker")
            and (parse_date(t["tx_date"]) or dt.date.min) >= since)


# ---------------------------------------------------------------- main

def run(previous: dict | None = None) -> dict:
    asof = today()
    http = Http(BROWSER_USER_AGENT, min_interval=0.25)
    errors: list[str] = []

    cache = read_json(CACHE_FILE, {}) or {}
    index = []
    cutoff = asof - dt.timedelta(days=HISTORY_DAYS)
    for year in range(cutoff.year, asof.year + 1):
        index += house_index(http, year)
    if not index:
        raise RuntimeError("House disclosure index returned no PTR filings")
    index = [r for r in index if r["filed"] and parse_date(r["filed"]) >= cutoff]

    # Download + parse filings we have not seen (or parsed with an older parser).
    todo = [r for r in index if cache.get(r["doc_id"], {}).get("v") != PARSER_VERSION]
    todo.sort(key=lambda r: r["filed"], reverse=True)
    if len(todo) > MAX_NEW_PDFS_PER_RUN:
        log.info("%d new filings; processing %d this run", len(todo), MAX_NEW_PDFS_PER_RUN)
        todo = todo[:MAX_NEW_PDFS_PER_RUN]
    for i, r in enumerate(todo, 1):
        url = PDF_URL.format(year=r["year"], doc=r["doc_id"])
        try:
            resp = http.get(url, allow_404=True)
            if resp.status_code == 404:
                status, trades = "missing", []
            else:
                status, trades = parse_ptr_pdf(resp.content)
        except Exception as e:  # noqa: BLE001 - one bad PDF must not stop the run
            log.warning("PTR %s failed: %s", r["doc_id"], e)
            continue  # not cached -> retried next run
        cache[r["doc_id"]] = {"v": PARSER_VERSION, "status": status, "trades": trades}
        if i % 50 == 0:
            log.info("parsed %d/%d PTRs", i, len(todo))
            write_json(CACHE_FILE, cache, indent=None)
    keep = {r["doc_id"] for r in index}
    cache = {k: v for k, v in cache.items() if k in keep}
    write_json(CACHE_FILE, cache, indent=None)

    legislators = load_legislators(http)
    all_trades = []
    stats = defaultdict(int)
    for r in index:
        c = cache.get(r["doc_id"])
        if not c:
            stats["pending"] += 1
            continue
        stats[c["status"]] += 1
        leg = match_legislator(legislators, r["state_dst"], r["last"])
        member = leg["name"] if leg else clean_name(r["first"], r["last"])
        party = leg["party"] if leg else None
        for t in c["trades"]:
            all_trades.append({**t, "member": member, "chamber": "House", "state_dst": r["state_dst"],
                               "party": party, "filed": r["filed"], "doc_id": r["doc_id"],
                               "url": PDF_URL.format(year=r["year"], doc=r["doc_id"])})
    stats["house_trades"] = len(all_trades)

    # Senate: isolated so an outage there never costs the House data.
    try:
        senate_trades(asof, cutoff)
    except Exception as e:  # noqa: BLE001
        log.exception("Senate fetch failed")
        errors.append(f"Senate site unavailable ({e}); using cached Senate filings")
    for doc_id, c in (read_json(SENATE_CACHE_FILE, {}) or {}).items():
        stats[f"senate_{c['status']}"] += 1
        leg = match_senator(legislators, c.get("first", ""), c.get("last", ""))
        member = leg["name"] if leg else f"{c.get('first', '')} {c.get('last', '')}".strip()
        for t in c["trades"]:
            all_trades.append({**t, "member": member, "chamber": "Senate",
                               "state_dst": leg["state"] if leg else "", "party": leg["party"] if leg else None,
                               "filed": c.get("filed"), "doc_id": doc_id, "url": f"{SENATE}{c.get('path', '')}"})
    all_trades = dedupe_amendments(all_trades)
    stats["trades"] = len(all_trades)

    by_member: dict[str, list[dict]] = defaultdict(list)
    for t in all_trades:
        by_member[f"{t['member']}|{t['chamber']}|{t['state_dst']}"].append(t)

    since = asof - dt.timedelta(days=WINDOW_DAYS)
    prices = Prices()
    board = []
    for key, trades in by_member.items():
        cand = [t for t in trades if is_scorable(t, since)]
        if len(cand) < MIN_SCORED:
            continue
        s = score_member(cand, prices, asof)
        if not s:
            continue
        trades_sorted = sorted(trades, key=lambda t: (t["tx_date"] or "", t["filed"] or ""), reverse=True)
        recent_window = [t for t in trades if (parse_date(t["tx_date"]) or dt.date.min) >= since]
        board.append({
            "member": trades[0]["member"], "chamber": trades[0]["chamber"], "state_dst": trades[0]["state_dst"],
            "party": trades[0]["party"], **s,
            "total_trades": len(recent_window),
            "est_volume": round(sum(midpoint(t) for t in recent_window)),
            "last_trade": trades_sorted[0]["tx_date"],
            "recent_trades": [_slim(t) for t in trades_sorted[:12]],
        })
    board.sort(key=lambda b: b["excess_return_pct"], reverse=True)
    qualified = len(board)

    leaderboard_stale = False
    if prices.lookups >= 20 and prices.failures / prices.lookups > 0.5:
        errors.append(f"price data unavailable for {prices.failures}/{prices.lookups} tickers; kept previous leaderboard")
        leaderboard_stale = True
        board = (previous or {}).get("leaderboard", [])
    else:
        board = board[:TOP_N]
        for i, b in enumerate(board, 1):
            b["rank"] = i

    latest = sorted(all_trades, key=lambda t: (t["filed"] or "", t["tx_date"] or ""), reverse=True)[:75]
    return {
        "actions": congress_actions(all_trades, asof),
        "generated_at": iso(utcnow()), "asof": iso(asof),
        "method": {"window_days": WINDOW_DAYS, "min_hold_days": MIN_HOLD_DAYS,
                   "max_hold_days": MAX_HOLD_DAYS, "min_scored": MIN_SCORED, "benchmark": "SPY"},
        "leaderboard": board, "leaderboard_stale": leaderboard_stale,
        "qualified_members": qualified,
        "latest_trades": [_slim(t, with_member=True) for t in latest],
        "stats": dict(stats), "price_lookups": prices.lookups, "price_failures": prices.failures,
        "errors": errors, "requests": http.request_count,
    }


def congress_actions(trades: list[dict], asof: dt.date) -> list[dict]:
    """Stock buys/sells for the overlap view and the backtest. 'known' is the filing
    date: the first day anyone outside Congress could have acted on the trade."""
    since = asof - dt.timedelta(days=HISTORY_DAYS)
    out = []
    for t in trades:
        d = parse_date(t.get("tx_date"))
        if t.get("asset_type") != "ST" or not t.get("ticker") or not d or d < since:
            continue
        if t["type"] == "Purchase":
            direction = "buy"
        elif (t["type"] or "").startswith("Sale"):
            direction = "sell"
        else:
            continue
        seat = f"Sen. {t['state_dst']}" if t["chamber"] == "Senate" else t["state_dst"]
        out.append({
            "g": "congress", "id": f"congress:{t['member']}|{t['chamber']}", "who": t["member"],
            "sub": f"{t.get('party') or '–'} · {seat}", "ticker": t["ticker"], "name": t["asset"],
            "dir": direction, "start": t["tx_date"], "end": t["tx_date"], "value": round(midpoint(t)),
            "detail": f"{t['type']} {t['amount_text']}" + (f" ({t['owner']})" if t.get("owner") not in (None, "", "Self") else ""),
            "url": t["url"], "known": t.get("filed") or t["tx_date"],
        })
    return out


def dedupe_amendments(trades: list[dict]) -> list[dict]:
    """Amended reports repeat the original's rows. Drop a trade identical to one
    from a *different* filing by the same member (identical rows in one filing are kept)."""
    first_doc: dict[tuple, str] = {}
    out = []
    for t in sorted(trades, key=lambda t: t.get("filed") or ""):
        key = (t["member"], t["chamber"], t["tx_date"], t["ticker"] or t["asset"], t["type"], t["amount_text"], t["owner"])
        doc = first_doc.setdefault(key, t["doc_id"])
        if doc != t["doc_id"]:
            continue
        out.append(t)
    return out


def _slim(t: dict, with_member: bool = False) -> dict:
    keys = ["tx_date", "filed", "type", "ticker", "asset", "asset_type", "owner", "amount_text",
            "amount_low", "amount_high", "url"]
    if with_member:
        keys = ["member", "chamber", "state_dst", "party"] + keys
    return {k: t.get(k) for k in keys}


if __name__ == "__main__":
    import json
    from common import setup_logging
    setup_logging()
    print(json.dumps(run(), indent=1)[:5000])
