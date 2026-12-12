"""
backfill_sector_history.py
--------------------------

Backfill 1 year of sector movement snapshots using existing local candle data.

For each month-end date over the past 12 months, this script calculates
sector performance as of that date (using only candles available up to that
date) and appends a historical snapshot to:

    data/market_data/sector_performance/history/indian_stocks_<period>.jsonl

This gives you immediate month-over-month sector movement data without
waiting for daily cron builds.

Candle CSVs are loaded once per symbol and cached in memory for speed.

Usage:
    python src/scanners/backfill_sector_history.py
"""

from __future__ import annotations

import csv
import json
import sys
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from scanner_base import (  # type: ignore[import-not-found]  # noqa: E402
    CANDLES_DIR,
    DATA_DIR,
    _market_first_by_country,
    load_local_candles,
)

SECTORS_DIR = DATA_DIR / "sectors"
COMBINED_CSV = SECTORS_DIR / "combined.csv"
HISTORY_DIR = DATA_DIR / "market_data" / "sector_performance" / "history"
HISTORY_DIR.mkdir(parents=True, exist_ok=True)

PERIOD_DAYS = {
    "1m": 21,
    "3m": 63,
    "6m": 126,
    "12m": 252,
}

# Resolve the default India market from Universe Config, with fallback.
_mkt = _market_first_by_country("India")
MARKET = _mkt.get("name", "Indian Stocks") if _mkt else "Indian Stocks"
SAFE_MARKET = MARKET.replace(" ", "_").lower()


def _period_return_asof(close: pd.Series, periods: int, asof: pd.Timestamp) -> float | None:
    """Return close[asof] / close[asof - periods] - 1, using candles up to `asof`."""
    if close is None or close.empty:
        return None
    available = close.index <= asof
    if not available.any():
        return None
    sub = close[available]
    if len(sub) <= periods:
        return None
    return float(sub.iloc[-1] / sub.iloc[-(periods + 1)] - 1.0)


def _load_sector_symbols() -> dict[str, list[str]]:
    """Load sector → symbol list from data/sectors/combined.csv."""
    sectors: dict[str, list[str]] = {}
    if not COMBINED_CSV.exists():
        print(f"[backfill] {COMBINED_CSV} not found; run /download-sector-symbols first.")
        return sectors
    with COMBINED_CSV.open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            sector = (row.get("Sector") or "").strip()
            symbols_raw = (row.get("Symbols") or "").strip()
            if not sector or not symbols_raw:
                continue
            symbols = [s.strip() for s in symbols_raw.split("+") if s.strip()]
            if symbols:
                sectors[sector] = symbols
    return sectors


def _month_ends(days_back: int = 365) -> list[date]:
    """Return a list of month-end dates going back `days_back` days from today."""
    today = date.today()
    start = today - timedelta(days=days_back)
    ends: list[date] = []
    d = start
    while d <= today:
        if d.month == 12:
            next_month = date(d.year + 1, 1, 1)
        else:
            next_month = date(d.year, d.month + 1, 1)
        last_day = next_month - timedelta(days=1)
        if last_day > today:
            last_day = today
        if last_day >= start and (not ends or ends[-1] != last_day):
            ends.append(last_day)
        d = next_month
    return ends


def backfill() -> None:
    sector_symbols = _load_sector_symbols()
    if not sector_symbols:
        print("[backfill] No sector symbols found.")
        return

    dates = _month_ends(365)
    print(f"[backfill] Backfilling {len(dates)} month-end dates over past year.")

    # --- Cache all candle DataFrames in memory (loaded once per symbol) ---
    all_symbols = set()
    for symbols in sector_symbols.values():
        all_symbols.update(symbols)

    candle_cache: dict[str, pd.Series | None] = {}
    for symbol in sorted(all_symbols):
        # Symbols are clean (no .NS / .BO); market routes to the right
        # candle subfolder via load_local_candles().
        df = load_local_candles(symbol, market=MARKET)
        if df is not None and not df.empty:
            close = df["Close"].astype(float)
            close.index = close.index.normalize()  # type: ignore[attr-defined]
            candle_cache[symbol] = close
        else:
            candle_cache[symbol] = None

    print(f"[backfill] Cached {sum(1 for v in candle_cache.values() if v is not None)} of {len(candle_cache)} symbol candle series.")

    # Load NIFTY 50 once
    nifty_close = None
    nifty_df = load_local_candles("^NSEI")
    if nifty_df is not None and not nifty_df.empty:
        nifty_close = nifty_df["Close"].astype(float)
        nifty_close.index = nifty_close.index.normalize()  # type: ignore[attr-defined]

    for asof in dates:
        asof_ts = pd.Timestamp(asof)
        print(f"[backfill] {asof.isoformat()} ...", end=" ", flush=True)

        for period, days in PERIOD_DAYS.items():
            # NIFTY return for this period as of this date
            nifty_ret = 0.0
            if nifty_close is not None:
                n_ret = _period_return_asof(nifty_close, days, asof_ts)
                if n_ret is not None:
                    nifty_ret = n_ret

            results: list[dict] = []
            for sector, symbols in sector_symbols.items():
                rets: list[float] = []
                valid = 0
                for symbol in symbols:
                    sym_close: pd.Series | None = candle_cache.get(symbol)
                    if sym_close is None:
                        continue
                    ret = _period_return_asof(sym_close, days, asof_ts)
                    if ret is None:
                        continue
                    rets.append(ret)
                    valid += 1
                if valid == 0:
                    continue
                avg_ret = float(np.mean(rets))
                results.append({
                    "sector": sector,
                    "return": avg_ret,
                    "return_pct": round(avg_ret * 100.0, 2),
                    "rs_pct": round((avg_ret - nifty_ret) * 100.0, 2),
                    "symbol_count": valid,
                    "total_symbols": len(symbols),
                })

            results.sort(key=lambda r: r["return"], reverse=True)
            for i, r in enumerate(results):
                r["rank"] = i + 1

            history_entry = {
                "date": asof.isoformat(),
                "period": period,
                "days": days,
                "sectors": results,
            }
            history_path = HISTORY_DIR / f"{SAFE_MARKET}_{period}.jsonl"
            with history_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(history_entry, indent=None) + "\n")

        print("done")

    print(f"[backfill] Complete. {len(dates)} snapshots written per period to {HISTORY_DIR}")


if __name__ == "__main__":
    backfill()
