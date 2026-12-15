"""
sector_performance.py
---------------------

Equal-weighted sector performance scanner — ranks sectors by constituent
returns over 1M / 3M / 6M / 12M periods.

Uses `data/sectors/combined.csv` (sector → symbol map) + local candles
(`data/candles/<SYMBOL>.csv`).

Output:
    data/market_data/sector_performance/<market>.json   (ranked sectors per period)
    data/market_data/sector_performance/<market>.csv

Usage:
    python scanners/sector_performance.py                    # default market from Universe Config, 1m
    python scanners/sector_performance.py "NSE Stocks" 3m
    python scanners/sector_performance.py "S&P 500" 12m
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
    CANDLES_DIR,
    CONFIG_PATH,
    DATA_DIR,
    REJECTED_DIR,
    SYMBOLS_DIR,
    FALLBACK_UNIVERSE,
    atomic_write_csv,
    atomic_write_json,
    load_config,
    load_markets,
    load_universe,
    load_local_candles,
    quarantine_rows,
    validate_dataframe,
    _is_indian_market,
    _benchmark_for_market,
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

SECTORS_DIR = DATA_DIR / "sectors"
COMBINED_CSV = SECTORS_DIR / "combined.csv"
US_INDUSTRIES_CSV = SECTORS_DIR / "us_industries.csv"

STATE_DIR = DATA_DIR / "market_data" / "sector_performance"
STATE_DIR.mkdir(parents=True, exist_ok=True)

HISTORY_DIR = STATE_DIR / "history"
HISTORY_DIR.mkdir(parents=True, exist_ok=True)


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
        print(f"[sector-performance] {path} not found; run /download-sector-symbols first.")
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


def run_sector_performance(market: str = DEFAULT_MARKET, period: str = DEFAULT_PERIOD) -> dict:
    """
    Compute equal-weighted sector performance for `market` over `period`.

    Args:
        market: Market name (key from config.json / Universe Config) — used to
            load candles from the right country subfolder via load_local_candles().
        period: Lookback key ("1m", "3m", "6m", "12m").

    Returns a dict with ranked sector results including RS vs benchmark.
    """
    days = PERIOD_DAYS.get(period, PERIOD_DAYS[DEFAULT_PERIOD])

    # Load sector→symbol map: NSE combined.csv for Indian, us_industries.csv for US.
    is_indian = _is_indian_market(market)
    if is_indian:
        sector_symbols = _load_sector_symbols()
        benchmark_symbol = _benchmark_for_market(market)
    else:
        sector_symbols = _load_sector_symbols(US_INDUSTRIES_CSV)
        benchmark_symbol = _benchmark_for_market(market)

    if not sector_symbols:
        return {
            "ok": False,
            "error": f"No sector data found. Run POST /download-sector-symbols to build data/sectors/combined.csv (Indian) or src/utilities/us_industries.py (US).",
            "market": market,
            "period": period,
        }

    # Load benchmark for RS calculation (resolved from benchmarks config, not hardcoded).
    benchmark_ret = 0.0
    benchmark_df = load_local_candles(benchmark_symbol, market=market)
    if benchmark_df is not None and not benchmark_df.empty:
        benchmark_close = benchmark_df["Close"].astype(float)
        benchmark_close.index = cast(DatetimeIndex, benchmark_close.index).normalize()
        b_ret = _period_return(benchmark_close, days)
        if b_ret is not None:
            benchmark_ret = b_ret

    results: list[dict] = []
    for sector, symbols in sector_symbols.items():
        rets: list[float] = []
        daily_rets: list[float] = []
        valid = 0
        winners_1d = losers_1d = 0
        # Per-symbol daily return series over the lookback window (for 3m volatility)
        symbol_daily_series: list[pd.Series] = []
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
            rets.append(ret)
            valid += 1
            # Today's daily return (close vs previous close)
            if len(close) >= 2:
                daily_ret = float(close.iloc[-1] / close.iloc[-2] - 1.0)
                daily_rets.append(daily_ret)
                if daily_ret > 0:
                    winners_1d += 1
                elif daily_ret < 0:
                    losers_1d += 1
            # Collect daily returns over the 3m window for volatility
            if period == "3m" and len(close) > days + 1:
                period_closes = close.iloc[-(days + 1):]
                symbol_daily_series.append(period_closes.pct_change().dropna())
        if valid == 0:
            continue
        avg_ret = float(np.mean(rets))
        avg_daily = float(np.mean(daily_rets)) if daily_rets else 0.0
        period_winners = sum(1 for r in rets if r > 0)
        period_losers = sum(1 for r in rets if r < 0)
        # 3-month volatility: mean of per-symbol daily-return stds (equal-weighted)
        sector_volatility = None
        if period == "3m" and symbol_daily_series:
            per_symbol_vols = [float(s.std()) for s in symbol_daily_series if len(s) > 1]
            if per_symbol_vols:
                sector_volatility = float(np.mean(per_symbol_vols))
        # Ret/Vol = 3m return % / 3m volatility % (raw, normalized to 0-100 below)
        ret_vol_raw = None
        if sector_volatility and sector_volatility > 0:
            ret_vol_raw = (avg_ret * 100.0) / (sector_volatility * 100.0)
        results.append({
            "sector": sector,
            "return": avg_ret,
            "return_pct": round(avg_ret * 100.0, 2),
            # RS vs benchmark: sector excess return over the benchmark.
            "rs_pct": round((avg_ret - benchmark_ret) * 100.0, 2),
            # Daily sector return (mean of constituent daily returns)
            "daily_return_pct": round(avg_daily * 100.0, 2),
            "winners_1d": winners_1d,
            "losers_1d": losers_1d,
            # Constituents up/down over this lookback period
            "winners": period_winners,
            "losers": period_losers,
            "symbol_count": valid,
            "total_symbols": len(symbols),
            # Ret/Vol raw score (3m only); normalized to 0-100 after the sector loop
            "ret_vol_raw": ret_vol_raw,
        })

    if not results:
        return {
            "ok": False,
            "error": "No valid sector returns calculated",
            "market": market,
            "period": period,
        }

    results.sort(key=lambda r: r["return"], reverse=True)
    for i, r in enumerate(results):
        r["rank"] = i + 1

    # Normalize Ret/Vol to a 0-100 score across sectors (3m period only)
    if period == "3m":
        raw_vals: list[float] = []
        for r in results:
            v = r.get("ret_vol_raw")
            if v is not None:
                raw_vals.append(float(v))
        if raw_vals:
            mn, mx = min(raw_vals), max(raw_vals)
            for r in results:
                v = r.get("ret_vol_raw")
                if v is not None:
                    r["ret_vol"] = round((float(v) - mn) / (mx - mn) * 100, 1) if mx > mn else 50.0
                else:
                    r["ret_vol"] = None

    # ---- Save artifacts ----
    safe_market = market.replace(" ", "_").lower()
    results_path = STATE_DIR / f"{safe_market}_{period}.csv"
    snapshot_path = STATE_DIR / f"{safe_market}_{period}.json"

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

    out = [{k: _norm(v) for k, v in r.items() if k != "ret_vol_raw"} for r in results]

    # Schema for sector performance rows.
    SECTOR_PERF_SCHEMA = {
        "sector": str,
        "sector_return_pct": (float, int, type(None)),
        "symbol_count": (int, type(None)),
        "total_symbols": (int, type(None)),
        "rank": (int, type(None)),
    }
    SECTOR_PERF_REQUIRED = ["sector"]

    # Validate + quarantine bad sector rows.
    valid_sectors, rejected_sectors = validate_dataframe(
        pd.DataFrame(out),
        SECTOR_PERF_SCHEMA,
        SECTOR_PERF_REQUIRED,
    )
    if rejected_sectors:
        for r in rejected_sectors:
            r = dict(r)
            quarantine_rows([r], Path(f"{safe_market}_{period}.csv"), "sector performance schema validation failure")

    if valid_sectors.empty:
        valid_sectors = pd.DataFrame(columns=list(SECTOR_PERF_SCHEMA.keys()))
    atomic_write_csv(valid_sectors, results_path, index=False)

    snapshot = {
        "market": market,
        "period": period,
        "days": days,
        "date": str(date.today().isoformat()),
        "sectors": out,
    }
    atomic_write_json(snapshot, snapshot_path)

    # --- Save historical snapshot (month-over-month movement tracking) ---
    # Each run appends a dated snapshot so we can compare month-to-month movement.
    history_entry = {
        "date": snapshot["date"],
        "period": period,
        "days": days,
        "sectors": out,
    }
    history_path = HISTORY_DIR / f"{safe_market}_{period}.jsonl"
    with history_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(history_entry, indent=None) + "\n")

    return {
        "ok": True,
        "market": market,
        "period": period,
        "days": days,
        "date": snapshot["date"],
        "sectors": out,
    }


def get_sector_peer_stocks(market: str = DEFAULT_MARKET, sector: str = "", period: str = DEFAULT_PERIOD) -> dict:
    """
    Get all stocks in a sector with per-stock returns across all periods,
    sorted by composite score (12m + 6m + 3m + 1m + daily).

    Used for peer comparison when a single stock is filtered in Sector Performance.

    Args:
        market: Market name (key from config.json).
        sector: Sector name to get peers for.
        period: Primary period for the "current" return column.

    Returns:
        dict with ok, market, sector, period, total, and peers list sorted
        by composite (desc). Each peer has ticker, close, daily_return_pct,
        return_1m/3m/6m/12m_pct, composite, and rank.
    """
    days_map = PERIOD_DAYS  # {"1m": 21, "3m": 63, "6m": 126, "12m": 252}

    # Symbols are clean (no .NS / .BO); market routes to the right candle
    # subfolder via load_local_candles().
    # NSE combined.csv for Indian markets, us_industries.csv for US (by country).
    csv_path = COMBINED_CSV if _is_indian_market(market) else US_INDUSTRIES_CSV
    sector_symbols = _load_sector_symbols(csv_path)
    if sector not in sector_symbols:
        return {
            "ok": False,
            "error": f"Sector '{sector}' not found",
            "market": market,
            "sector": sector,
        }

    symbols = sector_symbols[sector]

    peers: list[dict] = []
    for symbol in symbols:
        # Symbols are clean (no .NS / .BO); market routes to the right
        # candle subfolder via load_local_candles().
        df = load_local_candles(symbol, market=market)
        if df is None or df.empty:
            continue
        close = df["Close"].astype(float)
        close.index = cast(DatetimeIndex, close.index).normalize()

        # Compute returns across all periods.
        rets: dict[str, float | None] = {}
        for p_key, p_days in days_map.items():
            rets[p_key] = _period_return(close, p_days)

        # Daily return (today vs previous close).
        daily_ret: float | None = None
        if len(close) >= 2:
            daily_ret = float(close.iloc[-1] / close.iloc[-2] - 1.0)

        # Composite score: sum of all period returns + daily return.
        composite = sum(r for r in rets.values() if r is not None) + (daily_ret or 0.0)

        close_price = float(close.iloc[-1])

        peers.append({
            "ticker": symbol,
            "close": round(close_price, 2),
            "daily_return_pct": round((daily_ret or 0.0) * 100.0, 2) if daily_ret is not None else None,
            "return_1m_pct": round((rets["1m"] or 0.0) * 100.0, 2) if rets["1m"] is not None else None,
            "return_3m_pct": round((rets["3m"] or 0.0) * 100.0, 2) if rets["3m"] is not None else None,
            "return_6m_pct": round((rets["6m"] or 0.0) * 100.0, 2) if rets["6m"] is not None else None,
            "return_12m_pct": round((rets["12m"] or 0.0) * 100.0, 2) if rets["12m"] is not None else None,
            "composite": round(composite * 100.0, 2),
        })

    # Sort by composite descending.
    peers.sort(key=lambda p: p["composite"], reverse=True)

    # Add rank.
    for i, p in enumerate(peers):
        p["rank"] = i + 1

    return {
        "ok": True,
        "market": market,
        "sector": sector,
        "period": period,
        "total": len(peers),
        "peers": peers,
    }


def run_sector_movement(market: str = DEFAULT_MARKET, period: str = DEFAULT_PERIOD) -> dict:
    """
    Compute month-over-month movement for sectors using historical snapshots.

    Compares the latest snapshot against the previous one (or earliest) to show
    which sectors are improving (RS rising) vs deteriorating.

    Returns dict with latest + previous sector returns and the change (delta).
    """
    safe_market = market.replace(" ", "_").lower()
    history_path = HISTORY_DIR / f"{safe_market}_{period}.jsonl"
    if not history_path.exists():
        return {
            "ok": False,
            "error": f"No sector movement history found for {market} {period}. Run /build-market-data first.",
            "market": market,
            "period": period,
        }

    entries: list[dict] = []
    with history_path.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                entries.append(json.loads(line))

    if not entries:
        return {
            "ok": False,
            "error": "No history entries found",
            "market": market,
            "period": period,
        }

    # Sort by date so latest is always last, regardless of write order.
    entries.sort(key=lambda e: e.get("date", ""))

    # Find the latest entry and the previous entry with a *different* date.
    # Multiple runs on the same day can append duplicate-date entries, which
    # would otherwise produce a zero delta when compared against themselves.
    latest = entries[-1]
    previous = None
    for i in range(len(entries) - 2, -1, -1):
        if entries[i].get("date") != latest.get("date"):
            previous = entries[i]
            break

    latest_map = {s["sector"]: s for s in latest["sectors"]}
    prev_map = {s["sector"]: s for s in previous["sectors"]} if previous else {}

    movement: list[dict] = []
    for sector, latest_s in latest_map.items():
        prev_s = prev_map.get(sector)
        latest_ret = latest_s["return"]
        if prev_s is not None:
            prev_ret = prev_s["return"]
            delta = latest_ret - prev_ret
            previous_return_pct = round(prev_ret * 100.0, 2)
            delta_pct = round(delta * 100.0, 2)
            previous_rank = prev_s.get("rank")
            rank_change = (previous_rank - latest_s.get("rank", 9999)) if previous_rank and latest_s.get("rank") else None
        else:
            # First-ever snapshot for this market/period: no prior date to compare.
            # Show the sector with its current return/rank, but zero movement.
            previous_return_pct = None
            delta_pct = 0.0
            previous_rank = None
            rank_change = None
        movement.append({
            "sector": sector,
            "latest_return_pct": round(latest_ret * 100.0, 2),
            "previous_return_pct": previous_return_pct,
            "delta_pct": delta_pct,
            "latest_rank": latest_s.get("rank"),
            "previous_rank": previous_rank,
            "rank_change": rank_change,
            "symbol_count": latest_s.get("symbol_count"),
        })

    movement.sort(key=lambda m: m["delta_pct"], reverse=True)
    for i, m in enumerate(movement):
        m["movement_rank"] = i + 1

    return {
        "ok": True,
        "market": market,
        "period": period,
        "latest_date": latest["date"],
        "previous_date": previous["date"] if previous else None,
        "movement": movement,
    }


def get_sector_history(market: str = DEFAULT_MARKET, sector: str = "", period: str = DEFAULT_PERIOD) -> dict:
    """
    Return a sector's historical performance across all dated snapshots.

    Reads the monthly history JSONL written by run_sector_performance() and
    extracts the given sector's return_pct, rs_pct, rank, symbol_count and
    total_symbols for each date — oldest first — suitable for a 12-month
    time-series / accordion view in the Sector Movement tab.

    Returns dict with ok, market, sector, period, dates (ascending), and
    history: [{date, return_pct, rs_pct, rank, symbol_count, total_symbols}].
    """
    if not sector:
        return {
            "ok": False,
            "error": "sector is required",
            "market": market,
            "sector": sector,
            "period": period,
        }

    safe_market = market.replace(" ", "_").lower()
    history_path = HISTORY_DIR / f"{safe_market}_{period}.jsonl"
    if not history_path.exists():
        return {
            "ok": False,
            "error": f"No sector movement history found for {market} {period}.",
            "market": market,
            "sector": sector,
            "period": period,
        }

    entries: list[dict] = []
    with history_path.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                entries.append(json.loads(line))

    entries.sort(key=lambda e: e.get("date", ""))

    # Dedupe by date — keep the latest entry for each date (backfill or
    # same-day re-runs can append duplicate-date entries).
    by_date: dict[str, dict] = {}
    for entry in entries:
        by_date[entry.get("date")] = entry
    deduped = [by_date[d] for d in sorted(by_date.keys())]

    history: list[dict] = []
    for entry in deduped:
        for s in entry.get("sectors", []):
            if s.get("sector") == sector:
                history.append({
                    "date": entry.get("date"),
                    "return_pct": s.get("return_pct"),
                    "rs_pct": s.get("rs_pct"),
                    "rank": s.get("rank"),
                    "symbol_count": s.get("symbol_count"),
                    "total_symbols": s.get("total_symbols"),
                })
                break

    return {
        "ok": True,
        "market": market,
        "sector": sector,
        "period": period,
        "dates": [h["date"] for h in history],
        "history": history,
    }


# ---------------------------------------------------------------------------
# Reusable helper functions — sector performance lookup for momentum scanner
# ---------------------------------------------------------------------------

def get_sector_performance_map(market: str = DEFAULT_MARKET, period: str = "3m") -> dict[str, dict]:
    """Load latest sector performance results.

    Returns {sector_name: {rank, return_pct, rs_pct, ret_vol}} or empty dict
    if no sector performance data is available yet.
    """
    safe_market = market.replace(" ", "_").lower()
    snapshot_path = STATE_DIR / f"{safe_market}_{period}.json"
    if not snapshot_path.exists():
        return {}
    try:
        data = json.loads(snapshot_path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return {
        s["sector"]: {
            "rank": s.get("rank"),
            "return_pct": s.get("return_pct"),
            "rs_pct": s.get("rs_pct"),
            "ret_vol": s.get("ret_vol"),
        }
        for s in data.get("sectors", [])
    }


def get_stock_to_sector_map(market: str = DEFAULT_MARKET) -> dict[str, str]:
    """Load sector map and return {ticker: sector_name}.

    For Indian markets uses data/sectors/combined.csv (NSE sector lists).
    For US markets uses data/sectors/us_industries.csv (S&P 500 industries).

    Tickers are stored without market suffix (e.g. RELIANCE, not RELIANCE.NS;
    AAPL, not AAPL for US).
    Returns empty dict if the source CSV is not available.
    """
    is_indian = _is_indian_market(market)
    csv_path = COMBINED_CSV if is_indian else US_INDUSTRIES_CSV
    sectors = _load_sector_symbols(csv_path)
    stock_to_sector: dict[str, str] = {}
    for sector, symbols in sectors.items():
        for symbol in symbols:
            stock_to_sector[symbol.strip()] = sector
    return stock_to_sector


def compute_sector_tilt(sector_return_pct: float | None, weightage: float = 0.15) -> float:
    """Compute sector tilt adjustment for a stock's momentum score.

    Maps sector return (%) to a 0-1 score, then applies weightage centered at zero.
    Assumes sector returns typically range -20% to +20%.

    Returns the tilt adjustment to add to the stock's score (0-100 scale).
    A flat sector (0% return) yields 0 tilt; top/bottom sectors yield +/- weightage*50.
    Returns 0.0 if sector data is unavailable.
    """
    if sector_return_pct is None:
        return 0.0
    # Clamp sector return to [-20%, +20%] and normalize to [0, 1]
    sector_score = max(0.0, min(1.0, (sector_return_pct + 20.0) / 40.0))
    # Center around 0: flat sector (0% return) -> 0 tilt, top sector -> +, bottom -> -
    return (sector_score - 0.5) * 100.0 * weightage


def run_sector_rrg(market: str = DEFAULT_MARKET, period: str = DEFAULT_PERIOD,
                   limit: int = 6) -> dict:
    """
    Relative Rotation Graph data — last-quarter snapshots for plotting
    sector trails across quadrants (Leading / Improving / Lagging / Weakening).

    Each snapshot's sector return is normalized to an RS (relative strength)
    value vs NIFTY 50, and momentum (change from previous snapshot) is the Y-axis.
    Returns entries with x=RS, y=momentum for each sector at each date, so the
    frontend can draw trails connecting each sector's positions over time.
    """
    safe_market = market.replace(" ", "_").lower()
    history_path = HISTORY_DIR / f"{safe_market}_{period}.jsonl"
    if not history_path.exists():
        return {
            "ok": False,
            "error": f"No sector movement history found for {market} {period}.",
            "market": market,
            "period": period,
        }

    entries: list[dict] = []
    with history_path.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                entries.append(json.loads(line))

    if not entries:
        return {
            "ok": False,
            "error": "No history entries found",
            "market": market,
            "period": period,
        }

    entries.sort(key=lambda e: e.get("date", ""))

    # Deduplicate by date (keep the latest entry per date), then take the last
    # `limit` distinct dates. Multiple runs on the same day can append
    # duplicate-date entries, which would otherwise produce zero momentum
    # when compared against themselves.
    deduped: dict[str, dict] = {}
    for e in entries:
        deduped[e["date"]] = e
    entries = list(deduped.values())
    entries.sort(key=lambda e: e.get("date", ""))
    entries = entries[-limit:]

    # Build trail data: for each sector, a list of {date, x(rs), y(momentum), rank}
    trails: dict[str, list[dict]] = {}
    dates: list[str] = []

    for i, entry in enumerate(entries):
        dates.append(entry["date"])
        sectors = entry["sectors"]
        # NIFTY RS for this snapshot (already stored per sector as rs_pct)
        sector_map = {s["sector"]: s for s in sectors}

        if i == 0:
            # First snapshot: no previous to compute momentum; momentum = 0
            for sector, s in sector_map.items():
                trails.setdefault(sector, []).append({
                    "date": entry["date"],
                    "x": round(s.get("rs_pct", 0.0), 2),
                    "y": 0.0,
                    "rank": s.get("rank"),
                })
        else:
            prev_sectors = {s["sector"]: s for s in entries[i - 1]["sectors"]}
            for sector, s in sector_map.items():
                prev_s = prev_sectors.get(sector)
                momentum = 0.0
                if prev_s is not None:
                    momentum = round((s.get("return", 0) - prev_s.get("return", 0)) * 100.0, 2)
                trails.setdefault(sector, []).append({
                    "date": entry["date"],
                    "x": round(s.get("rs_pct", 0.0), 2),
                    "y": momentum,
                    "rank": s.get("rank"),
                })

    return {
        "ok": True,
        "market": market,
        "period": period,
        "dates": dates,
        "trails": trails,
        "snapshot_count": len(entries),
    }


def main() -> None:
    market = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_MARKET
    period = sys.argv[2] if len(sys.argv) > 2 else DEFAULT_PERIOD

    result = run_sector_performance(market=market, period=period)
    if result["ok"]:
        print(f"Sector performance for {market} over {period} ({len(result['sectors'])} sectors).")
        for s in result["sectors"][:10]:
            sign = "+" if s["return"] >= 0 else ""
            print(f"  #{s['rank']}  {s['sector']:<28} {sign}{s['return_pct']}%  ({s['symbol_count']} symbols)")
    else:
        print(f"Error: {result['error']}")
        sys.exit(1)


if __name__ == "__main__":
    main()
