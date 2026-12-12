"""
top_movers.py
-------------

Top Gainers / Losers scanner — ranks symbols in a market by % return over a
chosen lookback period (default 1 day; optional 1w / 1m / 3m / 6m / 12m).

Output:
    data/market_data/top_movers/<market>.json   (gainers + losers + full ranking)
    data/market_data/top_movers/<market>.csv    (full ranking)

Usage:
    python scanners/top_movers.py "Indian Stocks"     # 1-day return
    python scanners/top_movers.py "US Stocks" 1m      # 1-month return
    python scanners/top_movers.py "Indian Stocks" 3m 20  # 3-month, top 20 each
"""

from __future__ import annotations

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
    load_universe,
    load_local_candles,
    quarantine_rows,
    validate_dataframe,
)

# ---------------------------------------------------------------------------
# Configuration (env-overridable)
# ---------------------------------------------------------------------------
PERIOD_DAYS = {
    "1d": 1,
    "5d": 5,
    "1w": 5,
    "1m": 21,
    "3m": 63,
    "6m": 126,
    "12m": 252,
}
DEFAULT_PERIOD = "1d"
DEFAULT_TOP_N = 20

STATE_DIR = DATA_DIR / "market_data" / "top_movers"
STATE_DIR.mkdir(parents=True, exist_ok=True)


def _period_return(close: pd.Series, periods: int) -> float | None:
    """Return close[-1] / close[-periods-1] - 1, or None if insufficient history
    or the result is not a finite number (guards against div-by-zero / NaN
    closes that would break JSON serialization)."""
    if close is None or len(close) <= periods:
        return None
    denom = close.iloc[-periods - 1]
    if pd.isna(denom) or denom == 0:
        return None
    ret = float(close.iloc[-1] / denom - 1.0)
    if not np.isfinite(ret):
        return None
    return ret


def run_top_movers(market: str, period: str = DEFAULT_PERIOD, top_n: int = DEFAULT_TOP_N) -> dict:
    """
    Rank symbols in `market` by % return over `period`.

    Args:
        market: Market name (key from config.json).
        period: Lookback key ("1d", "5d", "1w", "1m", "3m", "6m", "12m").
        top_n: Number of gainers and losers to return each.

    Returns a dict with gainers, losers, and the full ranking.
    """
    days = PERIOD_DAYS.get(period, PERIOD_DAYS[DEFAULT_PERIOD])

    config = load_config()
    universe = load_universe(markets=[market], config_data=config)
    if not universe:
        return {
            "ok": False,
            "error": f"No symbols found for market '{market}'",
            "market": market,
            "period": period,
        }

    records: list[dict] = []
    for symbol in universe:
        df = load_local_candles(symbol, market=market)
        if df is None or df.empty:
            continue
        close = df["Close"].astype(float)
        close.index = cast(DatetimeIndex, close.index).normalize()
        ret = _period_return(close, days)
        if ret is None:
            continue
        records.append({
            "ticker": symbol,
            "close": round(float(close.iloc[-1]), 2),
            "return": ret,
            "return_pct": round(ret * 100.0, 2),
            "date": str(close.index[-1].date()),
        })

    if not records:
        return {
            "ok": False,
            "error": "No valid return data calculated",
            "market": market,
            "period": period,
        }

    df = pd.DataFrame(records)
    df = df.sort_values("return", ascending=False).reset_index(drop=True)
    df["rank"] = np.arange(1, len(df) + 1)

    gainers = df.head(top_n).copy()
    losers = df.tail(top_n).iloc[::-1].copy()  # worst first

    # Schema for top-movers ranking rows.
    MOVERS_SCHEMA = {
        "ticker": str,
        "return": (float, int),
        "return_pct": (float, int, type(None)),
        "rank": (int, type(None)),
        "close": (float, int, type(None)),
        "change_pct": (float, int, type(None)),
    }
    MOVERS_REQUIRED = ["ticker", "return"]

    # Validate + quarantine bad ranking rows.
    valid_movers, rejected_movers = validate_dataframe(
        df,
        MOVERS_SCHEMA,
        MOVERS_REQUIRED,
    )
    # ---- Save artifacts ----
    safe_market = market.replace(" ", "_").lower()
    results_path = STATE_DIR / f"{safe_market}_{period}.csv"

    if rejected_movers:
        for r in rejected_movers:
            r = dict(r)
            quarantine_rows([r], Path(f"{safe_market}_{period}.csv"), "top movers schema validation failure")
    snapshot_path = STATE_DIR / f"{safe_market}_{period}.json"

    if valid_movers.empty:
        valid_movers = pd.DataFrame(columns=list(MOVERS_SCHEMA.keys()))
    atomic_write_csv(valid_movers, results_path, index=False)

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

    full_ranking = [{k: _norm(v) for k, v in r.items()} for _, r in valid_movers.iterrows()]
    gainers_list = [{k: _norm(v) for k, v in r.items()} for _, r in gainers.iterrows()]
    losers_list = [{k: _norm(v) for k, v in r.items()} for _, r in losers.iterrows()]

    snapshot = {
        "market": market,
        "period": period,
        "days": days,
        "date": str(date.today().isoformat()),
        "total_ranked": len(df),
        "top_n": top_n,
        "gainers": gainers_list,
        "losers": losers_list,
        "ranking": full_ranking,
    }
    atomic_write_json(snapshot, snapshot_path)

    return {
        "ok": True,
        "market": market,
        "period": period,
        "days": days,
        "date": snapshot["date"],
        "total_ranked": len(df),
        "top_n": top_n,
        "gainers": gainers_list,
        "losers": losers_list,
        "ranking": full_ranking,
    }


def main() -> None:
    market = sys.argv[1] if len(sys.argv) > 1 else None
    if not market:
        print("Usage: python top_movers.py <market> [period] [top_n]")
        print("  period: 1d | 5d | 1w | 1m | 3m | 6m | 12m (default 1d)")
        sys.exit(1)

    period = sys.argv[2] if len(sys.argv) > 2 else DEFAULT_PERIOD
    top_n = DEFAULT_TOP_N
    if len(sys.argv) > 3:
        try:
            top_n = int(sys.argv[3])
        except ValueError:
            top_n = DEFAULT_TOP_N

    result = run_top_movers(market, period=period, top_n=top_n)
    if result["ok"]:
        print(f"Top movers for {market} over {period} ({result['total_ranked']} symbols).")
        print("  GAINERS:")
        for r in result["gainers"]:
            print(f"    #{r['rank']}  {r['ticker']}  +{r['return_pct']}%  close={r['close']}")
        print("  LOSERS:")
        for r in result["losers"]:
            print(f"    #{r['rank']}  {r['ticker']}  {r['return_pct']}%  close={r['close']}")
    else:
        print(f"Error: {result['error']}")
        sys.exit(1)


if __name__ == "__main__":
    main()
