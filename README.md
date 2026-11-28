# trade2rss

Daily trade metrics -> RSS (`docs/trade.xml`) and new congress trades -> RSS (`docs/congress.xml`), served by GitHub Pages.
Edit `symbols.txt` to change what is tracked.

Feed URLs: `https://<github-username>.github.io/<repo>/trade.xml` and `.../congress.xml`

## Setup (web upload, no git)
1. Create a GitHub repo, then **Add file > Upload files**: upload `trade2rss.py`, `pca_ri.py`, `symbols.txt`, `README.md`.
   Do NOT upload `docs/` — the workflow creates `docs/trade.xml`, `docs/congress.xml` and `docs/congress_state.json`.
   The `.github/workflows/trade2rss.yml` path can't be drag-uploaded reliably — use
   **Add file > Create new file**, type `.github/workflows/trade2rss.yml` as the name, paste the content.
2. Settings > Pages: Source = "Deploy from a branch", branch `main`, folder `/docs`.
   (Run the workflow once first so `docs/` exists.)
3. Create a fine-grained token: github.com/settings/personal-access-tokens > only this repo >
   Repository permissions: **Contents: Read and write**.

## cron-job.org
- URL: `https://api.github.com/repos/<github-username>/<repo>/dispatches`
- Schedule: daily at 08:00, timezone America/New_York. By then the previous US session,
  the previous US-Eastern crypto day (midnight-to-midnight ET) and the previous day's ETF flows are all final.
- Advanced > Request method: `POST`
- Headers:
  - `Accept: application/vnd.github+json`
  - `Authorization: Bearer <token>`
  - `Content-Type: application/json`
- Request body: `{"event_type":"trade-rss"}`
- Success = HTTP 204.

## Data sources
TradingView public chart data (no login) for almost everything, including Binance spot/perps;
CoinMetrics community API (BTC MVRV); CoinMarketCap data-api (Altcoin Season Index).
BTC ETF flow = Glassnode via TradingView (US trading days only). Crypto/stablecoin/Bitfinex premium
are rebuilt from hourly bars on US-Eastern days.
OKX public API: BTC CVD (daily net taker volume, UTC days) and bid-ask spread (snapshot at run time).
Binance.US top-5 order book: bid-ask spread %, imbalance, order-book VWAP premium (snapshots).
OKX: BTC liquidations, rolling 24h total in BTC (OKX keeps ~24h).
Congress trades: kadoa.com/congress/data/trades.json; each run lists new filings by Filed date
(unseen trades filed on/after the previous run's latest Filed date; first run: filed since Monday of this week). State: docs/congress_state.json.
PCA-RI column = Python port of the TradingView "PCA Risk Indicator" (PC1, Centered Reduced, defaults), daily bars.
TradingView's endpoint is unofficial and may change.
