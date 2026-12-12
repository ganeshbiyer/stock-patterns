"""
12_screen_multi_year_base.py
----------------------------

Stock Patterns screen: Multi-year base.
Source: https://bananapatterns.com/screens

"A multi-year base" = a stock that has consolidated (range-bound) over
multiple years before breaking out. Long bases often precede large moves
because of the extended accumulation period.

The /screens page does NOT publish specific criteria or thresholds — it says
"Every threshold is a dial you can move, combine or save as your own."
Defaults below are deliberately lenient so the scan surfaces more candidates;
tighten them to match your own criteria.

Criteria:
  1. Price range-bound over min_years years within band_pct% spread.
  2. Latest close near the top of the base band (position_in_band >= position_min).
  3. Breakout above base resistance (latest_close > base_high).
  4. RS vs Nifty500 >= rs_min.

By default a stock qualifies when at least `min_criteria` of the 4 conditions
pass (default = all 4). Lower `min_criteria` to surface more names.
"""

from __future__ import annotations

import pandas as pd

from scanner_base import (  # type: ignore[import-not-found]
    get_ticker_history,
    nifty500_equal_weighted_close,
    relative_strength_vs_index,
)


def scan_multi_year_base(
    universe: list[str],
    period: str = "5y",
    min_years: int = 1,
    band_pct: float = 40.0,
    position_min: float = 0.5,
    rs_min: float = -5.0,
    min_criteria: int = 3,
    benchmark_symbol: str | None = None,
    candles: dict[str, pd.DataFrame] | None = None,
    market: str | None = None,
) -> pd.DataFrame:
    """Scan for multi-year base candidates.

    Signal rules:
      1. Price range-bound over min_years years within band_pct% spread.
      2. Latest close near the top of the base band.
      3. Breakout above base resistance.
      4. RS vs Nifty500 >= rs_min.

    A stock qualifies when at least `min_criteria` of the 4 conditions pass.

    Returns a DataFrame of qualifying tickers with diagnostics.
    """
    benchmark_close = nifty500_equal_weighted_close(universe, period=period, benchmark_symbol=benchmark_symbol, market=market)

    results = []
    for ticker in universe:
        try:
            if candles is not None and ticker in candles:
                df = candles[ticker]
            else:
                df = get_ticker_history(ticker, period=period, interval="1d", market=market)
            if df is None or df.empty or len(df) < 100:
                continue
            df = df[["Open", "High", "Low", "Close", "Volume"]].dropna()
            if len(df) < 100:
                continue

            close = df["Close"]
            high = df["High"]
            low = df["Low"]
            latest_close = float(close.iloc[-1])

            # Lookback window: min_years of trading days (~252 days/year),
            # excluding today so the breakout test (c3) can actually fire.
            lookback_days = min(min_years * 252, len(close) - 1)
            if lookback_days < 1:
                continue
            window = close.tail(lookback_days)  # lookback days before today
            base_low = float(window.min())
            base_high = float(window.max())

            if base_low == 0:
                continue

            # Criterion 1: base band spread within band_pct%.
            spread_pct = (base_high / base_low - 1) * 100
            c1_tight_base = spread_pct <= band_pct

            # Criterion 2: latest close near top of band.
            position_in_band = (
                (latest_close - base_low) / (base_high - base_low)
                if base_high != base_low
                else 0.0
            )
            c2_near_top = position_in_band >= position_min

            # Criterion 3: breakout above base resistance.
            c3_broke_out = latest_close > base_high

            # Criterion 4: RS vs Nifty500 >= rs_min.
            rs = (
                relative_strength_vs_index(close, benchmark_close, 90)
                if benchmark_close is not None
                else float("nan")
            )
            c4_rs_positive = pd.notna(rs) and rs * 100 >= rs_min

            criteria_passed = sum([c1_tight_base, c2_near_top, c3_broke_out, c4_rs_positive])
            passed = criteria_passed >= min_criteria

            results.append(
                {
                    "ticker": ticker,
                    "signal": passed,
                    "criteria_passed": criteria_passed,
                    "close": round(latest_close, 2),
                    "base_low": round(base_low, 2),
                    "base_high": round(base_high, 2),
                    "spread_pct": round(spread_pct, 2),
                    "position_in_band": round(position_in_band, 2),
                    "broke_out": c3_broke_out,
                    "rs_vs_nifty_pct": round(rs * 100, 2) if pd.notna(rs) else None,
                }
            )
        except Exception as exc:  # pragma: no cover
            print(f"[multi_year_base] {ticker}: {exc}")

    out = pd.DataFrame(results)
    if not out.empty:
        out = out.sort_values(["signal", "spread_pct"], ascending=[False, True])
    return out


if __name__ == "__main__":
    from scanner_base import default_universe  # type: ignore[import-not-found]

    df = scan_multi_year_base(default_universe())
    print("\n=== Multi-year base screen ===")
    sig = df[df["signal"]]
    print(f"Qualifying: {len(sig)} of {len(df)}")
    if not sig.empty:
        print(sig.head(10).to_string(index=False))
    else:
        print(df.head(8).to_string(index=False))
