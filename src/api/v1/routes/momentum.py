"""Momentum route adapters — thin HTTP layer over MomentumService."""

from __future__ import annotations

from fastapi import APIRouter, Query

from src.api.v1.deps import json_response, momentum_service
from src.api.v1.models import (
    MomentumDeleteScan,
    MomentumRebalanceRequest,
    MomentumSaveLists,
    MomentumSaveScan,
    MomentumScanRequest,
)

router = APIRouter()


# ---------------------------------------------------------------------------
# Scan CRUD
# ---------------------------------------------------------------------------
@router.get("/scans")
def momentum_scans():
    result = momentum_service.get_scans()
    return json_response(result)


@router.post("/scans")
def momentum_save_scan(req: MomentumSaveScan):
    result = momentum_service.save_scan(req.model_dump(exclude_none=True))
    return json_response(result)


@router.post("/scans/delete")
def momentum_delete_scan(req: MomentumDeleteScan):
    result = momentum_service.delete_scan(req.key)
    return json_response(result)


# ---------------------------------------------------------------------------
# Run snapshot / rebalance
# ---------------------------------------------------------------------------
@router.post("/run-momentum-scan")
def momentum_run_scan(req: MomentumScanRequest):
    result = momentum_service.run_momentum_scan(
        scan_key=req.scan_key,
        market=req.market,
        top_n=req.top_n,
        exit_rank=req.exit_rank,
        sector_perf=req.sector_perf,
    )
    return json_response(result)


@router.post("/momentum-rebalance")
def momentum_rebalance(req: MomentumRebalanceRequest):
    result = momentum_service.compute_rebalance(
        scan_key=req.scan_key,
        market=req.market,
        portfolio_name=req.portfolio_name,
        top_n=req.top_n,
        exit_rank=req.exit_rank,
    )
    return json_response(result)


@router.get("/momentum-snapshot")
def momentum_snapshot(
    scan_key: str | None = Query(None),
    market: str | None = Query(None),
):
    result = momentum_service.get_snapshot(scan_key=scan_key, market=market)
    return json_response(result)


# ---------------------------------------------------------------------------
# Momentum lists config (scanner_lists.json)
# ---------------------------------------------------------------------------
@router.post("/save-momentum-lists")
def momentum_save_lists(req: MomentumSaveLists):
    result = momentum_service.save_momentum_lists(
        momentum=req.momentum,
        capital=req.capital,
        top_n=req.top_n,
        exit_rank=req.exit_rank,
        sector_perf=req.sector_perf,
        momentum_names=req.momentum_names,
        momentum_benchmark=req.momentum_benchmark,
    )
    return json_response(result)
