"""Historical buy actions for the backtest, beyond what the daily sources keep.

- Insiders: the SEC's quarterly "Insider Transactions Data Sets" (every Form 4 in
  one set of tables per quarter). Completed quarters never change, so each is
  downloaded once and cached. The current quarter comes from the daily Form 4 files.
- Hedge funds: every 13F quarter back to the start of the backtest (holdings are
  cached per filing in data/cache/13f).
- Congress: the daily source already keeps ~2 years (fetch_congress.HISTORY_DAYS).
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import logging
import re
import zipfile

import fetch_13f
import fetch_insiders
from common import CACHE_DIR, CONFIG_DIR, Http, read_json, sec_http, write_json
from tickers import TickerMap

log = logging.getLogger("history")

HIST_DIR = CACHE_DIR / "history"
BULK_PAGE = "https://www.sec.gov/data-research/sec-markets-data/insider-transactions-data-sets"
BULK_LINK = re.compile(r'href="([^"]*?(\d{4}q[1-4])_form345\.zip)"')


def quarter_key(d: dt.date) -> str:
    return f"{d.year}q{(d.month - 1) // 3 + 1}"


def quarter_bounds(key: str) -> tuple[dt.date, dt.date]:
    y, q = int(key[:4]), int(key[-1])
    start = dt.date(y, 3 * q - 2, 1)
    end = (dt.date(y + (q == 4), 1 if q == 4 else 3 * q + 1, 1) - dt.timedelta(days=1))
    return start, end


def _date(s: str) -> str | None:
    try:
        return dt.datetime.strptime(s.strip(), "%d-%b-%Y").date().isoformat()
    except ValueError:
        return None


def _role(relationship: str, title: str) -> tuple[str, bool]:
    rel = set(relationship.split(","))
    if "Officer" in rel:
        return (title or "Officer") + (" & Director" if "Director" in rel and "director" not in title.lower() else ""), True
    if "Director" in rel:
        return "Director", True
    if "TenPercentOwner" in rel:
        return "10% Owner", False
    return "Other", False


def parse_bulk_quarter(content: bytes) -> list[dict]:
    """Open-market purchases (code P) from one quarterly Form 3/4/5 dataset, as
    trade dicts shaped like fetch_insiders.parse_form4 output."""
    z = zipfile.ZipFile(io.BytesIO(content))

    def rows(name):
        with z.open(name) as f:
            yield from csv.DictReader(io.TextIOWrapper(f, encoding="utf-8", errors="replace"), delimiter="\t")

    subs = {}
    for r in rows("SUBMISSION.tsv"):
        if r["DOCUMENT_TYPE"] != "4":
            continue
        ticker = (r["ISSUERTRADINGSYMBOL"] or "").strip().upper()
        subs[r["ACCESSION_NUMBER"]] = {
            "filed": _date(r["FILING_DATE"]), "issuer_cik": r["ISSUERCIK"].lstrip("0"),
            "issuer": r["ISSUERNAME"], "plan": r["AFF10B5ONE"].strip().lower() in ("1", "true"),
            "ticker": ticker if fetch_insiders.TICKER_OK.match(ticker) and ticker not in fetch_insiders.NO_TICKER else None,
        }
    owners: dict[str, dict] = {}
    co: dict[str, int] = {}
    for r in rows("REPORTINGOWNER.tsv"):
        acc = r["ACCESSION_NUMBER"]
        if acc not in subs:
            continue
        co[acc] = co.get(acc, 0) + 1
        if acc not in owners:
            role, is_exec = _role(r["RPTOWNER_RELATIONSHIP"], r["RPTOWNER_TITLE"] or "")
            owners[acc] = {"owner_cik": r["RPTOWNERCIK"].lstrip("0"), "owner": r["RPTOWNERNAME"],
                           "role": role, "is_exec": is_exec}
    out = []
    for r in rows("NONDERIV_TRANS.tsv"):
        acc = r["ACCESSION_NUMBER"]
        s = subs.get(acc)
        if not s or r["TRANS_CODE"] != "P" or r["TRANS_ACQUIRED_DISP_CD"] not in ("A", ""):
            continue
        try:
            shares, price = float(r["TRANS_SHARES"] or 0), float(r["TRANS_PRICEPERSHARE"] or 0)
        except ValueError:
            continue
        tx_date = _date(r["TRANS_DATE"])
        if shares <= 0 or price <= 0 or not tx_date or acc not in owners:
            continue
        out.append({"dir": "buy", "accession": acc, "filed": s["filed"], "issuer_cik": s["issuer_cik"],
                    "issuer": s["issuer"], "ticker": s["ticker"], **owners[acc],
                    "co_filers": co.get(acc, 1) - 1, "tx_date": tx_date, "shares": shares,
                    "price": round(price, 4), "value": round(shares * price, 2), "plan_10b5_1": s["plan"]})
    return out


def bulk_links(http: Http) -> dict[str, str]:
    page = http.get(BULK_PAGE).text
    return {q: ("https://www.sec.gov" + href if href.startswith("/") else href)
            for href, q in BULK_LINK.findall(page)}


def insider_history(http: Http, since: dt.date, until: dt.date) -> list[dict]:
    """Buy actions from bulk quarters overlapping [since, until), cached per quarter."""
    wanted, d = [], since
    while d < until:
        wanted.append(quarter_key(d))
        d = quarter_bounds(wanted[-1])[1] + dt.timedelta(days=1)
    links = None
    actions = []
    for q in wanted:
        path = HIST_DIR / f"insiders_{q}.json"
        acts = read_json(path)
        if acts is None:
            links = links if links is not None else bulk_links(http)
            if q not in links:
                log.info("insider dataset %s not published yet", q)
                continue
            log.info("downloading insider dataset %s", q)
            trades = parse_bulk_quarter(http.get(links[q]).content)
            acts = [compact(a) for a in fetch_insiders.insider_actions(trades)]
            write_json(path, acts, indent=None)
        actions += acts
    return actions


def compact(a: dict) -> dict:
    """Backtest needs fewer fields than the overlap tab; keep history files small."""
    return {k: a[k] for k in ("g", "id", "who", "sub", "ticker", "name", "dir", "start", "end", "value", "known")}


def fund_history(http: Http, since: dt.date) -> list[dict]:
    tickers = TickerMap()
    out = []
    for cfg in read_json(CONFIG_DIR / "funds.json")["funds"]:
        try:
            out += [compact(a) for a in fetch_13f.fund_history_actions(http, tickers, cfg, since)]
        except Exception as e:  # noqa: BLE001 - one fund's history must not sink the backtest
            log.warning("13F history for %s failed: %s", cfg["firm"], e)
    tickers.save()
    return out


def load_all(since: dt.date, until: dt.date, http: Http | None = None) -> tuple[list[dict], dict]:
    """All buy-side actions since `since`, with notes on coverage."""
    http = http or sec_http()
    def buys(name):   # older cache files may predate the 'known' field: fall back to the trade date
        return [{**a, "known": a.get("known") or a["start"]}
                for a in read_json(CACHE_DIR / name, []) or [] if a["dir"] == "buy"]
    congress = buys("actions_congress.json")
    live_ins = buys("actions_insiders.json")
    live_from = min((a["known"] for a in live_ins), default=until.isoformat())
    bulk = [a for a in insider_history(http, since, dt.date.fromisoformat(live_from))
            if a["dir"] == "buy" and a["known"] < live_from]
    funds = [a for a in fund_history(http, since) if a["dir"] == "buy"]
    coverage = {
        "congress_from": min((a["known"] for a in congress), default=None),
        "insiders_from": min((a["known"] for a in bulk + live_ins), default=None),
        "funds_from": min((a["known"] for a in funds), default=None),
        "counts": {"fund": len(funds), "congress": len(congress), "insider": len(bulk) + len(live_ins)},
    }
    return funds + congress + bulk + [compact(a) for a in live_ins], coverage
