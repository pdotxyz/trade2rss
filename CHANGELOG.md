# Changelog

Dates are local (Asia/Shanghai). After any change, re-upload `trade2rss.py` to GitHub — the feeds are built there.

## 2026-12-20
- New feed **docs/13f.xml**: 13F 红黑榜 (top / bottom 1% by net change in institutional holders, all ~9k 13F filers,
  SEC Form 13F Data Sets), with the past 8 quarters' rank buckets and 13FPulse / SEC links. Only written when SEC publishes
  a new data set. State: `docs/13f_rank_state.json`. (`breadth_delta()`, `BREADTH_*` constants)
  Only tradable names (US ticker); black list skips names held by no one this quarter.
- trade.xml etf-flows tables: Trend is now a two-row zero-line chart, last 12 values, one char per day/week —
  inflows grow up (▁▄█), outflows hang down (▔▀█), 3 levels each side, scaled to the largest |flow|. (`spark_flow()`)

## 2026-12-19
- trade.xml: new **Hyperliquid whales** section at the end (after ETF flows), 3 tables:
  whale overview (top 20 by official 30D PnL + pinned BobbyBigSize), position changes vs the previous run
  (>= 5% of gross; style / rank / 30D PnL / win days / coin and account leverage), list changes (New / Dropped with reason),
  and whales by coin (long vs short).
  State: `docs/whale_state.json`. (`hl_whales()`, `WHALE_*` constants)
- Ranking uses the official `portfolio` 30D PnL, not the leaderboard's (the leaderboard counts free MAX spot tokens as profit).

## 2026-12-18
- trade.xml: PCA-RI column moved right after Trend.
- symbols.txt: new section "Cloud 9 (BofA Hartnett havens)": COST, WMT, LLY, BRK.B, AAPL, PG, BIIB, V, MA.

## 2026-12-16
- trade.xml: Trend column added to both etf-flows tables (crypto daily, US weekly; top 5 movers show `-`).
- **Restored** (lost when `trade2rss.py` was overwritten by an older copy on 12-15 10:01):
  - congress.xml `Record (closed)` column (from 12-14).
  - Hupu 流言板-only filter (from 12-14).
  - Trend sparkline column (from 12-14 / 12-15).

## 2026-12-15
- trade.xml: Trend column moved right after `%Change`.

## 2026-12-14
- trade.xml: new **Trend** column — 12-char Unicode block sparkline (▁▂▃▄▅▆▇█) of the last 26 daily closes,
  scaled to each row's own min/max. Snapshot-only rows show `-`. (`spark()`, `SPARK_POINTS`, `SPARK_DAYS`)
- congress.xml: new **Record (closed)** column per filer — closed trades only (sale closes oldest open buy, FIFO):
  `W/L (win %), avg return, PnL low ~ high` (PnL from the disclosed amount range). (`congress_records()`)
- alerts.xml: Hupu topics keep only 流言板 news (headline must contain player name AND `[流言板]`);
  `gnews` headline word can be a tuple (all words required).

## 2026-12-12
- news.xml: added Mark Minervini (filtered query).
- alerts.xml: Hupu topics return every headline from the last 7 days (`"all"` mode), not just one.

## 2026-12-11
- congress.xml: insider cluster buys (Form 4) and SC 13D filings from SEC EDGAR.
- alerts.xml: 杜兰特 / 恩比德 Hupu topics (Chinese Google News edition for Chinese queries; no translation for Chinese headlines).

## 2026-12-03 – 12-04
- congress.xml: superinvestor 13F changes (NEW/ADD/TRIM/EXIT, top 15 by $ flow), tickers via OpenFIGI.
- New **news.xml**: one headline per investor per day, English + Chinese; Bing News fallback when Google fails.
- New **alerts.xml**: same for topics (CMBS, Twilio, Venice AI, Kevin Durant, Joel Embiid).

## 2026-12-01 – 12-02
- trade.xml: ETF flows section — BTC/ETH spot ETFs (daily, Glassnode), HYPE ETFs + all US crypto ETFs,
  US ETFs weekly (totals, majors, top 5 in/out).
- Fix: unique RSS guid per run (readers missed same-day re-runs).

## 2026-11-28
- Initial version: trade.xml from `symbols.txt` (TradingView), US-Eastern crypto days, MA9/MA26, PCA-RI column
  (green < 25, red > 75), BTC OI/CVD/liquidations/order-book metrics, Bitfinex premium.
- congress.xml split into its own feed; delta by Filed date.
- GitHub Actions workflow + cron-job.org trigger.
