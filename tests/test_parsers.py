"""Offline parser tests against real (public) filing samples. Run: python -m pytest -q"""
import datetime as dt
import sys
from pathlib import Path

HERE = Path(__file__).parent
FIX = HERE / "fixtures"
sys.path.insert(0, str(HERE.parent / "scripts"))

import fetch_13f  # noqa: E402
import fetch_congress as fc  # noqa: E402
import fetch_insiders as fi  # noqa: E402
from prices import Prices, yahoo_symbol  # noqa: E402


# ---------------------------------------------------------------- House PTRs

def test_house_pdf_multi_page():
    status, trades = fc.parse_ptr_pdf((FIX / "house_ptr_multi_page.pdf").read_bytes())
    assert status == "ok"
    assert len(trades) == 16
    t = trades[1]
    assert (t["ticker"], t["asset_type"], t["type"], t["owner"]) == ("AAPL", "ST", "Purchase", "Joint")
    assert (t["amount_low"], t["amount_high"]) == (15001, 50000)
    assert t["tx_date"] == "2025-02-07"
    # row split across a page break: "Exxon Mobil Corporation Common" + header + "Stock (XOM) [ST] $50,000"
    xom = next(x for x in trades if x["ticker"] == "XOM")
    assert xom["asset"] == "Exxon Mobil Corporation Common Stock"
    assert xom["amount_high"] == 50000
    assert all(x["asset_type"] for x in trades)


def test_house_text_with_descriptions():
    trades = fc.parse_ptr_text((FIX / "house_ptr_20034201.txt").read_text())
    assert len(trades) == 9
    assert [t["ticker"] for t in trades[:4]] == ["AMZN", "AAPL", "T", "BRK.B"]
    assert all(t["type"] == "Sale (partial)" for t in trades)


def test_house_text_account_number_and_spouse():
    trades = fc.parse_ptr_text((FIX / "house_ptr_20034224.txt").read_text())
    assert len(trades) == 1 and trades[0]["type"] == "Purchase"
    assert not trades[0]["asset"].startswith("2000")
    sp = fc.parse_ptr_text((FIX / "house_ptr_20034945.txt").read_text())
    assert sp[0]["owner"] == "Spouse" and sp[0]["ticker"] == "INTU" and sp[0]["amount_high"] == 50000


def test_member_matching():
    legs = [{"state": "GA", "district": 7, "party": "R", "last": "McCormick", "name": "Richard McCormick"},
            {"state": "FL", "district": 18, "party": "R", "last": "Franklin", "name": "Scott Franklin"},
            {"state": "TX", "district": 1, "party": "R", "last": "Smith", "name": "A Smith"},
            {"state": "TX", "district": 2, "party": "D", "last": "Smith", "name": "B Smith"}]
    assert fc.match_legislator(legs, "FL18", "Franklin")["name"] == "Scott Franklin"
    assert fc.match_legislator(legs, "GA06", "McCormick")["party"] == "R"   # redistricted
    assert fc.match_legislator(legs, "TX03", "Smith") is None               # ambiguous
    assert fc.clean_name("Scott Scott", "Franklin") == "Scott Franklin"
    assert fc.clean_name("Richard Dean Dr", "McCormick") == "Richard Dean McCormick"


def test_senate_ptr_html():
    trades = fc.parse_senate_ptr((FIX / "senate_ptr.html").read_text())
    assert len(trades) >= 3
    t = trades[0]
    assert (t["ticker"], t["asset_type"], t["type"], t["owner"]) == ("NVDA", "ST", "Purchase", "Self")
    assert (t["amount_low"], t["amount_high"]) == (1001, 15000) and t["tx_date"] == "2026-11-05"


def test_amendment_dedupe():
    base = {"member": "A", "chamber": "Senate", "tx_date": "2026-11-05", "ticker": "NVDA", "asset": "",
            "type": "Purchase", "amount_text": "$1,001 - $15,000", "owner": "Self"}
    trades = [{**base, "doc_id": "orig", "filed": "2026-11-10"}, {**base, "doc_id": "orig", "filed": "2026-11-10"},
              {**base, "doc_id": "amend", "filed": "2026-11-20"}]
    out = fc.dedupe_amendments(trades)
    assert len(out) == 2 and {t["doc_id"] for t in out} == {"orig"}


def test_amounts():
    assert fc.parse_amount("$1,001 - $15,000") == (1001, 15000)
    assert fc.parse_amount("Over $50,000,000") == (50000000, None)
    assert fc.parse_amount("$2,722.50") == (2722.5, 2722.5)
    assert fc.midpoint({"amount_low": 1001, "amount_high": 15000}) == 8000.5


# ---------------------------------------------------------------- 13F

def test_info_table_units_detection():
    rows = fetch_13f.parse_info_table((FIX / "info_table_thousands.xml").read_bytes())
    assert len(rows) == 3 and rows[0]["cusip"] == "023135106"
    assert fetch_13f.reports_in_thousands(rows)


def test_compare_moves():
    def h(cusip, shares, value):
        return {("%s" % cusip, ""): {"cusip": cusip, "put_call": "", "issuer": cusip, "title": "COM",
                                       "shares": shares, "value": value}}
    prev = {**h("A", 100, 1000), **h("B", 100, 1000), **h("C", 100, 1000)}
    cur = {**h("A", 200, 2400), **h("C", 100.5, 1100), **h("D", 50, 500)}
    moves = {m["cusip"]: m for m in fetch_13f.compare(cur, prev)}
    assert moves["A"]["action"] == "Added" and moves["A"]["share_change_pct"] == 100.0
    assert moves["B"]["action"] == "Sold out"
    assert moves["D"]["action"] == "New"
    assert "C" not in moves  # <1% change is noise


# ---------------------------------------------------------------- Form 4

def test_form4_purchase_only():
    rows = fi.parse_form4((FIX / "form4_sample.xml").read_text(), "0000000000-26-000001", "2026-11-21")
    assert len(rows) == 1
    r = rows[0]
    assert r["ticker"] == "EXMP" and r["value"] == 255000 and r["is_exec"]
    assert r["role"].startswith("Chief Executive Officer")
    assert r["issuer_cik"] == "12345" and not r["plan_10b5_1"]


def test_form_index_dedupes_by_accession():
    text = (FIX / "form_idx_head.txt").read_text()
    paths = fi.parse_index(text)
    accs = [p.rsplit("/", 1)[-1] for p in paths]
    assert len(accs) == len(set(accs)) and paths


def test_aggregate_and_clusters():
    base = {"issuer": "X", "issuer_cik": "1", "ticker": "X", "role": "Director", "is_exec": True,
            "co_filers": 0, "plan_10b5_1": False, "owned_after": None, "accession": "0000000000-26-000001"}
    today = dt.date(2026, 11, 29)
    ps = [{**base, "owner": f"P{i}", "owner_cik": str(i), "tx_date": "2026-11-20", "shares": 1000, "price": 20, "value": 20000}
          for i in range(3)]
    ps.append({**base, "owner": "Plan", "owner_cik": "9", "tx_date": "2026-11-20", "shares": 1e6, "price": 1,
               "value": 1e6, "plan_10b5_1": True})
    # two affiliated fund entities reporting the same purchase -> one row
    ps += [{**base, "owner": f"Fund {i}", "owner_cik": f"f{i}", "role": "10% Owner", "is_exec": False,
            "tx_date": "2026-11-21", "shares": 5000, "price": 10, "value": 50000} for i in range(2)]
    # unlisted issuer (no ticker) -> ignored
    ps.append({**base, "owner": "Z", "owner_cik": "z", "ticker": None, "tx_date": "2026-11-21",
               "shares": 1, "price": 1e6, "value": 1e6})
    groups = fi.aggregate(ps, today - dt.timedelta(days=30))
    assert len(groups) == 4                       # 3 directors + 1 fund; plan trade excluded
    assert fi.clusters(groups)[0]["insiders"] == 4


def test_person_names():
    assert fi.person_name("PAGLIUCA STEPHEN G") == "Stephen G Pagliuca"
    assert fi.person_name("BIGLARI, SARDAR") == "Sardar Biglari"
    assert fi.person_name("SMITH JOHN A JR") == "John A Smith Jr"
    assert fi.person_name("Troim Tor Olav") == "Tor Olav Troim"
    assert fi.person_name("Casdin Partners Master Fund, L.P.") == "Casdin Partners Master Fund, L.P."


# ---------------------------------------------------------------- prices

def test_price_parsing_and_windows():
    payload = {"chart": {"result": [{"meta": {"gmtoffset": -18000},
               "timestamp": [1763994600, 1764081000, 1764253800],
               "indicators": {"quote": [{"close": [10, 11, 12]}], "adjclose": [{"adjclose": [10, 11, 12]}]}}]}}
    p = Prices(http=object())
    p._cache["TEST"] = Prices._parse(payload)
    d0 = p._cache["TEST"][0][0]
    r = p.window_return("TEST", d0, d0 + dt.timedelta(days=10))
    assert r and abs(r[2] - 0.2) < 1e-9
    assert yahoo_symbol("BRK.B") == "BRK-B" and yahoo_symbol("bad ticker") is None
