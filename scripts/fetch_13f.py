"""Hedge-fund holdings from SEC Form 13F-HR: latest quarter vs the one before."""
from __future__ import annotations

import datetime as dt
import logging
import re
import xml.etree.ElementTree as ET
from collections import defaultdict

from common import CACHE_DIR, CONFIG_DIR, Http, iso, parse_date, read_json, sec_http, today, utcnow, write_json
from tickers import TickerMap

log = logging.getLogger("13f")

FORMS = {"13F-HR", "13F-HR/A"}
STALE_AFTER_DAYS = 200          # a 13F is due 45 days after each quarter end
MIN_MOVE_PCT = 1.0              # ignore share-count changes smaller than this
TOP_N = 10
MOVES_N = 12
OVERLAP_MIN_PCT = 10.0          # adds/trims smaller than this are not counted as a buy/sell signal
NON_COMPANY_TYPES = {"Mutual Fund", "ETP", "Open-End Fund", "Closed-End Fund", "Unit", "Warrant",
                     "Right", "Option", "Index"}
FUND_NAME_RE = re.compile(r"\b(ETF|SPDR|ISHARES|SELECT SECTOR|PROSHARES|DIREXION|INVESCO QQQ|VANECK|INDEX F(UN)?DS?)\b", re.I)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _children(el):
    return {_local(c.tag): c for c in el}


def _text(el, name, default=""):
    for c in el.iter():
        if _local(c.tag) == name:
            return (c.text or "").strip()
    return default


# ---------------------------------------------------------------- parsing

def parse_info_table(xml_bytes: bytes, value_multiplier: int = 1) -> list[dict]:
    root = ET.fromstring(xml_bytes)
    rows = []
    for it in root.iter():
        if _local(it.tag) != "infoTable":
            continue
        ch = _children(it)
        sh = ch.get("shrsOrPrnAmt")
        shares = float(_text(sh, "sshPrnamt") or 0) if sh is not None else 0.0
        rows.append({
            "issuer": (ch["nameOfIssuer"].text or "").strip() if "nameOfIssuer" in ch else "",
            "title": (ch["titleOfClass"].text or "").strip() if "titleOfClass" in ch else "",
            "cusip": ((ch["cusip"].text or "").strip().upper() if "cusip" in ch else ""),
            "value": float((ch["value"].text or "0").replace(",", "")) * value_multiplier if "value" in ch else 0.0,
            "shares": shares,
            "sh_type": _text(sh, "sshPrnamtType") if sh is not None else "",
            "put_call": ((ch["putCall"].text or "").strip().title() if "putCall" in ch else ""),
        })
    return rows


def aggregate(rows: list[dict]) -> dict[tuple, dict]:
    """Funds report one row per sub-manager; merge rows of the same security."""
    out: dict[tuple, dict] = {}
    for r in rows:
        key = (r["cusip"], r["put_call"])
        if key in out:
            out[key]["value"] += r["value"]
            out[key]["shares"] += r["shares"]
        else:
            out[key] = dict(r)
    return out


def compare(cur: dict[tuple, dict], prev: dict[tuple, dict]) -> list[dict]:
    moves = []
    for key in set(cur) | set(prev):
        c, p = cur.get(key), prev.get(key)
        before = p["shares"] if p else 0.0
        after = c["shares"] if c else 0.0
        if before == after:
            continue
        ref = c or p
        price = ref["value"] / ref["shares"] if ref["shares"] else 0.0
        if p and c:
            pct = (after - before) / before * 100 if before else None
            if pct is not None and abs(pct) < MIN_MOVE_PCT:
                continue
            action = "Added" if after > before else "Reduced"
        elif c:
            action, pct = "New", None
        else:
            action, pct = "Sold out", -100.0
        moves.append({
            "action": action, "cusip": key[0], "put_call": key[1],
            "issuer": ref["issuer"], "title": ref["title"], "sh_type": ref.get("sh_type", ""),
            "shares_before": before, "shares_after": after,
            "share_change_pct": None if pct is None else round(pct, 1),
            "est_value_change": round((after - before) * price),
            "value_after": round(c["value"]) if c else 0,
            "value_before": round(p["value"]) if p else 0,
        })
    moves.sort(key=lambda m: abs(m["est_value_change"]), reverse=True)
    return moves


# ---------------------------------------------------------------- EDGAR access

def list_filings(http: Http, cik: int, min_periods: int = 2) -> tuple[str, list[dict]]:
    sub = http.get(f"https://data.sec.gov/submissions/CIK{cik:010d}.json").json()
    blocks = [sub["filings"]["recent"]]
    out = []

    def collect(b):
        for i, form in enumerate(b["form"]):
            if form in FORMS:
                out.append({"form": form, "accession": b["accessionNumber"][i],
                            "filed": b["filingDate"][i], "period": b["reportDate"][i]})
    collect(blocks[0])
    # Older filings live in extra pages; only needed if "recent" lacks enough periods.
    if len({f["period"] for f in out}) < min_periods:
        for extra in sub["filings"].get("files", []):
            collect(http.get(f"https://data.sec.gov/submissions/{extra['name']}").json())
            if len({f["period"] for f in out}) >= min_periods:
                break
    return sub.get("name", ""), out


def _filing_base(cik: int, accession: str) -> str:
    return f"https://www.sec.gov/Archives/edgar/data/{cik}/{accession.replace('-', '')}"


def fetch_holdings(http: Http, cik: int, filing: dict) -> list[dict]:
    base = _filing_base(cik, filing["accession"])
    items = http.get(f"{base}/index.json").json()["directory"]["item"]
    xmls = [i for i in items if i["name"].lower().endswith(".xml") and i["name"].lower() != "primary_doc.xml"]
    if not xmls:
        return []
    xmls.sort(key=lambda i: int(i.get("size") or 0), reverse=True)
    rows = parse_info_table(http.get(f"{base}/{xmls[0]['name']}").content)
    if filing["filed"] < "2023-01-03" or reports_in_thousands(rows):
        for r in rows:
            r["value"] *= 1000
    return rows


def reports_in_thousands(rows: list[dict]) -> bool:
    """Values must be in dollars since 2023, but some filers still report $1000s.

    Detect it from the implied share price: in dollars the median stock price is
    tens of dollars; in thousands it is a few cents.
    """
    px = sorted(r["value"] / r["shares"] for r in rows
                if r["shares"] > 0 and r["sh_type"] == "SH" and not r["put_call"])
    return bool(px) and px[len(px) // 2] < 1.0


def amendment_type(http: Http, cik: int, accession: str) -> str:
    xml = http.get(f"{_filing_base(cik, accession)}/primary_doc.xml").content
    return _text(ET.fromstring(xml), "amendmentType").upper()


HOLDINGS_CACHE = CACHE_DIR / "13f"


def cached_holdings(http: Http, cik: int, filings: list[dict]) -> dict[tuple, dict]:
    """holdings_for_period with an on-disk cache: filed 13Fs never change, so each
    set of filings for a period is downloaded once."""
    key = "_".join(sorted(f["accession"] for f in filings))
    path = HOLDINGS_CACHE / f"{cik}_{key[-60:]}.json"
    rows = read_json(path)
    if rows is None:
        rows = list(holdings_for_period(http, cik, filings).values())
        write_json(path, rows, indent=None)
    return {(r["cusip"], r["put_call"]): r for r in rows}


def holdings_for_period(http: Http, cik: int, filings: list[dict]) -> dict[tuple, dict]:
    """Original 13F-HR plus any amendments (restatements replace, new-holdings add)."""
    filings = sorted(filings, key=lambda f: (f["filed"], f["accession"]))
    originals = [f for f in filings if f["form"] == "13F-HR"]
    holdings: dict[tuple, dict] = aggregate(fetch_holdings(http, cik, originals[-1])) if originals else {}
    for f in filings:
        if f["form"] != "13F-HR/A" or (originals and f["filed"] < originals[-1]["filed"]):
            continue
        try:
            kind = amendment_type(http, cik, f["accession"])
        except Exception as e:  # noqa: BLE001 - an unreadable amendment should not sink the fund
            log.warning("skip amendment %s: %s", f["accession"], e)
            continue
        rows = aggregate(fetch_holdings(http, cik, f))
        if "RESTATEMENT" in kind:
            holdings = rows
        elif "NEW HOLDINGS" in kind:
            for k, v in rows.items():
                if k in holdings:
                    holdings[k]["value"] += v["value"]
                    holdings[k]["shares"] += v["shares"]
                else:
                    holdings[k] = v
    return holdings


# ---------------------------------------------------------------- build

def build_fund(http: Http, tickers: TickerMap, cfg: dict) -> dict:
    cik = int(cfg["cik"])
    name, filings = list_filings(http, cik)
    by_period: dict[str, list[dict]] = defaultdict(list)
    for f in filings:
        by_period[f["period"]].append(f)
    periods = sorted(by_period, reverse=True)
    if not periods:
        raise ValueError(f"no 13F-HR filings for CIK {cik}")
    cur_p = periods[0]
    prev_p = periods[1] if len(periods) > 1 else None
    cur = cached_holdings(http, cik, by_period[cur_p])
    prev = cached_holdings(http, cik, by_period[prev_p]) if prev_p else {}
    total = sum(h["value"] for h in cur.values())
    prev_total = sum(h["value"] for h in prev.values())

    top = sorted(cur.values(), key=lambda h: h["value"], reverse=True)[:TOP_N]
    moves = compare(cur, prev) if prev else []
    signal_moves = [m for m in moves if is_signal(m)]
    tickers.resolve([h["cusip"] for h in top] + [m["cusip"] for m in moves[:MOVES_N]]
                    + [m["cusip"] for m in signal_moves])

    counts = defaultdict(int)
    for m in moves:
        counts[m["action"]] += 1
    filed = max(f["filed"] for f in by_period[cur_p])
    period_date = parse_date(cur_p)
    move_by_key = {(m["cusip"], m["put_call"]): m for m in moves}

    def holding_out(h):
        m = move_by_key.get((h["cusip"], h["put_call"]))
        return {
            "issuer": h["issuer"], "ticker": tickers.get(h["cusip"]), "cusip": h["cusip"],
            "put_call": h["put_call"], "value": round(h["value"]), "shares": h["shares"],
            "weight": round(h["value"] / total * 100, 2) if total else 0,
            "change": m["action"] if m else "Unchanged",
            "share_change_pct": m["share_change_pct"] if m else 0,
        }

    def move_out(m):
        return {**m, "ticker": tickers.get(m["cusip"]),
                "weight_after": round(m["value_after"] / total * 100, 2) if total else 0,
                "weight_before": round(m["value_before"] / prev_total * 100, 2) if prev_total else 0}

    actions = fund_actions(cfg, cik, cur_p, signal_moves, tickers, filed)
    return {
        "_actions": actions,
        "cik": cik, "manager": cfg["manager"], "firm": cfg["firm"], "note": cfg.get("note", ""),
        "filer_name": name, "period": cur_p, "prev_period": prev_p, "filed": filed,
        "stale": bool(period_date and (today() - period_date).days > STALE_AFTER_DAYS),
        "total_value": round(total), "prev_total_value": round(prev_total), "positions": len(cur),
        "counts": {"new": counts["New"], "added": counts["Added"], "reduced": counts["Reduced"],
                   "sold_out": counts["Sold out"]},
        "top_holdings": [holding_out(h) for h in top],
        "moves": [move_out(m) for m in moves[:MOVES_N]],
        "edgar_url": f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={cik}&type=13F-HR",
    }


def is_signal(m: dict) -> bool:
    if m["put_call"] or m.get("sh_type") == "PRN" or FUND_NAME_RE.search(m["issuer"]):
        return False
    if m["action"] in ("Added", "Reduced"):
        return abs(m["share_change_pct"] or 0) >= OVERLAP_MIN_PCT
    return True


def quarter_start(period_end: dt.date) -> dt.date:
    m = period_end.month - 2
    return dt.date(period_end.year, m, 1) if m >= 1 else dt.date(period_end.year - 1, m + 12, 1)


def fund_actions(cfg: dict, cik: int, period: str, moves: list[dict], tickers: TickerMap,
                 filed: str) -> list[dict]:
    """Buy/sell actions for the overlap view and backtest. A 13F only says the change
    happened sometime in the quarter, so each action spans the whole quarter; it
    became public ('known') on the filing date."""
    end = parse_date(period)
    start = quarter_start(end)
    out = []
    for m in moves:
        t = tickers.get(m["cusip"])
        if not t or tickers.security_type(m["cusip"]) in NON_COMPANY_TYPES:
            continue
        pct = "" if m["share_change_pct"] is None or m["action"] == "Sold out" else f" {m['share_change_pct']:+.0f}%"
        out.append({
            "g": "fund", "id": f"fund:{cik}", "who": cfg["manager"], "sub": cfg["firm"],
            "ticker": t, "name": m["issuer"], "dir": "buy" if m["action"] in ("New", "Added") else "sell",
            "start": iso(start), "end": iso(end), "value": abs(m["est_value_change"]),
            "detail": f"{m['action']}{pct} in Q{(end.month - 1) // 3 + 1} {end.year}",
            "url": f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={cik}&type=13F-HR",
            "known": filed,
        })
    return out


def fund_history_actions(http: Http, tickers: TickerMap, cfg: dict, since: dt.date) -> list[dict]:
    """Quarter-by-quarter actions for one fund back to `since` (for the backtest)."""
    cik = int(cfg["cik"])
    need = max(3, (today() - since).days // 91 + 3)
    _, filings = list_filings(http, cik, min_periods=need)
    by_period: dict[str, list[dict]] = defaultdict(list)
    for f in filings:
        by_period[f["period"]].append(f)
    periods = sorted(p for p in by_period if parse_date(p) and parse_date(p) >= since - dt.timedelta(days=100))
    out = []
    for prev_p, cur_p in zip(periods, periods[1:]):
        cur = cached_holdings(http, cik, by_period[cur_p])
        prev = cached_holdings(http, cik, by_period[prev_p])
        moves = [m for m in compare(cur, prev) if is_signal(m)]
        tickers.resolve([m["cusip"] for m in moves])
        filed = max(f["filed"] for f in by_period[cur_p])
        out += fund_actions(cfg, cik, cur_p, moves, tickers, filed)
    return out


def run(previous: dict | None = None) -> dict:
    cfg = read_json(CONFIG_DIR / "funds.json")["funds"]
    http = sec_http()
    tickers = TickerMap()
    prev_by_cik = {f["cik"]: f for f in (previous or {}).get("funds", [])}
    prev_actions = read_json(CACHE_DIR / "actions_funds.json", []) or []
    funds, errors, actions = [], [], []
    for rank, c in enumerate(cfg, 1):
        try:
            f = build_fund(http, tickers, c)
        except Exception as e:  # noqa: BLE001 - keep last good copy of this fund
            log.exception("fund %s failed", c["firm"])
            errors.append(f"{c['firm']}: {e}")
            actions += [a for a in prev_actions if a["id"] == f"fund:{int(c['cik'])}"]
            f = prev_by_cik.get(int(c["cik"]))
            if not f:
                continue
            f = {**f, "fetch_error": str(e)}
        actions += f.pop("_actions", [])
        f["rank"] = rank
        funds.append(f)
        log.info("13F %-28s period=%s positions=%s moves=%s", c["firm"], f["period"], f["positions"], len(f["moves"]))
    tickers.save()
    if len(funds) < max(1, len(cfg) // 2):
        raise RuntimeError(f"only {len(funds)}/{len(cfg)} funds available: {errors}")
    return {"generated_at": iso(utcnow()), "funds": funds, "errors": errors,
            "requests": http.request_count, "actions": actions}


if __name__ == "__main__":
    import json
    from common import setup_logging
    setup_logging()
    print(json.dumps(run(), indent=1)[:4000])
