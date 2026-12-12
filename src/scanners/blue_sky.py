"""
11_screen_blue_sky.py
---------------------

Stock Patterns screen: Blue sky.
Source: https://bananapatterns.com/screens

"Blue sky" = a stock trading at or near its all-time high with no overhead
resistance — nothing above the current price to slow a breakout.

The /screens page does NOT publish specific criteria or thresholds — it says
"Every threshold is a dial you can move, combine or save as your own."
Defaults below are deliberately lenient so the scan surfaces more candidates;
tighten them to match your own criteria.

Criteria:
  1. Close within ath_pct_max% of the all-time high over ath_lookback_days.
  2. Close > resistance (prior swing high before the current high) = breakout.
  3. RS vs Nifty500 >= rs_min.
  4. Latest volume >= vol_multiple * average volume.

By default a stock qualifies when at least `min_criteria` of the 4 conditions
pass (default = all 4). Lower `min_criteria` to surface more names.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from scanner_base import (  # type: ignore[import-not-found]
    get_ticker_history,
    nifty500_equal_weighted_close,
    relative_strength_vs_index,
)


def scan_blue_sky(
    universe: list[str],
    period: str = "2y",
    ath_lookback_days: int = 500,
    ath_pct_max: float = 10.0,
    rs_min: float = -5.0,
    vol_multiple: float = 1.2,
    min_criteria: int = 3,
    benchmark_symbol: str | None = None,
    candles: dict[str, pd.DataFrame] | None = None,
    market: str | None = None,
) -> pd.DataFrame:
    """Scan for blue-sky candidates (at/near ATH, no overhead resistance).

    Signal rules:
      1. Close within ath_pct_max% of the all-time high over ath_lookback_days.
      2. Close > resistance (prior swing high before the current high).
      3. RS vs Nifty500 >= rs_min.
      4. Latest volume >= vol_multiple * average volume.

    A stock qualifies when at least `min_criteria` of the 4 conditions pass.

    Returns a DataFrame of qualifying tickers with diagnostics.
    """
    benchmark_close = nifty500_equal_weighted_close(universe, period=period, benchmark_symbol=benchmark_symbol)

    results = []
    for ticker in universe:
        try:
            if candles is not None and ticker in candles:
                df = candles[ticker]
            else:
                df = get_ticker_history(ticker, period=period, interval="1d", market=market)
            if df is None or df.empty or len(df) < 60:
                continue
            df = df[["Open", "High", "Low", "Close", "Volume"]].dropna()
            if len(df) < 60:
                continue

            close = df["Close"]
            high = df["High"]
            volume = df["Volume"]
            latest_close = float(close.iloc[-1])

            # Criterion 1: within ath_pct_max% of ATH.
            lookback = min(ath_lookback_days, len(close))
            window_high = float(high.tail(lookback).max())
            if window_high > 0:
                pct_below_ath = (window_high / latest_close - 1) * 100
                c1_near_ath = pct_below_ath <= ath_pct_max
            else:
                c1_near_ath = False
                pct_below_ath = float("nan")

            # Criterion 2: breakout above overhead resistance.
            # Use the first occurrence of the max high in the lookback window so
            # resistance is the prior swing high before the ATH was first reached.
            lookback_high = high.tail(lookback)
            first_ath_date = lookback_high.idxmax()
            _loc = df.index.get_loc(first_ath_date)
            if isinstance(_loc, slice):
                high_pos = _loc.start if _loc.start is not None else 0
            elif isinstance(_loc, np.ndarray):
                high_pos = int(_loc[0])
            else:
                high_pos = _loc
            if high_pos > 0:
                resistance = float(high.iloc[:high_pos].max())
            else:
                resistance = window_high
            c2_broke_out = latest_close > resistance

            # Criterion 3: RS vs Nifty500 >= rs_min.
            rs = (
                relative_strength_vs_index(close, benchmark_close, 90)
                if benchmark_close is not None
                else float("nan")
            )
            c3_rs_positive = pd.notna(rs) and rs * 100 >= rs_min

            # Criterion 4: volume confirmation.
            avg_vol = float(volume.tail(20).mean())
            latest_vol = float(volume.iloc[-1])
            c4_vol_confirmed = (
                avg_vol > 0 and latest_vol >= vol_multiple * avg_vol
            )
            vol_multiple_x = latest_vol / avg_vol if avg_vol > 0 else None

            criteria_passed = sum([c1_near_ath, c2_broke_out, c3_rs_positive, c4_vol_confirmed])
            passed = criteria_passed >= min_criteria

            results.append(
                {
                    "ticker": ticker,
                    "signal": passed,
                    "criteria_passed": criteria_passed,
                    "close": round(latest_close, 2),
                    "ath_high": round(window_high, 2),
                    "pct_below_ath": round(pct_below_ath, 2),
                    "resistance": round(resistance, 2),
                    "broke_out": c2_broke_out,
                    "rs_vs_nifty_pct": round(rs * 100, 2) if pd.notna(rs) else None,
                    "vol_multiple_x": round(vol_multiple_x, 2) if vol_multiple_x else None,
                }
            )
        except Exception as exc:  # pragma: no cover
            print(f"[blue_sky] {ticker}: {exc}")

    out = pd.DataFrame(results)
    if not out.empty:
        out = out.sort_values(["signal", "pct_below_ath"], ascending=[False, True])
    return out


if __name__ == "__main__":
    from scanner_base import default_universe  # type: ignore[import-not-found]

    df = scan_blue_sky(default_universe())
    print("\n=== Blue sky screen ===")
    sig = df[df["signal"]]
    print(f"Qualifying: {len(sig)} of {len(df)}")
    if not sig.empty:
        print(sig.head(10).to_string(index=False))
    else:
        print(df.head(8).to_string(index=False))
