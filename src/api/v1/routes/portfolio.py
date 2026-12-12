"""Portfolio route adapters — thin HTTP layer over PortfolioService."""

from __future__ import annotations

from fastapi import APIRouter, Query

from src.api.v1.deps import json_response, portfolio_service
from src.api.v1.models import (
    ClosedTradesSave,
    PortfolioCreateRequest,
    PortfolioDeleteHolding,
    PortfolioExitConfig,
    PortfolioImportCsv,
    PortfolioRebalanceRequest,
    PortfolioSaveHolding,
)

router = APIRouter()


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------
@router.get("")
def portfolio_get(market: str | None = Query(None)):
    result = portfolio_service.get_portfolio(market=market)
    return json_response(result)


@router.get("/holdings")
def portfolio_holdings(portfolio: str | None = Query(None)):
    result = portfolio_service.get_all_holdings(portfolio_name=portfolio)
    return json_response(result)


@router.get("/closed-trades")
def portfolio_closed_trades(market: str | None = Query(None)):
    result = portfolio_service.get_closed_trades(market=market)
    return json_response(result)


@router.get("/current-prices")
def portfolio_current_prices(market: str = Query(..., description="Market name")):
    result = portfolio_service.current_prices(market=market)
    return json_response(result)


@router.get("/exit-check")
def portfolio_exit_check(portfolio: str | None = Query(None)):
    return json_response(portfolio_service.exit_signals(portfolio=portfolio))


# ---------------------------------------------------------------------------
# Writes
# ---------------------------------------------------------------------------
@router.post("")
def portfolio_handle(req: PortfolioRebalanceRequest):
    result = portfolio_service.handle_portfolio(
        market=req.market,
        portfolio_name=req.portfolio_name,
        buys=req.buys,
        sells=req.sells,
        trade_date=req.date,
        capital=req.capital,
        allow_duplicate=req.allow_duplicate,
    )
    return json_response(result)


@router.post("/save-holding")
def portfolio_save_holding(req: PortfolioSaveHolding):
    result = portfolio_service.save_holding(
        market=req.market,
        old_ticker="",
        ticker=req.ticker,
        buy_price=req.entry_price,
        buy_date="",
        quantity=req.quantity,
        portfolio=None,
    )
    return json_response(result)


@router.post("/delete-holding")
def portfolio_delete_holding(req: PortfolioDeleteHolding):
    result = portfolio_service.delete_holding(
        market=req.portfolio_name or "",
        ticker=req.ticker,
    )
    return json_response(result)


@router.post("/create")
def portfolio_create(req: PortfolioCreateRequest):
    result = portfolio_service.create_portfolio(req.name)
    return json_response(result)


@router.post("/save-closed-trades")
def portfolio_save_closed_trades(req: ClosedTradesSave):
    result = portfolio_service.save_closed_trades(
        sells=req.sells,
        trade_date=req.trade_date,
        market=req.market,
    )
    return json_response(result)


@router.post("/exit-config")
def portfolio_exit_config(req: PortfolioExitConfig):
    result = portfolio_service.set_exit_check(req.portfolio, req.enabled, req.lookback)
    return json_response(result)


@router.post("/import")
def portfolio_import(req: PortfolioImportCsv):
    result = portfolio_service.import_holdings_csv(req.portfolio, req.csv, req.mode)
    return json_response(result)
