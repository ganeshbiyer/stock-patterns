"""
breadth.py
----------

Market breadth scanner — computes market-wide breadth statistics from local
candle CSVs for a given market.

For each symbol in the market universe:
- Advancers / decliners / unchanged (today's close vs prior close)
- New highs / new lows over a lookback (20-day and 52-week)
- % of stocks above EMA20 / EMA50 / EMA200
- Advance–decline line (cumulative advances minus declines)

Output:
    data/market_data/breadth/<market>.json   (breadth stats + per-symbol detail)
    data/market_data/breadth/<market>.csv    (per-symbol breadth rows)

Usage:
    python scanners/breadth.py "Indian Stocks"     # full market universe
    python scanners/breadth.py "US Stocks"         # full market universe
"""

from __future__ import annotations

import csv
import json
import sys
from datetime import date, datetime
from pathlib import Path
from typing import cast

import numpy as np
import pandas as pd
import pandas_ta_classic as ta
from pandas import DatetimeIndex

# Ensure scanner_base is importable when run directly.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from scanner_base import (  # type: ignore  # noqa: E402
    CANDLES_DIR,
    CONFIG_PATH,
    DATA_DIR,
    REJECTED_DIR,
    SYMBOLS_DIR,
    FALLBACK_UNIVERSE,
    atomic_write_csv,
    load_config,
    load_universe,
    load_local_candles,
    local_candle_path,
    quarantine_rows,
    validate_dataframe,
)

# Screen state dir (where per-scan fresh_breakouts.csv lives).
SCREEN_STATE_DIR = DATA_DIR / "scanner" / "screen_state"

# ---------------------------------------------------------------------------
# Configuration (env-overridable)
# ---------------------------------------------------------------------------
NEW_HIGH_LOOKBACK_DAYS = 20   # new highs over last 20 trading days
NEW_LOW_LOOKBACK_DAYS = 20    # new lows over last 20 trading days
YEAR_LOOKBACK_DAYS = 252      # 52-week highs/lows

STATE_DIR = DATA_DIR / "market_data" / "breadth"
STATE_DIR.mkdir(parents=True, exist_ok=True)


def _ema(close: pd.Series, length: int) -> pd.Series:
    """Exponential moving average (pandas_ta classic)."""
    return ta.ema(close, length=length)


def _breadth_for_symbol(ticker: str, df: pd.DataFrame) -> dict | None:
    """Compute breadth statistics for a single symbol from its candle DataFrame.

    Returns a dict with the symbol, advancer/decliner status, new-high/new-low
    flags, and above-EMA flags — or None if there isn't enough data.
    """
    if df is None or df.empty or len(df) < 2:
        return None

    close = df["Close"].astype(float)
    # Normalize index so dates align.
    close.index = cast(DatetimeIndex, close.index).normalize()

    n = len(close)
    if n < 2:
        return None

    latest_close = float(close.iloc[-1])
    prior_close = float(close.iloc[-2])

    # Advancer / decliner / unchanged.
    if latest_close > prior_close:
        direction = "advancing"
        change_pct = (latest_close / prior_close - 1.0) * 100.0
    elif latest_close < prior_close:
        direction = "declining"
        change_pct = (latest_close / prior_close - 1.0) * 100.0
    else:
        direction = "unchanged"
        change_pct = 0.0

    # New highs / lows over lookback windows.
    recent = close.tail(NEW_HIGH_LOOKBACK_DAYS)
    is_new_high_20d = latest_close >= recent.max()
    is_new_low_20d = latest_close <= recent.min()

    yearly = close.tail(min(n, YEAR_LOOKBACK_DAYS))
    is_new_high_52w = latest_close >= yearly.max()
    is_new_low_52w = latest_close <= yearly.min()

    # Above-EMA checks.
    ema20 = _ema(close, 20)
    ema50 = _ema(close, 50)
    ema200 = _ema(close, 200)

    above_ema20 = latest_close > float(ema20.iloc[-1]) if not ema20.dropna().empty else False
    above_ema50 = latest_close > float(ema50.iloc[-1]) if not ema50.dropna().empty else False
    above_ema200 = latest_close > float(ema200.iloc[-1]) if not ema200.dropna().empty else False

    # 14-day RSI.
    rsi = ta.rsi(close, length=14)
    latest_rsi = float(rsi.iloc[-1]) if not rsi.dropna().empty else None
    rsi_over_70 = latest_rsi is not None and latest_rsi > 70
    rsi_under_30 = latest_rsi is not None and latest_rsi < 30

    return {
        "ticker": ticker,
        "close": round(latest_close, 2),
        "prior_close": round(prior_close, 2),
        "change_pct": round(change_pct, 2),
        "direction": direction,
        "new_high_20d": is_new_high_20d,
        "new_low_20d": is_new_low_20d,
        "new_high_52w": is_new_high_52w,
        "new_low_52w": is_new_low_52w,
        "above_ema20": bool(above_ema20),
        "above_ema50": bool(above_ema50),
        "above_ema200": bool(above_ema200),
        "rsi": round(latest_rsi, 1) if latest_rsi is not None else None,
        "rsi_over_70": bool(rsi_over_70),
        "rsi_under_30": bool(rsi_under_30),
        "date": str(close.index[-1].date()),
    }


def fresh_breakout_scans(market: str) -> dict[str, list[str]]:
    """{ticker: [scan, ...]} for stocks that are a fresh breakout *now*.

    Read from the scanner state files on every call (not cached with the
    breadth snapshot), so a stock that the daily scan demoted to played_out
    or forming drops out of the Scans column straight away. A (ticker, scan)
    pair listed in played_out.csv or forming.csv with a later or equal
    date_last_seen than its fresh_breakouts.csv row is treated as no longer
    fresh, which guards against a stale fresh_breakouts.csv.
    """
    out: dict[str, list[str]] = {}
    state_dir = SCREEN_STATE_DIR / market
    fb_path = state_dir / "fresh_breakouts.csv"
    if not fb_path.exists():
        return out
    try:
        fb = pd.read_csv(fb_path, dtype=str)
    except Exception:
        return out
    if fb.empty or not {"ticker", "scan", "status"}.issubset(fb.columns):
        return out
    fb = fb[fb["status"] == "fresh_breakout"]

    superseded: dict[tuple[str, str], str] = {}
    for other in ("played_out.csv", "forming.csv"):
        p = state_dir / other
        if not p.exists():
            continue
        try:
            o = pd.read_csv(p, dtype=str)
        except Exception:
            continue
        if o.empty or not {"ticker", "scan"}.issubset(o.columns):
            continue
        seen = o["date_last_seen"] if "date_last_seen" in o.columns else pd.Series([""] * len(o))
        for t, sc, d in zip(o["ticker"], o["scan"], seen.fillna("")):
            k = (str(t), str(sc))
            if str(d) > superseded.get(k, ""):
                superseded[k] = str(d)

    fb_seen = fb["date_last_seen"] if "date_last_seen" in fb.columns else pd.Series([""] * len(fb), index=fb.index)
    for t, sc, d in zip(fb["ticker"], fb["scan"], fb_seen.fillna("")):
        k = (str(t), str(sc))
        if k in superseded and superseded[k] >= str(d):
            continue
        if sc not in out.setdefault(str(t), []):
            out[str(t)].append(str(sc))
    return out


def _scans_for(by_ticker: dict[str, list[str]], ticker: str) -> list[str]:
    """Match a breadth ticker (may carry .NS/.BO) to clean state tickers."""
    t = str(ticker)
    if t in by_ticker:
        return by_ticker[t]
    base = t.rsplit(".", 1)[0] if t.endswith((".NS", ".BO")) else t
    return by_ticker.get(base, [])



def run_breadth(market: str) -> dict:
    """
    Compute market breadth statistics for `market`.

    Args:
        market: Market name (key from config.json).

    Returns a dict with aggregate breadth stats and per-symbol detail.
    """
    config = load_config()
    universe = load_universe(markets=[market], config_data=config)
    if not universe:
        return {
            "ok": False,
            "error": f"No symbols found for market '{market}'",
            "market": market,
        }

    records: list[dict] = []
    for symbol in universe:
        df = load_local_candles(symbol, market=market)
        if df is None or df.empty:
            continue
        try:
            m = _breadth_for_symbol(symbol, df)
            if m is not None:
                records.append(m)
        except Exception as exc:  # pragma: no cover - skip bad symbol
            print(f"[breadth] {symbol}: {exc}")
            continue

    if not records:
        return {
            "ok": False,
            "error": "No valid breadth data calculated",
            "market": market,
        }

    df = pd.DataFrame(records)

    # Aggregate counts.
    advancing = int((df["direction"] == "advancing").sum())
    declining = int((df["direction"] == "declining").sum())
    unchanged = int((df["direction"] == "unchanged").sum())
    total = len(df)

    new_high_20d = int(df["new_high_20d"].sum())
    new_low_20d = int(df["new_low_20d"].sum())
    new_high_52w = int(df["new_high_52w"].sum())
    new_low_52w = int(df["new_low_52w"].sum())

    above_ema20 = int(df["above_ema20"].sum())
    above_ema50 = int(df["above_ema50"].sum())
    above_ema200 = int(df["above_ema200"].sum())

    rsi_over_70 = int(df["rsi_over_70"].sum()) if "rsi_over_70" in df.columns else 0
    rsi_under_30 = int(df["rsi_under_30"].sum()) if "rsi_under_30" in df.columns else 0

    pct_advancing = round(advancing / total * 100, 1) if total else 0.0
    pct_declining = round(declining / total * 100, 1) if total else 0.0
    pct_above_ema20 = round(above_ema20 / total * 100, 1) if total else 0.0
    pct_above_ema50 = round(above_ema50 / total * 100, 1) if total else 0.0
    pct_above_ema200 = round(above_ema200 / total * 100, 1) if total else 0.0
    pct_rsi_over_70 = round(rsi_over_70 / total * 100, 1) if total else 0.0
    pct_rsi_under_30 = round(rsi_under_30 / total * 100, 1) if total else 0.0

    # Advance–decline line: cumulative advances minus declines over the universe.
    # Snapshot value = advances − declines; also keep a running series by date
    # if we had per-date data — here we report the latest net value.
    adv_decline_net = advancing - declining
    adv_decline_ratio = round(advancing / declining, 2) if declining else float(advancing)

    stats = {
        "market": market,
        "date": str(date.today().isoformat()),
        "total_symbols": total,
        "advancing": advancing,
        "declining": declining,
        "unchanged": unchanged,
        "pct_advancing": pct_advancing,
        "pct_declining": pct_declining,
        "new_high_20d": new_high_20d,
        "new_low_20d": new_low_20d,
        "new_high_52w": new_high_52w,
        "new_low_52w": new_low_52w,
        "above_ema20": above_ema20,
        "above_ema50": above_ema50,
        "above_ema200": above_ema200,
        "pct_above_ema20": pct_above_ema20,
        "pct_above_ema50": pct_above_ema50,
        "pct_above_ema200": pct_above_ema200,
        "rsi_over_70": rsi_over_70,
        "rsi_under_30": rsi_under_30,
        "pct_rsi_over_70": pct_rsi_over_70,
        "pct_rsi_under_30": pct_rsi_under_30,
        "adv_decline_net": adv_decline_net,
        "adv_decline_ratio": adv_decline_ratio,
    }

    # ---- Save artifacts ----
    safe_market = market.replace(" ", "_").lower()
    results_path = STATE_DIR / f"{safe_market}.csv"
    snapshot_path = STATE_DIR / f"{safe_market}.json"

    # Normalize any numpy types for JSON serialization.
    def _to_json(v):
        if isinstance(v, (np.floating, float)):
            fv = float(v)
            if not np.isfinite(fv):
                return None
            return fv
        if isinstance(v, (np.integer, int)):
            return int(v)
        if isinstance(v, (np.bool_, bool)):
            return bool(v)
        return v

    # ---- Load fresh-breakout scan membership per symbol ----
    breakout_by_ticker = fresh_breakout_scans(market)

    detail_rows: list[dict] = []
    for symbol_rec in records:
        row: dict = {k: _to_json(v) for k, v in symbol_rec.items()}
        row["breakout_scans"] = _scans_for(breakout_by_ticker, symbol_rec["ticker"])
        detail_rows.append(row)

    # Schema for per-symbol breadth detail rows.
    BREADTH_SCHEMA = {
        "ticker": str,
        "direction": str,
        "close": (float, int),
        "change_pct": (float, int, type(None)),
        "above_ema20": (bool, type(None)),
        "above_ema50": (bool, type(None)),
        "above_ema200": (bool, type(None)),
        "new_high_20d": (bool, type(None)),
        "new_low_20d": (bool, type(None)),
        "new_high_52w": (bool, type(None)),
        "new_low_52w": (bool, type(None)),
        "rsi_over_70": (bool, type(None)),
        "rsi_under_30": (bool, type(None)),
        "breakout_scans": (list, type(None)),
    }
    BREADTH_REQUIRED = ["ticker", "direction", "close"]

    # Validate + quarantine bad detail rows.
    detail_records = [dict(r) for r in detail_rows]
    valid_detail, rejected_detail = validate_dataframe(
        pd.DataFrame(detail_records) if detail_records else pd.DataFrame(columns=list(BREADTH_SCHEMA.keys())),
        BREADTH_SCHEMA,
        BREADTH_REQUIRED,
    )
    if rejected_detail:
        for r in rejected_detail:
            r = dict(r)
            quarantine_rows([r], Path(f"{safe_market}.csv"), "breadth detail schema validation failure")

    # ---- Save artifacts ----
    results_path = STATE_DIR / f"{safe_market}.csv"
    snapshot_path = STATE_DIR / f"{safe_market}.json"

    if valid_detail.empty:
        valid_detail = pd.DataFrame(columns=list(BREADTH_SCHEMA.keys()))
    atomic_write_csv(valid_detail, results_path, index=False)

    snapshot = {
        "market": market,
        "date": stats["date"],
        "stats": stats,
        "detail": detail_rows,
        "total_ranked": total,
    }
    snapshot_path.write_text(json.dumps(snapshot, indent=2, allow_nan=False), encoding="utf-8")

    return {
        "ok": True,
        "market": market,
        "date": stats["date"],
        "stats": stats,
        "detail": detail_rows,
        "total_ranked": total,
    }


def main() -> None:
    market = sys.argv[1] if len(sys.argv) > 1 else None
    if not market:
        print("Usage: python breadth.py <market>")
        sys.exit(1)

    result = run_breadth(market)
    if result["ok"]:
        s = result["stats"]
        print(f"Breadth complete for {market} ({s['total_symbols']} symbols).")
        print(
            f"  Advancing: {s['advancing']} ({s['pct_advancing']}%)  "
            f"Declining: {s['declining']} ({s['pct_declining']}%)  "
            f"Unchanged: {s['unchanged']}"
        )
        print(
            f"  New highs 20d: {s['new_high_20d']}  New lows 20d: {s['new_low_20d']}  "
            f"New highs 52w: {s['new_high_52w']}  New lows 52w: {s['new_low_52w']}"
        )
        print(
            f"  Above EMA20: {s['above_ema20']} ({s['pct_above_ema20']}%)  "
            f"Above EMA50: {s['above_ema50']} ({s['pct_above_ema50']}%)  "
            f"Above EMA200: {s['above_ema200']} ({s['pct_above_ema200']}%)"
        )
        print(f"  A/D net: {s['adv_decline_net']}  A/D ratio: {s['adv_decline_ratio']}")
    else:
        print(f"Error: {result['error']}")
        sys.exit(1)


if __name__ == "__main__":
    main()
