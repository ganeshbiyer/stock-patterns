"""
car_darvas.py
-------------

Stock Patterns screen: CAR + Darvas box (Mahesh Kaushik's method).

CAR (Cumulative Average Reversal)
  1. Anchor = the day with the highest High in the last `car_lookback`
     trading days (250 ~ 1 year). On a tie, the earlier day.
  2. CAR today = average of every daily Close from the anchor day to today.
  3. A "CAR up day" is a day whose CAR is above yesterday's CAR. The run
     counts consecutive up days; a flat or lower day resets it to 0.

Signal (checked on the last trading day of each week, like his Sunday check)
  - The CAR run on the week's last bar is between `car_days` and
    `car_days + buffer_days - 1` (default 10 to 14). The 10th up day fell in
    the last `buffer_days` days, so the bounce is fresh; longer runs are stale.
  - Trigger = that week's highest High (the Darvas box top).
  - During the following week, the first Close above the trigger is the buy
    (the backtest fills it at the next open or that close, per its settings).
    If no close beats it that week, the setup expires.

Only the entry is defined here. Exits come from the Backtest settings.

Scanner status
  - On a Friday close (or a weekend run) the scan is the weekly check for
    next week: forming = place a GTT at this week's high.
  - Mid-week: forming = armed by last week's check, waiting for a close
    above the trigger; breakout = a close above it happened this week.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from scanner_base import (  # type: ignore[import-not-found]
    get_ticker_history,
    nifty500_equal_weighted_close,
    relative_strength_vs_index,
)

CAR_DAYS = 10
BUFFER_DAYS = 5
CAR_LOOKBACK = 250


def _anchor_index(high: np.ndarray, lookback: int) -> np.ndarray:
    """Row of the highest High in the window ending at each row (first on ties).

    Rows with fewer than `lookback` bars use all bars so far (expanding window).
    """
    n = len(high)
    out = np.zeros(n, dtype=np.int64)
    h = np.where(np.isfinite(high), high, -np.inf)
    if n == 0:
        return out
    if n >= lookback:
        win = np.lib.stride_tricks.sliding_window_view(h, lookback)
        out[lookback - 1:] = np.argmax(win, axis=1) + np.arange(n - lookback + 1)
    # expanding part
    best = 0
    for i in range(min(lookback - 1, n)):
        if h[i] > h[best]:
            best = i
        out[i] = best
    return out


def car_frame(df: pd.DataFrame, car_days: int = CAR_DAYS, buffer_days: int = BUFFER_DAYS,
              car_lookback: int = CAR_LOOKBACK) -> pd.DataFrame:
    """CAR columns and the weekly CAR + Darvas signal for one stock.

    `df` has Open/High/Low/Close (daily, ascending). Every value at row i uses
    only rows <= i, except that a week's last bar is known once the next
    week starts, which is when it is used. Returns a frame aligned with df:
      car, car_run       CAR and its consecutive up-day count
      car_armed          this week is armed by last week's check
      car_trigger        last week's high (the trigger) while armed
      car_signal         first close above the trigger in the armed week
      car_week_run       the run on last week's last bar (diagnostic)
    """
    car_days = max(1, int(car_days))
    buffer_days = max(1, int(buffer_days))
    car_lookback = max(2, int(car_lookback))

    close = df["Close"].to_numpy(dtype=float)
    high = df["High"].to_numpy(dtype=float)
    n = len(close)
    out = pd.DataFrame(index=df.index)
    if n == 0:
        for c in ("car", "car_run", "car_armed", "car_trigger", "car_signal", "car_live_trigger", "car_week_run"):
            out[c] = []
        return out

    anchor = _anchor_index(high, car_lookback)
    cs = np.concatenate([[0.0], np.cumsum(np.where(np.isfinite(close), close, 0.0))])
    idx = np.arange(n)
    car = (cs[idx + 1] - cs[anchor]) / (idx - anchor + 1)

    run = np.zeros(n, dtype=np.int64)
    for i in range(1, n):
        run[i] = run[i - 1] + 1 if car[i] > car[i - 1] else 0

    # Calendar weeks (ISO year + week). A week's last bar is the bar before
    # the next week's first bar (or the last bar of the data).
    dates = pd.DatetimeIndex(df.index)
    iso = dates.isocalendar()
    wk = (iso["year"].to_numpy(dtype=np.int64) * 100 + iso["week"].to_numpy(dtype=np.int64))
    new_week = np.ones(n, dtype=bool)
    new_week[1:] = wk[1:] != wk[:-1]
    week_start = np.flatnonzero(new_week)              # first row of each week
    week_end = np.append(week_start[1:] - 1, n - 1)    # last row of each week

    lo, hi = car_days, car_days + buffer_days - 1
    armed = np.zeros(n, dtype=bool)
    trigger = np.full(n, np.nan)
    signal = np.zeros(n, dtype=bool)
    live = np.full(n, np.nan)        # trigger a buy-stop works at on this bar
    week_run = np.full(n, np.nan)
    for w in range(1, len(week_start)):
        pe = week_end[w - 1]                     # last bar of the previous week
        r = run[pe]
        a, b = week_start[w], week_end[w]
        week_run[a:b + 1] = r
        if not (lo <= r <= hi):
            continue
        trig = float(np.nanmax(high[week_start[w - 1]:pe + 1]))
        if not np.isfinite(trig):
            continue
        armed[a:b + 1] = True
        trigger[a:b + 1] = trig
        for i in range(a, b + 1):
            if close[i] > trig:
                signal[i] = True                 # first close above the trigger
                break
        # Buy-stop at the trigger: live from the week's first bar until the
        # first bar whose high crosses it (that bar fills; one entry per run).
        for i in range(a, b + 1):
            live[i] = trig
            if high[i] > trig:
                break

    out["car"] = car
    out["car_run"] = run
    out["car_armed"] = armed
    out["car_trigger"] = trigger
    out["car_signal"] = signal
    out["car_live_trigger"] = live
    out["car_week_run"] = week_run
    return out


def scan_car_darvas(
    universe: list[str],
    period: str = "2y",
    car_days: int = CAR_DAYS,
    buffer_days: int = BUFFER_DAYS,
    car_lookback: int = CAR_LOOKBACK,
    rs_min: float = -100.0,
    min_criteria: int = 1,
    benchmark_symbol: str | None = None,
    candles: dict[str, pd.DataFrame] | None = None,
    market: str | None = None,
) -> pd.DataFrame:
    """Stocks armed this week by the CAR check, and whether they triggered.

    A row is a signal when this week is armed (last week's CAR run was
    car_days..car_days+buffer_days-1). `broke_out` is True once a close
    this week beat the trigger (last week's high).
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
            if df is None or df.empty:
                continue
            df = df[["Open", "High", "Low", "Close", "Volume"]].dropna(subset=["Close"])
            if len(df) < car_days + 10:
                continue
            idx = pd.DatetimeIndex(df.index)
            if idx.tz is not None:
                df = df.copy()
                df.index = idx.tz_convert(None)
            # Two years is enough history for a 250-day anchor.
            df = df.iloc[-(car_lookback + 260):]
            cf = car_frame(df, car_days, buffer_days, car_lookback)
            last = cf.iloc[-1]
            wk = pd.DatetimeIndex(cf.index).isocalendar()
            this_wk = ((wk["year"] == wk["year"].iloc[-1]) & (wk["week"] == wk["week"].iloc[-1])).to_numpy()
            if pd.Timestamp(cf.index[-1]).weekday() >= 4:
                # The week is complete (Friday close, or a weekend run):
                # this is the Sunday check, setting up next week's GTT.
                run_now = int(last["car_run"])
                armed = car_days <= run_now <= car_days + buffer_days - 1
                trig = float(df["High"].to_numpy()[this_wk].max()) if armed else None
                week_run = run_now
                broke = False
            else:
                # Mid-week: armed by last week's check; triggered yet?
                armed = bool(last["car_armed"])
                trig = float(last["car_trigger"]) if pd.notna(last["car_trigger"]) else None
                week_run = int(last["car_week_run"]) if pd.notna(last["car_week_run"]) else None
                broke = bool(cf.loc[this_wk, "car_signal"].any())
            close = df["Close"]
            latest_close = float(close.iloc[-1])
            rs = (
                relative_strength_vs_index(close, benchmark_close, 90)
                if benchmark_close is not None
                else float("nan")
            )
            results.append({
                "ticker": ticker,
                "signal": armed,
                "criteria_passed": int(armed),
                "close": round(latest_close, 2),
                "broke_out": broke,
                "car": round(float(last["car"]), 2),
                "car_run": week_run,
                "car_trigger": round(trig, 2) if trig is not None else None,
                "resistance": round(trig, 2) if trig is not None else None,
                "rs_vs_nifty_pct": round(rs * 100, 2) if pd.notna(rs) else None,
            })
        except Exception as exc:  # pragma: no cover - per-ticker issue
            print(f"[car_darvas] {ticker}: {exc}")

    out = pd.DataFrame(results)
    if not out.empty:
        out = out.sort_values(["signal", "broke_out", "car_run"], ascending=[False, False, True])
    return out


if __name__ == "__main__":
    from scanner_base import default_universe  # type: ignore[import-not-found]

    df = scan_car_darvas(default_universe())
    sig = df[df["signal"]] if not df.empty else df
    print(f"CAR + Darvas armed: {len(sig)} of {len(df)}")
    if not sig.empty:
        print(sig.head(20).to_string(index=False))
