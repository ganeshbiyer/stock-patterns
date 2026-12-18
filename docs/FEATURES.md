# Stock Patterns — Feature List

*Updated 11 December 2026.*

Stock Patterns is a desktop scanning, research and backtesting app for Indian (NSE) and US equities. It runs locally: a Python server (`serve.py`, port 8080) and a single-page JavaScript dashboard. All data is end-of-day; there are no live feeds.

---

## 1. Markets and universes

- **Markets:** the Markets page tabs (e.g. NSE Stocks, Nifty 100, NSE ETFs, US Stocks, US ETFs), defined in Settings → Markets Config (`data/config/markets.json`). Seq sets the tab order.
- **Per-market settings:** country, symbol list (universe CSV), and the flags Show News, Show Sector Data, Show Fundamentals and Show in Scanners.
- **Benchmarks:** ticker and name, saved in `data/config/benchmark.json`.
- **Universe Mapping:** stock list → benchmark, saved in `data/config/universe_benchmarks.json`. Backtest, scanners, sector performance and RRG use the benchmark of the list they run on. An unmapped list uses its market's list mapping, else `^NSEI` / `^GSPC`. Momentum scans keep their own benchmark (default `NIFTYMIDCAP150.NS`, falling back to `^NSEI`).
- **NSE benchmarks without Yahoo history** (Nifty LargeMidcap 250, Smallcap 50, Midcap 100): built from NSE's daily index file (`ind_close_all`) for the last 10 years, cached in `<bhav_dir>/indices/`. This happens on Download Candle Data or the bhav update when the file is missing or short. After that the daily update adds each session.
- **Point-in-time universes** (survivorship-free, used for research and future backtest masks):
  - India: `data/universe/nse_pit.parquet`. Each day it holds the top 500 and top 150 stocks by median turnover over the prior 60 sessions, built from NSE bhavcopy since 2010. ETFs are excluded.
  - US: `data/universe/us_pit.parquet`. Built from S&P 500 membership history since 2000, including delisted names.

---

## 2. Candle data

- **Format:** one Parquet file per symbol, at `data/candles/india/<SYMBOL>.parquet` and `data/candles/us/<SYMBOL>.parquet`. CSV is read only as a fallback.
- **India: built from NSE bhavcopy**, not Yahoo.
  - The first run builds full history from your bhavcopy archive (`sec_bhavdata_full` files since 2010, plus older `cm` bhav zips). The old candle folder is moved to `candles/india_backup_<timestamp>`.
  - Each daily update downloads the latest bhavcopy from NSE and keeps it only when its date matches. New rows are appended.
  - **Splits and bonuses** are adjusted using NSE's `PREV_CLOSE` against the prior close, confirmed by NSE corporate-action records. Demergers are not adjusted yet.
  - **Delisted and merged names** keep their files, so old backtests still see them. Their files are not touched by daily updates.
  - **Rights entitlements** (`-RE`, `-RE1`, ...) are skipped. The next update deletes any left by older builds.
  - **Index candles** (`^NSEI`, `^CRSLDX`, `^NSEMDCP50`, `NIFTYMIDCAP150.NS`, `^CNXSC`, `^NSEBANK`) are appended from NSE's daily index file.
  - **ETF exclusion:** an ETF name pattern, NSE's ETF list and your own `exclude_symbols` in `data/config/bhav.json`.
  - **Bhavcopy folder:** set by `STOCKPATTERNS_BHAV_DIR`, then `data/config/bhav.json`, then `<data>/bhav_copy`. An optional `symbolchange.csv` there maps renamed symbols.
- **US: S&P 500 history.** About 1,181 current and past members since 2000, total-return adjusted. Files that ETag-check as unchanged are skipped. When the release lags the last US session, today's members are topped up with the missing days from Yahoo (a null latest close is filled from Yahoo's quote); the next release rebuild replaces them.
- **Yahoo (yfinance)** is used only for US ETFs and for benchmark indices that have no file yet.
- **Download Candle Data** (Actions menu) lists sources, not tabs: India is one entry (all NSE stocks and ETFs from bhavcopy, plus India benchmarks), and each US list is its own entry. It shows a summary when it finishes.

---

## 3. Markets page

Tabs (some appear only for markets with Show Sector Data or Show News turned on):

| Tab | What it shows |
|---|---|
| **Indices** | First tab; Markets opens on it when the app is first opened. After that, coming back from another page or refreshing keeps the tab you were on. One card per index with daily candles (1 month, 3 months, 6 months or 1 year), last close and % change, the day's OHLC, date and RSI(14). India defaults: Nifty 50, BSE Sensex, Nifty Midcap 150, Smallcap 250, Microcap 250, Nifty 500, Nifty Bank and India VIX; US: S&P 500, Nasdaq, Dow, Russell 2000, Nasdaq 100 and VIX. **+** lists the available indices (every NSE index plus Sensex, or a US list, plus benchmark.json entries); × on a card removes it. The list is saved in `data/config/indices.json`. Candles come from Yahoo, or from NSE's daily index file for NSE indices Yahoo lacks. They're updated on first view when old, by **Update**, and by Build Market Data. |
| **Market Breadth** | Advancers and decliners, new 20-day and 52-week highs and lows, % above EMA 20/50/200, RSI over 70 and under 30. A per-stock table includes a live **Scans** column (Fresh Breakout membership, read fresh on each load). |
| **Gainers / Losers** | Top movers for 1d, 5d, 1w, 1m, 3m, 6m and 12m. |
| **Sector Performance** | Equal-weighted sector returns for 1m/3m/6m/12m: RS vs benchmark, winners and losers, and a peer list per sector. |
| **Sector Movement** | Month-over-month sector rank change, Δ Move and returns, coloured green and red. |
| **Rotation Map** | Sector rotation with the top stocks in each sector, for 1m/3m/6m/12m. |
| **Sector Rotation (RRG)** | Relative Rotation Graph built from sector price series against the benchmark: RS-Ratio (x) and RS-Momentum (y), Daily or Weekly, tail length 3/5/8/12. The sector list sits on the left with quadrant and RS Δ%. Hovering a row highlights its trail. |
| **News** | Google News headlines (India edition) by sector, industry or custom search, tagged RESULTS, POLICY or NEWS. |
| **Sentiment** | FII/DII sentiment index (0–100) with a one-month history (India). |
| **Fundamentals** | Analysis (score, seven graded sections, peers, DCF) above the normalised fundamentals tables; list sortable by score. Shows only the tab's own stocks ("X of Y symbols"), with **Download missing** for stocks that have no data yet. |
| **Insiders** | NSE bulk, block and large deals, plus SEBI PIT insider disclosures (India). |
| **Events** | NSE corporate event calendar (India): upcoming board meetings for results, dividends, fund raising and more, with date, days to go, purpose and details. Filter by type and by the tab's own stocks. Refreshed by Build Market Data or Fetch from NSE; cached in `market_data/events/events.json`. |

---

## 4. Pattern scanners

Eight scans run every day for each market that has Show in Scanners turned on. Each scan has tunable criteria and a "minimum criteria" threshold.

| Scan | What it finds |
|---|---|
| **VCP** | Volatility contraction: shrinking ATR, volume dry-up, tightening range, RS vs index, price above SMA 50. |
| **Blue Sky** | At or near the all-time high with no overhead resistance. |
| **Multi-Year Base** | Multi-year range-bound base and a breakout above its resistance. |
| **IPO Base** | A base after listing, with the close near its top. |
| **Donchian Breakout** | Close above the prior 20-bar high, with relative-volume support and an EMA 200 trend filter. |
| **Cycle-High Breakout** | Monthly setup: an old cycle peak, a crash of 60% or more, a multi-year base under a lower-high ceiling, then a monthly close above that ceiling. Stages: Watch, Breakout, ATH test, ATH breakout. |
| **CAR + Darvas** | The cumulative average return since the year high rises 10 days in a row; the trigger is that week's high. |
| **Follow The Leaders** | Mark Minervini's "buy the leader": the box high is at least 100% above the 6-month low, or the 6-month return is in the universe's top 10%. Then a tight 10–25 bar box no deeper than 15%, within 15% of the 52-week high, with box volume at or below the 50-day average. The pivot is the box high; a close above it is the breakout. Optional: **lead_anchor** 1 measures the run and RS rank from the index's lowest close of the last 252 bars, and **rs_div_drop** keeps only boxes that held while the index fell that % (RS divergence). |

**Daily state tracking.** Each (stock, scan) pair moves through **Forming → Fresh Breakout → Played Out**. Dates entered, broken out and played out are kept in `data/scanner/screen_state/<market>/`. Invalid rows are quarantined to `data/scanner/rejected/`.

**Criteria tuning.** A right-hand sidebar has a dial for each criterion. Rerun Scans, Restore Defaults and Save Criteria apply per market.

---

## 5. Scanners page

- Filters by market, scan (All, VCP, Blue Sky, Multi-Year Base, IPO Base, Donchian, Cycle High) and status (Forming, Fresh Breakout, Played Out).
- **Stock list.** The Status column hides when a single status is filtered, and the heading shows that status in bold colour. The list narrows when the research panel is docked.
- **Chart.** SVG candlestick chart, Daily/Weekly/Monthly interval, timeframes Fit, 1W, 1M, 3M, 6M, YTD, 12M, 18M, 3Yr, 5Yr, Max. The top-left legend shows the hovered (or latest) candle's date, OHLC and % change. Cycle-High rows open on Monthly/Max with the stage in the chart header.
- **Event marker.** An India stock with an NSE corporate event in the next 30 days shows a small filled square after its symbol. The colour matches the Markets → Events type (orange for Results, green for Dividend, blue for Fund raising, grey for Other), and the tooltip gives the date, days to go and purpose.
- **CSV export** of the current list.
- **How the Scans Work** (Actions menu) explains every scan, including Cycle-High.

---

## 6. Stock research panel

Opened from the **i** icon on any stock row. It docks as a third column, follows the selected row, and can be unpinned (×) and reopened.

- **Technical metrics:** returns from 1 week to 12 months, excess vs benchmark, volatility, max drawdown, beta, alpha, correlation, information ratio, EMA 20/50/200 and distance from each, RSI, ADX, ATR, % positive days, trend slope and R², relative volume, distance from the 52-week high, 20-day traded value and upper-circuit detection.
- **Report card** (India, from Screener.in fundamentals): Performance, Valuation, Growth, Profitability, Entry point and Red flags. Each section is graded Good, OK or Weak, with reasons.
- **Delivery card** (NSE): delivery quantity and delivery % over the last 60 sessions, split-adjusted, as bars coloured by signal: **Strong**, **Normal**, **Churn** (high volume, low delivery) or **Distribution?** (heavy delivery on a down day). A legend explains the colours.
- The panel's market follows the row it was opened from, and it shows a data-freshness indicator.

---

## 7. Recommendations

A Recommendations page after Scanners, with India and US shown separately.

- **Swing** picks: fresh Donchian, VCP, Follow The Leaders or CAR + Darvas signals (last 3 bars, or within 3% of the trigger), above the 20 and 50 DMA, RVOL ≥ 1.2, R:R ≥ 2, with entry, stop, target and daily support and resistance.
- **Positional** picks: Blue sky, Multi-year base, Cycle-high or IPO base results, or RS leaders, above a rising 200 DMA, RS rank ≥ 80 and fundamentals not Weak, with stop, target and weekly support and resistance.
- A 0–100 score from scans hit, RS rank, sector rank, RVOL, fundamentals and freshness, plus a plain list of reasons for each pick.
- Support and resistance from clustered swing highs and lows, the 50 and 200 DMA, and the all-time high (Blue sky when nothing is overhead).
- Next event for each pick: NSE event calendar for India, next earnings date (Yahoo, cached daily) for US, flagged when it is within 5 days.
- ASM/GSM stocks are excluded for India. Top N per list is editable (default 10).
- Rebuilt at the end of every scan run, by Rebuild, or when scan files are newer. Click a row for a chart with the levels; **+** adds it to a watchlist.

---

## 8. Backtest

Backtests one scan's entry signals as a portfolio over a date range on stored candles.

**Settings**

| Group | Options |
|---|---|
| Basics | Scan, universe (any stock list; the market follows it and the benchmark comes from Universe Mapping), start and end date, initial capital |
| Entry | **Next open** (default), signal-day close, or **At trigger** (a buy-stop at the scan's trigger: CAR + Darvas uses last week's high, Follow The Leaders uses the box high) |
| Stop | % below entry, ATR multiple (entry − k × ATR14 on the signal day, default k = 2), **Box low** (Follow The Leaders only: the box low of the trade's own signal minus N × ATR14, where N is ATR below box and 0 = at the box low; a trade that opens at or below that level is skipped), or no stop |
| Position size | Risk per trade as % of capital, a fixed amount, or none (equal weight) |
| Trailing stop | None, fixed % (its own value, default 10), or ATR Chandelier (default m = 3) |
| Exits | Take-profit %, trend-break days (0 = off, default 20), **max hold days** (time exit at the close, 0 = off) |
| Portfolio | Max concurrent positions, capital per trade (empty = auto), rank by (relative strength, relative volume, or A–Z), re-entry cooldown, fixed or compounding size, split check |
| Costs | Slippage %, charges, slippage in basis points |
| Criteria | Use the scan's saved criteria or edit them for this run |

**Results:** total return, PnL, win rate, max drawdown (amount, peak, dates, % of start), Sharpe, profit factor, expectancy, reward:risk, win and loss streaks, average days held, open positions, an equity curve, a daily PnL heatmap, a closed-trades list and an open-positions list.

**Library:** save a run by name, then reopen or delete it later. Runs are stored in `data/backtests/`.

The engine has been rewritten and verified with a 4,992-case scenario suite and a numba-accelerated day loop.

---

## 9. Momentum

- Define momentum scans by market, source (symbol list or watchlist), benchmark, Top N, exit rank, capital per trade, minimum quantity and sector tilt.
- **Composite score:** 3M/6M/12M excess momentum, 52-week-high proximity, volatility-adjusted momentum, trend quality, consistency and drawdown.
- **Trend gate:** price above EMA 50 and EMA 200, and EMA 50 above EMA 200. A liquidity floor applies, and ASM/GSM surveillance stocks are excluded.
- **Rebalance:** hold while rank ≤ exit rank, sell above it, and fill back to Top N. Results go to `data/momentum/`.

---

## 10. Portfolio

- Multiple named portfolios, with holdings tagged by market.
- **Overview:** totals, PnL, win rate, per-portfolio cards, performance by market, sector exposure, top winners and losers, largest positions, and health (average holding period, turnover, max drawdown, Sharpe).
- **Holdings:** a sortable table, Add Holding, edit and delete, and CSV export.
- **Import Holdings from CSV:** columns `Symbol, Buy Price, Quantity, Buy Date`, appended or replacing all. A sample CSV can be downloaded.
- **Exit Check:** a per-portfolio toggle that flags holdings whose close is below the lowest low of the previous N days (default 20, range 2–250). It adds an Exit Check column and a summary card.
- **Closed Trades:** a sortable history with exit reasons and CSV export.
- Current prices come from the latest stored candle and work for custom portfolio names. A holding with no candles shows "no data".

---

## 11. Watchlist

- Multiple named watchlists: create, rename, reorder and delete them.
- Add from any stock row with **+Watch**, or add in bulk. Symbols are validated against the universe.
- **Alerts** when a watchlist stock enters Fresh Breakout, shown in a dismissable banner.

---

## 12. Fundamentals

- **India:** Screener.in scraper for the Nifty 500 (the bundled `screener_scraper.py`). Refresh options: older than 7/30/90 days, or all.
- **US:** yfinance fundamentals.
- Normalised to one schema, used by the report card and the Fundamentals tab.
- **Analysis** (`src/scanners/fundamental_analysis.py`): Growth & Trend, Profitability & Capital Efficiency, Earnings Quality & Cash Flow, Balance Sheet & Solvency, Working Capital & Asset Efficiency, Valuation & Peers (own 5–10y bands, industry medians, DCF), Red Flags. Lender version for banks and NBFCs. Built after each fundamentals download into `analysis.json` per stock and `analysis_summary.csv` per market; rebuild without downloading via Rebuild analysis or `fundamental_analysis.py --market india|us`.
- Downloads cover every stock of the markets with Show Fundamentals ticked (India and US stored separately); ETF markets are skipped.
- Downloads run in the background, with per-job progress in the status bar.

---

## 13. Settings

- **Symbol Sources:** download NSE index lists (Nifty 50 through Total Market, ETFs) and US lists (S&P 100/500), NSE sector symbols (`data/sectors/combined.csv`) and US industries.
- **Benchmark:** add and remove benchmarks (ticker and name).
- **Universe Mapping:** a benchmark for each stock list.
- **Markets Config:** add, edit and order the Markets page tabs (Seq column).

---

## 14. Interface

- **Themes:** Light, Slate, Dark and Navy, chosen with the four swatches in the header.
- **Market status** indicators for India and the US in the header.
- **Actions menu:** Download Candle Data, Download Fundamental Data, Build Market Data, run scanner items, and How the Scans Work.
- **Data freshness** badges and Parquet freshness ticks.
- Themed scrollbars, a CSRF token on every POST, and atomic file writes.

---

## 15. Data layout

```
<DATA_DIR>/
├── candles/india/*.parquet, candles/us/*.parquet
├── universe/nse_pit.parquet, us_pit.parquet, us_source/
├── sectors/combined.csv, us_industries.csv
├── symbols/*.csv
├── market_data/        breadth, movers, sector_performance, sector_rrg, delivery, sentiment, insiders, recommendations
├── scanner/            screen_state/<market>/, groups, rejected
├── backtests/          saved backtest runs
├── momentum/           momentum results
├── portfolio/          holdings, closed trades, exit_checks.json
├── fundamentals/       per-market fundamentals
├── config/bhav.json    bhavcopy folder, index_map, exclude_symbols
├── config/markets.json, benchmark.json, universe_benchmarks.json, recommendations.json
├── holidays_in.json
```

No code reads or writes `data/results`.

---

## 16. Known limits

- Delivery data starts in late 2019; trade-to-trade (BE) stocks always show 100% delivery.
- Demergers are not adjusted in bhavcopy candles (for example HEGAM, September 2026).
- Backtests do not yet filter by point-in-time universe membership.
- The RRG uses an open z-score approximation of JdK RS-Ratio and RS-Momentum, so its values differ from StockCharts.
- On the breadth table, only the Scans column is live; other fields update when Build Market Data runs.

*For research and education. Not investment advice.*
