# Stock Patterns — User Guide

*Updated 11 December 2026.*

This guide covers how to install the app, load data, use each page, and run your daily routine. For the full list of what the app can do, see **FEATURES.md**.

---

## 1. Start the app

```bash
cd ~/stock-patterns
./run.sh                 # or: .venv/bin/python serve.py 8081
```

On Windows, double-click `run.bat` (or run `run.bat` in a Command Prompt). It creates `.venv`, installs the requirements and starts the server the same way.

Open **http://localhost:8081** in your browser.

- **Data folder.** On first launch the Setup page opens with `<app folder>/data` as the data folder; change it there if you want the data elsewhere. The choice is saved in `<app folder>/.data_dir`, so each copy of the app keeps its own data. To override it, set `STOCKPATTERNS_DATA_DIR`.
- **Installing packages.** Use `.venv/bin/python -m pip install …` (Windows: `.venv\Scripts\python -m pip install …`). The venv's `pip` script points at an old path, so don't call it directly.
- **After updating Python files** (anything under `src/` or `serve.py`), stop and restart `serve.py`.
- **After updating `dashboard.js` or `dashboard.css`**, hard refresh the browser (Ctrl+Shift+R).

---

## 2. First-time setup (one time)

Do these in order.

1. **Settings → Symbol Sources**
   - Download NSE Index Symbol Lists. This gives you Nifty 500, Midcap 150, ETFs and more.
   - Download US Index Symbol Lists (S&P 500).
   - Download NSE Sector Symbols. This creates `sectors/combined.csv`, which the sector tabs and RRG need.
   - Download US Sector Symbols, if you use US markets.
2. **Settings → Benchmark, Universe Mapping, Markets Config.**
   - **Benchmark:** the index tickers you use, with a name (e.g. `^CRSLDX` Nifty 500, `NIFTY_LARGEMID250.NS` Nifty LargeMidcap 250). For an NSE index Yahoo has no history for, the name must match NSE's index name; its history is then built from NSE's daily index files.
   - **Universe Mapping:** pick a benchmark for each stock list (e.g. `nifty500.csv` → `^CRSLDX`). Backtest, scanners, sectors and RRG use the benchmark of the list they run on. An unmapped list uses its market's benchmark, else `^NSEI` / `^GSPC`.
   - **Markets Config:** the tabs on the Markets page (country, name, stock list, Seq for tab order). Tick Show in Scanners for the markets you want scanned, and Show Fundamentals for the ones whose fundamentals you want.
3. **Point the app at your bhavcopy archive.** Create `data/config/bhav.json`:
   ```json
   { "bhav_dir": "/path/to/bhav_copy" }
   ```
   Optional keys: `index_map` (extra NSE index names → ticker files) and `exclude_symbols` (symbols to keep out of the universe). You can put a `symbolchange.csv` in the same folder to map renamed stocks.
4. **Actions → Download Candle Data.** Tick India and the US lists you use.
   - **India** is one entry: every NSE stock and ETF comes from bhavcopy, plus the India benchmarks. The first run builds full history from the bhavcopy archive. This takes a while. Your old candles are kept in `candles/india_backup_<time>`.
   - **US Stocks:** downloads S&P 500 history, including delisted members. Days the history file hasn't caught up on yet are filled from Yahoo.
   - A summary appears at the end, listing anything that failed.
5. **Actions → Download Fundamental Data.** Choose India and/or US, and a refresh age (older than 7, 30 or 90 days, or all). It downloads every stock of the markets with Show Fundamentals ticked. This runs in the background, and progress shows in the status bar.
   - When you add a Markets tab later, open its **Fundamentals** tab: it shows "X of Y symbols" and a **Download missing** button that fetches only the stocks without data.
6. **Actions → Build Market Data.** This pre-computes breadth, movers, sectors, rotation, sentiment, insiders and the NSE event calendar.
7. **Run the scans** from the Actions menu, using the scanner item for each market.

---

## 3. Daily routine (after market close)

| Step | Where | Why |
|---|---|---|
| 1 | Actions → **Download Candle Data** | Adds today's bhavcopy and index closes (NSE) and US prices |
| 2 | Actions → **Build Market Data** | Refreshes breadth, movers, sectors and sentiment |
| 3 | Actions → run the **scanners** | Updates Forming / Fresh Breakout / Played Out |
| 4 | **Scanners** page → Fresh Breakout | Review new setups, open the research panel |
| 5 | **Recommendations** page | Swing and Positional picks with levels, rebuilt after the scans |
| 6 | **Portfolio** → Exit Check | See holdings that broke their N-day low |
| 7 | **Markets → Sector Rotation (RRG)** | See which sectors are gaining or losing relative strength |

The bhavcopy download keeps a file only if its date matches the trading day. On a holiday, or before NSE publishes, nothing is added. Run it again later.

---

## 4. Header

- **Page tabs:** Markets, Watchlist, Scanners, Recommendations, Backtest, Momentum, Portfolio and Settings.
- **Market status:** shows whether the Indian and US markets are open.
- **Actions:** download candles, download fundamentals, build market data, run scanners, and How the Scans Work.
- **Theme swatches:** Navy, Dark, Slate and Light. Your choice is remembered.

---

## 5. Markets page

Pick a market (NSE Stocks, NSE ETFs, US Stocks, US ETFs) at the top, then a tab. Use **Refresh** to reload the current tab and **Filter** to search for a stock.

### Indices
Markets opens here. Each card shows an index's daily candles, last close and % change, the day's open, high, low and close, and RSI(14). Choose **1 month**, **3 months**, **6 months** or **1 year** at the top right.
- **+** lists every available index (all NSE indices and BSE Sensex for India, the main US indices for US). Click one to add it.
- Hover over a card and click **×** to remove it.
- **Update** downloads the latest candles. The tab also updates by itself the first time you open it when candles are old, and Build Market Data updates it too.
- The first NSE-only index you add (one Yahoo doesn't carry, such as Microcap 250) takes a minute or two, while a year of NSE daily files downloads. Those files are cached, so later ones are quick.

### Market Breadth
Health of the whole market: advancers and decliners, new highs and lows, % of stocks above each EMA, and RSI extremes. The table's **Scans** column shows which stocks are currently in Fresh Breakout. It updates as soon as a scan runs, without rebuilding market data.

### Gainers / Losers
Choose a period (1 day to 12 months) to see the top movers.

### Sector Performance and Sector Movement
Equal-weighted sector returns and RS vs the benchmark. Click a sector to see its stocks. Sector Movement shows how each sector's rank changed from last month.

### Rotation Map
The strongest stocks in each sector for the chosen period.

### Sector Rotation (RRG)
Shows where each sector sits in its rotation cycle against the benchmark.

- **Right (RS-Ratio above 100):** the sector is outperforming the benchmark.
- **Up (RS-Momentum above 100):** that outperformance is accelerating.
- **Quadrants:**
  - **Leading** (top right): strong and gaining.
  - **Weakening** (bottom right): strong but losing pace.
  - **Lagging** (bottom left): weak and falling further.
  - **Improving** (top left): weak but picking up.
- Sectors usually rotate **clockwise**: Improving → Leading → Weakening → Lagging.
- **Daily / Weekly:** Weekly is calmer and better for positioning. Daily reacts faster.
- **Tail:** how many past periods each trail shows. The big dot is the latest point.
- **Sector list (left):** tick or untick sectors to show or hide them. Sort by sector, quadrant or **RS Δ%** (sector vs benchmark over the tail). A small dot next to a quadrant means the sector just moved into it.
- Hover a row or a trail to highlight that sector.
- What to look for: sectors entering **Improving** or **Leading**, with trails pointing up and to the right.

### News, Sentiment, Fundamentals, Insiders, Events
Headlines by sector or custom search; FII/DII sentiment (0–100) with history; normalised fundamentals; and bulk, block and large deals with insider disclosures. Sentiment, Insiders and Events are India only.

**Events** lists NSE's upcoming corporate events: results, dividends, fund raising and other board meetings. Filter by type, and keep **This tab's stocks only** ticked to see just the tab's list. Events within 7 days are highlighted, so you can avoid buying a breakout right before results. Hover over a row to see NSE's details. Click **Fetch from NSE** to refresh the list; Build Market Data refreshes it too.

**Fundamentals analysis.** Each stock gets a 0–100 score and grade (A–D) from seven sections: Growth & Trend, Profitability & Capital Efficiency, Earnings Quality & Cash Flow, Balance Sheet & Solvency, Working Capital & Asset Efficiency, Valuation & Peers, and Red Flags. Each section shows a verdict (Strong / OK / Weak), a one-line reason, the numbers and small trend charts. Valuation compares P/E, P/B and EV/EBITDA with the stock's own 5–10 year bands (needs candles) and the median of its industry peers, and has an editable DCF calculator. Banks and NBFCs get a lender version (ROE, ROA, NPA, equity to assets). The symbol list can be sorted by score or any section. Stocks with fewer than 5 years of results have their score pulled toward 50.

The analysis is built at the end of every fundamentals download and saved as `analysis.json` in each stock's folder plus `analysis_summary.csv` per market. To rebuild it without downloading again, click **Rebuild analysis** on the Fundamentals page, or run `.venv/bin/python src/scanners/fundamental_analysis.py --market india` (or `--market us`, optionally `--symbols TCS,INFY`). Screener's public page has no contingent liabilities or pledge data, and India uses Investments as the cash figure.

---

## 6. Scanners page

1. Choose a **market** (or All), a **scan** and a **status**:
   - **Forming:** the setup is building but hasn't broken out yet.
   - **Fresh Breakout:** it broke out recently. This is the actionable list.
   - **Played Out:** the breakout failed or has run its course.
2. Click a row to load its **chart**. Set the interval (Daily, Weekly or Monthly) and the timeframe (Fit to Max). The top-left line shows the date, open, high, low, close and % change of the candle under the cursor, or the latest candle.
3. Click **i** to open the **research panel**. It docks on the right and follows your selection. Use × to unpin it.
4. **Scan Criteria** (sidebar): adjust the dials, then **Rerun Scans**. Use **Save Criteria** to keep them, or **Restore Defaults** to undo.
5. **Export** saves the current list as CSV.
6. A small **coloured square** after a symbol means that India stock has an NSE event in the next 30 days. Orange is Results, green is Dividend, blue is Fund raising and grey is Other. Hover over it for the date and purpose. The markers come from Markets → Events, so fetch that calendar first.

**Cycle-High Breakout** looks for long monthly bases after a big crash. Its chart opens on Monthly / Max, and the stage appears in the chart header:
- **Watch:** close is just under the ceiling.
- **Breakout:** a monthly close above the ceiling.
- **ATH test:** within 5% of the old peak.
- **ATH breakout:** above the old peak.

**Follow The Leaders** (Mark Minervini) buys stocks that are already leaders, not cheap laggards. A leader has more than doubled off its 6-month low, or ranks in the top 10% of the universe on 6-month return. It then rests in a tight box (10 to 25 days, no deeper than 15%) within 15% of its 52-week high while volume dries up.

Two optional settings in its criteria:

- **lead_anchor**: 0 measures the run and the RS rank over the last lead_days bars (126 ≈ 6 months). 1 measures them from the index's lowest close of the last 252 bars, so leaders are judged from the market bottom they bounced off. If that low is under 20 bars old, lead_days is used. In a long uptrend the low is about a year back, so the lookback is about 12 months.
- **rs_div_drop**: RS divergence. Set it to 5 to keep only boxes where the index fell at least 5% (peak to trough) during the box while the stock held and its RS line (stock ÷ index) is within 2% of its 52-week high. 0 turns it off.
- **Forming:** the box holds today. Put a buy-stop at the box high, shown on the chart as Pivot (box high).
- **Fresh Breakout:** today's close is above yesterday's box high.
- To backtest it the way it's traded, use Entry **At trigger** and Stop **Box low**.

### Reading the research panel
- **Report card** (India): each section is Good, OK or Weak, with reasons. Check **Red flags** first.
- **Delivery bars:** each bar is one session.
  - **Strong:** delivery quantity and % are both above normal, which suggests real buying.
  - **Churn:** high volume but low delivery %, which is mostly intraday trading.
  - **Distribution?:** heavy delivery on a down day.
  - Caution: block deals can inflate a single day, F&O arbitrage adds delivery that isn't directional, and BE-series stocks always show 100%.

---

## 7. Recommendations page

Swing and Positional picks, built from the latest scan results. The page rebuilds after every scan run. Use **India** or **US** to switch countries, **Top** to set how many picks each list shows (default 10), and **Rebuild** to build it again now.

**Swing** (days to about 3 weeks, daily levels)
- A Donchian, VCP, Follow The Leaders or CAR + Darvas breakout in the last 3 bars, or a setup within 3% of its trigger.
- Close above the 20 and 50 DMA, and RVOL at least 1.2 (best of the last 3 bars).
- **Entry** is the close for a breakout, or the trigger for a setup. **Stop** is the nearest support minus a quarter ATR, or 1.5 ATR when no support is close. **Target** is the first resistance above entry, or 3R when there is none. Picks need R:R of 2 or more.

**Positional** (weeks to months, weekly levels)
- A Blue sky, Multi-year base, Cycle-high or IPO base result, or an RS leader (RS rank 90 or more).
- Close above a rising 200 DMA, RS rank 80 or more, and fundamentals not Weak.
- **Stop** is 2% under the nearest weekly support, or 3% under the 200 DMA. **Target** is the next weekly resistance, or Open when there is none.

**Score** (0–100) sets the order of each list, highest first: scans hit (12 each, up to 3), RS rank × 0.3, sector strength (10 if in the top third by 3-month rank, 4 if in the top half), RVOL (up to 10), fundamentals score ÷ 10, and 8 for a fresh breakout. Hover a score to see its parts; the open row shows them too. RS rank is 1–99 within the country's scanned stocks, from 3, 6, 9 and 12-month returns.

**Support and Resistance** are the two nearest levels each way, from clusters of swing highs and lows (the 50 and 200 DMA count as support). ATH marks the all-time high; **Blue sky** means the stock is at or near it with nothing overhead.

**Event** shows the next corporate event: the NSE event calendar for India (refresh it in Markets → Events) and the next earnings date for US (from Yahoo, checked once a day). ⚠ marks an event within 5 days.

India drops stocks under ASM/GSM. Click a row to see its chart with the levels, entry, stop and target, and the full list of reasons. The chart opens under the row; click the row again to close it. **+** adds the stock to a watchlist.

---

## 8. Backtest page

1. Choose the **scan**, **universe** (any stock list in `data/symbols`), **dates** and **capital**. There is no market picker: the market follows the list, and the benchmark comes from Universe Mapping.
2. **Entry:** Next open is the default and the more realistic choice. Signal-day close assumes you buy at the same close that triggered the signal. **At trigger** places a buy-stop at the scan's trigger and fills at the higher of the open and the trigger. CAR + Darvas uses last week's high, and Follow The Leaders uses the box high.
3. **Stop:** % below entry, ATR multiple, **Box low**, or no stop. Box low works only with Follow The Leaders: the stop is the box low of the trade's own setup. Set **ATR below box** to 1 to put it one ATR below the box low; 0 keeps it at the box low. With Risk/Trade set, the position size comes from that stop distance.
4. **Position size:** risk % of capital, a fixed amount, or none (equal weight).
5. **Trailing:** none, fixed %, or ATR Chandelier.
6. **Exits:**
   - **Take-profit %.**
   - **Trend-break days:** exits when price breaks the N-day low. Set it to 0 to turn it off. The default of 20 is on.
   - **Max hold days:** a time exit at the close. 0 = off. Use this when you run without a stop, or positions can stay open forever.
7. **Portfolio:** max concurrent positions, capital per trade, rank by, re-entry cooldown, fixed or compounding size.
8. **Costs:** tick Slippage and Charges for realistic results.
9. Click **Run**. You get the metrics, equity curve, PnL heatmap, closed trades and open positions.
10. **Save** a run by name. Use the **Library** to reopen or delete saved runs.

**Tips**
- If a "no stop + take-profit" test loses money, check whether trend-break is still at 20.
- Open positions at the end are valued at the last close, and they are listed separately.

---

## 9. Momentum page

1. Click **Define Momentum Scan**. Set the name, market, source (symbol list or watchlist), benchmark, Top N, exit rank, capital per trade, minimum quantity and sector tilt.
2. **Run** the scan. Results are ranked by composite score, and stocks failing the trend gate are excluded.
3. **Rebalance** monthly: sell anything ranked worse than the exit rank, then buy the next best to get back to Top N.

---

## 10. Portfolio page

- Create a portfolio with **New Portfolio**, then use **Add Holding** (symbol, buy price, quantity, buy date).
- **Import Holdings from CSV:** columns `Symbol, Buy Price, Quantity, Buy Date`. Download the sample to see the format. Choose append, or **Replace all** (this deletes the existing lots).
- **Exit Check:** switch it on per portfolio and set N (default 20). Holdings that closed below the lowest low of the previous N days are flagged, which signals an exit at the next open.
- **Overview, Holdings, Closed Trades:** summary, sortable tables and CSV export.
- Prices come from the latest candle, so run Download Candle Data first.

---

## 11. Watchlist page

- Add stocks with **+Watch** from any row, or from the watchlist page.
- Use **Manage watchlists** to create, rename, reorder or delete lists.
- When a watchlist stock enters Fresh Breakout, an alert banner appears. Dismiss it once you've looked.

---

## 12. Troubleshooting

| Problem | Fix |
|---|---|
| Changes not showing | Restart `serve.py` (Python changes) and hard refresh (JS/CSS changes) |
| "Benchmark data unavailable" in the research panel | Run Download Candle Data. Index files are restored from the backup folder automatically. Restart `serve.py`. |
| Bhavcopy download added nothing | NSE hasn't published yet, or it's a holiday. Try again later. |
| Fundamentals stuck at "Initialising…" | Restart `serve.py`. Downloads run in a background thread. |
| Scans column or scan lists look stale | Run the scanners again. The Scans column reads the latest scan results directly. |
| RRG says "No sector data" | Download NSE Sector Symbols (Settings), then Download Candle Data. |
| RRG says the benchmark has no candles | Download Candle Data for that market. |
| A stock's chart has a big false gap | Probably a demerger (not adjusted yet). Check the corporate action. |
| `pip` errors | Use `.venv/bin/python -m pip`. |
| Testing POSTs with curl | Get a token from `GET /csrf-token` and send it as `X-CSRF-Token`. |

---

## 13. Where your data lives

| What | Path |
|---|---|
| Candles | `data/candles/india`, `data/candles/us` (Parquet) |
| Point-in-time universes | `data/universe/` |
| Scan states | `data/scanner/screen_state/<market>/` |
| Market data cache | `data/market_data/` |
| Recommendations | `data/market_data/recommendations/`, settings in `data/config/recommendations.json` |
| Backtests | `data/backtests/` |
| Momentum | `data/momentum/` |
| Portfolio | `data/portfolio/` |
| Bhavcopy settings | `data/config/bhav.json` |

Back up your data folder regularly.

*For research and education. Not investment advice.*
