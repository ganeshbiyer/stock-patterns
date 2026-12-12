"""
13_screen_ipo_base.py
---------------------

Stock Patterns screen: IPO base.
Source: https://bananapatterns.com/screens

"An IPO base" = a consolidation base forming after a stock's IPO. Post-IPO
stocks often undergo an initial hype cycle, a decline, then a base before a
potential breakout.

The /screens page does NOT publish specific criteria or thresholds — it says
"Every threshold is a dial you can move, combine or save as your own."
Defaults below are deliberately lenient so the scan surfaces more candidates;
tighten them to match your own criteria.

IPO dating: we do not have real IPO dates in the candle data, so we use the
earliest available local candle date as a proxy for the listing date. The
listing proxy filter is disabled by default since most Nifty 500 stocks have
long histories; set `use_listing_proxy=True` and tune `max_years_since_ipo`
to enable it.

Criteria:
  1. Stock listed within max_years_since_ipo years (proxy: first candle date).
  2. Post-IPO base: range-bound within band_pct% over lookback.
  3. Latest close near top of base / above base resistance.
  4. RS vs Nifty500 >= rs_min.
  5. Breakout above recent 20-day high.

By default a stock qualifies when at least `min_criteria` of the 5 conditions pass.
"""

from __future__ import annotations

import pandas as pd

from scanner_base import (  # type: ignore[import-not-found]
    CANDLES_DIR,
    get_ticker_history,
    nifty500_equal_weighted_close,
    relative_strength_vs_index,
)


def _listing_date_proxy(ticker: str, market: str | None = None) -> pd.Timestamp | None:
    """Best-effort proxy for IPO date: earliest date in the local candle CSV."""
    from scanner_base import local_candle_path  # type: ignore[import-not-found]

    path = local_candle_path(ticker, market=market)
    if not path.exists():
        return None
    try:
        df = pd.read_csv(path, nrows=1, parse_dates=["Date"])
        return pd.Timestamp(df["Date"].iloc[0])
    except Exception:  # pragma: no cover
        return None


def scan_ipo_base(
    universe: list[str],
    period: str = "5y",
    max_years_since_ipo: int = 5,
    band_pct: float = 40.0,
    position_min: float = 0.5,
    rs_min: float = -5.0,
    min_criteria: int = 4,
    use_listing_proxy: bool = False,
    benchmark_symbol: str | None = None,
    candles: dict[str, pd.DataFrame] | None = None,
    market: str | None = None,
) -> pd.DataFrame:
    """Scan for IPO base candidates.

    Signal rules:
      1. Listed within max_years_since_ipo years (proxy: first candle date) — only when use_listing_proxy=True.
      2. Post-IPO base: range-bound within band_pct% over lookback.
      3. Latest close near top of base / above base resistance.
      4. RS vs Nifty500 >= rs_min.
      5. Breakout above recent 20-day high.

    A stock qualifies when at least `min_criteria` of the 5 conditions pass.

    Returns a DataFrame of qualifying tickers with diagnostics.
    """
    benchmark_close = nifty500_equal_weighted_close(universe, period=period, benchmark_symbol=benchmark_symbol, market=market)
    now = pd.Timestamp.now()

    results = []
    for ticker in universe:
        try:
            # Criterion 1: recency since IPO (proxy from first candle date).
            if use_listing_proxy:
                first_date = _listing_date_proxy(ticker, market=market)
                if first_date is not None:
                    years_since = (now - first_date).days / 365.25
                    c1_recent_ipo = years_since <= max_years_since_ipo
                else:
                    c1_recent_ipo = False
                    years_since = float("nan")
            else:
                c1_recent_ipo = True
                years_since = float("nan")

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

            # Lookback for base: use available history (at least 6 months).
            lookback_days = min(252, len(close))
            window = close.tail(lookback_days)
            base_low = float(window.min())
            base_high = float(window.max())

            if base_low == 0:
                continue

            # Criterion 2: base band spread within band_pct%.
            spread_pct = (base_high / base_low - 1) * 100
            c2_tight_base = spread_pct <= band_pct

            # Criterion 3: near top of base / breakout above resistance.
            position_in_band = (
                (latest_close - base_low) / (base_high - base_low)
                if base_high != base_low
                else 0.0
            )
            c3_near_top_or_breakout = (
                position_in_band >= position_min or latest_close > base_high
            )

            # Breakout flag: close above recent 20-day high (excluding today).
            recent_high_excl = float(high.iloc[-21:-1].max()) if len(high) >= 21 else float("nan")
            c5_broke_out = latest_close > recent_high_excl if pd.notna(recent_high_excl) else False

            # Criterion 4: RS vs Nifty500 >= rs_min.
            rs = (
                relative_strength_vs_index(close, benchmark_close, 90)
                if benchmark_close is not None
                else float("nan")
            )
            c4_rs_positive = pd.notna(rs) and rs * 100 >= rs_min

            criteria_passed = sum(
                [c1_recent_ipo, c2_tight_base, c3_near_top_or_breakout, c4_rs_positive, c5_broke_out]
            )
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
                    "broke_out": c5_broke_out,
                    "years_since_ipo_proxy": round(years_since, 1) if pd.notna(years_since) else None,
                    "rs_vs_nifty_pct": round(rs * 100, 2) if pd.notna(rs) else None,
                }
            )
        except Exception as exc:  # pragma: no cover
            print(f"[ipo_base] {ticker}: {exc}")

    out = pd.DataFrame(results)
    if not out.empty:
        out = out.sort_values(["signal", "spread_pct"], ascending=[False, True])
    return out


if __name__ == "__main__":
    from scanner_base import default_universe  # type: ignore[import-not-found]

    df = scan_ipo_base(default_universe())
    print("\n=== IPO base screen ===")
    sig = df[df["signal"]]
    print(f"Qualifying: {len(sig)} of {len(df)}")
    if not sig.empty:
        print(sig.head(10).to_string(index=False))
    else:
        print(df.head(8).to_string(index=False))
