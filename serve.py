#!/usr/bin/env python3
"""
serve.py — Local server for the Stock Patterns dashboard.

Endpoints:
    GET  /                    -> serves dashboard.html (and any static file)
    GET  /config              -> returns data/config.json (market -> symbol file map)
    GET  /breadth             -> market breadth stats (?market=X)
    GET  /sector-performance  -> sector equal-weighted performance (?market=X&period=1m)
    GET  /sector-rotation     -> sector rotation map (?market=X&period=1m)
    GET  /sector-movement     -> month-over-month sector movement (?market=X&period=1m)
    POST /build-market-data   -> pre-compute & cache all market data (body: {"markets": [...]})
    POST /run-scan            -> runs src/scanners/run_daily_screens.py, returns JSON result
    GET  /download-status   -> returns last download status (?market=X optional)
    POST /download-candles    -> ensures candle CSVs exist for selected markets
    POST /download-us-pit     -> S&P 500 point-in-time candles + universe (sp500-data)
    POST /download-sector-symbols -> downloads NSE sector symbol lists, builds combined.csv
    POST /run-momentum-scan   -> runs src/scanners/momentum_scanner.py for one market

Run this from the Patterns root directory.
"""

from __future__ import annotations

import csv
import json
import math
import os
import shutil
import subprocess
import sys
import threading
import uuid
import re
from datetime import date, datetime, timedelta
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import unquote, urlparse

# Windows: make this process and every script it starts read and write UTF-8
# (the console default there is cp1252, which breaks on non-ASCII text).
os.environ.setdefault("PYTHONUTF8", "1")
os.environ.setdefault("PYTHONIOENCODING", "utf-8")
if os.name == "nt":
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(errors="replace")
        except Exception:
            pass

import pandas as pd
import holidays

from src.services.watchlist_service import WatchlistService
from src.services.portfolio_service import PortfolioService
from src.services.momentum_service import MomentumService
from src.services.market_data_service import MarketDataService
from src.services.backtest_service import BacktestService
from src.services.fundamentals_service import FundamentalsService
from src.services.job_service import JobService
from src.services.setup_service import SetupService, seed_data_dir

ROOT = Path(__file__).resolve().parent
SCANNER_DIR = ROOT / "src" / "scanners"
# The data-folder choice is stored per installation in <app>/.data_dir (the
# Setup page writes it); with none, data lives in <app>/data. The old per-user
# ~/.stockpatterns_data_dir is honoured only when it points inside this app
# folder, so a fresh copy of the app never picks up another install's data.
_APP_ROOT = next((p for p in Path(__file__).resolve().parents if (p / "serve.py").exists()),
                 Path(__file__).resolve().parent)
_PREFS_FILE = _APP_ROOT / ".data_dir"
_LEGACY_PREFS_FILE = Path.home() / ".stockpatterns_data_dir"
_DEFAULT_DATA_DIR = _APP_ROOT / "data"


def _read_saved_data_dir() -> Path | None:
    """The data folder saved for this installation, if it exists."""
    for prefs, inside_app_only in ((_PREFS_FILE, False), (_LEGACY_PREFS_FILE, True)):
        try:
            if not prefs.exists():
                continue
            saved = Path(prefs.read_text(encoding="utf-8").strip()).expanduser()
            if not saved.is_absolute() or not saved.exists():
                continue
            if inside_app_only:
                try:
                    saved.resolve().relative_to(_APP_ROOT)
                except ValueError:
                    continue
            return saved
        except Exception:
            pass
    return None


def _sanitize_for_json(obj):
    """Recursively replace NaN/Inf float values with None so json.dumps(allow_nan=False) never raises.

    Backtest results can contain NaN or Inf (e.g. Sharpe with zero std dev,
    profit factor with zero gross loss, trade PnL on missing price data).
    Without sanitization, json.dumps(allow_nan=False) raises ValueError before
    send_response() is called, leaving the HTTP connection half-open and the
    browser seeing net::ERR_EMPTY_RESPONSE.
    """
    if isinstance(obj, float):
        if math.isnan(obj) or math.isinf(obj):
            return None
        return obj
    if isinstance(obj, dict):
        return {k: _sanitize_for_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_for_json(v) for v in obj]
    return obj


# Default data dir is a user-writable location (<app>/data) so that
# candle downloads, scan results, and state files can be written even when the
# package is installed in read-only site-packages. Override with the
# STOCKPATTERNS_DATA_DIR environment variable to use a custom location.
# Must stay consistent with stockpatterns/serve.py's DATA_DIR default.
_DATA_DIR_ENV = os.environ.get("STOCKPATTERNS_DATA_DIR")
# main() exports STOCKPATTERNS_DATA_DIR for child processes, so remember
# whether the user set it (then the Setup page can't change the folder).
if _DATA_DIR_ENV and not os.environ.get("STOCKPATTERNS_DATA_DIR_AUTO"):
    os.environ["STOCKPATTERNS_DATA_DIR_USER"] = "1"
if _DATA_DIR_ENV:
    DATA_DIR = Path(_DATA_DIR_ENV).resolve()
else:
    _saved = _read_saved_data_dir()
    DATA_DIR = _saved.resolve() if _saved else _DEFAULT_DATA_DIR
SYMBOLS_DIR = DATA_DIR / "symbols"
DEFAULT_PORT = 8080

# ---------- Domain data directories (bounded contexts) ----------
# Separating per-domain files reduces cross-page contamination:
# settings, watchlists, portfolio, momentum, scanner state, market data.
WATCHLISTS_DIR = DATA_DIR / "watchlists"
SCANNER_DATA_DIR = DATA_DIR / "scanner"
PORTFOLIO_DIR = DATA_DIR / "portfolio"
MOMENTUM_DIR = DATA_DIR / "momentum"
MARKET_DATA_DIR = DATA_DIR / "market_data"
CONFIG_DIR = DATA_DIR / "config"

CONFIG_PATH = CONFIG_DIR / "config.json"
STATE_DIR = SCANNER_DATA_DIR / "screen_state"

# Thread safety for the threaded HTTP server.
# Guards shared JSON file writes (watchlists.json, alerts.json, scanner_criteria.json)
# so concurrent request threads don't clobber each other.
STATE_LOCK = threading.Lock()
# Guards scan subprocess launches so two tabs can't start overlapping scans.
SCAN_LOCK = threading.Lock()
# Guards group jobs (download → build → scan) so only one group runs at a time
# and steps don't overlap with direct download/scan requests.
GROUP_LOCK = threading.Lock()
# CSRF protection: a single server-generated token that must be sent as the
# X-CSRF-Token header on every POST request. Regenerated on server restart.
CSRF_TOKEN = uuid.uuid4().hex

# Watchlist service — owns watchlists.json and alerts.json data operations.
watchlist_service = WatchlistService(WATCHLISTS_DIR, SYMBOLS_DIR, STATE_DIR, SCANNER_DIR, STATE_LOCK)

# Portfolio service — owns portfolio.json and closed_trades.json data operations.
portfolio_service = PortfolioService(PORTFOLIO_DIR, STATE_LOCK)

# Momentum service — owns momentum_scans.json, snapshots, rebalance logic,
# and momentum lists config in scanner_lists.json.
momentum_service = MomentumService(
    MOMENTUM_DIR,
    SCANNER_DIR,
    DATA_DIR,
    SCANNER_DATA_DIR,
    ROOT,
    STATE_LOCK,
    SCAN_LOCK,
    watchlist_service,
    portfolio_service,
)

# Market data service — owns breadth, top-movers, sector performance/rotation,
# download status, candle download, and market data build operations.
market_data_service = MarketDataService(
    MARKET_DATA_DIR,
    SCANNER_DIR,
    DATA_DIR,
    ROOT,
    STATE_LOCK,
    GROUP_LOCK,
)


def safe_write_json(path: Path, data: dict) -> None:
    """Atomically write JSON data to *path* under STATE_LOCK.

    Writes to a sibling .tmp file, then os.replace()s it into place so readers
    never see a partially-written file. All callers must hold (or be happy to
    acquire) STATE_LOCK; this function acquires it itself so every JSON write
    is consistently protected.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with STATE_LOCK:
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(tmp, path)

# ---------- Group job store (EOD grouped actions) ----------
GROUP_JOBS: dict = {}  # job_id -> {status, step, step_name, percent, error, output, country, started, finished, steps_completed}
GROUP_JOBS_DIR = SCANNER_DATA_DIR / "groups"

# Group job service — owns GROUP_JOBS download → build → scan pipeline.
job_service = JobService(
    GROUP_JOBS_DIR,
    SCANNER_DIR,
    ROOT,
    STATE_LOCK,
    GROUP_LOCK,
    SCAN_LOCK,
)

# First-time setup (Setup page): folders, configs, downloads, first build.
setup_service = SetupService(DATA_DIR, ROOT, SCANNER_DIR, GROUP_LOCK, SCAN_LOCK)

# ---------- Backtest job store (async backtest engine) ----------
BACKTEST_LOCK = threading.Lock()
BACKTEST_JOBS: dict = {}  # job_id -> {status, step, percent, error, result, metrics, started, finished}
BACKTEST_JOBS_DIR = DATA_DIR / "backtests"
LIBRARY_DIR = DATA_DIR / "library"

# Backtest service — owns backtest jobs + library operations.
backtest_service = BacktestService(
    BACKTEST_JOBS_DIR,
    LIBRARY_DIR,
    SCANNER_DIR,
    ROOT,
    SCANNER_DATA_DIR,
    STATE_LOCK,
    BACKTEST_LOCK,
)

# ---------- Holiday calendars for trading-day staleness ----------
US_HOLIDAYS = holidays.US()  # federal holidays (good proxy for NYSE/NASDAQ closures)
IN_HOLIDAYS_CACHE = DATA_DIR / "holidays_in.json"


def _load_indian_holidays():
    """Load NSE trading holidays, cached locally to avoid repeated nsepython network calls."""
    try:
        if IN_HOLIDAYS_CACHE.exists():
            cached = json.loads(IN_HOLIDAYS_CACHE.read_text(encoding="utf-8"))
            cached_dates = {date.fromisoformat(d) for d in cached}
            # Refresh if older than 7 days
            cache_mtime = IN_HOLIDAYS_CACHE.stat().st_mtime
            cache_date = datetime.fromtimestamp(cache_mtime).date()
            if (datetime.now().date() - cache_date) < timedelta(days=7):
                return cached_dates
    except Exception:
        pass
    try:
        from nsepython import nse_holidays  # type: ignore[import-untyped]  # lazy import: network call
        raw = nse_holidays()
        # nse_holidays returns a list of date strings like 'DD-MMM-YYYY'
        holidays_set = set()
        for entry in raw:
            dstr = entry if isinstance(entry, str) else entry.get("date", "") if isinstance(entry, dict) else str(entry)
            try:
                holidays_set.add(datetime.strptime(dstr, "%d-%b-%Y").date())
            except Exception:
                continue
        with STATE_LOCK:
            IN_HOLIDAYS_CACHE.write_text(
                json.dumps(sorted(d.isoformat() for d in holidays_set), indent=2), encoding="utf-8"
            )
        return holidays_set
    except Exception:
        # Fallback: no Indian holidays (weekend-only exclusion)
        return set()


def trading_days_between(start_dt: date, end_dt: date, is_indian: bool = False) -> int:
    """Count trading days strictly between start_dt and end_dt.

    Excludes weekends and market holidays. Neither start_dt nor end_dt is
    counted, so a candle from the last working day reads as 0 days old
    ("today") until a subsequent trading day passes without new data.
    Returns 0 if start_dt >= end_dt.
    """
    if start_dt >= end_dt:
        return 0
    in_holidays = _load_indian_holidays() if is_indian else set()
    count = 0
    d = start_dt + timedelta(days=1)  # start exclusive: don't count the data date itself
    while d < end_dt:  # end exclusive: don't count today (incomplete)
        if d.weekday() < 5:  # Mon-Fri
            if is_indian and d in in_holidays:
                pass  # Indian market holiday
            elif not is_indian and d in US_HOLIDAYS:
                pass  # US market holiday
            else:
                count += 1
        d = date.fromordinal(d.toordinal() + 1)
    return count


# Fundamentals service — owns fundamentals download + normalized data reads.
fundamentals_service = FundamentalsService(
    MARKET_DATA_DIR,
    SCANNER_DIR,
    ROOT,
    STATE_LOCK,
    GROUP_LOCK,
    trading_days_between=trading_days_between,
)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # silence default stderr logging
        sys.stderr.write("%s - - [%s] %s\n" % (self.address_string(), self.log_date_time_string(), fmt % args))

    # ---------- GET: serve static files ----------
    def do_GET(self):
        path = self.path.split("?", 1)[0]

        if path == "/config":
            self._serve_config()
            return

        if path == "/data-dir":
            self._serve_data_dir()
            return

        if path == "/setup-status":
            self._json(200, setup_service.status())
            return

        if path == "/csrf-token":
            self._json(200, {"ok": True, "csrf_token": CSRF_TOKEN})
            return

        if path == "/candles":
            from urllib.parse import urlparse, parse_qs
            params = parse_qs(urlparse(self.path).query)
            result = market_data_service.get_candles(
                params.get("ticker", [""])[0],
                params.get("market", [None])[0],
            )
            status = result.pop("status", 200)
            self._json(status, result)
            return

        if path == "/breadth":
            from urllib.parse import urlparse, parse_qs
            parsed = urlparse(self.path)
            params = parse_qs(parsed.query)
            market = params.get("market", [None])[0]
            result = market_data_service.get_breadth(market)
            status = result.pop("status", 200)
            self._json(status, result)
            return

        if path == "/top-movers":
            from urllib.parse import urlparse, parse_qs
            parsed = urlparse(self.path)
            params = parse_qs(parsed.query)
            market = params.get("market", [None])[0]
            period = params.get("period", ["1d"])[0]
            top_n = params.get("top_n", ["20"])[0]
            result = market_data_service.get_top_movers(market, period=period, top_n=top_n)
            status = result.pop("status", 200)
            self._json(status, result)
            return

        if path == "/sector-performance":
            from urllib.parse import urlparse, parse_qs
            parsed = urlparse(self.path)
            params = parse_qs(parsed.query)
            market = params.get("market", [None])[0]
            period = params.get("period", ["1m"])[0]
            result = market_data_service.get_sector_performance(market, period=period)
            status = result.pop("status", 200)
            self._json(status, result)
            return

        if path == "/sector-peers":
            from urllib.parse import urlparse, parse_qs
            parsed = urlparse(self.path)
            params = parse_qs(parsed.query)
            market = params.get("market", [None])[0]
            sector = params.get("sector", [None])[0]
            period = params.get("period", ["1m"])[0]
            result = market_data_service.get_sector_peers(market, sector, period=period)
            status = result.pop("status", 200)
            self._json(status, result)
            return

        if path == "/sector-rotation":
            from urllib.parse import urlparse, parse_qs
            parsed = urlparse(self.path)
            params = parse_qs(parsed.query)
            market = params.get("market", [None])[0]
            period = params.get("period", ["1m"])[0]
            top_n = params.get("top_n", ["5"])[0]
            result = market_data_service.get_sector_rotation(market, period=period, top_n=top_n)
            status = result.pop("status", 200)
            self._json(status, result)
            return

        if path == "/sector-movement":
            from urllib.parse import urlparse, parse_qs
            parsed = urlparse(self.path)
            params = parse_qs(parsed.query)
            market = params.get("market", [None])[0]
            period = params.get("period", ["1m"])[0]
            result = market_data_service.get_sector_movement(market, period=period)
            status = result.pop("status", 200)
            self._json(status, result)
            return

        if path == "/sector-history":
            from urllib.parse import urlparse, parse_qs
            parsed = urlparse(self.path)
            params = parse_qs(parsed.query)
            market = params.get("market", [None])[0]
            sector = params.get("sector", [None])[0]
            period = params.get("period", ["1m"])[0]
            result = market_data_service.get_sector_history(market, sector, period=period)
            status = result.pop("status", 200)
            self._json(status, result)
            return

        if path == "/sector-rrg":
            from urllib.parse import urlparse, parse_qs
            parsed = urlparse(self.path)
            params = parse_qs(parsed.query)
            market = params.get("market", [None])[0]
            result = market_data_service.get_sector_rrg(
                market,
                timeframe=params.get("timeframe", ["weekly"])[0],
                tail=params.get("tail", ["5"])[0],
            )
            status = result.pop("status", 200)
            self._json(status, result)
            return

        if path == "/stock-sector":
            from urllib.parse import urlparse, parse_qs
            parsed = urlparse(self.path)
            params = parse_qs(parsed.query)
            market = params.get("market", [None])[0]
            ticker = params.get("ticker", [None])[0]
            result = market_data_service.get_stock_sector(market, ticker)
            status = result.pop("status", 200)
            self._json(status, result)
            return

        if path == "/watchlist":
            self._serve_watchlist()
            return

        if path == "/watchlist/alerts":
            self._serve_watchlist_alerts()
            return

        if path == "/watchlist/lists":
            self._serve_watchlist_lists()
            return

        if path == "/symbols/search":
            self._serve_symbols_search()
            return

        if path == "/symbols/validate":
            self._serve_symbols_validate()
            return

        if path == "/universe-count":
            self._serve_universe_count()
            return

        if path == "/symbol-lists":
            self._serve_symbol_lists()
            return

        if path.startswith("/symbols/universe"):
            self._serve_symbols_universe()
            return

        if path == "/download-status":
            from urllib.parse import urlparse, parse_qs
            parsed = urlparse(self.path)
            params = parse_qs(parsed.query)
            market = params.get("market", [None])[0]
            result = market_data_service.get_download_status(market=market)
            self._json(200, result)
            return

        if path.startswith("/group-status/"):
            job_id = path.split("/", 2)[2]
            result = job_service.get_group_status(job_id)
            if not result.get("ok"):
                result = fundamentals_service.get_group_status(job_id)
            # Job status ("running"/"completed"/"failed") lives in the body;
            # always return HTTP 200 so polling never crashes on a string status.
            self._json(200, result)
            return

        if path.startswith("/backtest-status/"):
            job_id = path.split("/", 2)[2]
            result = backtest_service.get_backtest_status(job_id)
            self._json(200, result)
            return

        if path.startswith("/backtest-status-light/"):
            job_id = path.split("/", 2)[2]
            result = backtest_service.get_backtest_status_light(job_id)
            self._json(200, result)
            return

        if path.startswith("/backtest-result/"):
            job_id = path.split("/", 2)[2]
            result = backtest_service.get_backtest_result(job_id)
            self._json(200, result)
            return

        if path == "/backtest-jobs":
            result = backtest_service.get_backtest_jobs()
            self._json(200, result)
            return

        if path == "/library/list":
            result = backtest_service.get_library_list()
            status = result.pop("status", 200)
            self._json(status, result)
            return

        if path.startswith("/library/scan/"):
            lib_id = path[len("/library/scan/"):]
            result = backtest_service.get_library_scan(lib_id)
            status = result.pop("status", 200)
            self._json(status, result)
            return

        if path == "/scanner-lists":
            self._serve_scanner_lists()
            return

        if path == "/momentum-scans":
            result = momentum_service.get_scans()
            self._json(200, result)
            return

        if path == "/benchmarks":
            self._serve_benchmarks()
            return

        if path == "/universe-benchmarks":
            self._serve_universe_benchmarks()
            return

        if path == "/markets":
            self._serve_markets()
            return

        if path == "/countries":
            self._serve_countries()
            return

        if path == "/scan-criteria":
            self._serve_scan_criteria()
            return

        if path == "/closed-trades":
            from urllib.parse import urlparse, parse_qs
            parsed = urlparse(self.path)
            params = parse_qs(parsed.query)
            market = params.get("market", [None])[0]
            result = portfolio_service.get_closed_trades(market=market)
            self._json(200, result)
            return

        if path == "/portfolio":
            from urllib.parse import urlparse, parse_qs
            parsed = urlparse(self.path)
            params = parse_qs(parsed.query)
            market = params.get("market", [None])[0]
            result = portfolio_service.get_portfolio(market=market)
            self._json(200, result)
            return

        if path == "/portfolio-holdings":
            from urllib.parse import urlparse, parse_qs
            parsed = urlparse(self.path)
            params = parse_qs(parsed.query)
            portfolio_name = params.get("portfolio", [None])[0]
            result = portfolio_service.get_all_holdings(portfolio_name=portfolio_name)
            self._json(200, result)
            return

        if path == "/portfolio-exit-check":
            from urllib.parse import urlparse, parse_qs
            params = parse_qs(urlparse(self.path).query)
            portfolio_name = params.get("portfolio", [None])[0]
            self._json(200, portfolio_service.exit_signals(portfolio=portfolio_name))
            return

        if path == "/current-prices":
            from urllib.parse import urlparse, parse_qs
            parsed = urlparse(self.path)
            params = parse_qs(parsed.query)
            market = params.get("market", [None])[0]
            result = portfolio_service.current_prices(market=market)
            status = result.pop("status", 200)
            self._json(status, result)
            return

        if path == "/momentum-snapshot":
            from urllib.parse import urlparse, parse_qs
            parsed = urlparse(self.path)
            params = parse_qs(parsed.query)
            scan_key = params.get("scan_key", [None])[0]
            market = params.get("market", [None])[0]
            result = momentum_service.get_snapshot(scan_key, market)
            status = result.pop("status", 200)
            self._json(status, result)
            return

        if path == "/news":
            self._serve_news()
            return

        if path == "/sentiment":
            self._serve_sentiment()
            return

        if path == "/sentiment-history":
            self._serve_sentiment_history()
            return

        if path == "/insiders":
            self._serve_insiders()
            return

        if path == "/insiders-history":
            self._serve_insiders_history()
            return

        if path == "/events":
            self._serve_events()
            return

        if path in ("/recommendations", "/recommendations-settings"):
            try:
                from urllib.parse import urlparse, parse_qs
                sys.path.insert(0, str(SCANNER_DIR))
                import recommendations as _rec  # type: ignore[import-not-found]
                if path == "/recommendations-settings":
                    self._json(200, {"ok": True, "settings": _rec.load_settings()})
                else:
                    country = parse_qs(urlparse(self.path).query).get("country", ["india"])[0]
                    self._json(200, _rec.get(country))
            except Exception as exc:  # pragma: no cover
                self._json(500, {"ok": False, "error": str(exc)})
            return

        if path in ("/indices", "/indices-available"):
            try:
                from urllib.parse import urlparse, parse_qs
                sys.path.insert(0, str(SCANNER_DIR))
                import indices as _idx  # type: ignore[import-not-found]
                country = parse_qs(urlparse(self.path).query).get("country", ["India"])[0]
                self._json(200, _idx.get_indices(country) if path == "/indices" else _idx.available(country))
            except Exception as exc:  # pragma: no cover
                self._json(500, {"ok": False, "error": str(exc)})
            return

        if path == "/stock-metrics":
            result = fundamentals_service.get_stock_metrics(self.path)
            status = result.pop("status", 200)
            self._json(status, result)
            return

        if path == "/fundamentals/symbols":
            from urllib.parse import urlparse, parse_qs
            _m = parse_qs(urlparse(self.path).query).get("market", [None])[0]
            result = fundamentals_service.get_fundamentals_symbols(market=_m)
            status = result.pop("status", 200)
            self._json(status, result)
            return

        if path.startswith("/fundamentals/normalized/"):
            # path may include query string; take the path part only.
            symbol = path.split("?", 1)[0].split("/", 3)[3]
            from urllib.parse import urlparse, parse_qs
            parsed = urlparse(self.path)
            params = parse_qs(parsed.query)
            market = params.get("market", [None])[0]
            result = fundamentals_service.get_fundamentals_normalized(symbol, market=market)
            status = result.pop("status", 200)
            self._json(status, result)
            return

        if path.startswith("/fundamentals/analysis/"):
            from urllib.parse import urlparse, parse_qs, unquote as _unq
            parsed = urlparse(self.path)
            symbol = _unq(parsed.path.split("/", 3)[3])
            market = parse_qs(parsed.query).get("market", [None])[0]
            result = fundamentals_service.get_fundamentals_analysis(symbol, market=market)
            status = result.pop("status", 200)
            self._json(status, result)
            return

        if path == "/fundamentals/summary":
            from urllib.parse import urlparse, parse_qs
            market = parse_qs(urlparse(self.path).query).get("market", [None])[0]
            result = fundamentals_service.get_fundamentals_summary(market=market)
            status = result.pop("status", 200)
            self._json(status, result)
            return

        if path == "/data-freshness":
            from urllib.parse import urlparse, parse_qs
            parsed = urlparse(self.path)
            params = parse_qs(parsed.query)
            market = params.get("market", [None])[0]
            result = fundamentals_service.get_data_freshness(market=market)
            status = result.pop("status", 200)
            self._json(status, result)
            return

        # Serve static assets (CSS, JS) from src/static/
        if path.startswith("/static/"):
            file_path = ROOT / "src" / path.lstrip("/")
            self._serve_file(file_path)
            return

        # Serve page HTML files from src/html/ (avoid conflict with API endpoints like /portfolio)
        page_map = {
            "": "dashboard.html",
            "/": "dashboard.html",
            "/dashboard": "dashboard.html",
            "/dashboard.html": "dashboard.html",
            "/page/market": "market.html",
            "/page/watchlist": "watchlist.html",
            "/page/scanner": "scanner.html",
            "/page/momentum": "momentum.html",
            "/page/portfolio": "portfolio.html",
            "/page/settings": "settings.html",
            "/page/sectors": "sectors.html",
            "/page/backtest": "backtest.html",
            "/page/recommendations": "recommendations.html",
            "/page/setup": "setup.html",
        }
        if path in page_map:
            file_path = ROOT / "src" / "html" / page_map[path]
            self._serve_file(file_path)
            return

        # Serve /data/<path> from the user-chosen DATA_DIR (so fundamentals/candles
        # tables work regardless of where data is stored).
        if path.startswith("/data/"):
            rel = unquote(path[len("/data/"):])
            file_path = DATA_DIR / rel
            self._serve_file(file_path)
            return

        # Fallback: serve only whitelisted static paths from root (no path traversal).
        path = unquote(path)
        rel = path.lstrip("/")
        # Reject any attempt to escape the root via ".." or absolute paths.
        if ".." in rel.split("/") or rel.startswith("/") or rel == "":
            self._json(403, {"ok": False, "error": "Forbidden path"})
            return
        file_path = (ROOT / rel).resolve()
        # Ensure the resolved path stays within ROOT.
        try:
            file_path.relative_to(ROOT)
        except ValueError:
            self._json(403, {"ok": False, "error": "Forbidden path"})
            return
        self._serve_file(file_path)

    # ---------- GET /config ----------
    def _serve_config(self):
        try:
            if CONFIG_PATH.exists():
                data = CONFIG_PATH.read_bytes()
                ctype = "application/json; charset=utf-8"
            else:
                data = b"{}"
                ctype = "application/json; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.end_headers()
            self.wfile.write(data)
        except Exception as exc:
            self._json(500, {"ok": False, "error": str(exc)})

    # ---------- GET /data-dir ----------
    def _serve_data_dir(self):
        """Return the resolved DATA_DIR path so the frontend can construct
        correct file URLs for candles, scan results, etc. regardless of where
        the user chose to store data."""
        try:
            self._json(200, {"ok": True, "data_dir": str(DATA_DIR)})
        except Exception as exc:
            self._json(500, {"ok": False, "error": str(exc)})










    # ---------- GET /watchlist/lists ----------
    def _serve_watchlist_lists(self):
        try:
            result = watchlist_service.get_lists()
            self._json(200, {
                "ok": True,
                "lists": result["lists"],
                "active_list": result["active_list"],
            })
        except Exception as exc:
            self._json(500, {"ok": False, "error": str(exc)})

    # ---------- GET /watchlist ----------
    def _serve_watchlist(self):
        try:
            result = watchlist_service.get_watchlist()
            self._json(200, result)
        except Exception as exc:
            self._json(500, {"ok": False, "error": str(exc)})

    # ---------- GET /watchlist/alerts ----------
    def _serve_watchlist_alerts(self):
        try:
            result = watchlist_service.get_alerts()
            self._json(200, result)
        except Exception as exc:
            self._json(500, {"ok": False, "error": str(exc)})

    # ---------- POST /watchlist/alerts/dismiss ----------
    def _handle_watchlist_alerts_dismiss(self, payload):
        try:
            alert_id = payload.get("id")
            symbol = payload.get("symbol")
            result = watchlist_service.dismiss_alert(alert_id=alert_id, symbol=symbol)
            status = result.pop("status", 200)
            self._json(status, result)
        except Exception as exc:
            self._json(500, {"ok": False, "error": str(exc)})

    # ---------- POST /watchlist/alerts/generate ----------
    def _handle_watchlist_alerts_generate(self, payload):
        """Manually trigger alert generation for watchlist stocks in fresh_breakout."""
        try:
            market = payload.get("market")
            result = watchlist_service.generate_alerts(market=market)
            self._json(200, result)
        except Exception as exc:
            self._json(500, {"ok": False, "error": str(exc)})

    # ---------- POST /watchlist/switch ----------
    def _handle_watchlist_switch(self, payload):
        try:
            name = payload.get("name")
            if not name:
                return self._json(400, {"ok": False, "error": "name is required"})
            result = watchlist_service.switch_list(name)
            status = result.pop("status", 200)
            self._json(status, result)
        except Exception as exc:
            self._json(500, {"ok": False, "error": str(exc)})

    # ---------- POST /watchlist/add ----------
    def _handle_watchlist_add(self, payload):
        try:
            symbol = payload.get("symbol")
            watchlist_name = payload.get("watchlist")
            result = watchlist_service.add_symbol(symbol, watchlist_name)
            status = result.pop("status", 200)
            self._json(status, result)
        except Exception as exc:
            self._json(500, {"ok": False, "error": str(exc)})

    # ---------- POST /watchlist/add-bulk ----------
    def _handle_watchlist_add_bulk(self, payload):
        try:
            symbols = payload.get("symbols") or []
            watchlist_name = payload.get("watchlist")
            result = watchlist_service.add_bulk(symbols, watchlist_name)
            status = result.pop("status", 200)
            self._json(status, result)
        except Exception as exc:
            self._json(500, {"ok": False, "error": str(exc)})

    # ---------- POST /watchlist/remove ----------
    def _handle_watchlist_remove(self, payload):
        try:
            symbol = payload.get("symbol")
            result = watchlist_service.remove_symbol(symbol)
            status = result.pop("status", 200)
            self._json(status, result)
        except Exception as exc:
            self._json(500, {"ok": False, "error": str(exc)})

    # ---------- POST /watchlist/create ----------
    def _handle_watchlist_create(self, payload):
        try:
            name = payload.get("name")
            result = watchlist_service.create_list(name)
            status = result.pop("status", 200)
            self._json(status, result)
        except Exception as exc:
            self._json(500, {"ok": False, "error": str(exc)})

    # ---------- POST /watchlist/delete ----------
    def _handle_watchlist_delete(self, payload):
        try:
            name = payload.get("name")
            result = watchlist_service.delete_list(name)
            status = result.pop("status", 200)
            self._json(status, result)
        except Exception as exc:
            self._json(500, {"ok": False, "error": str(exc)})

    # ---------- POST /watchlist/rename ----------
    def _handle_watchlist_rename(self, payload):
        try:
            old_name = payload.get("old_name")
            new_name = payload.get("new_name")
            result = watchlist_service.rename_list(old_name, new_name)
            status = result.pop("status", 200)
            self._json(status, result)
        except Exception as exc:
            self._json(500, {"ok": False, "error": str(exc)})

    # ---------- GET /symbols/search ----------
    def _serve_symbols_search(self):
        try:
            from urllib.parse import urlparse, parse_qs
            import csv
            parsed = urlparse(self.path)
            params = parse_qs(parsed.query)
            q = (params.get("q", [None])[0] or "").strip().upper()
            limit = int(params.get("limit", ["20"])[0])
            if not q:
                return self._json(200, {"ok": True, "symbols": []})

            matches = []
            seen = set()

            from scanner_base import _market_first_by_country  # type: ignore[import-not-found]
            _india_market = _market_first_by_country("India")
            _us_market = _market_first_by_country("US")
            _india_name = _india_market.get("name", "Indian Stocks") if _india_market else "Indian Stocks"
            _us_name = _us_market.get("name", "US Stocks") if _us_market else "US Stocks"

            # Search Nifty 500 (Indian)
            nifty_path = DATA_DIR / "symbols" / "nifty500.csv"
            if nifty_path.exists():
                with nifty_path.open(newline="", encoding="utf-8") as f:
                    reader = csv.DictReader(f)
                    for row in reader:
                        sym = (row.get("Symbol") or "").strip().upper()
                        if sym and sym.startswith(q) and sym not in seen:
                            seen.add(sym)
                            matches.append({
                                "symbol": sym,
                                "name": (row.get("Company Name") or "").strip(),
                                "market": _india_name,
                            })
                            if len(matches) >= limit:
                                break

            # Search SP500 (US)
            if len(matches) < limit:
                sp_path = DATA_DIR / "symbols" / "sp500.csv"
                if sp_path.exists():
                    with sp_path.open(newline="", encoding="utf-8") as f:
                        reader = csv.DictReader(f)
                        for row in reader:
                            sym = (row.get("Symbol") or "").strip().upper()
                            if sym and sym.startswith(q) and sym not in seen:
                                seen.add(sym)
                                matches.append({
                                    "symbol": sym,
                                    "name": (row.get("Company Name") or "").strip(),
                                    "market": _us_name,
                                })
                                if len(matches) >= limit:
                                    break

            self._json(200, {"ok": True, "query": q, "symbols": matches})
        except Exception as exc:
            self._json(500, {"ok": False, "error": str(exc)})

    # ---------- GET /symbols/validate ----------
    def _serve_symbols_validate(self):
        try:
            from urllib.parse import urlparse, parse_qs
            import csv
            parsed = urlparse(self.path)
            params = parse_qs(parsed.query)
            symbol = (params.get("symbol", [None])[0] or "").strip().upper()
            if not symbol:
                return self._json(200, {"ok": True, "valid": False, "symbol": symbol})

            valid = False
            market = None
            from scanner_base import _market_first_by_country  # type: ignore[import-not-found]
            _im = _market_first_by_country("India")
            _um = _market_first_by_country("US")
            for csv_name, mkt in (
                ("nifty500.csv", _im.get("name", "Indian Stocks") if _im else "Indian Stocks"),
                ("sp500.csv", _um.get("name", "US Stocks") if _um else "US Stocks"),
            ):
                path = DATA_DIR / "symbols" / csv_name
                if not path.exists():
                    continue
                with path.open(newline="", encoding="utf-8") as f:
                    reader = csv.DictReader(f)
                    for row in reader:
                        if (row.get("Symbol") or "").strip().upper() == symbol:
                            valid = True
                            market = mkt
                            break
                if valid:
                    break

            self._json(200, {"ok": True, "symbol": symbol, "valid": valid, "market": market})
        except Exception as exc:
            self._json(500, {"ok": False, "error": str(exc)})
    def _serve_universe_count(self):
        try:
            config = {}
            if CONFIG_PATH.exists():
                config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            total = 0
            breakdown = {}
            for market, filename in config.items():
                csv_path = SYMBOLS_DIR / filename
                count = 0
                if csv_path.exists():
                    with csv_path.open(newline="", encoding="utf-8") as f:
                        reader = csv.DictReader(f)
                        for row in reader:
                            if (row.get("Symbol") or "").strip():
                                count += 1
                breakdown[market] = count
                total += count
            resp = {
                "ok": True,
                "total": total,
                "breakdown": breakdown,
            }
            self._json(200, resp)
        except Exception as exc:
            self._json(500, {"ok": False, "error": str(exc)})

    # ---------- GET /symbol-lists ----------
    def _serve_symbol_lists(self):
        try:
            lists = []
            if SYMBOLS_DIR.exists():
                for p in sorted(SYMBOLS_DIR.glob("*.csv")):
                    count = 0
                    try:
                        with p.open(newline="", encoding="utf-8") as f:
                            reader = csv.DictReader(f)
                            for row in reader:
                                if (row.get("Symbol") or "").strip():
                                    count += 1
                    except Exception:
                        pass
                    lists.append({
                        "file": p.name,
                        "name": p.stem,
                        "count": count,
                    })
            self._json(200, {"ok": True, "lists": lists})
        except Exception as exc:
            self._json(500, {"ok": False, "error": str(exc)})

    # ---------- GET /symbols/universe?file=<csv> ----------
    def _serve_symbols_universe(self):
        try:
            from urllib.parse import urlparse, parse_qs
            qs = parse_qs(urlparse(self.path).query)
            file = qs.get("file", [None])[0]
            if not file:
                return self._json(400, {"ok": False, "error": "file parameter required"})
            csv_path = SYMBOLS_DIR / file
            if not csv_path.exists():
                return self._json(404, {"ok": False, "error": "symbol CSV not found: " + file})
            symbols = []
            with csv_path.open(newline="", encoding="utf-8") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    sym = (row.get("Symbol") or "").strip()
                    if sym:
                        symbols.append(sym)
            self._json(200, {"ok": True, "symbols": symbols, "file": file})
        except Exception as exc:
            self._json(500, {"ok": False, "error": str(exc)})


    # ---------- GET /scanner-lists ----------
    def _serve_scanner_lists(self):
        try:
            SCANNER_LISTS_PATH = SCANNER_DATA_DIR / "scanner_lists.json"
            if SCANNER_LISTS_PATH.exists():
                data = json.loads(SCANNER_LISTS_PATH.read_text(encoding="utf-8"))
            else:
                data = {}
            self._json(200, {"ok": True, "assignments": data})
        except Exception as exc:
            self._json(500, {"ok": False, "error": str(exc)})

    # ---------- GET /benchmarks ----------
    def _serve_benchmarks(self):
        try:
            BENCHMARKS_PATH = CONFIG_DIR / "benchmark.json"
            if BENCHMARKS_PATH.exists():
                data = json.loads(BENCHMARKS_PATH.read_text(encoding="utf-8"))
            else:
                # Fallback defaults before first-run seeding has copied the file
                data = {
                    "benchmarks": [
                        {"ticker": "^NSEI", "name": "Nifty 50"},
                        {"ticker": "^NSEMDCP50", "name": "Nifty Midcap 150"},
                        {"ticker": "^GSPC", "name": "S&P 500"},
                    ]
                }
            self._json(200, {"ok": True, **data})
        except Exception as exc:
            self._json(500, {"ok": False, "error": str(exc)})

    # ---------- GET /universe-benchmarks ----------
    def _serve_universe_benchmarks(self):
        """Settings → Universe Mapping: symbol list CSV → benchmark ticker."""
        try:
            sys.path.insert(0, str(SCANNER_DIR))
            from scanner_base import load_universe_benchmarks  # type: ignore[import-not-found]
            self._json(200, {"ok": True, "mappings": load_universe_benchmarks()})
        except Exception as exc:  # pragma: no cover
            self._json(500, {"ok": False, "error": str(exc)})

    # ---------- POST /save-universe-benchmarks ----------
    def _handle_save_universe_benchmarks(self, payload):
        try:
            items = payload.get("mappings")
            if not isinstance(items, list):
                return self._json(400, {"ok": False, "error": "mappings must be a list"})
            clean, seen = [], set()
            for m in items:
                if not isinstance(m, dict):
                    return self._json(400, {"ok": False, "error": "each mapping must be an object"})
                uni = Path(str(m.get("universe") or "")).name.strip()
                bm = str(m.get("benchmark") or "").strip()
                if not uni or not bm or uni.lower() in seen:
                    continue
                seen.add(uni.lower())
                clean.append({"universe": uni, "benchmark": bm})
            safe_write_json(CONFIG_DIR / "universe_benchmarks.json", {"mappings": clean})
            self._json(200, {"ok": True, "mappings": clean})
        except Exception as exc:  # pragma: no cover
            self._json(500, {"ok": False, "error": str(exc)})

    # ---------- GET /markets ----------
    def _serve_markets(self):
        try:
            sys.path.insert(0, str(SCANNER_DIR))
            from scanner_base import load_markets, _benchmark_for_market  # type: ignore[import-not-found]
            markets = [dict(m) for m in load_markets()]
            for m in markets:  # read-only: the benchmark this market resolves to
                try:
                    m["mappedBenchmark"] = _benchmark_for_market(m.get("name", ""))
                except Exception:
                    m["mappedBenchmark"] = m.get("benchmark") or ""
            self._json(200, {"ok": True, "markets": markets})
        except Exception as exc:  # pragma: no cover
            self._json(500, {"ok": False, "error": str(exc)})

    # ---------- GET /countries ----------
    def _serve_countries(self):
        try:
            sys.path.insert(0, str(SCANNER_DIR))
            from scanner_base import load_countries  # type: ignore[import-not-found]
            countries = load_countries()
            self._json(200, {"ok": True, "countries": countries})
        except Exception as exc:  # pragma: no cover
            self._json(500, {"ok": False, "error": str(exc)})

    # ---------- GET /scan-criteria ----------
    def _serve_scan_criteria(self):
        try:
            from urllib.parse import parse_qs, urlparse
            qs = parse_qs(urlparse(self.path).query)
            market = qs.get("market", [None])[0]
            SCANNER_CRITERIA_PATH = SCANNER_DATA_DIR / "scanner_criteria.json"
            if SCANNER_CRITERIA_PATH.exists():
                all_criteria = json.loads(SCANNER_CRITERIA_PATH.read_text(encoding="utf-8"))
            else:
                all_criteria = {}
            if market:
                criteria = all_criteria.get(market, {})
            else:
                criteria = all_criteria
            self._json(200, {"ok": True, "market": market, "criteria": criteria})
        except Exception as exc:
            self._json(500, {"ok": False, "error": str(exc)})

    # ---------- POST: run the scan / download candles ----------
    def do_POST(self):
        # CSRF protection: require X-CSRF-Token header matching server token.
        token = self.headers.get("X-CSRF-Token", "")
        if not token or token != CSRF_TOKEN:
            self._json(403, {"ok": False, "error": "CSRF token missing or invalid"})
            return

        # Read request body
        content_length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(content_length) if content_length else b""
        payload = {}
        if body:
            try:
                parsed = json.loads(body)
                payload = parsed if isinstance(parsed, dict) else {}
            except json.JSONDecodeError:
                payload = {}

        markets = payload.get("markets")  # list of market names or None

        if self.path == "/run-scan":
            self._handle_run_scan(markets, payload.get("criteria"))
        elif self.path == "/setup-start":
            result = setup_service.start(payload)
            status = result.pop("status", 200)
            self._json(status, result)
        elif self.path == "/setup-data-dir":
            self._handle_setup_data_dir(payload)
        elif self.path == "/download-candles":
            result = market_data_service.download_candles(markets)
            status = result.pop("status", 200)
            self._json(status, result)
        elif self.path == "/download-indian-fundamentals":
            # The service only registers the job; start the scrape here (the
            # FastAPI route does the same with BackgroundTasks). Without this
            # the job sat at "Initialising…" forever.
            result = fundamentals_service.download_indian_fundamentals(payload)
            status = result.pop("status", 200)
            if result.get("ok") and result.get("accepted"):
                threading.Thread(
                    target=fundamentals_service._download_indian_fundamentals_steps,
                    args=(result["job_id"], result.get("symbols"), result.get("delay", 3.0)),
                    daemon=True,
                ).start()
                result = {"ok": True, "job_id": result["job_id"], "operation": result.get("operation")}
            self._json(status, result)
        elif self.path == "/download-us-fundamentals":
            # The service only registers the job; start the scrape here (the
            # FastAPI route does the same with BackgroundTasks). Without this
            # the job sat at "Initialising…" forever.
            result = fundamentals_service.download_us_fundamentals(payload)
            status = result.pop("status", 200)
            if result.get("ok") and result.get("accepted"):
                threading.Thread(
                    target=fundamentals_service._download_us_fundamentals_steps,
                    args=(result["job_id"], result.get("symbols"), result.get("delay", 3.0)),
                    daemon=True,
                ).start()
                result = {"ok": True, "job_id": result["job_id"], "operation": result.get("operation")}
            self._json(status, result)
        elif self.path == "/build-fundamentals-analysis":
            result = fundamentals_service.build_fundamentals_analysis(payload)
            status = result.pop("status", 200)
            self._json(status, result)
        elif self.path == "/download-sector-symbols":
            result = market_data_service.download_sector_symbols()
            status = result.pop("status", 200)
            self._json(status, result)
        elif self.path == "/download-us-sector-symbols":
            result = market_data_service.download_us_sector_symbols()
            status = result.pop("status", 200)
            self._json(status, result)
        elif self.path == "/bhav-config":
            result = market_data_service.set_bhav_dir(payload.get("bhav_dir", ""))
            status = result.pop("status", 200)
            self._json(status, result)
        elif self.path == "/download-bhav":
            result = market_data_service.download_bhav()
            status = result.pop("status", 200)
            self._json(status, result)
        elif self.path == "/download-us-pit":
            result = market_data_service.download_us_pit(bool(payload.get("force")))
            status = result.pop("status", 200)
            self._json(status, result)
        elif self.path == "/build-market-data":
            result = market_data_service.build_market_data(markets)
            status = result.pop("status", 200)
            self._json(status, result)
        elif self.path == "/download-nse-indexes":
            result = market_data_service.download_nse_indexes()
            status = result.pop("status", 200)
            self._json(status, result)
        elif self.path == "/download-us-indexes":
            self._handle_download_us_indexes()
        elif self.path == "/save-scanner-lists":
            self._handle_save_scanner_lists(payload)
        elif self.path == "/save-download-universe":
            self._handle_save_download_universe(payload)
        elif self.path == "/scan-criteria":
            self._handle_save_scan_criteria(payload)
        elif self.path == "/save-momentum-lists":
            result = momentum_service.save_momentum_lists(
                momentum=payload.get("momentum"),
                capital=payload.get("capital"),
                top_n=payload.get("top_n"),
                exit_rank=payload.get("exit_rank"),
                sector_perf=payload.get("sector_perf"),
                momentum_names=payload.get("momentum_names"),
                momentum_benchmark=payload.get("momentum_benchmark"),
            )
            status = result.pop("status", 200)
            self._json(status, result)
        elif self.path == "/save-benchmarks":
            self._handle_save_benchmarks(payload)
        elif self.path == "/save-universe-benchmarks":
            self._handle_save_universe_benchmarks(payload)
        elif self.path == "/save-markets":
            self._handle_save_markets(payload)
        elif self.path == "/momentum-scans":
            result = momentum_service.save_scan(payload.get("scan", {}))
            status = result.pop("status", 200)
            self._json(status, result)
        elif self.path == "/momentum-scans/delete":
            result = momentum_service.delete_scan(payload.get("key"))
            status = result.pop("status", 200)
            self._json(status, result)
        elif self.path == "/library/save":
            result = backtest_service.save_library_scan(payload)
            status = result.pop("status", 200)
            self._json(status, result)
        elif self.path.startswith("/library/delete/"):
            lib_id = self.path[len("/library/delete/"):]
            result = backtest_service.delete_library_scan(lib_id)
            status = result.pop("status", 200)
            self._json(status, result)
        elif self.path == "/run-momentum-scan":
            result = momentum_service.run_momentum_scan(
                scan_key=payload.get("scan_key"),
                market=payload.get("market"),
                top_n=payload.get("top_n"),
                exit_rank=payload.get("exit_rank"),
                sector_perf=payload.get("sector_perf", False),
            )
            status = result.pop("status", 200)
            self._json(status, result)
        elif self.path.startswith("/run-group/"):
            country = self.path.split("/", 2)[2]
            result = job_service.run_group(country)
            status = result.pop("status", 200)
            self._json(status, result)
        elif self.path == "/run-backtest":
            result = backtest_service.run_backtest(payload)
            status = result.pop("status", 200)
            self._json(status, result)
        elif self.path == "/sentiment-refresh":
            self._handle_sentiment_refresh(payload)
        elif self.path == "/insiders-refresh":
            self._handle_insiders_refresh(payload)
        elif self.path == "/events-refresh":
            self._handle_events_refresh(payload)
        elif self.path in ("/recommendations-rebuild", "/recommendations-settings"):
            try:
                sys.path.insert(0, str(SCANNER_DIR))
                import recommendations as _rec  # type: ignore[import-not-found]
                if self.path == "/recommendations-settings":
                    self._json(200, _rec.save_settings(payload.get("settings") or {}))
                else:
                    self._json(200, _rec.build(payload.get("country") or "india"))
            except Exception as exc:  # pragma: no cover
                self._json(500, {"ok": False, "error": str(exc)})
        elif self.path in ("/indices-refresh", "/indices-config"):
            try:
                sys.path.insert(0, str(SCANNER_DIR))
                import indices as _idx  # type: ignore[import-not-found]
                country = payload.get("country") or "India"
                if self.path == "/indices-refresh":
                    self._json(200, _idx.refresh(country, only=payload.get("only") or None))
                else:
                    self._json(200, _idx.save_config(country, payload.get("indices") or []))
            except Exception as exc:  # pragma: no cover
                self._json(500, {"ok": False, "error": str(exc)})
        elif self.path == "/momentum-rebalance":
            result = momentum_service.compute_rebalance(
                scan_key=payload.get("scan_key"),
                market=payload.get("market"),
                portfolio_name=payload.get("portfolio_name"),
                top_n=payload.get("top_n"),
                exit_rank=payload.get("exit_rank"),
            )
            status = result.pop("status", 200)
            self._json(status, result)
        elif self.path == "/save-closed-trades":
            sells = payload.get("sells")
            trade_date = payload.get("date")
            market = payload.get("market")
            result = portfolio_service.save_closed_trades(sells, trade_date, market)
            status = result.pop("status", 200)
            self._json(status, result)
        elif self.path == "/closed-trades":
            from urllib.parse import urlparse, parse_qs
            parsed = urlparse(self.path)
            params = parse_qs(parsed.query)
            market = params.get("market", [None])[0]
            result = portfolio_service.get_closed_trades(market=market)
            self._json(200, result)
        elif self.path == "/portfolio":
            market = payload.get("market")
            portfolio_name = payload.get("portfolio_name")
            buys = payload.get("buys", [])
            sells = payload.get("sells", [])
            trade_date = payload.get("date")
            capital = payload.get("capital")
            allow_duplicate = bool(payload.get("allow_duplicate", False))
            result = portfolio_service.handle_portfolio(
                market, portfolio_name, buys, sells, trade_date, capital, allow_duplicate
            )
            status = result.pop("status", 200)
            self._json(status, result)
        elif self.path == "/save-holding":
            result = portfolio_service.save_holding(
                market=payload.get("market"),
                old_ticker=payload.get("old_ticker", ""),
                ticker=payload.get("ticker", ""),
                buy_price=payload.get("buy_price"),
                buy_date=payload.get("buy_date"),
                quantity=payload.get("quantity"),
                portfolio=payload.get("portfolio"),
            )
            status = result.pop("status", 200)
            self._json(status, result)
        elif self.path == "/delete-holding":
            result = portfolio_service.delete_holding(
                market=payload.get("market"),
                ticker=payload.get("ticker", ""),
                buy_date=payload.get("buy_date"),
                buy_price=payload.get("buy_price"),
                quantity=payload.get("quantity"),
            )
            status = result.pop("status", 200)
            self._json(status, result)
        elif self.path == "/portfolio-exit-config":
            result = portfolio_service.set_exit_check(
                payload.get("portfolio", ""),
                bool(payload.get("enabled")),
                payload.get("lookback", 20),
            )
            status = result.pop("status", 200)
            self._json(status, result)
        elif self.path == "/portfolio-import":
            result = portfolio_service.import_holdings_csv(
                payload.get("portfolio", ""),
                payload.get("csv", ""),
                payload.get("mode", "add"),
            )
            status = result.pop("status", 200)
            self._json(status, result)
        elif self.path == "/portfolio-create":
            result = portfolio_service.create_portfolio(payload.get("name", ""))
            status = result.pop("status", 200)
            self._json(status, result)
        elif self.path == "/portfolio-delete":
            result = portfolio_service.delete_portfolio(payload.get("name", ""))
            status = result.pop("status", 200)
            self._json(status, result)
        elif self.path == "/watchlist/switch":
            self._handle_watchlist_switch(payload)
        elif self.path == "/watchlist/add":
            self._handle_watchlist_add(payload)
        elif self.path == "/watchlist/add-bulk":
            self._handle_watchlist_add_bulk(payload)
        elif self.path == "/watchlist/remove":
            self._handle_watchlist_remove(payload)
        elif self.path == "/watchlist/create":
            self._handle_watchlist_create(payload)
        elif self.path == "/watchlist/delete":
            self._handle_watchlist_delete(payload)
        elif self.path == "/watchlist/rename":
            self._handle_watchlist_rename(payload)
        elif self.path == "/watchlist/alerts/dismiss":
            self._handle_watchlist_alerts_dismiss(payload)
        elif self.path == "/watchlist/alerts/generate":
            self._handle_watchlist_alerts_generate(payload)
        else:
            self.send_error(404, "Not found")

    # ---------- PUT ----------
    def do_PUT(self):
        # CSRF protection
        token = self.headers.get("X-CSRF-Token", "")
        if not token or token != CSRF_TOKEN:
            self._json(403, {"ok": False, "error": "CSRF token missing or invalid"})
            return

        # Read request body
        content_length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(content_length) if content_length else b""
        payload = {}
        if body:
            try:
                parsed = json.loads(body)
                payload = parsed if isinstance(parsed, dict) else {}
            except json.JSONDecodeError:
                payload = {}

        self.send_error(404, "Not found")

    # ---------- DELETE ----------
    def do_DELETE(self):
        # CSRF protection
        token = self.headers.get("X-CSRF-Token", "")
        if not token or token != CSRF_TOKEN:
            self._json(403, {"ok": False, "error": "CSRF token missing or invalid"})
            return

        self.send_error(404, "Not found")

    # ---------- POST /run-scan ----------
    def _handle_run_scan(self, markets, criteria=None, download_candles=False):
        # Persist criteria overrides before running the scanner so
        # run_daily_screens.py can pick them up.
        if criteria:
            SCANNER_CRITERIA_PATH = SCANNER_DATA_DIR / "scanner_criteria.json"
            try:
                existing = {}
                if SCANNER_CRITERIA_PATH.exists():
                    existing = json.loads(SCANNER_CRITERIA_PATH.read_text(encoding="utf-8"))
                if not isinstance(existing, dict):
                    existing = {}
                for market, crit in criteria.items():
                    existing[market] = crit
                safe_write_json(SCANNER_CRITERIA_PATH, existing)
            except Exception as exc:  # pragma: no cover - write failure
                print(f"[scan] failed to persist criteria: {exc}")

        # Determine which markets to scan (None = all markets in config)
        config = self._load_config_dict()
        target_markets = markets if markets else list(config.keys())

        cmd = [sys.executable, str(SCANNER_DIR / "run_daily_screens.py")]
        if target_markets:
            cmd.append(",".join(target_markets))
        if download_candles:
            cmd.append("--download")
        # Guard: reject if another scan is already running (prevents overlapping
        # subprocesses writing to the same screen-state CSVs under the threaded server).
        if not SCAN_LOCK.acquire(blocking=False):
            self._json(409, {"ok": False, "error": "A scan is already running. Please wait for it to finish."})
            return
        try:
            try:
                result = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    cwd=str(ROOT),
                    timeout=900,  # 15 min max
                    encoding="utf-8", errors="replace",
                )
                output = result.stdout + ("\n--- STDERR ---\n" + result.stderr if result.stderr else "")
                resp = {
                    "ok": result.returncode == 0,
                    "returncode": result.returncode,
                    "output": output[-8000:],
                }

                # If scan succeeded, read back the state CSVs so the frontend can
                # merge results in-memory instead of reloading everything from disk.
                if result.returncode == 0:
                    market_data = {}
                    for m in target_markets:
                        mdata = {}
                        for fname in ["forming.csv", "fresh_breakouts.csv", "played_out.csv"]:
                            path = STATE_DIR / m / fname
                            if path.exists():
                                df = pd.read_csv(path)
                                # Replace NaN/NaT with None so JSON serialization (allow_nan=False) works.
                                df = df.astype(object).where(pd.notnull(df), None)
                                mdata[fname.replace(".csv", "")] = df.to_dict("records")
                        market_data[m] = mdata
                    resp["markets"] = market_data

                self._json(200, resp)
            except subprocess.TimeoutExpired:
                self._json(504, {"ok": False, "error": "Scan timed out (>15 min)"})
            except Exception as exc:  # pragma: no cover
                self._json(500, {"ok": False, "error": str(exc)})
        finally:
            SCAN_LOCK.release()


    # ---------- POST /download-us-indexes ----------
    def _handle_setup_data_dir(self, payload: dict):
        """Setup page: switch the data folder. Saves <app>/.data_dir,
        creates and seeds the folder, then restarts this server so every
        module and service picks up the new path."""
        if os.environ.get("STOCKPATTERNS_DATA_DIR_USER"):
            self._json(400, {"ok": False, "error": "STOCKPATTERNS_DATA_DIR is set; change it there and restart."})
            return
        raw = str(payload.get("data_dir") or "").strip()
        if not raw:
            self._json(400, {"ok": False, "error": "folder is required"})
            return
        new = Path(raw).expanduser()
        if not new.is_absolute():
            self._json(400, {"ok": False, "error": "use a full path, e.g. /home/you/StockPatterns/data"})
            return
        if setup_service.job and not setup_service.job.get("finished"):
            self._json(409, {"ok": False, "error": "Setup is running; wait for it to finish."})
            return
        try:
            new.mkdir(parents=True, exist_ok=True)
            seed_data_dir(new, ROOT)
        except Exception as exc:
            self._json(400, {"ok": False, "error": f"Cannot use {new}: {exc}"})
            return
        if _same_path(new, DATA_DIR):
            _save_data_dir(new)
            self._json(200, {"ok": True, "data_dir": str(new), "restarting": False})
            return
        old = DATA_DIR
        _save_data_dir(new)
        _remove_unused_default_dir(old)
        self._json(200, {"ok": True, "data_dir": str(new.resolve()), "restarting": True})
        threading.Thread(target=_restart_server, daemon=True).start()

    def _handle_download_us_indexes(self):
        try:
            sys.path.insert(0, str(SCANNER_DIR))
            from scanner_base import download_us_index_symbols  # type: ignore[import-not-found]
            results = download_us_index_symbols()
            ok_count = sum(1 for r in results.values() if r.get("ok"))
            total = len(results)
            self._json(200, {
                "ok": ok_count == total,
                "downloaded": ok_count,
                "total": total,
                "results": results,
            })
        except Exception as exc:  # pragma: no cover
            self._json(500, {"ok": False, "error": str(exc)})


    # ---------- GET /news ----------
    def _serve_news(self):
        try:
            from urllib.parse import urlparse, parse_qs
            parsed = urlparse(self.path)
            params = parse_qs(parsed.query)
            sector_name = params.get("sector", [None])[0]
            industry_name = params.get("industry", [None])[0]
            q = params.get("q", [None])[0]
            try:
                days = int(params.get("days", ["30"])[0])
            except (TypeError, ValueError):
                days = 30
            try:
                limit = int(params.get("limit", ["20"])[0])
            except (TypeError, ValueError):
                limit = 20

            sys.path.insert(0, str(SCANNER_DIR))
            from news import sector as news_sector, stock as news_stock, search as news_search, us_industry as news_us_industry  # type: ignore[import-not-found]

            if q:
                headlines = news_search(q, days=days, limit=limit)
                label = q
            elif sector_name:
                headlines = news_sector(sector_name)
                label = sector_name
            elif industry_name:
                headlines = news_us_industry(industry_name)
                label = industry_name
            else:
                headlines = news_sector("Nifty 50")
                label = "Nifty 50"

            self._json(200, {"ok": True, "sector": label, "headlines": headlines})
        except Exception as exc:  # pragma: no cover
            self._json(500, {"ok": False, "error": str(exc)})

    # ---------- GET /sentiment ----------
    def _serve_sentiment(self):
        try:
            from pathlib import Path
            import json
            snapshot_path = MARKET_DATA_DIR / "sentiment" / "sentiment.json"
            if not snapshot_path.exists():
                return self._json(200, {"ok": False, "error": "No sentiment data yet. Click Refresh to fetch from NSE."})
            data = json.loads(snapshot_path.read_text(encoding="utf-8"))
            self._json(200, {
                "ok": True,
                "date": data["date"],
                "fii_net": data["fii_net"],
                "dii_net": data["dii_net"],
                "combined_net": data["combined_net"],
                "fii_buy": data["fii_buy"],
                "fii_sell": data["fii_sell"],
                "dii_buy": data["dii_buy"],
                "dii_sell": data["dii_sell"],
                "sentiment_score": data["sentiment_score"],
                "sentiment_label": data["sentiment_label"],
            })
        except Exception as exc:  # pragma: no cover
            self._json(500, {"ok": False, "error": str(exc)})

    # ---------- POST /sentiment-refresh ----------
    def _handle_sentiment_refresh(self, payload):
        try:
            sys.path.insert(0, str(SCANNER_DIR))
            from sentiment import run_sentiment  # type: ignore[import-not-found]
            result = run_sentiment()
            if not result.get("ok"):
                return self._json(200, {"ok": False, "error": result.get("error", "sentiment failed")})
            self._json(200, {
                "ok": True,
                "date": result["date"],
                "fii_net": result["fii_net"],
                "dii_net": result["dii_net"],
                "combined_net": result["combined_net"],
                "fii_buy": result["fii_buy"],
                "fii_sell": result["fii_sell"],
                "dii_buy": result["dii_buy"],
                "dii_sell": result["dii_sell"],
                "sentiment_score": result["sentiment_score"],
                "sentiment_label": result["sentiment_label"],
            })
        except Exception as exc:  # pragma: no cover
            self._json(500, {"ok": False, "error": str(exc)})

    # ---------- GET /insiders ----------
    # ---------- Helpers for insiders deal filtering ----------

    _HFT_KEYWORDS = (
        "GRAVITON", "JUMP TRADING", "HRTI", "QE SECURITIES",
        "ALGOCORE", "BLITZQUANT", "BULLPULSE", "HJS SECURITIES",
        "J4S FINANCIAL", "MICROCURVES", "NK SECURITIES", "PLUTUS",
        "SHRI MUKTA", "SMC GLOBAL", "IRAGE BROKING", "NEO APEX",
        "MARWADI", "MATALIA STOCK", "VISTAAR TRADING",
    )

    @staticmethod
    def _is_hft_client(client: str) -> bool:
        """Return True if the client name looks like an HFT/prop/broker firm."""
        c = (client or "").upper()
        return any(kw in c for kw in Handler._HFT_KEYWORDS)

    @staticmethod
    def _filter_one_sided_deals(rows: list[dict]) -> list[dict]:
        """Net each client's buys vs sells per symbol, drop HFT names,
        keep only one-sided deals (all buys or all sells for symbol+client)."""
        from collections import defaultdict

        groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
        for r in rows:
            key = (str(r.get("symbol", "") or ""), str(r.get("client", "") or ""))
            groups[key].append(r)

        filtered: list[dict] = []
        for (symbol, client), group in groups.items():
            # Drop HFT / prop / broker clients.
            if Handler._is_hft_client(client):
                continue

            # One-sided only: every row for this symbol+client must be on the same side.
            sides = {str(r.get("side", "") or "").upper() for r in group}
            if len(sides) != 1:
                continue

            side = sides.pop()
            net_qty = sum(int(str(r.get("qty") or "0").replace(",", "") or 0) for r in group)

            rep = dict(group[0])
            rep["qty"] = net_qty
            rep["side"] = side
            filtered.append(rep)

        return filtered

    def _serve_insiders(self):
        try:
            sys.path.insert(0, str(SCANNER_DIR))
            from insiders_scanner import load_cached_insiders  # type: ignore[import-not-found]
            from urllib.parse import urlparse, parse_qs
            qs = parse_qs(urlparse(self.path).query)
            requested_date = qs.get("date", [None])[0]
            data = load_cached_insiders(requested_date)
            if data.get("ok") and isinstance(data.get("deals"), dict):
                deals = data["deals"]
                filtered = {}
                for kind in ("bulk", "block", "large"):
                    rows = deals.get(kind, []) or []
                    filtered[kind] = self._filter_one_sided_deals(rows)
                data["deals"] = filtered
            status = 200 if data.get("ok") else 200
            self._json(status, data)
        except Exception as exc:  # pragma: no cover
            self._json(500, {"ok": False, "error": str(exc)})

    # ---------- GET /insiders-history ----------
    def _serve_insiders_history(self):
        try:
            from pathlib import Path
            from datetime import datetime, timedelta
            import json

            HISTORY_PATH = MARKET_DATA_DIR / "insiders" / "insiders_history.json"
            if not HISTORY_PATH.exists():
                return self._json(200, {"ok": True, "rows": []})

            cutoff = datetime.now() - timedelta(days=7)
            history = json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
            if not isinstance(history, list):
                return self._json(200, {"ok": True, "rows": []})

            rows = []
            seen_dates: set[str] = set()
            for entry in history:  # newest first
                try:
                    run_dt = datetime.fromisoformat(entry.get("run_at", ""))
                except ValueError:
                    continue
                if run_dt < cutoff:
                    continue
                dd = entry.get("date", "")
                if dd in seen_dates:
                    continue
                seen_dates.add(dd)

                deals = entry.get("deals", {}) or {}
                filtered = {}
                for kind in ("bulk", "block", "large"):
                    deal_rows = deals.get(kind, []) or []
                    filtered[kind] = self._filter_one_sided_deals(deal_rows)

                rows.append({
                    "run_at": entry.get("run_at", ""),
                    "date": dd,
                    "market": entry.get("market", ""),
                    "bulk_count": len(filtered.get("bulk", [])),
                    "block_count": len(filtered.get("block", [])),
                    "large_count": len(filtered.get("large", [])),
                    "pit_count": len(entry.get("pit", []) or []),
                    "error": entry.get("error"),
                    "deals": filtered,
                })

            self._json(200, {"ok": True, "rows": rows})
        except Exception as exc:  # pragma: no cover
            self._json(500, {"ok": False, "error": str(exc)})

    # ---------- POST /insiders-refresh ----------
    def _handle_insiders_refresh(self, payload):
        try:
            sys.path.insert(0, str(SCANNER_DIR))
            from insiders_scanner import run_insiders, save_insiders  # type: ignore[import-not-found]
            result = run_insiders()
            save_insiders(result)
            if not result.get("ok"):
                return self._json(200, {"ok": False, "error": result.get("error", "insiders failed")})
            d = result.get("deals", {})
            self._json(200, {
                "ok": True,
                "date": result["date"],
                "bulk_count": len(d.get("bulk", [])),
                "block_count": len(d.get("block", [])),
                "large_count": len(d.get("large", [])),
                "pit_count": len(result.get("pit", [])),
            })
        except Exception as exc:  # pragma: no cover
            self._json(500, {"ok": False, "error": str(exc)})

    # ---------- GET /events, POST /events-refresh (NSE event calendar) ----------
    def _serve_events(self):
        try:
            sys.path.insert(0, str(SCANNER_DIR))
            from events_calendar import load_events  # type: ignore[import-not-found]
            self._json(200, load_events())
        except Exception as exc:  # pragma: no cover
            self._json(500, {"ok": False, "error": str(exc)})

    def _handle_events_refresh(self, payload):
        try:
            sys.path.insert(0, str(SCANNER_DIR))
            from events_calendar import run_events  # type: ignore[import-not-found]
            self._json(200, run_events())
        except Exception as exc:  # pragma: no cover
            self._json(500, {"ok": False, "error": str(exc)})

    # ---------- GET /sentiment-history ----------
    def _serve_sentiment_history(self):
        try:
            from pathlib import Path
            import csv
            from datetime import datetime, timedelta

            history_path = MARKET_DATA_DIR / "sentiment" / "sentiment_history.csv"
            if not history_path.exists():
                return self._json(200, {"ok": True, "rows": []})

            cutoff = datetime.now() - timedelta(days=30)
            rows = []
            with history_path.open(newline="", encoding="utf-8") as fh:
                for r in csv.DictReader(fh):
                    run_at = r.get("run_at", "")
                    try:
                        run_dt = datetime.fromisoformat(run_at)
                    except ValueError:
                        continue
                    if run_dt < cutoff:
                        continue
                    rows.append({
                        "run_at": run_at,
                        "data_date": r.get("data_date", ""),
                        "fii_net": float(r.get("fii_net") or 0),
                        "dii_net": float(r.get("dii_net") or 0),
                        "combined_net": float(r.get("combined_net") or 0),
                        "fii_buy": float(r.get("fii_buy") or 0),
                        "fii_sell": float(r.get("fii_sell") or 0),
                        "dii_buy": float(r.get("dii_buy") or 0),
                        "dii_sell": float(r.get("dii_sell") or 0),
                        "sentiment_score": float(r.get("sentiment_score") or 0),
                        "sentiment_label": r.get("sentiment_label", ""),
                    })
            # Newest first.
            rows.sort(key=lambda x: x["run_at"], reverse=True)

            # Deduplicate by data_date — keep only the latest reading per date.
            # Multiple refresh runs on the same day (or NSE returning an unchanged
            # data_date) would otherwise produce duplicate date entries.
            seen_dates: set[str] = set()
            deduped: list[dict] = []
            for r in rows:
                dd = r.get("data_date") or r.get("run_at") or ""
                if dd in seen_dates:
                    continue
                seen_dates.add(dd)
                deduped.append(r)

            self._json(200, {"ok": True, "rows": deduped})
        except Exception as exc:  # pragma: no cover
            self._json(500, {"ok": False, "error": str(exc)})

    def _load_config_dict(self):
        try:
            return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            return {}

    # ---------- POST /save-scanner-lists ----------
    def _handle_save_scanner_lists(self, payload):
        try:
            assignments = payload.get("assignments")  # {scanner_name: list_name}
            scanner_benchmarks = payload.get("scanner_benchmarks")  # {market: {scanner: ticker}}
            if not isinstance(assignments, dict):
                return self._json(400, {"ok": False, "error": "assignments must be an object"})
            SCANNER_LISTS_PATH = SCANNER_DATA_DIR / "scanner_lists.json"
            existing = {}
            if SCANNER_LISTS_PATH.exists():
                try:
                    existing = json.loads(SCANNER_LISTS_PATH.read_text(encoding="utf-8"))
                    if not isinstance(existing, dict):
                        existing = {}
                except Exception:
                    existing = {}
            # Merge assignments into existing data instead of overwriting wholesale,
            # so momentum keys and other scanner settings are preserved.
            existing["scanner_assignments"] = assignments
            if isinstance(scanner_benchmarks, dict):
                existing["scanner_benchmarks"] = scanner_benchmarks
            safe_write_json(SCANNER_LISTS_PATH, existing)
            self._json(200, {"ok": True, "assignments": assignments, "scanner_benchmarks": scanner_benchmarks})
        except Exception as exc:  # pragma: no cover
            self._json(500, {"ok": False, "error": str(exc)})

    # ---------- POST /save-download-universe ----------
    def _handle_save_download_universe(self, payload):
        """Save the data download universe config (market -> symbol CSV) to
        data/config.json so candle downloads and group jobs build the right
        universe instead of falling back to the 21-symbol FALLBACK_UNIVERSE."""
        try:
            universe = payload.get("universe")
            if not isinstance(universe, dict):
                return self._json(400, {"ok": False, "error": "universe must be an object"})
            # Validate keys against configured market names (Universe Config),
            # not a hardcoded list.
            from scanner_base import load_markets  # type: ignore[import-not-found]
            allowed = {m.get("name") for m in load_markets() if m.get("name")}
            for key in universe:
                if key not in allowed:
                    return self._json(400, {"ok": False, "error": f"unknown market key: {key}"})
            # Normalize: drop empty values so missing markets aren't persisted.
            clean = {k: v for k, v in universe.items() if v}
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            safe_write_json(CONFIG_PATH, clean)
            self._json(200, {"ok": True, "universe": clean})
        except Exception as exc:  # pragma: no cover
            self._json(500, {"ok": False, "error": str(exc)})

    # ---------- POST /scan-criteria ----------
    def _handle_save_scan_criteria(self, payload):
        try:
            market = payload.get("market")
            criteria = payload.get("criteria")
            if not market or not isinstance(criteria, dict):
                return self._json(400, {"ok": False, "error": "market and criteria (object) are required"})
            SCANNER_CRITERIA_PATH = SCANNER_DATA_DIR / "scanner_criteria.json"
            existing = {}
            if SCANNER_CRITERIA_PATH.exists():
                try:
                    existing = json.loads(SCANNER_CRITERIA_PATH.read_text(encoding="utf-8"))
                except Exception:
                    existing = {}
            if not isinstance(existing, dict):
                existing = {}
            existing[market] = criteria
            safe_write_json(SCANNER_CRITERIA_PATH, existing)
            self._json(200, {"ok": True, "market": market, "criteria": criteria})
        except Exception as exc:  # pragma: no cover
            self._json(500, {"ok": False, "error": str(exc)})


    # ---------- POST /save-benchmarks ----------
    def _handle_save_benchmarks(self, payload):
        try:
            benchmarks = payload.get("benchmarks")
            if not isinstance(benchmarks, list):
                return self._json(400, {"ok": False, "error": "benchmarks must be a list"})
            # Validate each entry
            for b in benchmarks:
                if not isinstance(b, dict):
                    return self._json(400, {"ok": False, "error": "each benchmark must be an object"})
                if not b.get("ticker"):
                    return self._json(400, {"ok": False, "error": "each benchmark must have a ticker"})
            BENCHMARKS_PATH = CONFIG_DIR / "benchmark.json"
            data = {"benchmarks": benchmarks}
            safe_write_json(BENCHMARKS_PATH, data)
            self._json(200, {"ok": True, "benchmarks": benchmarks})
        except Exception as exc:  # pragma: no cover
            self._json(500, {"ok": False, "error": str(exc)})

    # ---------- POST /save-markets ----------
    def _handle_save_markets(self, payload):
        try:
            markets = payload.get("markets")
            if not isinstance(markets, list):
                return self._json(400, {"ok": False, "error": "markets must be a list"})
            # Validate each entry
            for m in markets:
                if not isinstance(m, dict):
                    return self._json(400, {"ok": False, "error": "each market must be an object"})
                if not m.get("name"):
                    return self._json(400, {"ok": False, "error": "each market must have a name"})
                if not m.get("universe"):
                    return self._json(400, {"ok": False, "error": f"market '{m.get('name')}' must have a universe"})
            # Check duplicate names
            names = [m.get("name") for m in markets]
            if len(names) != len(set(names)):
                return self._json(400, {"ok": False, "error": "duplicate market names are not allowed"})
            # Order by Seq and renumber 1..n so the file reads in tab order.
            try:
                sys.path.insert(0, str(SCANNER_DIR))
                from scanner_base import sort_markets_by_seq  # type: ignore[import-not-found]
                markets = sort_markets_by_seq(markets)
            except Exception:
                pass
            # Benchmarks now live in Settings → Universe Mapping. Seed that
            # file from the old per-market benchmarks once, then drop them.
            _ub = CONFIG_DIR / "universe_benchmarks.json"
            if not _ub.exists():
                try:
                    from scanner_base import load_universe_benchmarks  # type: ignore[import-not-found]
                    safe_write_json(_ub, {"mappings": load_universe_benchmarks()})
                except Exception:
                    pass
            if _ub.exists():
                for _m in markets:
                    _m.pop("benchmark", None)
            for _i, _m in enumerate(markets, 1):
                _m["seq"] = _i
                _m.pop("mappedBenchmark", None)
            MARKETS_PATH = CONFIG_DIR / "markets.json"
            data = {"markets": markets}
            safe_write_json(MARKETS_PATH, data)
            try:  # scanners read markets through an lru_cache
                sys.path.insert(0, str(SCANNER_DIR))
                import scanner_base  # type: ignore[import-not-found]
                scanner_base.load_markets.cache_clear()
            except Exception:
                pass
            self._json(200, {"ok": True, "markets": markets})
        except Exception as exc:  # pragma: no cover
            self._json(500, {"ok": False, "error": str(exc)})

    def _json(self, status, obj):
        body = json.dumps(_sanitize_for_json(obj), allow_nan=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_file(self, file_path):
        """Serve a file with proper content type and CORS headers."""
        if not file_path.exists() or not file_path.is_file():
            self.send_error(404, "Not found")
            return
        ext = file_path.suffix.lower()
        ctype = {
            ".html": "text/html; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".json": "application/json; charset=utf-8",
            ".csv": "text/csv; charset=utf-8",
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".svg": "image/svg+xml",
            ".ico": "image/x-icon",
        }.get(ext, "application/octet-stream")
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.end_headers()
        self.wfile.write(file_path.read_bytes())


def _prefs_path() -> Path:
    """Location of the single file that remembers the user's chosen data dir.

    Kept outside the data directory itself (chicken-and-egg: CONFIG_PATH lives
    inside DATA_DIR, so we can't store the choice there). A single hidden file
    in the user's home — not a folder — keeps the footprint minimal.
    """
    return _PREFS_FILE


def _save_data_dir(data_dir: Path) -> None:
    """Persist the chosen data dir so we don't re-prompt on next start.

    Stores an absolute path so that moving to a different project folder
    invalidates the saved choice and triggers a re-prompt.
    """
    try:
        with STATE_LOCK:
            _prefs_path().write_text(str(data_dir.resolve()), encoding="utf-8")
    except Exception:
        pass  # non-fatal; we'll re-prompt next time


def _same_path(a: Path, b: Path) -> bool:
    """True if `a` and `b` resolve to the same file/directory.

    Used to skip starter-data copies when the user chose the project's own
    data folder as DATA_DIR (source and destination would otherwise be
    identical, which shutil.copytree rejects).
    """
    try:
        return a.resolve() == b.resolve()
    except Exception:
        return False


def _prompt_data_dir() -> Path:
    """Prompt the user to choose a data directory on first run.

    Shows a GUI folder picker (tkinter) pre-filled with the default path,
    falling back to text input when tkinter is unavailable (headless).
    Returns the chosen directory, or the default on cancel / EOF / error.
    """
    default_dir = _DEFAULT_DATA_DIR

    # Try GUI folder picker first
    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()  # hide the main window
        root.attributes("-topmost", True)  # bring dialog to front
        chosen = filedialog.askdirectory(
            title="Choose Stock Patterns data directory",
            initialdir=str(default_dir),
        )
        root.destroy()
        if chosen:  # user picked a folder
            return Path(chosen)
        # User cancelled → fall through to default
    except Exception:
        # tkinter not available (headless) → fall back to text input
        pass

    print("\n" + "=" * 60)
    print("Stock Patterns — First Run Setup")
    print("=" * 60)
    print(f"\nDefault data directory: {default_dir}")
    print("This is where candle downloads, scan results, watchlists,")
    print("and other app data will be stored.")
    print("\nYou can choose a different location (e.g. inside your project folder).")
    try:
        user_input = input(f"\nData directory [{default_dir}]: ").strip()
    except (EOFError, KeyboardInterrupt):
        print("\nUsing default data directory.")
        return default_dir

    if not user_input:
        return default_dir
    return Path(user_input)


def _remove_unused_default_dir(old: Path) -> None:
    """After switching away from the default <app>/data, delete it
    when it only holds what the app seeded (no candles, portfolio, lists)."""
    default = _DEFAULT_DATA_DIR
    if not _same_path(old, default) or not old.exists():
        return
    user_dirs = ("candles", "universe", "portfolio", "watchlists", "backtests", "library",
                 "bhav_copy", "fundamentals", "market_data", "momentum")
    for d in user_dirs:
        p = old / d
        if p.exists() and any(f.is_file() for f in p.rglob("*")):
            return
    try:
        shutil.rmtree(old)
        print(f"[stockpatterns] removed unused default data folder {old}")
    except Exception:
        pass


def _restart_server() -> None:
    """Re-exec serve.py (same args) so the new data folder applies everywhere."""
    import time
    time.sleep(0.8)
    os.environ.pop("STOCKPATTERNS_DATA_DIR", None)
    os.environ.pop("STOCKPATTERNS_DATA_DIR_AUTO", None)
    print("[stockpatterns] data folder changed; restarting server")
    sys.stdout.flush()
    try:
        if os.name == "nt":
            # Windows has no real exec. Under run.bat, exit with code 3 and the
            # launcher starts the server again in the same window; otherwise
            # start a fresh copy and exit.
            if os.environ.get("STOCKPATTERNS_LAUNCHER") == "run.bat":
                os._exit(3)
            subprocess.Popen([sys.executable, *sys.argv], cwd=os.getcwd())
            os._exit(0)
        os.execv(sys.executable, [sys.executable, *sys.argv])
    except Exception as exc:
        print(f"[stockpatterns] restart failed ({exc}); please restart serve.py")


def main():
    global DATA_DIR, CONFIG_PATH, SYMBOLS_DIR, STATE_DIR, GROUP_JOBS_DIR, IN_HOLIDAYS_CACHE

    port = int(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_PORT

    # Resolve DATA_DIR:
    #   1. STOCKPATTERNS_DATA_DIR env var (highest priority)
    #   2. Saved choice in <app>/.data_dir (legacy ~/.stockpatterns_data_dir only if inside the app)
    #      (only if that directory still exists; otherwise re-prompt)
    #   3. First run: prompt user (GUI folder picker or text input)
    #   4. Default: <app>/data
    env_data_dir = os.environ.get("STOCKPATTERNS_DATA_DIR")
    saved_dir = _read_saved_data_dir()

    if env_data_dir:
        DATA_DIR = Path(env_data_dir)
    elif saved_dir and saved_dir.exists():
        DATA_DIR = saved_dir
    else:
        # No saved choice (or it points at a folder that no longer exists, e.g.
        # an unmounted drive): start on the default folder. The browser opens
        # the Setup page, where the user picks the real folder.
        if saved_dir and not saved_dir.exists():
            print(f"\n[stockpatterns] Saved data directory no longer exists: {saved_dir}")
        DATA_DIR = (_DEFAULT_DATA_DIR).resolve()
        print(f"\n[stockpatterns] Using {DATA_DIR} until a folder is chosen on the Setup page.\n")

    # Propagate DATA_DIR to child modules/subprocesses via env var so that
    # utilities like sectors.py and us_industries.py (which read the env var
    # directly) use the same user-chosen directory.
    os.environ["STOCKPATTERNS_DATA_DIR"] = str(DATA_DIR)
    if not env_data_dir:
        os.environ["STOCKPATTERNS_DATA_DIR_AUTO"] = "1"

    # Recompute all derived paths so the rest of the app uses them.
    CONFIG_PATH = CONFIG_DIR / "config.json"
    SYMBOLS_DIR = DATA_DIR / "symbols"
    STATE_DIR = SCANNER_DATA_DIR / "screen_state"
    GROUP_JOBS_DIR = SCANNER_DATA_DIR / "groups"
    IN_HOLIDAYS_CACHE = DATA_DIR / "holidays_in.json"

    # Create directories (now that DATA_DIR is finalized).
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    # Create domain subdirectories (bounded contexts)
    for d in (
        WATCHLISTS_DIR,
        SCANNER_DATA_DIR,
        PORTFOLIO_DIR,
        MOMENTUM_DIR,
        MARKET_DATA_DIR,
        CONFIG_DIR,
        GROUP_JOBS_DIR,
        IN_HOLIDAYS_CACHE.parent,
    ):
        d.mkdir(parents=True, exist_ok=True)

    # Create missing folders and starter configs (config/, us_etfs.csv,
    # sectors.csv). Never overwrites; the Setup page downloads the rest.
    created = seed_data_dir(DATA_DIR, ROOT)
    if created:
        print(f"[stockpatterns] Initialized data directory {DATA_DIR}: {', '.join(created)}")

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True  # don't block shutdown on active request threads
    print(f"Stock Patterns dashboard server (threaded): http://localhost:{port}/dashboard.html")
    if not setup_service.status().get("complete"):
        print(f"First run: open http://localhost:{port}/ to finish Setup.")
    print("GET  /config     -> market config")
    print("GET  /breadth    -> market breadth")
    print("GET  /sector-*   -> sector performance & rotation")
    print("POST /build-market-data -> pre-compute & cache all market data")
    print("POST /run-scan   -> run scans (body: {\"markets\": [\"Indian Stocks\"]})")
    print("POST /download-candles -> download missing candles")
    print("Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.")
        server.server_close()


if __name__ == "__main__":
    main()
