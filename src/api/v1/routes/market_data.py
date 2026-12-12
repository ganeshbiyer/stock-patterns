"""Market data route adapters — thin HTTP layer over MarketDataService.

Covers breadth, top movers, sector performance/peers/rotation/movement/history/RRG,
stock-to-sector mapping, download status, candle download, sector symbol download,
market data build, and NSE index download.
"""

from __future__ import annotations

from fastapi import APIRouter, Query

from src.api.v1.deps import json_response, market_data_service
from src.api.v1.models import (
    MarketDataBuildRequest,
    MarketDataDownloadRequest,
)

router = APIRouter()


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------
@router.get("/breadth")
def market_data_breadth(market: str = Query(..., description="Market name")):
    result = market_data_service.get_breadth(market)
    return json_response(result)


@router.get("/top-movers")
def market_data_top_movers(
    market: str = Query(..., description="Market name"),
    period: str = Query("1d"),
    top_n: int = Query(20),
):
    result = market_data_service.get_top_movers(market, period=period, top_n=top_n)
    return json_response(result)


@router.get("/sector-performance")
def market_data_sector_performance(
    market: str = Query(..., description="Market name"),
    period: str = Query("1m"),
):
    result = market_data_service.get_sector_performance(market, period=period)
    return json_response(result)


@router.get("/sector-peers")
def market_data_sector_peers(
    market: str = Query(..., description="Market name"),
    sector: str = Query(..., description="Sector name"),
    period: str = Query("1m"),
):
    result = market_data_service.get_sector_peers(market, sector, period=period)
    return json_response(result)


@router.get("/sector-rotation")
def market_data_sector_rotation(
    market: str = Query(..., description="Market name"),
    period: str = Query("1m"),
    top_n: int = Query(5),
):
    result = market_data_service.get_sector_rotation(market, period=period, top_n=top_n)
    return json_response(result)


@router.get("/sector-movement")
def market_data_sector_movement(
    market: str = Query(..., description="Market name"),
    period: str = Query("1m"),
):
    result = market_data_service.get_sector_movement(market, period=period)
    return json_response(result)


@router.get("/sector-history")
def market_data_sector_history(
    market: str = Query(..., description="Market name"),
    sector: str = Query(..., description="Sector name"),
    period: str = Query("1m"),
):
    result = market_data_service.get_sector_history(market, sector, period=period)
    return json_response(result)


@router.get("/sector-rrg")
def market_data_sector_rrg(
    market: str = Query(..., description="Market name"),
    period: str = Query("1m"),
    timeframe: str = Query("weekly"),
    tail: int = Query(5),
):
    result = market_data_service.get_sector_rrg(market, period=period, timeframe=timeframe, tail=tail)
    return json_response(result)


@router.get("/stock-sector")
def market_data_stock_sector(
    market: str = Query(..., description="Market name"),
    ticker: str = Query(..., description="Stock ticker"),
):
    result = market_data_service.get_stock_sector(market, ticker)
    return json_response(result)


@router.get("/candles")
def market_data_candles(
    ticker: str = Query(..., description="Ticker (with or without .NS)"),
    market: str | None = Query(None),
):
    return json_response(market_data_service.get_candles(ticker, market))


@router.get("/download-status")
def market_data_download_status(market: str | None = Query(None)):
    result = market_data_service.get_download_status(market=market)
    return json_response(result)


# ---------------------------------------------------------------------------
# Writes (subprocess-backed, guarded by locks)
# ---------------------------------------------------------------------------
@router.post("/download-candles")
def market_data_download_candles(req: MarketDataDownloadRequest):
    result = market_data_service.download_candles(markets=req.markets)
    return json_response(result)


@router.post("/bhav-config")
def market_data_bhav_config(req: dict):
    return json_response(market_data_service.set_bhav_dir((req or {}).get("bhav_dir", "")))


@router.post("/download-bhav")
def market_data_download_bhav():
    return json_response(market_data_service.download_bhav())


@router.post("/download-us-pit")
def market_data_download_us_pit(req: dict | None = None):
    return json_response(market_data_service.download_us_pit(bool((req or {}).get("force"))))


@router.post("/download-sector-symbols")
def market_data_download_sector_symbols():
    result = market_data_service.download_sector_symbols()
    return json_response(result)


@router.post("/download-us-sector-symbols")
def market_data_download_us_sector_symbols():
    result = market_data_service.download_us_sector_symbols()
    return json_response(result)


@router.post("/build-market-data")
def market_data_build_market_data(req: MarketDataBuildRequest):
    result = market_data_service.build_market_data(markets=req.markets)
    return json_response(result)


@router.post("/download-nse-indexes")
def market_data_download_nse_indexes():
    result = market_data_service.download_nse_indexes()
    return json_response(result)
