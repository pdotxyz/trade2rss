# trade2rss

Daily trade metrics -> RSS (`docs/trade.xml`) and new congress trades + superinvestor 13F changes -> RSS (`docs/congress.xml`), served by GitHub Pages.
Edit `symbols.txt` to change what is tracked.

Feed URLs: `https://<github-username>.github.io/<repo>/trade.xml`, `.../congress.xml`, `.../news.xml`, `.../alerts.xml` and `.../13f.xml`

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
13F filings (also in congress.xml): SEC EDGAR, funds in F13_FUNDS in trade2rss.py; each new 13F-HR is diffed against the fund's
previous one (NEW/ADD/TRIM/EXIT, top 15 by $ flow; tickers from CUSIP via OpenFIGI). First run (or a newly added fund) reports the latest filing. State: docs/13f_state.json.
Insider cluster buys + new 13D (also in congress.xml): SEC EDGAR daily index, every day published since the previous run (first run: last 4 days).
Cluster = 3+ distinct insiders with open-market buys (Form 4 code P) in one company filed within 30 days (CLUSTER_MIN / CLUSTER_DAYS), shown when a new buy arrives.
13D = initial filings only (no amendments). Scanning all Form 4s takes ~7 min per trading day. State: docs/edgar_state.json.
Investor news (docs/news.xml): Google News RSS (Bing News RSS if Google fails), one headline per investor in NEWS_QUERIES (last 7 days, headline must
name the investor, never repeated), English + Chinese (Google Translate public endpoint). State: docs/news_state.json.
Topic news (docs/alerts.xml): same as investor news, for the topics in TOPIC_QUERIES. State: docs/alerts_state.json.
ETF flows (end of trade.xml): BTC/ETH = Glassnode via TradingView (daily). HYPE ETFs, all US crypto ETFs and
US ETFs (weekly; Monday's run closes the week) = TradingView screener, flow = change in each fund's YTD flow
between runs. State: docs/etf_flows_state.json (first values after 2 runs / 1 full week; resets at new year).
PCA-RI column = Python port of the TradingView "PCA Risk Indicator" (PC1, Centered Reduced, defaults), daily bars.
TradingView's endpoint is unofficial and may change.
Hyperliquid whales (end of trade.xml): Hyperliquid public info API (no key). Candidates = top 60 by 30D PnL on the unofficial
stats-data leaderboard (equity >= $1M), re-ranked by the official `portfolio` 30D PnL (the leaderboard counts free spot tokens
such as MAX as profit); top 20 + `WHALE_PINNED`. Positions cover the main perps and the `xyz` dex (stocks/commodities).
Changes = position size change since the previous run x today's price (price moves alone don't count), shown if >= 5% of gross.
Style from the last 24h of fills: MM (>= 300 fills, >= 30 coins, >= 60% maker, buys ~= sells), HFT (other many-coin), Algo (>= 300 fills),
Low-freq, Holding (no fills, has positions), Flat. List changes: New / Dropped vs the previous run's watchlist (reason: rank fell, equity < $1M, or off the leaderboard top 60). Win Days = up days / days with PnL change over 30D (US-Eastern days). State: docs/whale_state.json.
13F 红黑榜 (docs/13f.xml): SEC Form 13F Data Sets (one zip per ~quarter, published ~1 month after the 13F deadline).
Written only when a new data set appears. Per CUSIP: net change in distinct filers holding it (shares, no options/bonds) vs the previous
data set's quarter, ranked over all CUSIPs (ETFs/funds included); red = top 1%, black = bottom 1%, with the past 8 quarters' top/bottom
1/5/10/20% buckets. Only names with a US ticker (OpenFIGI) are listed; the black list skips names now held by no one
(acquired, delisted, liquidated SPACs). CUSIP changes (one CUSIP loses most holders, another gains them with >= half overlap) are merged.
First run downloads ~10 zips (~1GB); later quarters 2. State: docs/13f_rank_state.json.
