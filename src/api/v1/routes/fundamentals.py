"""Fundamentals route adapters — thin HTTP layer over FundamentalsService.

Covers fundamentals symbol listing, normalized data reads, data freshness,
stock metrics, and asynchronous Indian/US fundamentals downloads.

Background downloads are scheduled via FastAPI BackgroundTasks instead of
raw threading.Thread.
"""

from __future__ import annotations

from fastapi import APIRouter, BackgroundTasks, Path, Query

from src.api.v1.deps import json_response, fundamentals_service
from src.api.v1.models import FundamentalsDownloadRequest

router = APIRouter()


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------
@router.get("/symbols")
def fundamentals_symbols():
    result = fundamentals_service.get_fundamentals_symbols()
    return json_response(result)


@router.get("/normalized/{symbol}")
def fundamentals_normalized(
    symbol: str = Path(..., description="Stock ticker"),
    market: str | None = Query(None),
):
    result = fundamentals_service.get_fundamentals_normalized(symbol, market=market)
    return json_response(result)


@router.get("/data-freshness")
def fundamentals_data_freshness(market: str | None = Query(None)):
    result = fundamentals_service.get_data_freshness(market=market)
    return json_response(result)


@router.get("/stock-metrics")
def fundamentals_stock_metrics(
    ticker: str = Query(..., description="Stock ticker"),
    market: str | None = Query(None),
):
    result = fundamentals_service.get_stock_metrics(
        f"/stock-metrics?ticker={ticker}&market={market or ''}"
    )
    return json_response(result)


# ---------------------------------------------------------------------------
# Writes (asynchronous downloads via BackgroundTasks)
# ---------------------------------------------------------------------------
@router.post("/download-indian-fundamentals")
def fundamentals_download_indian(
    req: FundamentalsDownloadRequest, background_tasks: BackgroundTasks
):
    payload = {
        "delay": req.delay,
        "symbols": req.symbols,
        "max_age_days": req.max_age_days,
    }
    result = fundamentals_service.download_indian_fundamentals(payload)
    if not result.get("accepted"):
        return json_response(result)
    job_id = result["job_id"]
    background_tasks.add_task(
        fundamentals_service._download_indian_fundamentals_steps,
        job_id,
        result.get("symbols"),
        result.get("delay"),
    )
    return json_response(
        {
            "ok": True,
            "job_id": job_id,
            "operation": "indian_fundamentals_download",
            "status": 200,
        }
    )


@router.post("/download-us-fundamentals")
def fundamentals_download_us(
    req: FundamentalsDownloadRequest, background_tasks: BackgroundTasks
):
    payload = {
        "delay": req.delay,
        "symbols": req.symbols,
        "max_age_days": req.max_age_days,
    }
    result = fundamentals_service.download_us_fundamentals(payload)
    if not result.get("accepted"):
        return json_response(result)
    job_id = result["job_id"]
    background_tasks.add_task(
        fundamentals_service._download_us_fundamentals_steps,
        job_id,
        result.get("symbols"),
        result.get("delay"),
    )
    return json_response(
        {
            "ok": True,
            "job_id": job_id,
            "operation": "us_fundamentals_download",
            "status": 200,
        }
    )
