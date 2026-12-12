"""
cycle_high.py
-------------

Stock Patterns screen: Cycle-high breakout (monthly).

A multi-year cup on the monthly chart: an old cycle peak, a deep crash,
a long base with a lower-high ceiling, then a monthly close back above that
ceiling on the way to (or through) the old peak. Examples: HEG / HEGAM and
Graphite India (2018 peak, 2020 low, 2021 ceiling, breakout 2026).

Everything is computed on monthly bars resampled from daily candles. The
current (partial) month counts as the latest bar, like a monthly chart.

Mandatory (all required):
  1. Old peak: the highest monthly high is at least peak_min_years old.
  2. Crash: lowest low after the peak is >= drawdown_min_pct below it.
  3. Base: at least base_min_years from the crash low to now, and a ceiling
     (highest high from the crash low to ceiling_gap_months ago) that sits
     below the old peak.
  4. Not run away: close <= peak * (1 + max_above_peak_pct/100).

Then the stock is reported when it is either
  - Watch:     close within watch_pct below the ceiling, or
  - Breakout:  monthly close above the ceiling, first crossed within the
               last fresh_months months.

Confirmations counted in criteria_passed (shown, not required unless
min_confirm > 0): volume (max volume of the last 3 months >= vol_multiple x
the 12-month average before them), close within near_peak_pct of the old
peak, RS vs benchmark >= rs_min.

Stage column: watch / breakout / ath_test (within 5% of the old peak) /
ath_breakout (monthly close above the old peak high).
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from scanner_base import (  # type: ignore[import-not-found]
    get_ticker_history,
    nifty500_equal_weighted_close,
    relative_strength_vs_index,
)


def _monthly(df: pd.DataFrame) -> pd.DataFrame:
    idx = pd.DatetimeIndex(df.index)
    if idx.tz is not None:
        idx = idx.tz_convert(None)
    d = df.copy()
    d.index = idx
    m = d.resample("ME").agg(
        {"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"}
    )
    return m.dropna(subset=["Close"])


def evaluate_cycle_high(
    df: pd.DataFrame,
    peak_min_years: float = 4.0,
    drawdown_min_pct: float = 50.0,
    base_min_years: float = 3.0,
    ceiling_gap_months: int = 12,
    watch_pct: float = 10.0,
    fresh_months: int = 12,
    near_peak_pct: float = 30.0,
    max_above_peak_pct: float = 25.0,
    vol_multiple: float = 1.5,
) -> dict | None:
    """Evaluate one daily OHLCV frame. Returns diagnostics or None if no data."""
    m = _monthly(df[["Open", "High", "Low", "Close", "Volume"]].dropna())
    n = len(m)
    peak_gap = int(round(peak_min_years * 12))
    if n < peak_gap + 12:
        return None

    high = m["High"].to_numpy(float)
    low = m["Low"].to_numpy(float)
    close = m["Close"].to_numpy(float)
    vol = m["Volume"].to_numpy(float)
    dates = m.index

    # 1. Old peak: highest high, excluding the last peak_gap months.
    search_end = n - peak_gap
    peak_i = int(np.argmax(high[:search_end]))
    peak_high = high[peak_i]

    # 2. Crash low after the peak.
    trough_rel = int(np.argmin(low[peak_i:]))
    trough_i = peak_i + trough_rel
    trough = low[trough_i]
    drawdown_pct = (1 - trough / peak_high) * 100 if peak_high > 0 else 0.0

    # 3. Base + ceiling.
    months_in_base = n - 1 - trough_i
    ceil_end = n - ceiling_gap_months
    if ceil_end > trough_i:
        ceiling = float(high[trough_i:ceil_end].max())
    else:
        ceiling = float("nan")

    # The old peak must not have been exceeded during the base (before the
    # ceiling window ends); highs after that belong to the breakout itself.
    retaken = bool(ceil_end > peak_i + 1 and high[peak_i + 1: ceil_end].max() > peak_high)

    latest = close[-1]
    c_peak_old = (n - 1 - peak_i) >= peak_gap and not retaken
    c_crash = drawdown_pct >= drawdown_min_pct
    c_base = (
        months_in_base >= base_min_years * 12
        and np.isfinite(ceiling)
        and ceiling < peak_high
    )
    c_not_extended = latest <= peak_high * (1 + max_above_peak_pct / 100)

    broke_out = bool(np.isfinite(ceiling) and latest > ceiling)
    # Month of the first close above the ceiling in the current run.
    first_cross_ago = None
    if broke_out:
        k = n - 1
        while k - 1 > trough_i and close[k - 1] > ceiling:
            k -= 1
        first_cross_ago = n - 1 - k
    c_fresh = broke_out and first_cross_ago is not None and first_cross_ago < fresh_months
    pct_below_ceiling = (1 - latest / ceiling) * 100 if np.isfinite(ceiling) and ceiling > 0 else None
    c_watch = (not broke_out) and pct_below_ceiling is not None and pct_below_ceiling <= watch_pct

    # Confirmations.
    if n >= 15:
        recent_vol = vol[-3:].max()
        base_vol = vol[-15:-3].mean()
        vol_x = recent_vol / base_vol if base_vol > 0 else None
    else:
        vol_x = None
    c_vol = vol_x is not None and vol_x >= vol_multiple
    pct_below_ath = (1 - latest / peak_high) * 100 if peak_high > 0 else None
    c_near_peak = pct_below_ath is not None and pct_below_ath <= near_peak_pct

    if latest > peak_high:
        stage = "ath_breakout"
    elif broke_out and pct_below_ath is not None and pct_below_ath <= 5:
        stage = "ath_test"
    elif broke_out:
        stage = "breakout"
    elif c_watch:
        stage = "watch"
    else:
        stage = "none"

    return {
        "mandatory": bool(c_peak_old and c_crash and c_base and c_not_extended),
        "candidate": bool(c_watch or c_fresh),
        "c_vol": bool(c_vol),
        "c_near_peak": bool(c_near_peak),
        "close": round(float(latest), 2),
        "ath_high": round(float(peak_high), 2),
        "peak_date": dates[peak_i].strftime("%Y-%m"),
        "base_low": round(float(trough), 2),
        "trough_date": dates[trough_i].strftime("%Y-%m"),
        "drawdown_pct": round(float(drawdown_pct), 1),
        "months_in_base": int(months_in_base),
        "base_high": round(ceiling, 2) if np.isfinite(ceiling) else None,
        "resistance": round(ceiling, 2) if np.isfinite(ceiling) else None,
        "pct_below_ath": round(float(pct_below_ath), 2) if pct_below_ath is not None else None,
        "vol_multiple_x": round(float(vol_x), 2) if vol_x is not None else None,
        "broke_out": broke_out,
        "months_since_breakout": first_cross_ago,
        "stage": stage,
    }


def scan_cycle_high(
    universe: list[str],
    period: str = "max",
    peak_min_years: float = 4.0,
    drawdown_min_pct: float = 50.0,
    base_min_years: float = 3.0,
    ceiling_gap_months: int = 12,
    watch_pct: float = 10.0,
    fresh_months: int = 12,
    near_peak_pct: float = 30.0,
    max_above_peak_pct: float = 25.0,
    vol_multiple: float = 1.5,
    rs_min: float = -100.0,
    min_confirm: int = 0,
    benchmark_symbol: str | None = None,
    candles: dict[str, pd.DataFrame] | None = None,
    market: str | None = None,
) -> pd.DataFrame:
    """Scan for cycle-high breakout candidates. Returns diagnostics per ticker."""
    try:
        benchmark_close = nifty500_equal_weighted_close(
            universe, period="2y", benchmark_symbol=benchmark_symbol, market=market
        )
    except Exception:
        benchmark_close = None

    results = []
    for ticker in universe:
        try:
            if candles is not None and ticker in candles:
                df = candles[ticker]
            else:
                df = get_ticker_history(ticker, period=period, interval="1d", market=market)
            if df is None or df.empty:
                continue
            ev = evaluate_cycle_high(
                df,
                peak_min_years=peak_min_years,
                drawdown_min_pct=drawdown_min_pct,
                base_min_years=base_min_years,
                ceiling_gap_months=int(ceiling_gap_months),
                watch_pct=watch_pct,
                fresh_months=int(fresh_months),
                near_peak_pct=near_peak_pct,
                max_above_peak_pct=max_above_peak_pct,
                vol_multiple=vol_multiple,
            )
            if ev is None:
                continue
            rs = float("nan")
            if benchmark_close is not None:
                try:
                    rs = relative_strength_vs_index(df["Close"], benchmark_close, 90)
                except Exception:
                    rs = float("nan")
            c_rs = pd.notna(rs) and rs * 100 >= rs_min
            confirms = int(ev["c_vol"]) + int(ev["c_near_peak"]) + int(bool(c_rs))
            signal = ev["mandatory"] and ev["candidate"] and confirms >= min_confirm
            row = {k: v for k, v in ev.items() if not k.startswith("c_") and k not in ("mandatory", "candidate")}
            row.update(
                ticker=ticker,
                signal=bool(signal),
                criteria_passed=confirms,
                rs_vs_nifty_pct=round(rs * 100, 2) if pd.notna(rs) else None,
            )
            results.append(row)
        except Exception as exc:  # pragma: no cover
            print(f"[cycle_high] {ticker}: {exc}")

    out = pd.DataFrame(results)
    if not out.empty:
        order = {"ath_breakout": 0, "ath_test": 1, "breakout": 2, "watch": 3, "none": 4}
        out["_o"] = out["stage"].map(order).fillna(9)
        out = out.sort_values(["signal", "_o", "pct_below_ath"], ascending=[False, True, True]).drop(columns="_o")
    return out


if __name__ == "__main__":
    import sys

    from scanner_base import default_universe  # type: ignore[import-not-found]

    uni = sys.argv[1].split(",") if len(sys.argv) > 1 else default_universe()
    df = scan_cycle_high(uni)
    print("\n=== Cycle-high breakout ===")
    if df.empty:
        print("no data")
    else:
        sig = df[df["signal"]]
        print(f"Qualifying: {len(sig)} of {len(df)}")
        cols = ["ticker", "stage", "close", "resistance", "ath_high", "peak_date",
                "drawdown_pct", "months_in_base", "pct_below_ath", "vol_multiple_x"]
        print((sig if not sig.empty else df.head(10))[cols].to_string(index=False))
