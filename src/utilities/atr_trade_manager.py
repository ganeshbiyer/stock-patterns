"""
atr_trade_manager.py
--------------------
Daily-candle trade manager: ATR trailing stop + risk-based position sizing.

Rules
-----
- Risk per trade: ₹15,000 (configurable)
- Initial stop: ATR-based, but NEVER wider than 5% below entry
- SL Points = Entry Price − Initial Stop Price
- Quantity = Risk Amount / SL Points  (rounded down to integer)
- Trailing stop only moves UP; exit when price closes below it
- No fixed profit target — you stay in for bigger moves
"""

from __future__ import annotations

import pandas as pd
import numpy as np


def _col(df: pd.DataFrame, name: str) -> str:
    """Return the actual column name in df matching `name` case-insensitively."""
    for c in df.columns:
        if c.lower() == name.lower():
            return c
    raise KeyError(f"Column '{name}' not found. Columns: {list(df.columns)}")


def compute_atr(df: pd.DataFrame, period: int = 5) -> pd.Series:
    """Wilder's ATR (matches Pine Script ta.atr)."""
    hi = _col(df, 'high')
    lo = _col(df, 'low')
    cl = _col(df, 'close')
    prev_close = df[cl].shift(1)
    tr = pd.concat([
        df[hi] - df[lo],
        (df[hi] - prev_close).abs(),
        (df[lo] - prev_close).abs(),
    ], axis=1).max(axis=1)
    return tr.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()


def initial_stop_price(entry_price: float, atr_value: float,
                       multiplier: float = 2.0, max_risk_pct: float = 0.05) -> float:
    """
    Stop price for a new long trade.

    - ATR stop   = entry - multiplier * ATR
    - Hard cap   = entry * (1 - 5%)   <- stop cannot be more than 5% away
    Returns the higher price (tighter stop) of the two.
    """
    atr_stop = entry_price - multiplier * atr_value
    cap_stop = entry_price * (1.0 - max_risk_pct)
    return max(atr_stop, cap_stop)


def position_qty_from_risk(entry_price: float, stop_price: float,
                           risk_amount: float = 15000.0) -> int:
    """
    Quantity based on risk: risk_amount / (entry_price - stop_price).

    SL Points = entry_price - stop_price
    Qty       = risk_amount / SL Points

    Returns 0 if stop is invalid (>= entry).
    """
    sl_points = entry_price - stop_price
    if sl_points <= 0:
        return 0
    return max(int(risk_amount // sl_points), 1)


def simulate_trade(df: pd.DataFrame, entry_date: str | pd.Timestamp,
                   risk_amount: float = 15000.0,
                   atr_period: int = 5,
                   hhv_period: int = 10,
                   multiplier: float = 2.0,
                   max_risk_pct: float = 0.05) -> dict:
    """
    Simulate a long trade starting at entry_date.

    Walks forward day by day:
      - Trails stop up only when close is above current stop AND above prev close
      - Exits on first close at or below trailing stop
    """
    df = df.copy().sort_index()
    cl = _col(df, 'close')
    hi = _col(df, 'high')

    entry_ts = pd.Timestamp(entry_date)
    if entry_ts not in df.index:
        pos = df.index.get_indexer(pd.Index([entry_ts]), method='nearest')[0]
        entry_ts = df.index[pos]
    entry_idx = df.index.get_loc(entry_ts)
    if isinstance(entry_idx, slice):
        entry_idx = entry_idx.start if entry_idx.start is not None else 0
    elif isinstance(entry_idx, np.ndarray):
        entry_idx = int(entry_idx[0])
    entry_price = float(df[cl].iloc[entry_idx])

    # --- Initial stop & size ---
    atr_series = compute_atr(df, atr_period)
    atr_at_entry = float(atr_series.iloc[entry_idx])
    if np.isnan(atr_at_entry):
        lo = _col(df, 'low')
        atr_at_entry = float(df[hi].iloc[entry_idx] - df[lo].iloc[entry_idx])

    stop = initial_stop_price(entry_price, atr_at_entry, multiplier, max_risk_pct)
    sl_points = entry_price - stop
    shares = position_qty_from_risk(entry_price, stop, risk_amount)

    capital_required = shares * entry_price
    total_risk = shares * sl_points
    risk_pct = sl_points / entry_price * 100

    # --- Forward trail ---
    atr = compute_atr(df, atr_period)
    raw_stop = df[hi] - multiplier * atr
    hhv_stop = raw_stop.rolling(window=hhv_period, min_periods=1).max()

    current_stop = stop
    max_price = entry_price
    exit_idx = None
    exit_price = None

    for i in range(entry_idx + 1, len(df)):
        close = float(df[cl].iloc[i])
        prev_close = float(df[cl].iloc[i - 1])
        cand = float(hhv_stop.iloc[i])

        if pd.isna(cand):
            continue

        # Ratchet up only on strength
        if close > current_stop and close > prev_close:
            current_stop = max(current_stop, cand)

        max_price = max(max_price, close)

        # Hard exit
        if close <= current_stop:
            exit_idx = i
            exit_price = close
            break

    if exit_idx is None:
        exit_idx = len(df) - 1
        exit_price = float(df[cl].iloc[-1])
    assert exit_price is not None

    exit_date = df.index[exit_idx]
    pnl = (exit_price - entry_price) * shares
    pnl_pct = (exit_price / entry_price - 1) * 100
    max_profit_pct = (max_price / entry_price - 1) * 100
    r_multiple = pnl / total_risk if total_risk > 0 else 0

    return {
        'entry_date': entry_ts,
        'entry_price': round(entry_price, 2),
        'initial_stop': round(stop, 2),
        'sl_points': round(sl_points, 2),
        'shares': shares,
        'capital_required₹': round(capital_required, 2),
        'total_risk₹': round(total_risk, 2),
        'risk_pct_of_entry': round(risk_pct, 2),
        'exit_date': exit_date,
        'exit_price': round(exit_price, 2),
        'pnl₹': round(pnl, 2),
        'pnl_pct': round(pnl_pct, 2),
        'max_profit_pct': round(max_profit_pct, 2),
        'r_multiple': round(r_multiple, 2),
        'exit_reason': 'trailing_stop' if exit_idx < len(df) - 1 else 'end_of_data',
    }


def current_trailing_stop(df: pd.DataFrame, entry_price: float,
                          entry_date: str | pd.Timestamp,
                          atr_period: int = 5,
                          hhv_period: int = 10,
                          multiplier: float = 2.0,
                          max_risk_pct: float = 0.05) -> float:
    """
    Current stop level for an OPEN position. Run this each evening with
    updated daily data to know where your stop sits.
    """
    df = df.copy().sort_index()
    cl = _col(df, 'close')
    hi = _col(df, 'high')

    entry_ts = pd.Timestamp(entry_date)
    entry_idx = df.index.get_loc(entry_ts)
    if isinstance(entry_idx, slice):
        entry_idx = entry_idx.start if entry_idx.start is not None else 0
    elif isinstance(entry_idx, np.ndarray):
        entry_idx = int(entry_idx[0])

    atr = compute_atr(df, atr_period)
    atr_at_entry = float(atr.iloc[entry_idx])
    stop = initial_stop_price(entry_price, atr_at_entry, multiplier, max_risk_pct)

    raw_stop = df[hi] - multiplier * atr
    hhv_stop = raw_stop.rolling(window=hhv_period, min_periods=1).max()

    cur = stop
    for i in range(entry_idx + 1, len(df)):
        close = float(df[cl].iloc[i])
        prev_close = float(df[cl].iloc[i - 1])
        cand = float(hhv_stop.iloc[i])
        if pd.isna(cand):
            continue
        if close > cur and close > prev_close:
            cur = max(cur, cand)
    return cur


# ---------------------------------------------------------------------------
# Quick demo
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    from pathlib import Path
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src" / "scanners"))
    from scanner_base import DATA_DIR, load_local_candles  # type: ignore[import-not-found]
    df = load_local_candles("RELIANCE.NS")
    if df is None:
        print("RELIANCE candle data not found; skipping demo.")
        sys.exit(0)

    # Example: entered on 2026-10-13 (recent swing low), risk ₹15,000
    res = simulate_trade(
        df,
        entry_date='2026-10-13',
        risk_amount=15000,
        atr_period=5,
        hhv_period=10,
        multiplier=2.0,      # tighter than default 2.5
        max_risk_pct=0.05,   # hard 5% ceiling on initial stop
    )

    for k, v in res.items():
        print(f"{k}: {v}")
