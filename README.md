# Stock Patterns Scanner

A local, end-of-day stock scanning and backtesting dashboard for NSE (India) and US equities. Python backend (`serve.py`), vanilla JavaScript frontend, runs in your browser on your own machine. No live feeds.

---

## What it does

- **Pattern scanners:** VCP, Blue Sky, Multi-Year Base, IPO Base, Donchian Breakout, Cycle-High Breakout (monthly). Each stock moves through `forming` → `fresh_breakout` → `played_out`.
- **Research panel:** chart, report card (performance, valuation, growth, profitability, entry point, red flags), delivery % signal, benchmark comparison.
- **Markets:** breadth, gainers/losers, sector performance and movement, rotation map, Sector Rotation (RRG), FII/DII sentiment, insiders (bulk/block/large deals), news, fundamentals.
- **Backtest:** next-open or close entry, % / ATR / no stop, % or ATR (Chandelier) trailing, take-profit, max-hold exit, trend-break exit, re-entry cooldown, ranking, fixed or compounding sizing. Saved runs with report and drawdown details.
- **Momentum:** composite momentum score with a monthly rebalance workflow.
- **Portfolio:** holdings per portfolio, CSV import, closed trades, N-day-low exit check.
- **Watchlists:** multiple named lists with fresh-breakout alerts.
- **Point-in-time data:** NSE candles and Nifty 500 / Midcap 150 universe built from NSE bhavcopy (2010 onward, delisted names kept, split/bonus adjusted). US S&P 500 history including former members.

---

## Screenshots
![Market Breadth](docs/images/market_breadth.png)
*Shows Market breadth of Indian and US Stocks*

![Market Indices](docs/images/market_indices.png)
*Shows EOD Indices Chart and Option to add more*

![Sector performance](docs/images/sector_performance.png)
*Sector Performance — equal-weighted constituent returns across periods (click a column to sort)*

![Sector Peers](docs/images/sector_peers.png)
*Filtering a Stock shows its peer performance under Sector Performance*

![Stock Fundamentals](docs/images/Fundementals.png)
*View Analysis based on Stock Fundamentals along with score.*

![Stock Scanners](docs/images/Scanners.png)
*Contains a mix of Swing and Positional scanners.*

![Recommendations](docs/images/Recommendations.png)
*Show Recommendations based on the Scan Results.*

![Back-Tester](docs/images/Backtest1.png)

![Back-Tester](docs/images/Backtest2.png)

![Back-Tester](docs/images/Backtest3.png)
*Comprehensive Back-Tester.*

![Momentum Scanner](docs/images/Momentum_Scanner.png)
*Configure and Run Momentum Scanner with Rebalance.*

---

## Requirements

- Linux, macOS or Windows 10/11 with Python 3.10 or newer (on Windows, tick *Add python.exe to PATH* when installing, or use the `py` launcher)
- About 2–4 GB disk for full NSE + US history
- Internet access to NSE, Yahoo Finance, GitHub releases and (optionally) screener.in

---

## Quick start

```bash
git clone https://github.com/ganeshbiyer/stock-patterns.git
cd stock-patterns
./run.sh
```

On **Windows**, double-click `run.bat`, or run it from a Command Prompt:

```bat
git clone https://github.com/ganeshbiyer/stock-patterns.git
cd stock-patterns
run.bat
```

(Or unzip a release zip and run `./run.sh` or `run.bat` inside it.)

Open **http://localhost:8081/**.

`run.sh` creates `.venv` on first start (picks the newest Python 3.10+), installs `requirements.txt`, and reinstalls automatically whenever `requirements.txt` changes. A broken venv is rebuilt.

```bash
./run.sh            # start the dashboard (port 8081)
./run.sh install    # install/update dependencies only
./run.sh install --force
./run.sh scan       # run the daily scans from the command line
PYTHON=/usr/bin/python3.12 ./run.sh   # choose the interpreter for .venv
```

`run.bat` takes the same `app`, `scan` and `install [--force]` arguments. On Windows the venv lives in `.venv\Scripts\`, so install packages by hand with `.venv\Scripts\python -m pip install …`.

---

## First-time Setup

On first start the **Setup** page opens by itself.

1. **Data folder.** Defaults to `<app folder>/data`. Change it here if you want data elsewhere. The choice is saved in `<app folder>/.data_dir`, so each copy of the app keeps its own data.
2. **Choose markets** (India, US), the start year for history, the bhavcopy folder, and whether to download fundamentals.
3. **Start.** Setup creates folders and configs, downloads NSE index/sector lists, NSE bhavcopy history and candles, index/ETF/US candles, optional fundamentals, then builds market data and runs the scans.

Progress shows in the status bar. Completed steps are skipped, so if a step fails (for example an NSE timeout), press Start again and it resumes. Full NSE history from 2010 takes roughly an hour.

After setup, the Setup button lives in the **Settings** tab bar.

---

## Daily routine (after market close)

| Step | Where |
|---|---|
| 1 | Actions → **Download Candle Data** (today's bhavcopy, index closes, US prices) |
| 2 | Actions → **Build Market Data** (breadth, movers, sectors, RRG, sentiment, insiders) |
| 3 | Actions → run the **scanners** |
| 4 | Scanners → Fresh Breakout, open the research panel |
| 5 | Portfolio → Exit Check |

NSE publishes the bhavcopy in the evening; on holidays or before it is out, nothing is added. Run it again later.

---

## Data sources

Patterns ships with **no market data**. Everything below is downloaded by you, on your own machine, when you run Setup or the download actions.

| Source | Used for |
|---|---|
| [NSE India](https://www.nseindia.com) (nseindia.com, archives) | Bhavcopy candles, delivery %, corporate actions, index closes, ETF list, point-in-time universe |
| [NSE Indices](https://www.niftyindices.com) (niftyindices.com) | Index and sector constituent lists |
| [Screener.in](https://www.screener.in) | Indian company fundamentals (results, balance sheet, cash flow, ratios, shareholding) |
| [Yahoo Finance](https://finance.yahoo.com) via [yfinance](https://github.com/ranaroussi/yfinance) | US prices, US fundamentals, ETFs and benchmark indices |
| [nsepython](https://github.com/aeron7/nsepython) | FII/DII sentiment, insider trades, NSE holidays |
| [Google News](https://news.google.com) RSS | Stock news headlines |
| [Wikipedia](https://en.wikipedia.org) | S&P 100 / S&P 500 constituent lists |
| [marketcalls/india-index-pit-universe](https://github.com/marketcalls/india-index-pit-universe) (MIT licence) | NSE index membership history |
| [Johnbrick123/sp500-data](https://github.com/Johnbrick123/sp500-data) | US S&P 500 membership history, including delisted members |

**Please note**

- Patterns is not affiliated with, endorsed by or sponsored by NSE, NSE Indices, Screener.in, Yahoo, Google, Wikipedia or any other source above. Their names and trademarks belong to their owners.
- All data stays the property of its provider. Use it only for your own personal, non-commercial research, and do not redistribute the downloaded data.
- You are responsible for following each provider's terms of use. Downloads are throttled (for example, 3 seconds between Screener.in requests); please don't remove the delays or run downloads more often than you need.
- The GitHub datasets are downloaded at run time and are not bundled. The marketcalls dataset is MIT-licensed, Copyright (c) its authors; see its repository for the licence text.
- Data can be delayed, incomplete or wrong, and sites can change or block access at any time.

---

## Data folder layout

```
<DATA_DIR>/
├── config/             markets, benchmark, bhav.json, setup_state.json
├── candles/india/      <SYMBOL>.parquet
├── candles/us/         <SYMBOL>.parquet
├── universe/           nse_pit.parquet, us_pit.parquet, corp-action and ETF caches
├── symbols/            index and universe CSVs
├── sectors/            combined.csv, us_industries.csv
├── market_data/        breadth, movers, sectors, RRG, delivery, sentiment, insiders
├── scanner/            screen_state/<market>/, groups, rejected
├── backtests/          saved runs
├── momentum/           momentum results
├── portfolio/          holdings, closed trades, exit checks
├── fundemental/        india/, us/
└── watchlists/
```

Override the folder for one run with `STOCKPATTERNS_DATA_DIR=/path ./run.sh`.

---

## Project layout

```
Patterns/
├── serve.py            HTTP server and API
├── run.sh              launcher for Linux/macOS (venv check, install, start)
├── run.bat             launcher for Windows
├── requirements.txt
├── docs/               FEATURES.md, USERGUIDE.md (+ .html)
└── src/
    ├── html/           page templates (dashboard, setup, settings, backtest…)
    ├── static/         dashboard.js, dashboard.css
    ├── services/       setup, market data, backtest, portfolio, momentum, jobs…
    ├── scanners/       pattern scanners, backtest engine, downloads, sentiment, RRG
    ├── utilities/      bhav_pit, us_pit, delivery, sectors, ATR tools
    ├── api/            FastAPI routes (v1)
    └── data/starter/   starter configs copied into a new data folder
```

---

## Troubleshooting

- **Something fails after changing Python files:** restart `./run.sh`.
- **UI looks stale after an update:** hard refresh the browser (Ctrl+Shift+R).
- **Build Market Data reports failures:** the status bar names the failed parts. Sentiment and insiders need NSE to be reachable.
- **Installing a package by hand:** use `.venv/bin/python -m pip install …`.
- More in `docs/USERGUIDE.md`.

---

## Known limits

- Delivery data starts in late 2019.
- Demergers are not adjusted in bhavcopy candles.
- Backtests do not yet filter by point-in-time universe membership.
- RRG values are an approximation and differ from StockCharts.

---

## License

Copyright (C) 2026 Ganesh Iyer

This program is free software: you can redistribute it and/or modify it under the terms of the GNU General Public License as published by the Free Software Foundation, either version 3 of the License, or (at your option) any later version.

This program is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See [LICENSE](./LICENSE) for details.

## Disclaimer

For research and education only. End-of-day data, provided as is with no warranty of accuracy or completeness. Nothing in this app is investment advice or a recommendation to buy or sell any security. Do your own research or consult a registered adviser before investing.
