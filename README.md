# Top Traders Tracker

A self-updating dashboard showing what top hedge-fund managers, members of Congress and
company insiders are trading, built from official public disclosures. A GitHub Actions
job refreshes the data every day and GitHub Pages serves the page.

| Section | Source | Delay | "Top 10" means |
|---|---|---|---|
| Hedge funds | SEC Form 13F (EDGAR) | quarterly, ≤45 days after quarter end | 10 hand-picked managers with long track records (`config/funds.json`) |
| Congress | House Clerk PDFs + Senate eFD (STOCK Act) | ≤45 days after the trade | best money-weighted return of stock purchases vs the S&P 500, last 12 months |
| Insiders | SEC Form 4 (EDGAR) | ≤2 business days | largest open-market purchases, last 30 days |
| **Track record** | all of the above + SEC bulk insider datasets | — | backtest: buy each consensus (3+ people, or 2+ groups, in 90 days) the day after it became public; returns after 1/3/6/12 months vs the S&P 500, plus a live log from the first run on |
| **Watchlist** | all of the above | — | forward-only scorecard of people/pairs chosen in advance (`config/watchlist.json`); picks logged when public, never revised |
| **Overlap** | all of the above | — | companies 3+ people bought (or sold) in the same 30/90/180-day window, or 2+ people from different groups; plus "conflicts" where some buy while others sell |

## One-time setup

1. **Enable Pages:** Settings → Pages → Source *Deploy from a branch* → `main` / `docs`.
2. **SEC contact (recommended):** Settings → Secrets and variables → Actions → *Variables* →
   add `SEC_USER_AGENT`, for example `Jane Doe jane@example.com`. The SEC asks automated tools to
   identify themselves; without this a placeholder is used.
3. **Optional:** add an `OPENFIGI_API_KEY` *secret* (free at openfigi.com) to speed up ticker lookups.
4. **First run:** Actions → *Daily data update* → *Run workflow*. The first run backfills 30 days
   of insider filings and takes about an hour. Later runs take a few minutes.

## Reliability

- Each source runs on its own. If one fails, the last good data stays up.
- New data is checked before it replaces the old files.
- `docs/data/status.json` records every run, and the page shows a status badge for each source.
- When a run fails, the workflow fails too, and GitHub e-mails the repo owner.
- Parser tests run against real filing samples before any data is touched.
- Downloaded and parsed filings are cached in `data/cache/`, so a daily run fetches only what's new.
- The bot commits data daily, which also keeps GitHub from switching off the schedule
  (it does that after 60 days without repository activity).

## Run locally

```bash
pip install -r requirements.txt
python -m pytest -q
python scripts/run_all.py            # or: python scripts/run_all.py funds
python -m http.server -d docs 8000   # open http://localhost:8000
```

## Limits

- 13F: long US stock positions only, reported once a quarter.
- Congress: amounts are ranges. Scanned paper filings are skipped (they are counted in
  `congress.json` → `stats.scanned`).
- Overlap: 13F moves are dated to their whole quarter; fund adds/trims count only at ±10%+; insider sales
  only at $100K+ per filing and not under a 10b5-1 plan. Insider history grows to 180 days over time.
- Track record: uses filing dates (not trade dates) so it never acts on information before it was public.
  Possible flattering factors: hand-picked fund list, delisted stocks missing prices, no costs/taxes,
  a short 2-year sample. The live log (`data/cache/history/live_signals.json`) is append-only.
- Prices come from Yahoo Finance's public chart endpoint and are used only for estimates.
- This is not investment advice.

## Senate terms of use

The Senate's eFD site asks every visitor to accept that the data won't be used for commercial
purposes, credit ratings or soliciting money. The daily job accepts this on the owner's behalf on
the basis that this dashboard is personal and non-commercial. Keep it that way, or remove the
Senate part (`senate_trades` in `scripts/fetch_congress.py`).
