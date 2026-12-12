"""
insiders_scanner.py
-------------------

SEBI PIT insider disclosures + NSE bulk/block/large deals for the Markets page.

All fetching logic is self-contained inside this project; it imports no
external scripts.

Data sources (nsepython is already a project dependency, used by sentiment.py):
- Bulk / block / large deals via nsepython's session-aware fetchers:
    * get_bulkdeals() / nse_largedeals(mode="bulk_deals")
    * get_blockdeals() / nse_largedeals(mode="block_deals")
    * nse_largedeals()                          (combined large-deals view)
- SEBI PIT insider disclosures fetched directly from
    https://www.nseindia.com/api/corporates-pit?symbol=X
  using nsepython's nsefetch() for NSE Akamai cookie warmup/retry.
  (nsepython has no dedicated PIT function — confirmed gap.)

Output shape: run_insiders(market, kind) -> {"ok": bool, "pit": [...], "deals": [...],
"date": str, "error": str|None}
"""

from __future__ import annotations

import json
import sys
from datetime import date, datetime
from pathlib import Path
from typing import cast

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from scanner_base import (  # type: ignore[import-not-found]  # noqa: E402
    DATA_DIR,
    _is_indian_market,
    _market_first_by_country,
    atomic_write_json,
    load_markets,
)

STATE_DIR = DATA_DIR / "market_data" / "insiders"
STATE_DIR.mkdir(parents=True, exist_ok=True)


def _default_market() -> str:
    """First India market from Universe Config, with fallback."""
    try:
        entry = _market_first_by_country("India")
        if entry:
            return entry.get("name", "Indian Stocks")
    except Exception:
        pass
    return "Indian Stocks"


DEFAULT_MARKET: str = _default_market()

PIT_PATH = STATE_DIR / "pit.json"
DEALS_PATH = STATE_DIR / "deals.json"
INSIDERS_JSON = STATE_DIR / "insiders.json"
HISTORY_PATH = STATE_DIR / "insiders_history.json"

# NSE symbols to run per-symbol PIT lookups against (curated list, Nifty 50-ish).
PIT_SYMBOLS = [
    "RELIANCE", "TCS", "HDFCBANK", "INFY", "ICICIBANK", "HINDUNILVR", "ITC",
    "SBIN", "BHARTIARTL", "BAJFINANCE", "KOTAKBANK", "LT", "AXISBANK", "HCLTECH",
    "MARUTI", "SUNPHARMA", "TITAN", "TATAMOTORS", "ASIANPAINT", "NTPC",
    "POWERGRID", "ONGC", "TATASTEEL", "ULTRACEMCO", "NESTLEIND", "WIPRO",
    "JSWSTEEL", "GRASIM", "ADANIENT", "ADANIPORTS", "COALINDIA", "HINDALCO",
    "DRREDDY", "EICHERMOT", "BRITANNIA", "BAJAJ-AUTO", "CIPLA", "DIVISLAB",
    "HEROMOTOCO", "INDUSINDBK", "M&M", "SBILIFE", "TATACONSUM", "TECHM", "UPL",
]


def _norm_row(r: dict) -> dict:
    """Normalize a deals row into a common schema for all three deals tabs."""
    return {
        "date": str(r.get("Date") or r.get("date") or ""),
        "symbol": str(r.get("Symbol") or r.get("symbol") or r.get("name") or ""),
        "client": str(r.get("Client Name") or r.get("clientName") or ""),
        "side": str(r.get("Buy/Sell") or r.get("buySell") or ""),
        "qty": r.get("Quantity Traded") or r.get("qty") or "",
        "price": r.get("Trade Price / Wght. Avg. Price") or r.get("watp") or "",
        "remarks": str(r.get("Remarks") or r.get("remarks") or ""),
    }


def _fetch_deals(kind: str) -> list[dict]:
    """Fetch bulk/block/large deals via nsepython (session handled by nsefetch)."""
    from nsepython import (  # type: ignore[import-untyped]  # noqa: E402
        get_bulkdeals,
        get_blockdeals,
        nse_largedeals,
    )

    rows: list[dict] = []

    def _rows_from_df(df) -> list[dict]:
        if hasattr(df, "to_dict"):
            return [_norm_row(cast(dict, r)) for r in df.to_dict("records")]
        return []

    if kind == "bulk":
        df = get_bulkdeals()
        rows = _rows_from_df(df)
    elif kind == "block":
        df = get_blockdeals()
        rows = _rows_from_df(df)
    elif kind == "large":
        # Combined view: bulk + block merged, deduplicated by (date, symbol, client, side, qty).
        bulk_df = get_bulkdeals()
        block_df = get_blockdeals()
        all_rows: list[dict] = []
        for df in (bulk_df, block_df):
            if hasattr(df, "to_dict"):
                all_rows.extend(df.to_dict("records"))
        seen: set[tuple] = set()
        deduped: list[dict] = []
        for r in all_rows:
            key = (
                str(r.get("Date") or r.get("date") or ""),
                str(r.get("Symbol") or r.get("symbol") or r.get("name") or ""),
                str(r.get("Client Name") or r.get("clientName") or ""),
                str(r.get("Buy/Sell") or r.get("buySell") or ""),
                str(r.get("Quantity Traded") or r.get("qty") or ""),
            )
            if key in seen:
                continue
            seen.add(key)
            deduped.append(r)
        rows = [_norm_row(cast(dict, r)) for r in deduped]
    else:
        raise ValueError(f"Unknown deals kind: {kind}")

    return list(rows)


def _fetch_pit(symbols: list[str] | None = None) -> list[dict]:
    """Fetch SEBI PIT insider disclosures per symbol via nsefetch (cookie session)."""
    from nsepython import nsefetch  # type: ignore[import-untyped]  # noqa: E402

    symbols = symbols or PIT_SYMBOLS
    pit_rows: list[dict] = []

    for symbol in symbols:
        try:
            payload = nsefetch(f"https://www.nseindia.com/api/corporates-pit?symbol={symbol}")
        except Exception:  # pragma: no cover - network / session failure
            continue  # skip this symbol, keep going with the rest

        data = payload.get("data", []) if isinstance(payload, dict) else []
        for r in data:
            pit_rows.append({
                "symbol": str(r.get("symbol", "")),
                "company": str(r.get("company", "")),
                "person": str(r.get("acqName", "")),
                "category": str(r.get("personCategory", "")),
                "transaction": str(r.get("tdpTransactionType", "")),
                "mode": str(r.get("acqMode", "")),
                "buy_qty": str(r.get("buyQuantity", "")),
                "buy_value": str(r.get("buyValue", "")),
                "sell_qty": str(r.get("sellquantity", "")),
                "sell_value": str(r.get("sellValue", "")),
                "sec_acq": str(r.get("secAcq", "")),
                "bef_shares": str(r.get("befAcqSharesNo", "")),
                "after_shares": str(r.get("afterAcqSharesNo", "")),
                "date": str(r.get("date", "")),
                "intimation_date": str(r.get("intimDt", "")),
                "anex": str(r.get("anex", "")),
                "remarks": str(r.get("remarks", "")),
            })

    return pit_rows


def run_insiders(market: str = DEFAULT_MARKET, kind: str = "deals") -> dict:
    """
    Fetch insider disclosures and deals for the Markets Insiders tab.

    Args:
        market: Market name (from Universe Config). PIT/bulk-deal data is
            NSE-sourced, so this is primarily meaningful for Indian markets.
        kind: "deals" (default) returns only deals; "pit" returns only PIT;
              "both" returns both.

    Returns a dict with ok, pit, deals, date, and error (on failure).
    """
    # Insider data (SEBI PIT + NSE bulk/block deals) is India-only.
    # Return an empty, ok result for non-Indian markets so the frontend
    # can display a market-appropriate message instead of Indian data.
    if not _is_indian_market(market):
        return {
            "ok": True,
            "market": market,
            "date": date.today().isoformat(),
            "pit": [],
            "deals": {"bulk": [], "block": [], "large": []},
            "error": None,
            "india_only": True,
            "message": "Insider data (SEBI PIT + NSE bulk/block deals) is available for Indian markets only.",
        }

    result: dict = {
        "ok": False,
        "market": market,
        "date": date.today().isoformat(),
        "pit": [],
        "deals": [],
        "error": None,
    }

    want_pit = kind in ("pit", "both")
    want_deals = kind in ("deals", "both")

    # ---- Deals (bulk / block / combined large) ----
    if want_deals:
        try:
            bulk = _fetch_deals("bulk")
            block = _fetch_deals("block")
            large = _fetch_deals("large")
            result["deals"] = {
                "bulk": bulk,
                "block": block,
                "large": large,
            }
        except Exception as exc:  # pragma: no cover - network failure
            result["error"] = f"Failed to fetch NSE deals: {exc}"
            return result

    # ---- PIT insider disclosures (per-symbol) ----
    if want_pit:
        try:
            result["pit"] = _fetch_pit()
        except Exception as exc:  # pragma: no cover - session failure
            if not result["error"]:
                result["error"] = f"Failed to fetch PIT disclosures: {exc}"
            result["pit"] = []

    result["ok"] = True
    return result


def save_insiders(result: dict) -> None:
    """Persist the insiders result to DATA_DIR/market_data/insiders/insiders.json for GET /insiders,
    and append a dated entry to insiders_history.json (latest first)."""
    try:
        atomic_write_json(result, INSIDERS_JSON)

        # Append datewise history entry (latest first).
        run_at = datetime.now().isoformat(timespec="seconds")
        history_entry = {
            "run_at": run_at,
            "date": result.get("date", date.today().isoformat()),
            "market": result.get("market", DEFAULT_MARKET),
            "pit": result.get("pit", []),
            "deals": result.get("deals", {"bulk": [], "block": [], "large": []}),
            "error": result.get("error"),
        }
        history: list[dict] = []
        if HISTORY_PATH.exists():
            try:
                history = json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
                if not isinstance(history, list):
                    history = []
            except Exception:
                history = []
        history.insert(0, history_entry)
        # Keep last 90 days of history.
        history = history[:90]
        atomic_write_json(history, HISTORY_PATH)
    except Exception:  # pragma: no cover - disk failure
        pass


def load_cached_insiders(requested_date: str | None = None) -> dict:
    """Load the cached insiders.json for GET /insiders.

    If requested_date is given, look up that date from insiders_history.json.
    Otherwise return the latest entry.
    """
    if requested_date:
        if HISTORY_PATH.exists():
            try:
                history = json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
                if isinstance(history, list):
                    for entry in history:
                        if entry.get("date") == requested_date:
                            return {
                                "ok": True,
                                "date": entry["date"],
                                "pit": entry.get("pit", []),
                                "deals": entry.get("deals", {"bulk": [], "block": [], "large": []}),
                            }
            except Exception:
                pass
        return {
            "ok": False,
            "error": f"No insider data for date {requested_date}. Click Refresh to fetch latest.",
            "pit": [],
            "deals": {"bulk": [], "block": [], "large": []},
        }

    if not INSIDERS_JSON.exists():
        return {
            "ok": False,
            "error": "No insider data yet. Click Refresh to fetch NSE bulk/block deals and PIT disclosures.",
            "pit": [],
            "deals": {"bulk": [], "block": [], "large": []},
        }
    try:
        data = json.loads(INSIDERS_JSON.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("cached insiders is not a dict")
        return data
    except Exception:
        return {
            "ok": False,
            "error": "Cached insider data is unreadable. Click Refresh to re-fetch.",
            "pit": [],
            "deals": {"bulk": [], "block": [], "large": []},
        }


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Fetch NSE insider disclosures and deals")
    parser.add_argument("kind", nargs="?", default="both", choices=["deals", "pit", "both"],
                        help="What to fetch: deals (bulk/block/large), pit, or both")
    args = parser.parse_args()

    result = run_insiders(kind=args.kind)
    save_insiders(result)

    if result["ok"]:
        d = result["deals"]
        print(f"Insiders complete ({result['date']}).")
        print(f"  Bulk deals:   {len(d.get('bulk', []))}")
        print(f"  Block deals:  {len(d.get('block', []))}")
        print(f"  Large deals:  {len(d.get('large', []))}")
        print(f"  PIT disclosures: {len(result.get('pit', []))}")
    else:
        print(f"Error: {result['error']}")
        sys.exit(1)


if __name__ == "__main__":
    main()
