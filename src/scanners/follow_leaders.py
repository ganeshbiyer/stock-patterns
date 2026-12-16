"""
follow_leaders.py
-----------------

Stock Patterns screen: Follow The Leaders (Mark Minervini).

Buy a stock that is already a leader, not a cheap laggard: it has had a big
run, pauses in a tight box near its highs while volume dries up, then breaks
out of the box.

Setup (judged on the bars up to yesterday's close)
  1. Leader: the box high is at least `min_runup_pct` (100%) above the
     lowest low of the last `lead_days` (126 ~ 6 months) bars, OR the
     stock's `lead_days` return ranks in the top (100 - `rs_rank_min`)% of
     the universe (rs_rank_min 90 = top 10%; 0 turns the RS route off).
  2. Near the high: the box high is within `near_high_pct` (15%) of the
     52-week high.
  3. Tight box: the last `box_min`..`box_max` bars (10 to 25) stay inside a
     range no deeper than `max_depth_pct` (15%), high to low. The longest
     such window is the box; its high is the pivot (trigger).
  4. Volume dries up: the box's average volume is at most `vol_dryup_max`
     (1.0) times the 50-day average volume.
  5. Optional RS divergence (`rs_div_drop` > 0): during the box the
     benchmark fell at least `rs_div_drop`% (peak to trough), while the
     stock held in its box and its RS line (close / benchmark) is within 2%
     of its 252-bar high.

Lead Days anchor (`lead_anchor`)
  0 = fixed: run-up and RS rank use the last `lead_days` bars.
  1 = index low: the lookback starts at the benchmark's lowest close of the
      last 252 bars (the low as known on that day, no look-ahead). When that
      low is under 20 bars old, `lead_days` is used instead.

Signal
  - Breakout: today's close is above the pivot of yesterday's setup.
  - "At trigger" entry in the backtest: a buy-stop sits at the pivot and
    fills when the day's high crosses it (at the pivot, or the open on a gap).

Scanner status
  - Forming: the setup holds today; place a buy-stop at the box high.
  - Breakout: today's close beat yesterday's box high.

Only the entry is defined here. Exits come from the Backtest settings.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from scanner_base import (  # type: ignore[import-not-found]
    get_ticker_history,
    nifty500_equal_weighted_close,
    relative_strength_vs_index,
)

SCAN_NAME = "Follow The Leaders"

DEFAULTS = {
    "lead_days": 126,
    "min_runup_pct": 100.0,
    "rs_rank_min": 90.0,
    "near_high_pct": 15.0,
    "box_min": 10,
    "box_max": 25,
    "max_depth_pct": 15.0,
    "vol_dryup_max": 1.0,
    "lead_anchor": 0,
    "rs_div_drop": 0.0,
}

ANCHOR_WINDOW = 252   # bars searched for the index low
ANCHOR_MIN = 20       # a low younger than this falls back to lead_days
RS_NEAR_HIGH = 0.98   # RS line within 2% of its 252-bar high


def _p(params: dict | None) -> dict:
    p = {**DEFAULTS, **(params or {})}
    p["lead_days"] = max(5, int(p["lead_days"]))
    p["box_min"] = max(2, int(p["box_min"]))
    p["box_max"] = max(p["box_min"], int(p["box_max"]))
    p["lead_anchor"] = 1 if int(float(p.get("lead_anchor") or 0)) == 1 else 0
    for k in ("min_runup_pct", "rs_rank_min", "near_high_pct", "max_depth_pct", "vol_dryup_max",
              "rs_div_drop"):
        p[k] = float(p[k])
    return p


def _naive(s: pd.Series) -> pd.Series:
    idx = pd.DatetimeIndex(s.index)
    if idx.tz is not None:
        s = s.copy()
        s.index = idx.tz_convert(None)
    s = s[~s.index.duplicated(keep="last")].sort_index()
    return s.astype(float)


def lead_lengths(index: pd.Index, bench: pd.Series | None, params: dict | None = None) -> np.ndarray:
    """Lookback length (bars of `index`) per row.

    Fixed anchor (or no benchmark): lead_days everywhere. Index-low anchor:
    bars since the benchmark's lowest close of the last ANCHOR_WINDOW
    benchmark bars, as known on that day; younger than ANCHOR_MIN -> lead_days.
    """
    p = _p(params)
    n = len(index)
    L = np.full(n, p["lead_days"], dtype=np.int64)
    if not p["lead_anchor"] or bench is None or len(bench) < ANCHOR_MIN:
        return L
    b = _naive(bench).dropna()
    bv = b.to_numpy()
    m = len(bv)
    W = min(ANCHOR_WINDOW, m)
    # Position of the rolling minimum (latest occurrence on ties).
    from numpy.lib.stride_tricks import sliding_window_view
    pos = np.full(m, -1, dtype=np.int64)
    if m >= W:
        win = sliding_window_view(bv, W)            # row r covers bars r..r+W-1
        arg = W - 1 - np.argmin(win[:, ::-1], axis=1)
        pos[W - 1:] = np.arange(m - W + 1) + arg
    for t in range(min(W - 1, m)):                   # warm-up: expanding window
        seg = bv[: t + 1]
        pos[t] = t - int(np.argmin(seg[::-1]))
    anchor_date = pd.Series(b.index[np.maximum(pos, 0)], index=b.index)
    anchor_date[pos < 0] = pd.NaT
    idx = pd.DatetimeIndex(index)
    if idx.tz is not None:
        idx = idx.tz_convert(None)
    ad = anchor_date.reindex(idx, method="ffill")
    ok = ad.notna().to_numpy()
    if not ok.any():
        return L
    start = np.searchsorted(idx.values, ad.values[ok].astype("datetime64[ns]"), side="left")
    rows = np.arange(n)[ok]
    span = rows - start + 1                          # bars from the anchor to t, inclusive
    good = span >= ANCHOR_MIN
    L[rows[good]] = span[good]
    return L


def _var_window(values: np.ndarray, L: np.ndarray, how: str) -> np.ndarray:
    """min of values[t-L[t]+1 .. t] per row (NaN when not enough history)."""
    n = len(values)
    out = np.full(n, np.nan)
    if n == 0:
        return out
    W = int(max(L.max(), 1))
    if n < W:
        W = n
    from numpy.lib.stride_tricks import sliding_window_view
    pad = np.concatenate([np.full(W - 1, np.nan), values.astype(float)])
    win = sliding_window_view(pad, W)                # row t covers t-W+1 .. t
    cols = np.arange(W)[None, :]
    Lc = np.minimum(L, W)[:, None]
    masked = np.where(cols >= W - Lc, win, np.nan)
    with np.errstate(all="ignore"):
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            out = np.nanmin(masked, axis=1)
    enough = np.arange(n) - L + 1 >= 0
    out[~enough] = np.nan
    return out


def lead_returns(close: pd.Series, L: np.ndarray) -> np.ndarray:
    """close[t] / close[t - L[t]] - 1 per row."""
    c = close.to_numpy(dtype=float)
    n = len(c)
    j = np.arange(n) - L
    out = np.full(n, np.nan)
    ok = j >= 0
    with np.errstate(divide="ignore", invalid="ignore"):
        out[ok] = c[ok] / c[j[ok]] - 1.0
    return out


def ftl_base(df: pd.DataFrame, params: dict | None = None,
             bench: pd.Series | None = None) -> pd.DataFrame:
    """Per-bar box and leader columns for one stock (no cross-sectional rank).

    Every value at row t uses only rows <= t (the box ends at t).
      box_high, box_low, box_days, box_depth_pct   the tight box ending at t
      runup_pct      box_high vs the lowest low of the last lead_days bars
      ret_lead       lead_days return (for the universe RS rank)
      struct_ok      tight box + near the 52-week high + volume dried up
      runup_ok       runup_pct >= min_runup_pct
    """
    p = _p(params)
    high = df["High"].astype(float)
    low = df["Low"].astype(float)
    close = df["Close"].astype(float)
    vol = df["Volume"].astype(float).fillna(0.0)
    n = len(df)
    out = pd.DataFrame(index=df.index)

    bh = np.full(n, np.nan)
    bl = np.full(n, np.nan)
    bdays = np.zeros(n, dtype=np.int64)
    bvol = np.full(n, np.nan)
    lim = 1.0 + p["max_depth_pct"] / 100.0
    # Depth only grows with the window, so the longest valid window wins.
    for L in range(p["box_min"], p["box_max"] + 1):
        hh = high.rolling(L, min_periods=L).max().to_numpy()
        ll = low.rolling(L, min_periods=L).min().to_numpy()
        vm = vol.rolling(L, min_periods=L).mean().to_numpy()
        with np.errstate(divide="ignore", invalid="ignore"):
            ok = (ll > 0) & (hh / ll <= lim)
        bh = np.where(ok, hh, bh)
        bl = np.where(ok, ll, bl)
        bvol = np.where(ok, vm, bvol)
        bdays = np.where(ok, L, bdays)

    vol50 = vol.rolling(50, min_periods=50).mean().to_numpy()
    hh252 = high.rolling(252, min_periods=60).max().to_numpy()
    Lv = lead_lengths(df.index, bench, p)
    if p["lead_anchor"] and bench is not None:
        lowest = _var_window(low.to_numpy(dtype=float), Lv, "min")
    else:
        lowest = low.rolling(p["lead_days"], min_periods=p["lead_days"]).min().to_numpy()
    with np.errstate(divide="ignore", invalid="ignore"):
        runup = (bh / lowest - 1.0) * 100.0
        dry = bvol / np.where(vol50 > 0, vol50, np.nan)
        near = bh >= (1.0 - p["near_high_pct"] / 100.0) * hh252
    ret_lead = lead_returns(close, Lv)

    # RS divergence: benchmark peak-to-trough fall inside the box window,
    # and the RS line near its 252-bar high.
    rs_div_ok = np.ones(n, dtype=bool)
    idx_dd = np.full(n, np.nan)
    if p["rs_div_drop"] > 0:
        rs_div_ok = np.zeros(n, dtype=bool)
        if bench is not None and len(bench) > 1:
            didx = pd.DatetimeIndex(df.index)
            if didx.tz is not None:
                didx = didx.tz_convert(None)
            bc = _naive(bench).reindex(didx, method="ffill").to_numpy(dtype=float)
            from numpy.lib.stride_tricks import sliding_window_view
            for L in range(p["box_min"], p["box_max"] + 1):
                if n < L:
                    break
                w = sliding_window_view(bc, L)
                with np.errstate(all="ignore"):
                    acc = np.maximum.accumulate(w, axis=1)
                    dd = np.nanmax(1.0 - w / acc, axis=1) * 100.0
                full = np.full(n, np.nan)
                full[L - 1:] = dd
                idx_dd = np.where(bdays == L, full, idx_dd)
            with np.errstate(divide="ignore", invalid="ignore"):
                rsl = close.to_numpy(dtype=float) / bc
            rsl_s = pd.Series(rsl)
            rs_hi = rsl_s.rolling(252, min_periods=60).max().to_numpy()
            near_rs = np.nan_to_num(rsl >= RS_NEAR_HIGH * rs_hi, nan=0).astype(bool)
            rs_div_ok = near_rs & (np.nan_to_num(idx_dd, nan=-np.inf) >= p["rs_div_drop"])

    has_box = bdays > 0
    struct_ok = has_box & np.nan_to_num(near, nan=0).astype(bool) & (np.nan_to_num(dry, nan=np.inf) <= p["vol_dryup_max"])
    out["box_high"] = bh
    out["box_low"] = bl
    out["box_days"] = bdays
    with np.errstate(divide="ignore", invalid="ignore"):
        out["box_depth_pct"] = (bh / bl - 1.0) * 100.0
    out["runup_pct"] = runup
    out["vol_dry"] = dry
    out["ret_lead"] = ret_lead
    out["lead_len"] = Lv
    out["idx_dd_pct"] = idx_dd
    out["rs_div_ok"] = rs_div_ok
    out["struct_ok"] = struct_ok
    out["runup_ok"] = np.nan_to_num(runup, nan=-np.inf) >= p["min_runup_pct"]
    return out


def ftl_finish(base: pd.DataFrame, close: pd.Series | np.ndarray,
               rs_rank: pd.Series | np.ndarray | None, params: dict | None = None) -> pd.DataFrame:
    """Add rs_rank, setup, the breakout signal and the buy-stop trigger.

      setup             the setup holds at the close of row t
      ftl_signal        row t's close beats row t-1's box high (setup at t-1)
      ftl_live_trigger  buy-stop price working on row t (row t-1's box high)
    """
    p = _p(params)
    out = base.copy()
    c = np.asarray(close, dtype=float)
    n = len(out)
    rr = np.full(n, np.nan) if rs_rank is None else np.asarray(rs_rank, dtype=float)
    rs_ok = (np.nan_to_num(rr, nan=-np.inf) >= p["rs_rank_min"]) if p["rs_rank_min"] > 0 else np.zeros(n, dtype=bool)
    leader = out["runup_ok"].to_numpy(dtype=bool) | rs_ok
    setup = out["struct_ok"].to_numpy(dtype=bool) & leader
    if p["rs_div_drop"] > 0 and "rs_div_ok" in out.columns:
        setup = setup & out["rs_div_ok"].to_numpy(dtype=bool)
    bh = out["box_high"].to_numpy(dtype=float)
    prev_setup = np.zeros(n, dtype=bool)
    prev_bh = np.full(n, np.nan)
    if n > 1:
        prev_setup[1:] = setup[:-1]
        prev_bh[1:] = bh[:-1]
    out["rs_rank"] = rr
    out["setup"] = setup
    out["ftl_signal"] = prev_setup & (c > prev_bh)
    out["ftl_live_trigger"] = np.where(prev_setup, prev_bh, np.nan)
    return out


def rs_rank_panel(closes: dict[str, pd.Series], lead_days: int,
                  bench: pd.Series | None = None, params: dict | None = None) -> pd.DataFrame:
    """Percentile (0-100) of each stock's lookback return across the universe, per date.

    The lookback is lead_days, or the bars since the index low when
    params lead_anchor = 1 and a benchmark is given.
    """
    p = _p({**(params or {}), "lead_days": lead_days})
    rets = {}
    for t, c in closes.items():
        c = c[~c.index.duplicated(keep="last")]
        if p["lead_anchor"] and bench is not None:
            L = lead_lengths(c.index, bench, p)
            rets[t] = pd.Series(lead_returns(c, L), index=c.index)
        else:
            rets[t] = c / c.shift(int(lead_days)) - 1.0
    if not rets:
        return pd.DataFrame()
    panel = pd.DataFrame(rets).sort_index()
    return panel.rank(axis=1, pct=True) * 100.0


def _clean(df: pd.DataFrame) -> pd.DataFrame:
    df = df[["Open", "High", "Low", "Close", "Volume"]].dropna(subset=["Close"])
    idx = pd.DatetimeIndex(df.index)
    if idx.tz is not None:
        df = df.copy()
        df.index = idx.tz_convert(None)
    return df[~df.index.duplicated(keep="last")].sort_index()


def scan_follow_leaders(
    universe: list[str],
    period: str = "2y",
    lead_days: int = DEFAULTS["lead_days"],
    min_runup_pct: float = DEFAULTS["min_runup_pct"],
    rs_rank_min: float = DEFAULTS["rs_rank_min"],
    near_high_pct: float = DEFAULTS["near_high_pct"],
    box_min: int = DEFAULTS["box_min"],
    box_max: int = DEFAULTS["box_max"],
    max_depth_pct: float = DEFAULTS["max_depth_pct"],
    vol_dryup_max: float = DEFAULTS["vol_dryup_max"],
    lead_anchor: int = DEFAULTS["lead_anchor"],
    rs_div_drop: float = DEFAULTS["rs_div_drop"],
    benchmark_symbol: str | None = None,
    candles: dict[str, pd.DataFrame] | None = None,
    market: str | None = None,
    **_ignored,
) -> pd.DataFrame:
    """Leaders in a tight box today (forming) or breaking out of it (breakout)."""
    params = dict(lead_days=lead_days, min_runup_pct=min_runup_pct, rs_rank_min=rs_rank_min,
                  near_high_pct=near_high_pct, box_min=box_min, box_max=box_max,
                  max_depth_pct=max_depth_pct, vol_dryup_max=vol_dryup_max,
                  lead_anchor=lead_anchor, rs_div_drop=rs_div_drop)
    p = _p(params)
    frames: dict[str, pd.DataFrame] = {}
    for ticker in universe:
        try:
            if candles is not None and ticker in candles:
                df = candles[ticker]
            else:
                df = get_ticker_history(ticker, period=period, interval="1d", market=market)
            if df is None or df.empty:
                continue
            df = _clean(df).iloc[-520:]
            if len(df) < max(p["lead_days"], p["box_max"]) + 5:
                continue
            frames[ticker] = df
        except Exception as exc:  # pragma: no cover - per-ticker issue
            print(f"[follow_leaders] {ticker}: {exc}")

    benchmark_close = nifty500_equal_weighted_close(
        universe, period=period, benchmark_symbol=benchmark_symbol
    )
    bench = _naive(benchmark_close) if benchmark_close is not None else None
    ranks = rs_rank_panel({t: d["Close"] for t, d in frames.items()}, p["lead_days"], bench, p)

    results = []
    for ticker, df in frames.items():
        try:
            rr = ranks[ticker].reindex(df.index).to_numpy() if ticker in ranks.columns else None
            f = ftl_finish(ftl_base(df, p, bench), df["Close"], rr, p)
            last = f.iloc[-1]
            broke = bool(last["ftl_signal"])
            forming = bool(last["setup"]) and not broke
            if not (broke or forming):
                continue
            ref = f.iloc[-2] if broke else last   # the box the signal refers to
            close = df["Close"]
            rs = (relative_strength_vs_index(close, benchmark_close, 90)
                  if benchmark_close is not None else float("nan"))

            def _r(v, nd=2):
                return round(float(v), nd) if pd.notna(v) else None

            results.append({
                "ticker": ticker,
                "signal": True,
                "criteria_passed": 1,
                "close": round(float(close.iloc[-1]), 2),
                "broke_out": broke,
                "resistance": _r(ref["box_high"]),
                "base_high": _r(ref["box_high"]),
                "base_low": _r(ref["box_low"]),
                "box_days": int(ref["box_days"]),
                "box_depth_pct": _r(ref["box_depth_pct"], 1),
                "runup_pct": _r(ref["runup_pct"], 1),
                "rs_rank": _r(ref["rs_rank"], 1),
                "lead_days_used": int(ref["lead_len"]),
                "index_dd_pct": _r(ref["idx_dd_pct"], 1),
                "vol_multiple_x": _r(ref["vol_dry"]),
                "rs_vs_nifty_pct": round(rs * 100, 2) if pd.notna(rs) else None,
            })
        except Exception as exc:  # pragma: no cover
            print(f"[follow_leaders] {ticker}: {exc}")

    out = pd.DataFrame(results)
    if not out.empty:
        out = out.sort_values(["broke_out", "runup_pct"], ascending=[False, False])
    return out


if __name__ == "__main__":
    from scanner_base import default_universe  # type: ignore[import-not-found]

    res = scan_follow_leaders(default_universe())
    print(f"{SCAN_NAME}: {len(res)} rows")
    if not res.empty:
        print(res.head(30).to_string(index=False))
