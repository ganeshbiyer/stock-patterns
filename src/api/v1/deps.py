"""Dependency injection for FastAPI v1 routes.

Provides the same service instances used by serve.py so the FastAPI
adapters delegate to the exact same domain objects — no duplicated
state, no cross-page contamination.
"""

from __future__ import annotations

import threading
from pathlib import Path

from fastapi.responses import JSONResponse

from src.services.backtest_service import BacktestService
from src.services.fundamentals_service import FundamentalsService
from src.services.job_service import JobService
from src.services.market_data_service import MarketDataService
from src.services.momentum_service import MomentumService
from src.services.portfolio_service import PortfolioService
from src.services.watchlist_service import WatchlistService

# ---------------------------------------------------------------------------
# Paths — mirror serve.py's domain directory layout
# ---------------------------------------------------------------------------
ROOT = Path(__file__).resolve().parent.parent.parent.parent  # Patterns repo root
DATA_DIR = ROOT / "data"

SCANNER_DIR = ROOT / "src" / "scanners"

WATCHLISTS_DIR = DATA_DIR / "watchlists"
SCANNER_DATA_DIR = DATA_DIR / "scanner"
PORTFOLIO_DIR = DATA_DIR / "portfolio"
MOMENTUM_DIR = DATA_DIR / "momentum"
MARKET_DATA_DIR = DATA_DIR / "market_data"
CONFIG_DIR = DATA_DIR / "config"

GROUP_JOBS_DIR = SCANNER_DATA_DIR / "groups"
BACKTEST_JOBS_DIR = DATA_DIR / "backtests"
LIBRARY_DIR = DATA_DIR / "library"

# ---------------------------------------------------------------------------
# Concurrency guards — mirror serve.py's lock layout
# ---------------------------------------------------------------------------
STATE_LOCK = threading.Lock()
SCAN_LOCK = threading.Lock()
GROUP_LOCK = threading.Lock()
BACKTEST_LOCK = threading.Lock()

# ---------------------------------------------------------------------------
# Services — instantiated once, shared across all route handlers
# ---------------------------------------------------------------------------
watchlist_service = WatchlistService(
    WATCHLISTS_DIR,
    DATA_DIR / "symbols",
    SCANNER_DATA_DIR,
    STATE_LOCK,
)

portfolio_service = PortfolioService(PORTFOLIO_DIR, STATE_LOCK)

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

market_data_service = MarketDataService(
    MARKET_DATA_DIR,
    SCANNER_DIR,
    DATA_DIR,
    ROOT,
    STATE_LOCK,
    GROUP_LOCK,
)

job_service = JobService(
    GROUP_JOBS_DIR,
    SCANNER_DIR,
    ROOT,
    STATE_LOCK,
    GROUP_LOCK,
    SCAN_LOCK,
)

backtest_service = BacktestService(
    BACKTEST_JOBS_DIR,
    LIBRARY_DIR,
    SCANNER_DIR,
    ROOT,
    STATE_LOCK,
    BACKTEST_LOCK,
)

fundamentals_service = FundamentalsService(
    MARKET_DATA_DIR,
    SCANNER_DIR,
    ROOT,
    STATE_LOCK,
    GROUP_LOCK,
)

def json_response(result: dict) -> JSONResponse:
    """Convert a service result dict into a FastAPI JSONResponse.

    Service methods return dicts that may carry a ``status`` key. When it is
    an int it is used as the HTTP status code; otherwise (e.g. the string
    ``"never"`` from ``get_download_status``) the response defaults to 200 and
    the value is left in the body. Route handlers stay one-liners:
    ``return json_response(service.method(...))``.
    """
    status = result.pop("status", 200)
    try:
        status = int(status)
    except (TypeError, ValueError):
        status = 200
    return JSONResponse(status_code=status, content=result)


__all__ = [
    "watchlist_service",
    "portfolio_service",
    "momentum_service",
    "market_data_service",
    "job_service",
    "backtest_service",
    "fundamentals_service",
    "STATE_LOCK",
    "SCAN_LOCK",
    "GROUP_LOCK",
    "BACKTEST_LOCK",
    "ROOT",
    "DATA_DIR",
    "SCANNER_DIR",
    "json_response",
]
