"""
14_screen_donchian_breakout.py
-----------------------------

Stock Patterns screen: Donchian Channel breakout.
Source: https://bananapatterns.com/screens

"A Donchian breakout" = price closes above the prior 20-bar high (Donchian
Channel upper band) with volume support and an uptrend filter (EMA 200).

Criteria:
  1. Donchian breakout: Close > prior 20-bar high.
  2. Volume support: RVol (volume / N-SMA volume) > vol_multiple.
  3. Trend filter: Close > EMA200.
  4. RS vs benchmark >= rs_min.

By default a stock qualifies when the Donchian breakout passes **and** at least
`min_criteria - 1` of the remaining conditions pass (default min_criteria = 2,
i.e. Donchian breakout + at least one of volume support / EMA 200 / RS).

Returns a DataFrame of qualifying tickers with diagnostics.
"""

from __future__ import annotations

import pandas as pd

import pandas_ta_classic as ta

from scanner_base import (  # type: ignore[import-not-found]
    get_ticker_history,
    nifty500_equal_weighted_close,
    relative_strength_vs_index,
)


DONCHIAN_PERIOD = 20
VOLUME_MULTIPLE = 1.0


def scan_donchian(
    universe: list[str],
    period: str = "6mo",
    donchian_period: int = DONCHIAN_PERIOD,
    vol_multiple: float = VOLUME_MULTIPLE,
    rs_min: float = -5.0,
    min_criteria: int = 2,
    benchmark_symbol: str | None = None,
    candles: dict[str, pd.DataFrame] | None = None,
    market: str | None = None,
) -> pd.DataFrame:
    """Scan for Donchian Channel breakout candidates.

    Signal rules (each returns True/False):
      1. close > prior 20-bar high        (Donchian upper band breakout) — **mandatory**
      2. rvol > vol_multiple             (volume support)
      3. close > EMA200                  (uptrend filter)
      4. rs vs benchmark >= rs_min       (relative strength)

    A stock qualifies when criterion 1 passes **and** at least
    `min_criteria - 1` of criteria 2-4 pass.

    Returns a DataFrame of all scanned tickers with a `signal` column plus
    per-criterion diagnostic columns.
    """
    benchmark_close = nifty500_equal_weighted_close(
        universe, period=period, benchmark_symbol=benchmark_symbol
    )

    results = []
    for ticker in universe:
        try:
            if candles is not None and ticker in candles:
                df = candles[ticker]
            else:
                df = get_ticker_history(ticker, period=period, interval="1d", market=market)
            if df is None or df.empty or len(df) < donchian_period + 50:
                continue
            df = df[["Open", "High", "Low", "Close", "Volume"]].dropna()
            if len(df) < donchian_period + 50:
                continue

            close = df["Close"]
            high = df["High"]
            low = df["Low"]
            volume = df["Volume"]
            latest_close = float(close.iloc[-1])

            # Indicators (pandas_ta_classic).
            df = df.copy()
            df["Ema200"] = ta.ema(df["Close"], 200)
            df["DonchianHigh"] = df["High"].shift(1).rolling(donchian_period).max()
            df["DonchianLow"] = df["Low"].shift(1).rolling(donchian_period).min()
            df["VolSma20"] = ta.sma(df["Volume"], 20)
            df["Rvol"] = df["Volume"] / df["VolSma20"]

            curr = df.iloc[-1]
            donchian_high = (
                float(curr.DonchianHigh) if pd.notna(curr.DonchianHigh) else float("nan")
            )
            ema200 = float(curr.Ema200) if pd.notna(curr.Ema200) else float("nan")
            rvol = float(curr.Rvol) if pd.notna(curr.Rvol) else float("nan")

            # Criterion 1: Donchian breakout.
            c1_breakout = (
                latest_close > donchian_high if pd.notna(donchian_high) else False
            )

            # Criterion 2: volume support.
            c2_volume_support = rvol > vol_multiple if pd.notna(rvol) else False

            # Criterion 3: uptrend filter (above EMA200).
            c3_above_ema200 = latest_close > ema200 if pd.notna(ema200) else False

            # Criterion 4: RS vs benchmark.
            rs = (
                relative_strength_vs_index(close, benchmark_close, 90)
                if benchmark_close is not None
                else float("nan")
            )
            c4_rs_positive = pd.notna(rs) and rs * 100 >= rs_min

            criteria_passed = sum(
                [c2_volume_support, c3_above_ema200, c4_rs_positive]
            )
            # Criterion 1 (Donchian breakout) is mandatory — no signal without it.
            # Then at least (min_criteria - 1) of the remaining 3 must pass.
            passed = c1_breakout and criteria_passed >= (min_criteria - 1)

            # Breakout flag: close above recent 20-day high (excluding today).
            recent_high_excl = (
                float(high.iloc[-21:-1].max()) if len(high) >= 21 else float("nan")
            )
            broke_out = (
                latest_close > recent_high_excl if pd.notna(recent_high_excl) else False
            )

            results.append(
                {
                    "ticker": ticker,
                    "signal": passed,
                    "criteria_passed": criteria_passed,
                    "close": round(latest_close, 2),
                    "broke_out": broke_out,
                    "donchian_high": (
                        round(donchian_high, 2) if pd.notna(donchian_high) else None
                    ),
                    "donchian_low": (
                        round(float(curr.DonchianLow), 2)
                        if pd.notna(curr.DonchianLow)
                        else None
                    ),
                    "rvol": round(rvol, 2) if pd.notna(rvol) else None,
                    "ema200": round(ema200, 2) if pd.notna(ema200) else None,
                    "rs_vs_nifty_pct": round(rs * 100, 2) if pd.notna(rs) else None,
                }
            )
        except Exception as exc:  # pragma: no cover - per-ticker issue
            print(f"[donchian] {ticker}: {exc}")

    out = pd.DataFrame(results)
    if not out.empty:
        out = out.sort_values(["signal", "rvol"], ascending=[False, False])
    return out


if __name__ == "__main__":
    from scanner_base import default_universe  # type: ignore[import-not-found]

    df = scan_donchian(default_universe())
    print("\n=== Donchian Channel breakout ===")
    sig = df[df["signal"]]
    print(f"Qualifying: {len(sig)} of {len(df)}")
    if not sig.empty:
        print(sig.head(10).to_string(index=False))
    else:
        print(df.head(8).to_string(index=False))
