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


# ---------------------------------------------------------------- overlap

import overlap  # noqa: E402


def _act(g, who, ticker, d, start, end=None, value=1000):
    return {"g": g, "id": f"{g}:{who}", "who": who, "sub": "", "ticker": ticker, "name": ticker,
            "dir": d, "start": start, "end": end or start, "value": value, "detail": "", "url": None}


def test_overlap_same_direction_and_conflicts():
    cmap = {"GOOG": [1652044, "Alphabet Inc."], "GOOGL": [1652044, "Alphabet Inc."],
            "SPY": [884394, "SPDR S&P 500 ETF TRUST"]}
    asof = dt.date(2026, 11, 29)
    acts = [
        _act("fund", "Fund A", "GOOGL", "buy", "2026-07-01", "2026-09-30"),   # quarter-dated
        _act("congress", "Rep B", "GOOG", "buy", "2026-11-10"),               # other share class
        _act("insider", "Ins C", "XYZ", "sell", "2026-11-01"),
        _act("insider", "Ins D", "XYZ", "sell", "2026-11-02"),
        _act("insider", "Ins E", "XYZ", "sell", "2026-11-03"),
        _act("congress", "Rep F", "XYZ", "buy", "2026-11-05"),
        _act("congress", "Rep B", "SPY", "buy", "2026-11-10"),               # ETF: ignored
        _act("congress", "Rep G", "SPY", "buy", "2026-11-11"),
        _act("fund", "Fund H", "SPY", "buy", "2026-07-01", "2026-09-30"),
    ]
    w90 = overlap.compute(acts, cmap, asof, 90)
    by = {(o["ticker"], o["dir"]): o for o in w90["same"]}
    goog = next(o for o in w90["same"] if o["company"] == "Alphabet Inc.")
    assert goog["actors"] == 2 and set(goog["groups"]) == {"fund", "congress"}   # GOOG+GOOGL merged
    assert by[("XYZ", "sell")]["actors"] == 3                                    # 3 people, one group
    assert w90["same"][0]["company"] == "Alphabet Inc."                          # cross-group ranks first
    assert not any("SPDR" in o["company"] for o in w90["same"])
    assert w90["conflicts"][0]["ticker"] == "XYZ" and w90["conflicts"][0]["sellers"] == 3
    # 30-day window ends after the fund's quarter: Alphabet is then a single person -> not listed
    w30 = overlap.compute(acts, cmap, asof, 30)
    assert not any(o["company"] == "Alphabet Inc." for o in w30["same"])


def test_form4_sales_filtered():
    base = (FIX / "form4_sample.xml").read_text()
    big = base.replace("<value>500</value>", "<value>10000</value>")          # $260K sale
    rows = fi.parse_form4(big, "a", "2026-11-21")
    assert {r["dir"] for r in rows} == {"buy", "sell"}
    planned = big.replace("<aff10b5One>0</aff10b5One>", "<aff10b5One>1</aff10b5One>")
    assert {r["dir"] for r in fi.parse_form4(planned, "a", "2026-11-21")} == {"buy"}


def test_fund_signal_filter():
    m = {"put_call": "", "sh_type": "SH", "issuer": "ACME CORP", "action": "Added", "share_change_pct": 4.0}
    assert not fetch_13f.is_signal(m)                       # small add is noise
    assert fetch_13f.is_signal({**m, "share_change_pct": 25.0})
    assert not fetch_13f.is_signal({**m, "action": "New", "put_call": "Put"})
    assert not fetch_13f.is_signal({**m, "action": "New", "issuer": "SPDR S&P 500 ETF TR"})
    assert fetch_13f.quarter_start(dt.date(2026, 9, 30)) == dt.date(2026, 7, 1)
    assert fetch_13f.quarter_start(dt.date(2026, 3, 31)) == dt.date(2026, 1, 1)


# ---------------------------------------------------------------- backtest

import backtest  # noqa: E402


def _buy(g, who, ticker, traded, known):
    return {"g": g, "id": f"{g}:{who}", "who": who, "sub": "", "ticker": ticker, "name": ticker,
            "dir": "buy", "start": traded, "end": traded, "value": 1000, "known": known}


def test_signals_use_only_public_information():
    acts = [_buy("congress", "A", "XYZ", "2025-03-01", "2025-04-10"),   # filed 40 days later
            _buy("insider", "B", "XYZ", "2025-03-05", "2025-03-07")]
    sigs = backtest.detect_signals(acts, {}, dt.date(2025, 1, 1), dt.date(2025, 12, 31))
    assert len(sigs) == 1
    s = sigs[0]
    assert s["date"] == "2025-04-10"            # not Mar 7: the Congress trade wasn't public yet
    assert s["type"] == "cross" and s["mix"] == "Congress + Insiders"


def test_signal_window_and_cooldown():
    acts = [_buy("congress", w, "XYZ", t, t) for w, t in
            [("A", "2025-01-02"), ("B", "2025-01-03"), ("C", "2025-01-04"),     # 3 people -> signal Jan 4
             ("D", "2025-02-01"),                                              # inside 90-day cooldown
             ("E", "2025-09-01"), ("F", "2025-09-02")]]                        # only 2 people in window
    sigs = backtest.detect_signals(acts, {}, dt.date(2025, 1, 1), dt.date(2025, 12, 31))
    assert [s["date"] for s in sigs] == ["2025-01-04"]


def test_scoring_against_spy():
    p = backtest.Prices(http=object())
    days = [dt.date(2025, 1, 6) + dt.timedelta(days=i) for i in range(0, 400)]
    p._cache["SPY"] = (days, [100 + i * 0.01 for i in range(len(days))])
    p._cache["XYZ"] = (days, [50 + i * 0.1 for i in range(len(days))])
    book = backtest.Book(p)
    s = backtest.score({"key": "t:XYZ", "date": "2025-01-06", "ticker": "XYZ", "company": "X", "actors": 3,
                        "groups": {"congress": 3}, "type": "same", "mix": "Congress", "who": []}, book)
    assert s["status"] == "ok" and s["entry"] == "2025-01-07"      # next trading day after the signal
    r = s["r"]["3m"]
    assert r["done"] and r["ret"] > r["spy"] and abs(r["ex"] - (r["ret"] - r["spy"])) < 0.02
    st = backtest.stats([s], "3m")
    assert st["n"] == 1 and st["win_rate"] == 100.0


def test_top_combo_definition():
    assert overlap.is_top_exec("Chief Executive Officer") and overlap.is_top_exec("CFO & Treasurer")
    assert overlap.is_top_exec("President and COO")
    assert not overlap.is_top_exec("Vice President, Sales") and not overlap.is_top_exec("EVP, President of EMEA")
    assert not overlap.is_top_exec("Director")
    assert overlap.is_top_combo({"congress": 1, "insider": 1}, ["Chief Executive Officer"])
    assert not overlap.is_top_combo({"insider": 3}, ["CEO", "CFO", "Director"])          # no Congress
    assert not overlap.is_top_combo({"congress": 2, "insider": 1}, ["Director"])          # no top exec


def test_backtest_flags_top_combo():
    acts = [_buy("congress", "Rep A", "XYZ", "2025-03-01", "2025-03-20"),
            {**_buy("insider", "CEO B", "XYZ", "2025-03-05", "2025-03-07"), "sub": "Chief Executive Officer"}]
    sigs = backtest.detect_signals(acts, {}, dt.date(2025, 1, 1), dt.date(2025, 12, 31))
    assert len(sigs) == 1 and sigs[0]["top"] is True


# ---------------------------------------------------------------- watchlist

import watchlist  # noqa: E402


def _row(g, who, key, traded, known, sub=""):
    return {"g": g, "id": f"{g}:{who}", "who": who, "sub": sub, "ticker": key, "name": key, "co": key, "key": key,
            "dir": "buy", "start": traded, "end": traded, "value": 1, "known": known}


def test_watchlist_only_counts_events_after_start():
    rows = [_row("congress", "John Fetterman", "XYZ", "2026-10-01", "2026-10-20"),      # before start
            _row("congress", "John Fetterman", "ABC", "2026-11-25", "2026-12-05"),      # after start
            _row("congress", "John Fetterman", "ABC", "2026-12-10", "2026-12-20")]      # cooldown
    entry = {"id": "f", "type": "person", "who": "John Fetterman", "since": "2026-11-29"}
    ev = watchlist.new_events(entry, rows, [])
    assert [e["ticker"] for e in ev] == ["ABC"]


def test_watchlist_combo_types():
    rows = [_row("fund", "Warren Buffett / Greg Abel", "ABC", "2026-10-01", "2027-02-14"),
            _row("congress", "John Fetterman", "ABC", "2026-12-01", "2026-12-20"),
            _row("insider", "Jane CEO", "ABC", "2026-12-03", "2026-12-05", sub="Chief Executive Officer"),
            _row("insider", "Joe VP", "DEF", "2026-12-03", "2026-12-05", sub="Vice President")]
    rows[0]["start"], rows[0]["end"] = "2026-10-01", "2026-12-31"                         # quarter-long 13F move
    pair = {"id": "p", "type": "pair", "a": "Warren Buffett / Greg Abel", "b": "John Fetterman", "since": "2026-11-29"}
    pe = {"id": "e", "type": "person_exec", "who": "John Fetterman", "since": "2026-11-29"}
    top = {"id": "t", "type": "top_combo", "since": "2026-11-29"}
    assert [e["date"] for e in watchlist.new_events(pair, rows, [])] == ["2027-02-14"]    # when the 13F made it public
    assert [e["date"] for e in watchlist.new_events(pe, rows, [])] == ["2026-12-20"]
    assert len(watchlist.new_events(top, rows, [])) == 1                                  # VP at DEF doesn't count
