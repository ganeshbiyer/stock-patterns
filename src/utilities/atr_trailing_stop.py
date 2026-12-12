"""
atr_trailing_stop.py
--------------------

Python port of the TradingView "ATR Trailing Stoploss" indicator.
Buy/Sell signal logic removed — this file only computes the trailing stop level.

Inputs (matching the Pine Script):
    atr_period : int   - ATR lookback period  (default 5)
    hhv_period : int   - Highest Value lookback for the stop level (default 10)
    multiplier : float - ATR multiplier       (default 2.5)

Output:
    df['atr_ts'] : trailing stop level (float). NaN while ATR is warming up.

Usage:
    >>> from atr_trailing_stop import atr_trailing_stop
    >>> df = pd.read_csv('data/candles/RELIANCE.csv', parse_dates=['Date'])
    >>> df = atr_trailing_stop(df, atr_period=5, hhv_period=10, multiplier=2.5)
    >>> print(df[['close', 'atr_ts']].tail())
"""

from __future__ import annotations

import numpy as np
import pandas as pd


def _col(df: pd.DataFrame, name: str) -> str:
    """Return the actual column name in df matching `name` case-insensitively."""
    for c in df.columns:
        if c.lower() == name.lower():
            return c
    raise KeyError(f"Column '{name}' not found in DataFrame. Columns: {list(df.columns)}")


def atr_trailing_stop(
    df: pd.DataFrame,
    atr_period: int = 5,
    hhv_period: int = 10,
    multiplier: float = 2.5,
) -> pd.DataFrame:
    """
    Compute an ATR-based trailing stop loss.

    The stop only moves up (trails price) and freezes when price drops below it.
    This matches the intent of the Pine Script version:
        TS = highest(high - multiplier * ATR(atr_period), hhv_period)
    but with proper "trail up, hold flat" state so the stop never ratchets down.

    Parameters
    ----------
    df : pd.DataFrame
        Must contain 'high', 'low', 'close' columns (case-insensitive).
    atr_period : int
        ATR lookback period.
    hhv_period : int
        Lookback period for the highest stop level.
    multiplier : float
        ATR multiplier applied to the stop distance.

    Returns
    -------
    pd.DataFrame
        Copy of `df` with an added 'atr_ts' column.
    """
    df = df.copy()

    hi = _col(df, 'high')
    lo = _col(df, 'low')
    cl = _col(df, 'close')

    # ---------- True Range ----------
    prev_close = df[cl].shift(1)
    tr1 = df[hi] - df[lo]
    tr2 = (df[hi] - prev_close).abs()
    tr3 = (df[lo] - prev_close).abs()
    tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)

    # ---------- ATR (Wilder's smoothing, matches Pine Script ta.atr) ----------
    # alpha = 1/period, adjust=False gives Wilder's recursive smoothing
    atr = tr.ewm(alpha=1.0 / atr_period, min_periods=atr_period, adjust=False).mean()

    # ---------- Raw stop level ----------
    # Pine Script: high - Multiplier * ATR
    raw_stop = df[hi] - multiplier * atr

    # ---------- Highest raw stop over HHV lookback ----------
    hhv_stop = raw_stop.rolling(window=hhv_period, min_periods=1).max()

    # ---------- Trailing state (path-dependent, must iterate) ----------
    n = len(df)
    ts = np.full(n, np.nan)

    # Seed the first valid value once ATR is available
    first_valid = atr.first_valid_index()
    if first_valid is None:
        df['atr_ts'] = np.nan
        return df

    _loc = df.index.get_loc(first_valid)
    if isinstance(_loc, slice):
        start_idx = _loc.start if _loc.start is not None else 0
    elif isinstance(_loc, np.ndarray):
        start_idx = int(_loc[0])
    else:
        start_idx = _loc
    ts[start_idx] = df[cl].iloc[start_idx]

    prev_ts = ts[start_idx]
    for i in range(start_idx + 1, n):
        curr_hhv = hhv_stop.iloc[i]
        curr_close = df[cl].iloc[i]
        prev_close_val = df[cl].iloc[i - 1]

        if pd.isna(curr_hhv):
            ts[i] = prev_ts
            continue

        # Pine Script condition (simplified intent):
        #   if close > hhv_stop and close > previous close -> trail up to hhv_stop
        #   else -> hold previous TS
        if curr_close > curr_hhv and curr_close > prev_close_val:
            ts[i] = max(prev_ts, curr_hhv)
        else:
            # Price below the stop or not making a new high — freeze the stop
            ts[i] = prev_ts

        prev_ts = ts[i]

    df['atr_ts'] = ts
    return df


# ---------------------------------------------------------------------------
# Quick self-test when run directly
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src" / "scanners"))
    from scanner_base import DATA_DIR, load_local_candles  # type: ignore[import-not-found]

    df = load_local_candles("RELIANCE.NS")
    if df is None:
        print(f"RELIANCE candle data not found; skipping demo.")
        sys.exit(0)
    df = atr_trailing_stop(df, atr_period=5, hhv_period=10, multiplier=2.5)

    print(df[['Date', 'Close', 'atr_ts']].tail(10).to_string(index=False))
