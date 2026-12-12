"""
sector_rotation.py
------------------

Rotation map scanner — ranks sectors by equal-weighted constituent returns,
then lists the top-performing stocks within each sector over a lookback
period (1M / 3M / 6M / 12M).

Uses `data/sectors/combined.csv` (sector → symbol map) + local candles
(`data/candles/<SYMBOL>.csv`).

Output:
    data/market_data/sector_rotation/<market>.json   (sectors → top stocks per period)
    data/market_data/sector_rotation/<market>.csv

Usage:
    python scanners/sector_rotation.py                  # default market from Universe Config, 1m, top 5 per sector
    python scanners/sector_rotation.py "S&P 500" 3m 10
"""

from __future__ import annotations

import csv
import json
import sys
from datetime import date
from pathlib import Path
from typing import cast

import numpy as np
import pandas as pd
from pandas import DatetimeIndex

sys.path.insert(0, str(Path(__file__).resolve().parent))
from scanner_base import (  # type: ignore[import-not-found]  # noqa: E402
    DATA_DIR,
    REJECTED_DIR,
    atomic_write_csv,
    atomic_write_json,
    load_local_candles,
    load_markets,
    quarantine_rows,
    validate_dataframe,
    _is_indian_market,
)

# ---------------------------------------------------------------------------
# Configuration (env-overridable)
# ---------------------------------------------------------------------------
PERIOD_DAYS = {
    "1m": 21,
    "3m": 63,
    "6m": 126,
    "12m": 252,
}
DEFAULT_PERIOD = "1m"


def _default_market() -> str:
    """First India market from Settings -> Universe Config, with fallback."""
    try:
        for m in load_markets():
            if str(m.get("country", "")).strip().lower() == "india":
                return m.get("name", "Indian Stocks")
    except Exception:
        pass
    return "Indian Stocks"


DEFAULT_MARKET: str = _default_market()
DEFAULT_TOP_STOCKS = 5  # top stocks to show per sector

SECTORS_DIR = DATA_DIR / "sectors"
COMBINED_CSV = SECTORS_DIR / "combined.csv"
US_INDUSTRIES_CSV = SECTORS_DIR / "us_industries.csv"

STATE_DIR = DATA_DIR / "market_data" / "sector_rotation"
STATE_DIR.mkdir(parents=True, exist_ok=True)


def _period_return(close: pd.Series, periods: int) -> float | None:
    """Return close[-1] / close[-periods-1] - 1, or None if insufficient history."""
    if close is None or len(close) <= periods:
        return None
    return float(close.iloc[-1] / close.iloc[-periods - 1] - 1.0)


def _load_sector_symbols(csv_path: Path | None = None) -> dict[str, list[str]]:
    """Load sector → symbol list from a CSV file.

    The Symbols column contains tickers joined with '+' (e.g. RELIANCE+TCS+...).
    Returns a dict {sector_name: [symbol, ...]} without market suffix.
    """
    sectors: dict[str, list[str]] = {}
    path = csv_path or COMBINED_CSV
    if not path.exists():
        print(f"[sector-rotation] {path} not found; run /download-sector-symbols first.")
        return sectors
    with path.open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            sector = (row.get("Sector") or row.get("Industry") or "").strip()
            symbols_raw = (row.get("Symbols") or "").strip()
            if not sector or not symbols_raw:
                continue
            symbols = [s.strip() for s in symbols_raw.split("+") if s.strip()]
            if symbols:
                sectors[sector] = symbols
    return sectors


def run_sector_rotation(market: str = DEFAULT_MARKET, period: str = DEFAULT_PERIOD,
                        top_stocks: int = DEFAULT_TOP_STOCKS) -> dict:
    """
    Compute sector rotation map for `market` over `period`.

    For each sector: equal-weighted constituent return + top N stocks by return.

    Args:
        market: Market name (key from config.json / Universe Config) — used to
            load candles from the right country subfolder via load_local_candles().
        period: Lookback key ("1m", "3m", "6m", "12m").
        top_stocks: Number of top stocks to list per sector.

    Returns a dict with ranked sectors and their top stocks.
    """
    days = PERIOD_DAYS.get(period, PERIOD_DAYS[DEFAULT_PERIOD])

    # Load sector→symbol map: NSE combined.csv for Indian, us_industries.csv for US.
    is_indian = _is_indian_market(market)
    if is_indian:
        sector_symbols = _load_sector_symbols()
    else:
        sector_symbols = _load_sector_symbols(US_INDUSTRIES_CSV)

    if not sector_symbols:
        return {
            "ok": False,
            "error": f"No sector data found. Run POST /download-sector-symbols to build data/sectors/combined.csv (Indian) or src/utilities/us_industries.py (US).",
            "market": market,
            "period": period,
        }

    rotation: list[dict] = []
    for sector, symbols in sector_symbols.items():
        stock_returns: list[dict] = []
        sector_rets: list[float] = []
        for symbol in symbols:
            # Symbols are clean (no .NS / .BO); market routes to the right
            # candle subfolder via load_local_candles().
            df = load_local_candles(symbol, market=market)
            if df is None or df.empty:
                continue
            close = df["Close"].astype(float)
            close.index = cast(DatetimeIndex, close.index).normalize()
            ret = _period_return(close, days)
            if ret is None:
                continue
            sector_rets.append(ret)
            stock_returns.append({
                "ticker": symbol,
                "return": ret,
                "return_pct": round(ret * 100.0, 2),
            })
        if not sector_rets:
            continue
        sector_avg = float(np.mean(sector_rets))
        stock_returns.sort(key=lambda s: s["return"], reverse=True)
        rotation.append({
            "sector": sector,
            "sector_return": sector_avg,
            "sector_return_pct": round(sector_avg * 100.0, 2),
            "symbol_count": len(sector_rets),
            "total_symbols": len(symbols),
            "top_stocks": stock_returns[:top_stocks],
        })

    if not rotation:
        return {
            "ok": False,
            "error": "No valid sector returns calculated",
            "market": market,
            "period": period,
        }

    rotation.sort(key=lambda r: r["sector_return"], reverse=True)
    for i, r in enumerate(rotation):
        r["rank"] = i + 1

    # ---- Save artifacts ----
    def _norm(v):
        if isinstance(v, (np.floating,)):
            return float(v)
        if isinstance(v, (np.integer,)):
            return int(v)
        if isinstance(v, np.bool_):
            return bool(v)
        if isinstance(v, bool):
            return bool(v)
        return v

    safe_market = market.replace(" ", "_").lower()
    results_path = STATE_DIR / f"{safe_market}_{period}.csv"
    snapshot_path = STATE_DIR / f"{safe_market}_{period}.json"

    out = [{k: _norm(v) for k, v in r.items()} for r in rotation]

    rows = []
    for r in out:
        for s in r["top_stocks"]:
            rows.append({
                "rank": r["rank"],
                "sector": r["sector"],
                "sector_return_pct": r["sector_return_pct"],
                "ticker": s["ticker"],
                "stock_return_pct": s["return_pct"],
            })
    # Schema for sector rotation rows.
    ROTATION_SCHEMA = {
        "sector": str,
        "sector_return_pct": (float, int, type(None)),
        "symbol_count": (int, type(None)),
        "total_symbols": (int, type(None)),
        "rank": (int, type(None)),
    }
    ROTATION_REQUIRED = ["sector"]

    # Validate + quarantine bad rotation rows.
    valid_rotation, rejected_rotation = validate_dataframe(
        pd.DataFrame(rows),
        ROTATION_SCHEMA,
        ROTATION_REQUIRED,
    )
    if rejected_rotation:
        for r in rejected_rotation:
            r = dict(r)
            quarantine_rows([r], Path(f"{safe_market}_{period}.csv"), "sector rotation schema validation failure")

    if valid_rotation.empty:
        valid_rotation = pd.DataFrame(columns=list(ROTATION_SCHEMA.keys()))
    atomic_write_csv(valid_rotation, results_path, index=False)

    snapshot = {
        "market": market,
        "period": period,
        "days": days,
        "top_stocks": top_stocks,
        "date": str(date.today().isoformat()),
        "rotation": out,
    }
    atomic_write_json(snapshot, snapshot_path)

    return {
        "ok": True,
        "market": market,
        "period": period,
        "days": days,
        "top_stocks": top_stocks,
        "date": snapshot["date"],
        "rotation": out,
    }


def main() -> None:
    market = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_MARKET
    period = sys.argv[2] if len(sys.argv) > 2 else DEFAULT_PERIOD
    top_stocks = int(sys.argv[3]) if len(sys.argv) > 3 else DEFAULT_TOP_STOCKS

    result = run_sector_rotation(market=market, period=period, top_stocks=top_stocks)
    if result["ok"]:
        print(f"Sector rotation for {market} over {period} ({len(result['rotation'])} sectors).")
        for r in result["rotation"][:10]:
            sign = "+" if r["sector_return"] >= 0 else ""
            top = ", ".join(s["ticker"] + f"({s['return_pct']:+}%)" for s in r["top_stocks"][:3])
            print(f"  #{r['rank']}  {r['sector']:<28} {sign}{r['sector_return_pct']}%  top: {top}")
    else:
        print(f"Error: {result['error']}")
        sys.exit(1)


if __name__ == "__main__":
    main()
