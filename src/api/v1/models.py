"""Pydantic models for FastAPI v1 request/response validation."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field
from typing import Any


class BaseResponse(BaseModel):
    """Common response envelope used across all v1 endpoints."""

    ok: bool = True
    error: str | None = None
    status: int = 200

    model_config = ConfigDict(extra="allow")


# ---------------------------------------------------------------------------
# Watchlist models
# ---------------------------------------------------------------------------
class WatchlistAddRequest(BaseModel):
    symbol: str
    watchlist: str | None = None


class WatchlistBulkAddRequest(BaseModel):
    symbols: list[str]
    watchlist: str | None = None


class WatchlistCreateRequest(BaseModel):
    name: str


class WatchlistRenameRequest(BaseModel):
    old_name: str
    new_name: str


class WatchlistSwitchRequest(BaseModel):
    name: str


class WatchlistAlertDismiss(BaseModel):
    alert_id: str


# ---------------------------------------------------------------------------
# Portfolio models
# ---------------------------------------------------------------------------
class PortfolioCreateRequest(BaseModel):
    name: str


class PortfolioSaveHolding(BaseModel):
    ticker: str
    market: str
    entry_price: float
    quantity: float
    stop_loss: float | None = None
    target: float | None = None


class PortfolioDeleteHolding(BaseModel):
    ticker: str
    portfolio_name: str | None = None


class PortfolioRebalanceRequest(BaseModel):
    market: str
    portfolio_name: str | None = None
    buys: list = []
    sells: list = []
    date: str | None = None
    capital: float | None = None
    allow_duplicate: bool = False


class ClosedTradesSave(BaseModel):
    sells: list[dict]
    trade_date: str | None = None
    market: str


# ---------------------------------------------------------------------------
# Momentum models
# ---------------------------------------------------------------------------
class MomentumScanRequest(BaseModel):
    scan_key: str | None = None
    market: str
    top_n: int | None = None
    exit_rank: int | None = None
    sector_perf: bool = False


class MomentumSaveScan(BaseModel):
    model_config = ConfigDict(extra="allow")
    key: str | None = None
    name: str | None = None
    criteria: dict | None = None


class MomentumDeleteScan(BaseModel):
    key: str


class MomentumRebalanceRequest(BaseModel):
    scan_key: str | None = None
    market: str
    portfolio_name: str | None = None
    top_n: int | None = None
    exit_rank: int | None = None


class MomentumSaveLists(BaseModel):
    momentum: str | None = None
    capital: float | None = None
    top_n: int | None = None
    exit_rank: float | None = None
    sector_perf: str | None = None
    momentum_names: list[str] | None = None
    momentum_benchmark: str | None = None


# ---------------------------------------------------------------------------
# Market data models
# ---------------------------------------------------------------------------
class MarketDataDownloadRequest(BaseModel):
    markets: list[str] | None = None


class MarketDataBuildRequest(BaseModel):
    markets: list[str] | None = None


# ---------------------------------------------------------------------------
# Backtest models
# ---------------------------------------------------------------------------
class BacktestRunRequest(BaseModel):
    market: str
    scan: str
    start_date: str
    end_date: str
    take_profit_pct: float | None = None
    trailing_stop_pct: float | None = None
    entry_at_close: bool = False  # default: next-bar open
    capital_per_trade: float | None = None
    risk_per_trade_pct: float | None = None
    slippage_pct: float = 0.20
    charges_pct: float = 0.10
    stop_loss_mode: str = "pct"
    stop_loss_value: float | None = None
    disable_stop_loss: bool = False
    trailing_stop_mode: str = "none"
    trend_break_lookback: int = 20
    sizing_mode: str = "equal_weight"
    risk_amount: float | None = None
    stop_basis: str = "pct"
    stop_atr_mult: float | None = None
    trailing_atr_mult: float | None = None
    atr_period: int = 14
    initial_capital: float = 500_000.0
    max_concurrent: int = 10
    slippage_bps: float = 0.0
    reentry_cooldown_days: int = 3
    max_hold_days: int = 0
    buy_limit: int = 0
    skip_profit_days: bool = False
    universe_file: str | None = None
    entry_at_trigger: bool = False
    scan_criteria: dict | None = None
    rank_by: str = "rs"
    compound: bool = False
    check_splits: bool = False


class BacktestLibrarySave(BaseModel):
    name: str
    payload: dict


# ---------------------------------------------------------------------------
# Job models
# ---------------------------------------------------------------------------
class GroupJobRunRequest(BaseModel):
    country: str


# ---------------------------------------------------------------------------
# Fundamentals models
# ---------------------------------------------------------------------------
class FundamentalsDownloadRequest(BaseModel):
    delay: float | None = None
    symbols: list[str] | None = None
    max_age_days: float | None = 7


# ---------------------------------------------------------------------------
# Generic request body (for endpoints that accept arbitrary JSON)
# ---------------------------------------------------------------------------
class GenericRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    data: dict[str, Any] | None = None


class PortfolioExitConfig(BaseModel):
    portfolio: str
    enabled: bool = True
    lookback: int = 20


class PortfolioImportCsv(BaseModel):
    portfolio: str
    csv: str
    mode: str = "add"
