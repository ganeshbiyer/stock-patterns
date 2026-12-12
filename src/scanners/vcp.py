"""
08_idea_vcp.py
--------------

Stock Patterns Idea 034 — Contractions and the VCP
Source: https://bananapatterns.com/ideas

"Find the quiet before the move": daily moves shrink and fewer shares
trade before a breakout (Volatility Contraction Pattern).

The source page does NOT publish specific thresholds — it says
"Every threshold is a dial you can move, combine or save as your own."
Defaults below are deliberately lenient so the scan surfaces more
candidates; tighten them to match your own criteria.

Criteria:
  1. ATR% 5-day / ATR% 50-day < atr_ratio_max          (last days calmer)
  2. Recent avg volume < vol_dryup_max * prior avg      (volume dry-up)
     AND recent price range < prior median * range_tight_max  (tightening)
  3. RS vs Nifty500 >= rs_min                           (trend behind it)
  4. Close > SMA(50)                                    (price above 50-MA)

By default a stock qualifies when at least `min_criteria` of the 5 conditions
pass (default = 3). Lower `min_criteria` to surface more names.
"""

from __future__ import annotations

import pandas as pd

from scanner_base import (  # type: ignore[import-not-found]
    atr_pct,
    get_ticker_history,
    nifty500_equal_weighted_close,
    relative_strength_vs_index,
    sma,
)


def scan_vcp(
    universe: list[str],
    period: str = "6mo",
    atr_ratio_max: float = 1.5,
    vol_dryup_max: float = 0.9,
    range_tight_max: float = 0.9,
    rs_min: float = -5.0,
    min_criteria: int = 3,
    benchmark_symbol: str | None = None,
    candles: dict[str, pd.DataFrame] | None = None,
) -> pd.DataFrame:
    """Scan for VCP (volatility contraction) candidates.

    Signal rules (each returns True/False):
      1. atr_ratio   = ATR%(5d) / ATR%(50d)  < atr_ratio_max
      2. vol_dryup   = recent avg vol / prior avg vol  < vol_dryup_max
      3. tightening  = recent range / prior median range  < range_tight_max
      4. rs_vs_nifty = RS return over rs_lookback bars >= rs_min
      5. price_vs_ma = Close / SMA(50) - 1  >= 0

    A stock qualifies when at least `min_criteria` of the 5 conditions pass.

    Returns a DataFrame of all scanned tickers with a `signal` column plus
    per-criterion boolean columns so you can see exactly which dials fired.
    """
    benchmark_close = nifty500_equal_weighted_close(universe, period=period, benchmark_symbol=benchmark_symbol)

    results = []
    for ticker in universe:
        try:
            if candles is not None and ticker in candles:
                df = candles[ticker]
            else:
                df = get_ticker_history(ticker, period=period, interval="1d")
            if df is None or df.empty or len(df) < 60:
                continue
            df = df[["Open", "High", "Low", "Close", "Volume"]].dropna()
            if len(df) < 60:
                continue

            close = df["Close"]
            high = df["High"]
            low = df["Low"]
            volume = df["Volume"]
            latest_close = float(close.iloc[-1])

            # Criterion 1: last few days calmer (ATR% ratio).
            atr5 = float(atr_pct(df, 5).iloc[-1])
            atr50 = float(atr_pct(df, 50).iloc[-1])
            atr_ratio = atr5 / atr50 if atr50 and atr50 > 0 else float("nan")
            c1_atr_calmer = pd.notna(atr_ratio) and atr_ratio < atr_ratio_max

            # Criterion 2 & 3: end of base calmer — volume dry-up + tightening.
            ranges = (high - low) / close * 100
            recent_range = float(ranges.tail(5).mean())
            prior_range = float(ranges.iloc[-30:-5].median())
            c3_tightening = (
                recent_range < prior_range * range_tight_max if prior_range > 0 else False
            )

            recent_vol = float(volume.tail(5).mean())
            prior_vol = float(volume.iloc[-30:-5].mean())
            c2_vol_dryup = (
                recent_vol < vol_dryup_max * prior_vol if prior_vol > 0 else False
            )

            # Criterion 4: RS vs Nifty500.
            rs = (
                relative_strength_vs_index(close, benchmark_close, 90)
                if benchmark_close is not None
                else float("nan")
            )
            c4_rs_positive = pd.notna(rs) and rs * 100 >= rs_min

            # Criterion 5: price above 50-MA.
            ma50 = float(sma(close, 50).iloc[-1])
            c5_price_above_ma50 = latest_close > ma50

            # Breakout flag: close above recent 20-day high (excluding today).
            recent_high_excl = float(high.iloc[-21:-1].max()) if len(high) >= 21 else float("nan")
            broke_out = latest_close > recent_high_excl if pd.notna(recent_high_excl) else False

            criteria_passed = sum(
                [c1_atr_calmer, c2_vol_dryup, c3_tightening, c4_rs_positive, c5_price_above_ma50]
            )
            passed = criteria_passed >= min_criteria

            results.append(
                {
                    "ticker": ticker,
                    "signal": passed,
                    "criteria_passed": criteria_passed,
                    "close": round(latest_close, 2),
                    "broke_out": broke_out,
                    "atr5_pct": round(atr5, 2),
                    "atr50_pct": round(atr50, 2),
                    "atr_ratio": round(atr_ratio, 2),
                    "vol_dryup": c2_vol_dryup,
                    "tightening": c3_tightening,
                    "rs_vs_nifty_pct": round(rs * 100, 2) if pd.notna(rs) else None,
                    "price_vs_ma50_pct": round((latest_close / ma50 - 1) * 100, 2),
                }
            )
        except Exception as exc:  # pragma: no cover
            print(f"[vcp] {ticker}: {exc}")

    out = pd.DataFrame(results)
    if not out.empty:
        out = out.sort_values(["signal", "atr_ratio"], ascending=[False, True])
    return out


if __name__ == "__main__":
    from scanner_base import default_universe  # type: ignore[import-not-found]

    df = scan_vcp(default_universe())
    print("\n=== Idea 034 — Contractions and the VCP ===")
    sig = df[df["signal"]]
    print(f"Qualifying: {len(sig)} of {len(df)}")
    if not sig.empty:
        print(sig.head(10).to_string(index=False))
    else:
        print(df.head(8).to_string(index=False))
