"""FastAPI v1 API package."""

from __future__ import annotations

from src.api.v1.routes import (
    backtest,
    fundamentals,
    jobs,
    market_data,
    momentum,
    portfolio,
    watchlist,
)

from fastapi import APIRouter

api_router = APIRouter(prefix="/api/v1")

api_router.include_router(watchlist.router, prefix="/watchlist", tags=["watchlist"])
api_router.include_router(portfolio.router, prefix="/portfolio", tags=["portfolio"])
api_router.include_router(momentum.router, prefix="/momentum", tags=["momentum"])
api_router.include_router(market_data.router, prefix="/market-data", tags=["market-data"])
api_router.include_router(backtest.router, prefix="/backtest", tags=["backtest"])
api_router.include_router(jobs.router, prefix="/jobs", tags=["jobs"])
api_router.include_router(fundamentals.router, prefix="/fundamentals", tags=["fundamentals"])

__all__ = ["api_router"]
