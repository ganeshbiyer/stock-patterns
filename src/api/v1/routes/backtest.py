"""Backtest route adapters — thin HTTP layer over BacktestService.

Covers backtest job run/status/result/list and scan library CRUD.
Background jobs are scheduled via FastAPI BackgroundTasks instead of
raw threading.Thread.
"""

from __future__ import annotations

from fastapi import APIRouter, BackgroundTasks

from src.api.v1.deps import json_response, backtest_service
from src.api.v1.models import BacktestRunRequest, BacktestLibrarySave

router = APIRouter()


# ---------------------------------------------------------------------------
# Backtest job status / result / list
# ---------------------------------------------------------------------------
@router.get("/status/{job_id}")
def backtest_status(job_id: str):
    result = backtest_service.get_backtest_status(job_id)
    return json_response(result)


@router.get("/status-light/{job_id}")
def backtest_status_light(job_id: str):
    result = backtest_service.get_backtest_status_light(job_id)
    return json_response(result)


@router.get("/result/{job_id}")
def backtest_result(job_id: str):
    result = backtest_service.get_backtest_result(job_id)
    return json_response(result)


@router.get("/jobs")
def backtest_jobs():
    result = backtest_service.get_backtest_jobs()
    return json_response(result)


# ---------------------------------------------------------------------------
# Scan library
# ---------------------------------------------------------------------------
@router.get("/library/list")
def backtest_library_list():
    result = backtest_service.get_library_list()
    return json_response(result)


@router.get("/library/scan/{lib_id}")
def backtest_library_scan(lib_id: str):
    result = backtest_service.get_library_scan(lib_id)
    return json_response(result)


@router.post("/library/save")
def backtest_library_save(req: BacktestLibrarySave):
    result = backtest_service.save_library_scan(
        {
            "name": req.name,
            "payload": req.payload,
        }
    )
    return json_response(result)


@router.delete("/library/delete/{lib_id}")
def backtest_library_delete(lib_id: str):
    result = backtest_service.delete_library_scan(lib_id)
    return json_response(result)


# ---------------------------------------------------------------------------
# Run backtest (async via BackgroundTasks)
# ---------------------------------------------------------------------------
@router.post("/run-backtest")
def backtest_run(req: BacktestRunRequest, background_tasks: BackgroundTasks):
    payload = {
        "market": req.market,
        "scan": req.scan,
        "start_date": req.start_date,
        "end_date": req.end_date,
        "take_profit_pct": req.take_profit_pct,
        "trailing_stop_pct": req.trailing_stop_pct,
        "entry_at_close": req.entry_at_close,
        "capital_per_trade": req.capital_per_trade,
        "risk_per_trade_pct": req.risk_per_trade_pct,
        "slippage_pct": req.slippage_pct,
        "charges_pct": req.charges_pct,
        "stop_loss_mode": req.stop_loss_mode,
        "stop_loss_value": req.stop_loss_value,
        "disable_stop_loss": req.disable_stop_loss,
        "trailing_stop_mode": req.trailing_stop_mode,
        "trend_break_lookback": req.trend_break_lookback,
        "sizing_mode": req.sizing_mode,
        "risk_amount": req.risk_amount,
        "stop_basis": req.stop_basis,
        "stop_atr_mult": req.stop_atr_mult,
        "trailing_atr_mult": req.trailing_atr_mult,
        "atr_period": req.atr_period,
        "initial_capital": req.initial_capital,
        "max_concurrent": req.max_concurrent,
        "slippage_bps": req.slippage_bps,
        "reentry_cooldown_days": req.reentry_cooldown_days,
        "max_hold_days": req.max_hold_days,
        "buy_limit": req.buy_limit,
        "skip_profit_days": req.skip_profit_days,
        "universe_file": req.universe_file,
        "entry_at_trigger": req.entry_at_trigger,
        "scan_criteria": req.scan_criteria,
        "rank_by": req.rank_by,
        "compound": req.compound,
        "check_splits": req.check_splits,
    }
    result = backtest_service.run_backtest(payload)
    if not result.get("accepted"):
        return json_response(result)
    job_id = result["job_id"]
    # run_backtest() already started the worker thread; scheduling
    # _run_backtest_steps again here ran every job twice.
    return json_response(
        {
            "ok": True,
            "job_id": job_id,
            "market": req.market,
            "scan": req.scan,
            "status": "running",
        }
    )
