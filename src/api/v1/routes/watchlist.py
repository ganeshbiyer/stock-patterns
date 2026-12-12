"""Watchlist route adapters — thin HTTP layer over WatchlistService.

Each handler calls the corresponding service method and returns
json_response(result), which pops the ``status`` key for the HTTP code.
"""

from __future__ import annotations

from fastapi import APIRouter, Query

from src.api.v1.deps import json_response, watchlist_service
from src.api.v1.models import (
    WatchlistAddRequest,
    WatchlistAlertDismiss,
    WatchlistBulkAddRequest,
    WatchlistCreateRequest,
    WatchlistRenameRequest,
    WatchlistSwitchRequest,
)

router = APIRouter()


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------
@router.get("/lists")
def watchlist_lists():
    result = watchlist_service.get_lists()
    return json_response(result)


@router.get("")
def watchlist_get():
    result = watchlist_service.get_watchlist()
    return json_response(result)


@router.get("/alerts")
def watchlist_alerts():
    result = watchlist_service.get_alerts()
    return json_response(result)


# ---------------------------------------------------------------------------
# Writes
# ---------------------------------------------------------------------------
@router.post("/switch")
def watchlist_switch(req: WatchlistSwitchRequest):
    result = watchlist_service.switch_list(req.name)
    return json_response(result)


@router.post("/add")
def watchlist_add(req: WatchlistAddRequest):
    result = watchlist_service.add_symbol(req.symbol, req.watchlist)
    return json_response(result)


@router.post("/add-bulk")
def watchlist_add_bulk(req: WatchlistBulkAddRequest):
    result = watchlist_service.add_bulk(req.symbols, req.watchlist)
    return json_response(result)


@router.post("/remove")
def watchlist_remove(symbol: str = Query(..., description="Stock symbol to remove")):
    result = watchlist_service.remove_symbol(symbol)
    return json_response(result)


@router.post("/create")
def watchlist_create(req: WatchlistCreateRequest):
    result = watchlist_service.create_list(req.name)
    return json_response(result)


@router.post("/delete")
def watchlist_delete(name: str = Query(..., description="Watchlist name to delete")):
    result = watchlist_service.delete_list(name)
    return json_response(result)


@router.post("/rename")
def watchlist_rename(req: WatchlistRenameRequest):
    result = watchlist_service.rename_list(req.old_name, req.new_name)
    return json_response(result)


@router.post("/alerts/dismiss")
def watchlist_alerts_dismiss(req: WatchlistAlertDismiss):
    result = watchlist_service.dismiss_alert(alert_id=req.alert_id)
    return json_response(result)


@router.post("/alerts/generate")
def watchlist_alerts_generate(market: str | None = Query(None)):
    result = watchlist_service.generate_alerts(market=market)
    return json_response(result)
