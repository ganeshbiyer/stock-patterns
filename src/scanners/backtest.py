"""
backtest.py — EOD backtesting engine for the Stock Patterns Scanner.

Reconstructs scan signals day-by-day (no look-ahead) over local candle data,
simulates entries/exits with stop-loss / take-profit / trailing-stop /
trend-break rules, and produces an equity curve, a trade list, and
performance metrics.

The signal rules for each scan mirror the corresponding scanner module
(vcp.py, blue_sky.py, multi_year_base.py, ipo_base.py, donchian.py) but are
evaluated on a per-day causal slice of history so that no future data leaks
into a signal on the day it fires.

Usage (CLI):
    python src/scanners/backtest.py \
        --market "NSE Stocks" --scan VCP \
        --start 2022-01-01 --end 2023-12-31 \
        --capital 100000 --stop-loss 8 --take-profit 20 \
        --max-concurrent 5 --sizing equal_weight --out data/backtests/

Returns (and prints) a dict with keys: market, scan, start_date, end_date,
initial_capital, metrics, trades (list), equity (list), benchmark (dict).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import threading
from datetime import date, datetime, timedelta
from pathlib import Path
from collections.abc import Callable

import numpy as np
import pandas as pd
import pandas_ta_classic as ta

from numba import njit

# ---------------------------------------------------------------------------
# Path bootstrap: allow running both as `python src/scanners/backtest.py`
# (script dir -> src/scanners on sys.path) and as a module imported by
# serve.py from the project root.
# -------------------------------------------------------------------------
_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

# src/utilities sits next to src/scanners under src/.
_UTIL = _HERE.parent / "utilities"
if str(_UTIL) not in sys.path:
    sys.path.insert(0, str(_UTIL))

from scanner_base import (  # type: ignore[import-not-found]
    DATA_DIR,
    _benchmark_for_market,
    _is_indian_market,
    atr_pct,
    get_ticker_history,
    load_all_candles,
    load_local_candles,
    load_markets,
    load_universe,
    relative_strength_vs_index,
    repair_splits,
    sma,
)

# ---------------------------------------------------------------------------
# Scan registry — maps display name -> (module, function). Defaults below
# mirror the scanner module defaults so backtest results are comparable to
# live scans.
# ---------------------------------------------------------------------------
SCAN_REGISTRY = {
    "VCP": {
        "module": "vcp",
        "fn": "scan_vcp",
        "defaults": {
            "period": "6mo",
            "atr_ratio_max": 1.5,
            "vol_dryup_max": 0.9,
            "range_tight_max": 0.9,
            "rs_min": -5.0,
            "min_criteria": 3,
            "rs_lookback": 90,
        },
    },
    "Blue sky": {
        "module": "blue_sky",
        "fn": "scan_blue_sky",
        "defaults": {
            "period": "2y",
            "ath_lookback_days": 500,
            "ath_pct_max": 10.0,
            "rs_min": -5.0,
            "vol_multiple": 1.2,
            "min_criteria": 3,
            "rs_lookback": 90,
        },
    },
    "Multi-year base": {
        "module": "multi_year_base",
        "fn": "scan_multi_year_base",
        "defaults": {
            "period": "5y",
            "min_years": 1,
            "band_pct": 40.0,
            "position_min": 0.5,
            "rs_min": -5.0,
            "min_criteria": 3,
            "rs_lookback": 90,
        },
    },
    "IPO base": {
        "module": "ipo_base",
        "fn": "scan_ipo_base",
        "defaults": {
            "period": "5y",
            "max_years_since_ipo": 5,
            "band_pct": 40.0,
            "position_min": 0.5,
            "rs_min": -5.0,
            "min_criteria": 4,
            "rs_lookback": 90,
        },
    },
    "Donchian breakout": {
        "module": "donchian",
        "fn": "scan_donchian",
        "defaults": {
            "period": "6mo",
            "donchian_period": 20,
            "vol_multiple": 1.0,
            "rs_min": -5.0,
            "min_criteria": 2,
            "rs_lookback": 90,
        },
    },
    "CAR + Darvas": {
        "module": "car_darvas",
        "fn": "scan_car_darvas",
        "defaults": {
            "period": "2y",
            "car_days": 10,
            "buffer_days": 5,
            "car_lookback": 250,
            "rs_lookback": 90,
        },
    },
    "Follow The Leaders": {
        "module": "follow_leaders",
        "fn": "scan_follow_leaders",
        "defaults": {
            "period": "2y",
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
            "rs_lookback": 90,
        },
    },
}

# Default risk / sizing parameters.
DEFAULT_STOP_LOSS_PCT = 3.14
DEFAULT_TAKE_PROFIT_PCT = None
DEFAULT_MAX_CONCURRENT = 10
DEFAULT_SIZING_MODE = "equal_weight"  # or "risk_based"
DEFAULT_RISK_PER_TRADE_PCT = None
# Used when risk-based sizing has no risk % or risk amount supplied.
DEFAULT_RISK_PER_TRADE_PCT_FALLBACK = 1.0
DEFAULT_TRAILING_STOP_PCT = None
DEFAULT_TREND_BREAK_LOOKBACK = 20
# Default entry: next bar's OPEN (changed 2026-12-10). Filling at the signal
# day's close assumes you buy in the last minutes on a near-final price, and is
# impossible on upper-circuit breakout days. "close" stays available.
DEFAULT_ENTRY_AT_CLOSE = False

# Stop basis: "pct" (stop % below entry) or "atr" (stop = entry - mult x ATR).
DEFAULT_STOP_BASIS = "pct"
DEFAULT_STOP_ATR_MULT = 2.0
DEFAULT_TRAILING_ATR_MULT = 3.0
DEFAULT_ATR_PERIOD = 14

# Per-trade capital override: when set (not None), this fixed dollar amount is
# used as the target notional per position instead of initial_capital /
# max_concurrent (equal_weight) or capital / max_concurrent (risk_based fallback).
DEFAULT_CAPITAL_PER_TRADE = None

# When True, there is no stop-loss exit (same as stop_loss_mode="none").
# Trailing stop, trend-break and target still apply.
DEFAULT_DISABLE_STOP_LOSS = False

# Stop-loss mode: "pct" (fixed % below entry), "amount" (fixed rupee amount below
# entry), "pct_capital" (% of current capital recalculated daily), "none" (no stop-loss exit).
DEFAULT_STOP_LOSS_MODE = "pct"
DEFAULT_STOP_LOSS_VALUE = None  # computed at runtime for "amount" mode

# Trailing-stop mode: "none" (no trailing), "pct" (fixed-% trail below the
# highest close since entry), "atr" (Chandelier: highest close since entry
# minus trailing_atr_mult x current ATR). The trail has its own value and no
# longer reuses the stop-loss %.
DEFAULT_TRAILING_STOP_MODE = "none"

# Slippage defaults.
# slippage_pct is a single round-trip percentage applied per trade (entry+exit
# together). Default 0.22% round-trip = Indian equity delivery government
# charges only (STT 0.10% buy + 0.10% sell = 0.20%, Stamp Duty 0.015% buy,
# SEBI turnover/IPFT ~0.0004%, GST 18% on SEBI ~0.00007%). Exchange charges
# and brokerage are excluded per CNC delivery assumption. Set to 0 to disable.
DEFAULT_SLIPPAGE_PCT = 0.22

# Charges defaults.
# charges_pct is a single round-trip charges percentage applied per trade
# (brokerage + exchange-type charges, separate from slippage's government-only
# CNC cost). Default 0.10% round-trip. Set to 0 to disable.
DEFAULT_CHARGES_PCT = 0.10

# Market-impact slippage (basis points), default 0 = off (backward compatible).
# When > 0, each leg incurs slippage_bps * (notional / adv_dollar_volume),
# capped at DEFAULT_SLIPPAGE_IMPACT_CAP_PCT per leg.
DEFAULT_SLIPPAGE_BPS = 0.0
DEFAULT_SLIPPAGE_IMPACT_CAP_PCT = 5.0


# Bounded cache of base indicator frames (without rs_pct). Keyed by
# (ticker, scan, indicator-relevant params, data fingerprint) so a run with
# different dates / params / new candles can never reuse a stale frame.
# Cleared when it grows past _INDICATOR_CACHE_MAX to keep memory bounded.
_INDICATOR_CACHE: dict[tuple, pd.DataFrame] = {}
_INDICATOR_CACHE_MAX = 4000
_INDICATOR_CACHE_LOCK = threading.Lock()

_INDICATOR_PARAM_KEYS = {
    "VCP": (),
    "Blue sky": ("ath_lookback_days",),
    "Multi-year base": ("min_years",),
    "IPO base": (),
    "Donchian breakout": ("donchian_period",),
    "CAR + Darvas": ("car_days", "buffer_days", "car_lookback"),
    "Follow The Leaders": ("lead_days", "min_runup_pct", "near_high_pct", "box_min",
                           "box_max", "max_depth_pct", "vol_dryup_max", "lead_anchor",
                           "rs_div_drop"),
}


# ---------------------------------------------------------------------------
# Candle / benchmark loading
# ---------------------------------------------------------------------------
def _clean_frame(df: pd.DataFrame) -> pd.DataFrame:
    """Normalize a raw candle DataFrame: select OHLCV, drop NaN closes,
    normalize the index, deduplicate, sort, and fill missing Open/High/Low
    from Close so fills never see NaN."""
    df = df[["Open", "High", "Low", "Close", "Volume"]].dropna(subset=["Close"]).copy()
    idx = df.index
    if hasattr(idx, "tz") and idx.tz is not None:
        idx = idx.tz_localize(None)
    df.index = pd.DatetimeIndex(idx).normalize()
    df = df[~df.index.duplicated(keep="last")].sort_index()
    for col in ("Open", "High", "Low"):
        df[col] = df[col].fillna(df["Close"])
    df["Volume"] = df["Volume"].fillna(0.0)
    return df


def _universe_for(market: str, universe_file: str | None = None) -> list[str]:
    """Symbols to backtest: a symbol list CSV from data/symbols when one is
    picked (e.g. nifty100.csv), else the market's own universe."""
    if universe_file:
        from scanner_base import _load_symbols_from_csv, config as _cfg  # type: ignore[import-not-found]
        name = Path(str(universe_file)).name          # no paths, file name only
        if not name.lower().endswith(".csv"):
            name += ".csv"
        path = Path(_cfg.symbols_dir) / name
        if not path.exists():
            raise ValueError(f"universe list not found: {name}")
        return _load_symbols_from_csv(path, suffix="")
    return load_universe(markets=[market])


def _load_market_candles(market: str, start_date: str, end_date: str,
                         check_splits: bool = False,
                         universe_file: str | None = None) -> dict[str, pd.DataFrame]:
    """Load full-history local candles for every symbol in `market`.

    Returns {ticker: DataFrame} with a DatetimeIndex and columns
    Open/High/Low/Close/Volume. The full history is returned unsliced so that
    indicators can be computed with warm-up history; callers slice to
    [start_date, end_date] as needed.

    The lru cache on load_local_candles is cleared first so candles downloaded
    since the server started are used (not stale cached copies). Each CSV is
    read exactly once. Symbols without local data are skipped.

    If ``check_splits`` is True, each stored CSV is checked against a fresh
    yfinance download (auto_adjust=True, 1mo) using ``repair_splits``: if the
    overlapping closes differ by more than 1%, the stored OHLCV is rescaled to
    remove split/bonus distortion. This adds one network call per symbol and is
    disabled by default for speed; enable it when you suspect local candles
    predate a corporate action.
    """
    universe = _universe_for(market, universe_file)
    if not universe:
        return {}

    try:
        load_local_candles.cache_clear()  # type: ignore[attr-defined]
    except Exception:
        pass

    # Load all candles once, reused for every day of the backtest.
    candles = load_all_candles(universe, period="10y", market=market)

    out: dict[str, pd.DataFrame] = {}
    for ticker, df in candles.items():
        try:
            df = _clean_frame(df)
            if df.empty:
                continue
            if len(df) >= 2:
                if check_splits:
                    try:
                        from scanner_base import download_ticker_candles as _dl
                        # Download fresh 1mo adjusted data for split comparison.
                        import yfinance as yf
                        yf_ticker = ticker
                        if not ticker.startswith("^") and _is_indian_market(market):
                            if not ticker.endswith((".NS", ".BO")):
                                yf_ticker = ticker + ".NS"
                        tk = yf.Ticker(yf_ticker)
                        fresh = tk.history(period="1mo", interval="1d", auto_adjust=True)
                        if fresh is not None and not fresh.empty:
                            fresh = fresh[["Open", "High", "Low", "Close", "Volume"]]
                            fresh = fresh.round(2)
                            from scanner_base import _normalize_index
                            fresh = _normalize_index(fresh)
                            df = repair_splits(df, fresh)
                    except Exception:
                        pass  # proceed with stored data on any network/parse issue
                out[ticker] = df
        except Exception:
            continue
    return out


def _load_benchmark(market: str, start_date: str, end_date: str,
                    universe_file: str | None = None) -> pd.Series | None:
    """Load the full local benchmark close series for `market`, sliced to
    [start, end].

    Uses ``load_local_candles`` directly (not ``get_ticker_history``) because
    the latter applies a period-based lookback cutoff (``period="10y"`` is not
    in its lookback map, so it defaults to 180 days and would silently drop the
    earlier history we need for backtesting).
    """
    benchmark_symbol = _benchmark_for_market(market, universe_file)
    if not benchmark_symbol:
        return None
    try:
        df = load_local_candles(benchmark_symbol, market=market)
        if df is None or df.empty:
            return None
        close = df["Close"].dropna()
        close = close[~close.index.duplicated(keep="last")]
        idx = close.index
        if hasattr(idx, "tz") and idx.tz is not None:
            idx = idx.tz_convert(None)
        close.index = idx
        sl = close.loc[pd.Timestamp(start_date): pd.Timestamp(end_date)]
        return sl if len(sl) >= 2 else None
    except Exception:
        return None


def _load_benchmark_full(market: str, universe_file: str | None = None) -> pd.Series | None:
    """Load the full local benchmark close series for `market` (unsliced).

    Used for RS warm-up so that relative-strength lookbacks have sufficient
    prior history inside the backtest window.
    """
    benchmark_symbol = _benchmark_for_market(market, universe_file)
    if not benchmark_symbol:
        return None
    try:
        df = load_local_candles(benchmark_symbol, market=market)
        if df is None or df.empty:
            return None
        close = df["Close"].dropna()
        close = close[~close.index.duplicated(keep="last")]
        idx = close.index
        if hasattr(idx, "tz") and idx.tz is not None:
            idx = idx.tz_convert(None)
        close.index = idx
        return close
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Per-scan indicator precomputation + day-by-day signal evaluation.
#
# For each symbol we precompute causal indicator series once (rolling/ewm/shift
# only use current-or-earlier data -> no look-ahead), then evaluate the scan's
# criteria bar-by-bar via cheap index lookups.
# ---------------------------------------------------------------------------
def _indicator_frame(df: pd.DataFrame, scan: str, params: dict,
                     bench: pd.Series | None = None) -> pd.DataFrame:
    """Build a per-bar indicator DataFrame for `df` under `scan`.

    The returned frame is indexed like `df` and contains causal indicator
    series plus a `signal` boolean column evaluated bar-by-bar (value at row i
    depends only on data up to row i).
    """
    close = df["Close"].astype(float)
    high = df["High"].astype(float)
    low = df["Low"].astype(float)
    open_ = df["Open"].astype(float)
    volume = df["Volume"].astype(float)
    n = len(df)

    reg = SCAN_REGISTRY[scan]
    defaults = reg["defaults"]
    p = {**defaults, **params}
    rs_lookback = int(p.get("rs_lookback", 90))

    ind = pd.DataFrame(index=df.index)
    ind["open"] = open_
    ind["close"] = close
    ind["high"] = high
    ind["low"] = low
    ind["volume"] = volume

    # ------------------------------------------------------------------
    # Relative strength vs benchmark (fraction -> pct column rs_pct).
    # Causal: return over lookback bars ending at row i.
    # ------------------------------------------------------------------
    # Benchmark alignment is done by the caller (passed via params? no — we
    # compute rs symbol-by-symbol below using an externally aligned benchmark.
    # Here we just reserve the column; the caller fills rs_pct.
    ind["rs_pct"] = np.nan

    if scan == "VCP":
        ind["atr5_pct"] = atr_pct(df, 5)
        ind["atr50_pct"] = atr_pct(df, 50)
        ind["sma50"] = sma(close, 50)
        rng = (high - low) / close * 100.0
        ind["range_mean_5"] = rng.rolling(5).mean()
        ind["range_median_25"] = rng.rolling(25).median()
        ind["vol_mean_5"] = volume.rolling(5).mean()
        ind["vol_mean_25"] = volume.rolling(25).mean()

    elif scan == "Blue sky":
        al = int(p.get("ath_lookback_days", 500))
        ind["ath"] = high.rolling(al).max()
        ind["resistance"] = high.shift(1).rolling(al).max()
        ind["vol_mean_20"] = volume.rolling(20).mean()

    elif scan == "Multi-year base":
        lookback = int(p.get("min_years", 1)) * 252
        ind["base_high"] = high.shift(1).rolling(lookback).max()
        ind["base_low"] = low.shift(1).rolling(lookback).min()

    elif scan == "IPO base":
        lookback = 252
        ind["base_high"] = high.shift(1).rolling(lookback).max()
        ind["base_low"] = low.shift(1).rolling(lookback).min()
        ind["recent_high_20"] = high.shift(1).rolling(20).max()

    elif scan == "Donchian breakout":
        dc = int(p.get("donchian_period", 20))
        ind["donchian_high"] = high.shift(1).rolling(dc).max()
        ind["vol_sma_20"] = volume.rolling(20).mean()
        ind["ema200"] = ta.ema(close, 200)

    elif scan == "CAR + Darvas":
        from car_darvas import car_frame  # type: ignore[import-not-found]
        cf = car_frame(df, int(p.get("car_days", 10)), int(p.get("buffer_days", 5)),
                       int(p.get("car_lookback", 250)))
        for col in ("car", "car_run", "car_trigger", "car_signal", "car_live_trigger"):
            ind[col] = cf[col].to_numpy()

    elif scan == "Follow The Leaders":
        from follow_leaders import ftl_base  # type: ignore[import-not-found]
        fb = ftl_base(df, p, bench)
        for col in fb.columns:
            ind["ftl_" + col] = fb[col].to_numpy()

    return ind


def _fill_rs(ind: pd.DataFrame, close: pd.Series, benchmark: pd.Series | None,
             rs_lookback: int) -> pd.Series:
    """Return an rs_pct series (percent) for `close` vs `benchmark`."""
    if benchmark is None or len(benchmark) < 2:
        return pd.Series(index=ind.index, dtype=float)
    # Align benchmark to close dates (forward fill), then compute causal
    # lookback returns ending at each row.
    bench = benchmark.reindex(close.index).ffill()
    t_ret = close / close.shift(rs_lookback) - 1.0
    b_ret = bench / bench.shift(rs_lookback) - 1.0
    rs = (t_ret - b_ret) * 100.0  # percent
    return rs


def _eval_signal(scan: str, ind: pd.DataFrame, i: int, params: dict) -> tuple[bool, dict]:
    """Evaluate the scan's criteria at row index `i` of `ind`.

    Returns (signal_bool, criteria_detail_dict). Only data up to row i is used.
    """
    reg = SCAN_REGISTRY[scan]
    defaults = reg["defaults"]
    p = {**defaults, **params}

    def _v(row: pd.Series, col: str, default=float("nan")):
        if col not in ind.columns:
            return default
        v = row[col]
        return v if pd.notna(v) else default

    row = ind.iloc[i]
    close = float(_v(row, "close"))
    high = float(_v(row, "high"))
    low = float(_v(row, "low"))
    volume = float(_v(row, "volume"))
    rs_pct = float(_v(row, "rs_pct"))
    min_criteria = int(p.get("min_criteria", 3))
    rs_min = float(p.get("rs_min", -5.0))

    detail: dict = {}
    passed = 0

    if scan == "VCP":
        atr5 = float(_v(row, "atr5_pct"))
        atr50 = float(_v(row, "atr50_pct"))
        atr_ratio = (atr5 / atr50) if (atr50 and atr50 > 0) else float("nan")
        c1 = bool(pd.notna(atr_ratio) and atr_ratio < float(p["atr_ratio_max"]))
        rng_mean_5 = float(_v(row, "range_mean_5"))
        rng_med_25 = float(_v(row, "range_median_25"))
        c3 = bool(rng_med_25 > 0 and rng_mean_5 < rng_med_25 * float(p["range_tight_max"]))
        vol_mean_5 = float(_v(row, "vol_mean_5"))
        vol_mean_25 = float(_v(row, "vol_mean_25"))
        c2 = bool(vol_mean_25 > 0 and vol_mean_5 < float(p["vol_dryup_max"]) * vol_mean_25)
        c4 = bool(pd.notna(rs_pct) and rs_pct >= rs_min)
        sma50 = float(_v(row, "sma50"))
        c5 = bool(close > sma50)
        detail = {"atr_ratio": atr_ratio, "vol_dryup": c2, "tightening": c3,
                  "rs_pct": rs_pct, "price_vs_ma50": c5}
        passed = sum([c1, c2, c3, c4, c5])

    elif scan == "Blue sky":
        ath = float(_v(row, "ath"))
        pct_below_ath = ((ath / close - 1.0) * 100.0) if (ath and close and ath > 0) else float("nan")
        c1 = bool(pd.notna(pct_below_ath) and pct_below_ath <= float(p["ath_pct_max"]))
        resistance = float(_v(row, "resistance"))
        c2 = bool(close > resistance)
        c4 = bool(pd.notna(rs_pct) and rs_pct >= rs_min)
        vol_mean_20 = float(_v(row, "vol_mean_20"))
        c3 = bool(vol_mean_20 > 0 and volume >= float(p["vol_multiple"]) * vol_mean_20)
        detail = {"pct_below_ath": pct_below_ath, "resistance": resistance,
                  "rs_pct": rs_pct, "vol_multiple_x": (volume / vol_mean_20) if vol_mean_20 else None}
        passed = sum([c1, c2, c3, c4])

    elif scan == "Multi-year base":
        base_high = float(_v(row, "base_high"))
        base_low = float(_v(row, "base_low"))
        spread_pct = ((base_high / base_low - 1.0) * 100.0) if (base_low and base_low > 0) else float("nan")
        c1 = bool(pd.notna(spread_pct) and spread_pct <= float(p["band_pct"]))
        if base_high != base_low:
            position_in_band = (close - base_low) / (base_high - base_low)
        else:
            position_in_band = 0.0
        c2 = bool(position_in_band >= float(p["position_min"]))
        c3 = bool(close > base_high)
        c4 = bool(pd.notna(rs_pct) and rs_pct >= rs_min)
        detail = {"spread_pct": spread_pct, "position_in_band": position_in_band,
                  "base_high": base_high, "base_low": base_low, "rs_pct": rs_pct}
        passed = sum([c1, c2, c3, c4])

    elif scan == "IPO base":
        base_high = float(_v(row, "base_high"))
        base_low = float(_v(row, "base_low"))
        spread_pct = ((base_high / base_low - 1.0) * 100.0) if (base_low and base_low > 0) else float("nan")
        c2 = bool(pd.notna(spread_pct) and spread_pct <= float(p["band_pct"]))
        if base_high != base_low:
            position_in_band = (close - base_low) / (base_high - base_low)
        else:
            position_in_band = 0.0
        c3 = bool(position_in_band >= float(p["position_min"]) or close > base_high)
        recent_high_20 = float(_v(row, "recent_high_20"))
        c5 = bool(pd.notna(recent_high_20) and close > recent_high_20)
        c4 = bool(pd.notna(rs_pct) and rs_pct >= rs_min)
        # Listing-proxy criterion (c1): disabled by default in backtest (mirrors
        # scanner default use_listing_proxy=False).
        c1 = True
        detail = {"spread_pct": spread_pct, "position_in_band": position_in_band,
                  "rs_pct": rs_pct, "broke_out_20d": c5}
        passed = sum([c1, c2, c3, c4, c5])

    elif scan == "Donchian breakout":
        donchian_high = float(_v(row, "donchian_high"))
        c1 = bool(pd.notna(donchian_high) and close > donchian_high)
        vol_sma_20 = float(_v(row, "vol_sma_20"))
        c2 = bool(vol_sma_20 > 0 and (volume / vol_sma_20) > float(p["vol_multiple"]))
        ema200 = float(_v(row, "ema200"))
        c3 = bool(pd.notna(ema200) and close > ema200)
        c4 = bool(pd.notna(rs_pct) and rs_pct >= rs_min)
        detail = {"donchian_high": donchian_high, "rvol": ((volume / vol_sma_20) if vol_sma_20 else None),
                  "ema200": ema200, "rs_pct": rs_pct}
        # Criterion 1 (Donchian breakout) is mandatory — no signal without it.
        # Then at least (min_criteria - 1) of the remaining 3 must pass.
        # Encode as an int count so the shared `passed >= min_criteria` return works:
        # without breakout the count is 0; with breakout it's 1 + criteria_passed,
        # which is >= min_criteria exactly when criteria_passed >= min_criteria - 1.
        criteria_passed = sum([c2, c3, c4])
        passed = int(c1) * (1 + criteria_passed)

    elif scan == "Follow The Leaders":
        sig = bool(_v(row, "ftl_signal", False))
        detail = {"box_high": float(_v(row, "ftl_box_high")), "box_low": float(_v(row, "ftl_box_low"))}
        return sig, detail

    elif scan == "CAR + Darvas":
        sig = bool(_v(row, "car_signal", False))
        detail = {"car": float(_v(row, "car")), "car_trigger": float(_v(row, "car_trigger"))}
        return sig, detail

    else:
        c1 = False
        detail = {}

    return (passed >= min_criteria), detail


def _ftl_finish(ind: pd.DataFrame, params: dict, rs_rank) -> None:
    """Follow The Leaders: add ftl_signal, live_trigger and box_stop to `ind`.

    rs_rank is the stock's universe percentile of its lead_days return
    (aligned with ind), or None. box_stop = the low of the box behind the
    signal / trigger on that row (the Box low stop).
    """
    from follow_leaders import ftl_finish  # type: ignore[import-not-found]
    base = pd.DataFrame({c[4:]: ind[c].to_numpy() for c in ind.columns if c.startswith("ftl_")
                         and c not in ("ftl_signal",)}, index=ind.index)
    fin = ftl_finish(base, ind["close"].to_numpy(dtype=float), rs_rank, params)
    bl = fin["box_low"].to_numpy(dtype=float)
    setup = fin["setup"].to_numpy(dtype=bool)
    prev = np.full(len(fin), np.nan)
    if len(fin) > 1:
        prev[1:] = np.where(setup[:-1], bl[:-1], np.nan)
    ind["ftl_signal"] = fin["ftl_signal"].to_numpy(dtype=bool)
    ind["live_trigger"] = fin["ftl_live_trigger"].to_numpy(dtype=float)
    ind["box_stop"] = prev
    ind["ftl_rs_rank"] = fin["rs_rank"].to_numpy(dtype=float)


def _signal_series(scan: str, ind: pd.DataFrame, params: dict) -> np.ndarray:
    """Vectorised signal for every bar (same rules as _eval_signal).

    Returns a boolean numpy array aligned with `ind.index`. Row i is True if
    the scan fires at bar i using only data up to bar i (causal, no look-ahead).
    """
    p = {**SCAN_REGISTRY[scan]["defaults"], **(params or {})}
    min_criteria = int(p.get("min_criteria", 3))
    rs_min = float(p.get("rs_min", -5.0))
    c = ind["close"]
    rs_ok = (ind["rs_pct"] >= rs_min).fillna(False)

    def b(x):
        return x.fillna(False).astype(bool) if hasattr(x, "fillna") else x

    if scan == "VCP":
        ratio = ind["atr5_pct"] / ind["atr50_pct"].where(ind["atr50_pct"] > 0)
        c1 = b(ratio < float(p["atr_ratio_max"]))
        c2 = b((ind["vol_mean_25"] > 0) & (ind["vol_mean_5"] < float(p["vol_dryup_max"]) * ind["vol_mean_25"]))
        c3 = b((ind["range_median_25"] > 0) & (ind["range_mean_5"] < ind["range_median_25"] * float(p["range_tight_max"])))
        c5 = b(c > ind["sma50"])
        passed = c1.astype(int) + c2 + c3 + rs_ok + c5
    elif scan == "Blue sky":
        pct_below = (ind["ath"] / c - 1.0) * 100.0
        c1 = b(pct_below <= float(p["ath_pct_max"]))
        c2 = b(c > ind["resistance"])
        c3 = b((ind["vol_mean_20"] > 0) & (ind["volume"] >= float(p["vol_multiple"]) * ind["vol_mean_20"]))
        passed = c1.astype(int) + c2 + c3 + rs_ok
    elif scan == "Multi-year base":
        bh, bl = ind["base_high"], ind["base_low"]
        spread = (bh / bl.where(bl > 0) - 1.0) * 100.0
        c1 = b(spread <= float(p["band_pct"]))
        pos = ((c - bl) / (bh - bl).where(bh != bl)).fillna(0.0)
        c2 = b(pos >= float(p["position_min"]))
        c3 = b(c > bh)
        passed = c1.astype(int) + c2 + c3 + rs_ok
    elif scan == "IPO base":
        bh, bl = ind["base_high"], ind["base_low"]
        spread = (bh / bl.where(bl > 0) - 1.0) * 100.0
        c2 = b(spread <= float(p["band_pct"]))
        pos = ((c - bl) / (bh - bl).where(bh != bl)).fillna(0.0)
        c3 = b((pos >= float(p["position_min"])) | (c > bh))
        c5 = b(c > ind["recent_high_20"])
        passed = 1 + c2.astype(int) + c3 + rs_ok + c5  # c1 listing proxy disabled (as scanner)
    elif scan == "Donchian breakout":
        c1 = b(c > ind["donchian_high"])
        rvol = ind["volume"] / ind["vol_sma_20"].where(ind["vol_sma_20"] > 0)
        c2 = b(rvol > float(p["vol_multiple"]))
        c3 = b(c > ind["ema200"])
        passed = c1.astype(int) * (1 + c2.astype(int) + c3 + rs_ok)
    elif scan == "CAR + Darvas":
        return ind["car_signal"].fillna(False).to_numpy(dtype=bool)
    elif scan == "Follow The Leaders":
        if "ftl_signal" not in ind.columns:
            _ftl_finish(ind, p, None)
        return ind["ftl_signal"].fillna(False).to_numpy(dtype=bool)
    else:
        return np.zeros(len(ind), dtype=bool)
    return (passed >= min_criteria).to_numpy(dtype=bool)


# ---------------------------------------------------------------------------
# Numba-optimized day loop
# ---------------------------------------------------------------------------
# Rewritten 2026-12-09 to match the verified pure-Python engine exactly
# (same fills, stops, sizing, ranking and accounting), only faster.
#
# Day order (all on the unified trading calendar, index i):
#   1) fill next-open orders queued yesterday at today's OPEN (an order lapses
#      if the symbol has no bar today, or no slot / cash is left);
#   2) exits for open positions: gap through stop/target at the OPEN, then
#      stop (checked before target, conservative), target, trend-break at the
#      CLOSE. A position entered at today's close cannot exit today; one
#      entered at today's open can hit its stop/target intraday but not "gap";
#   3) survivors raise their trailing stop from today's close (effective
#      from the NEXT bar);
#   4) today's signals are ranked (rs / rvol / none) and fill free slots,
#      either at today's close or queued for tomorrow's open;
#   5) mark-to-market equity at today's close (last known close if no bar).

# Exit reason encodings
EXIT_NONE = 0
EXIT_STOP = 1
EXIT_TARGET = 2
EXIT_TRAIL = 3
EXIT_TREND = 4
EXIT_TIME = 5
_EXIT_REASON_NAMES = {EXIT_NONE: "", EXIT_STOP: "stop_loss", EXIT_TARGET: "target",
                      EXIT_TRAIL: "trailing_stop", EXIT_TREND: "trend_break",
                      EXIT_TIME: "max_hold"}

# Risk modes (how risk-based sizing picks the rupee risk per trade)
RISK_PCT = 0        # risk_per_trade_pct % of equity
RISK_PCT_CAP = 1    # risk_amount % of equity (UI "Percent Of Capital")
RISK_AMOUNT = 2     # risk_amount rupees (UI "Fixed Amount")


@njit(cache=True)
def _nb_shares(price, equity_now, cash, notional, sizing_risk, stop_pct,
               risk_mode, risk_amount, risk_per_trade_pct, is_indian, cost_rate):
    """Shares to buy (0.0 = skip).

    equal weight -> notional / price; risk based -> min(that, risk / (price x stop%)).
    Always capped by cash (entry costs included); whole shares for Indian markets.
    """
    if price <= 0.0 or not np.isfinite(price) or cash <= 0.0:
        return 0.0
    shares = notional / price
    if sizing_risk and np.isfinite(stop_pct) and stop_pct > 0.0:
        if risk_mode == RISK_AMOUNT and np.isfinite(risk_amount) and risk_amount > 0.0:
            risk = risk_amount
        elif risk_mode == RISK_PCT_CAP and np.isfinite(risk_amount) and risk_amount > 0.0:
            risk = equity_now * risk_amount / 100.0
        else:
            risk = equity_now * risk_per_trade_pct / 100.0
        rs = risk / (price * stop_pct / 100.0)
        if rs < shares:
            shares = rs
    # never spend more cash than we have (entry costs included)
    max_cash_sh = cash / (1.0 + cost_rate) * 0.999 / price
    if max_cash_sh < shares:
        shares = max_cash_sh
    if is_indian:
        shares = np.floor(shares)
    if shares <= 0.0:
        return 0.0
    return shares


@njit(cache=True)
def _nb_day_loop(
    open_, high, low, close, has_bar, sig, score, tb, adv, row, prev_close0, atr,
    trig, entry_at_trigger, boxstop, stop_box, box_atr_off,
    initial_capital, max_concurrent, compound,
    stop_pct, trail_pct, tp, stop_atr_mult, trail_atr_mult,
    entry_at_close, reentry_cooldown, max_hold, buy_limit, skip_profit_day,
    cost_rate, slip_rate, chg_rate, slippage_bps, impact_cap,
    sizing_risk, risk_mode, risk_amount, risk_per_trade_pct, cap_per_trade,
    is_indian,
    # outputs
    t_sym, t_eday, t_xday, t_epx, t_xpx, t_sh, t_pnl, t_slip, t_chg, t_imp,
    t_bars, t_reason, eq_out, eqg_out, pos_out, last_close_out,
):
    n_syms = close.shape[0]
    n_days = close.shape[1]
    M = max_concurrent

    p_active = np.zeros(M, dtype=np.bool_)
    p_sym = np.zeros(M, dtype=np.int64)
    p_eday = np.zeros(M, dtype=np.int64)
    p_epx = np.zeros(M, dtype=np.float64)
    p_sh = np.zeros(M, dtype=np.float64)
    p_eval = np.zeros(M, dtype=np.float64)
    p_stop = np.full(M, np.nan)
    p_trail = np.full(M, np.nan)
    p_tgt = np.full(M, np.nan)
    p_hi = np.zeros(M, dtype=np.float64)
    p_at_open = np.zeros(M, dtype=np.bool_)   # entered at an open (next-open mode)

    in_pos = np.full(n_syms, -1, dtype=np.int64)    # slot index or -1
    exit_day = np.full(n_syms, -1, dtype=np.int64)
    last_close = prev_close0.copy()

    pend = np.zeros(M, dtype=np.int64)
    n_pend = 0
    cash = initial_capital
    cash_g = initial_capital
    equity_prev = initial_capital
    n_tr = 0
    n_open = 0
    cooldown = reentry_cooldown if reentry_cooldown > 1 else 1

    for i in range(n_days):
        profit_today = False
        # ---- 1) next-open fills -------------------------------------------
        if n_pend > 0:
            eq_now = equity_prev
            filled = 0
            for k in range(n_pend):
                s = pend[k]
                if in_pos[s] >= 0 or n_open >= M or not has_bar[s, i]:
                    continue
                price = open_[s, i]
                if entry_at_trigger:
                    # Buy-stop at the trigger: fills only if today's high
                    # crosses it, at the trigger or the open if it gapped
                    # above. Orders were ranked last evening; Buy Limit caps
                    # the fills.
                    tp_ = trig[s, i]
                    if not np.isfinite(tp_) or not (high[s, i] > tp_):
                        continue
                    if buy_limit > 0 and filled >= buy_limit:
                        continue
                    price = open_[s, i] if open_[s, i] > tp_ else tp_
                    filled += 1
                # ATR known before today's open = signal day's ATR (i - 1)
                a_ref = atr[s, i - 1] if i > 0 else np.nan
                if stop_box:
                    # Box low of the signal's box: today's row for a buy-stop
                    # fill, the signal day's row for a next-open fill.
                    lvl = boxstop[s, i] if entry_at_trigger else (boxstop[s, i - 1] if i > 0 else np.nan)
                    if box_atr_off > 0.0:
                        lvl = lvl - box_atr_off * a_ref if (np.isfinite(a_ref) and a_ref > 0.0) else np.nan
                    if not np.isfinite(lvl) or lvl <= 0.0 or lvl >= price:
                        continue
                    sp_eff = (price - lvl) / price * 100.0
                elif np.isfinite(stop_atr_mult):
                    if not (np.isfinite(a_ref) and a_ref > 0.0) or price <= 0.0:
                        continue  # ATR stop needs an ATR value
                    sp_eff = stop_atr_mult * a_ref / price * 100.0
                    if sp_eff >= 100.0:
                        continue
                else:
                    sp_eff = stop_pct
                if cap_per_trade > 0.0:
                    notional = cap_per_trade
                elif compound:
                    notional = eq_now / M
                else:
                    notional = initial_capital / M
                sh = _nb_shares(price, eq_now, cash, notional, sizing_risk, sp_eff,
                                risk_mode, risk_amount, risk_per_trade_pct, is_indian, cost_rate)
                if sh <= 0.0:
                    continue
                if np.isfinite(tp) and tp < (2.0 * cost_rate * 100.0):
                    continue  # target smaller than round-trip costs
                val = sh * price
                cash -= val * (1.0 + cost_rate)
                cash_g -= val
                slot = -1
                for q in range(M):
                    if not p_active[q]:
                        slot = q
                        break
                p_active[slot] = True
                p_sym[slot] = s
                p_eday[slot] = i
                p_epx[slot] = price
                p_sh[slot] = sh
                p_eval[slot] = val
                p_stop[slot] = price * (1.0 - sp_eff / 100.0) if np.isfinite(sp_eff) else np.nan
                if np.isfinite(trail_atr_mult):
                    p_trail[slot] = price - trail_atr_mult * a_ref if (np.isfinite(a_ref) and a_ref > 0.0) else np.nan
                else:
                    p_trail[slot] = price * (1.0 - trail_pct / 100.0) if np.isfinite(trail_pct) else np.nan
                p_tgt[slot] = price * (1.0 + tp / 100.0) if np.isfinite(tp) else np.nan
                p_hi[slot] = price
                p_at_open[slot] = True
                in_pos[s] = slot
                n_open += 1
            n_pend = 0

        # ---- 2) exits + 3) trailing raise -----------------------------------
        for q in range(M):
            if not p_active[q]:
                continue
            s = p_sym[q]
            if not has_bar[s, i]:
                continue
            o = open_[s, i]
            h = high[s, i]
            l = low[s, i]
            c = close[s, i]
            last_close[s] = c
            entered_today = p_eday[q] == i
            st = p_stop[q]
            tr = p_trail[q]
            has_st = np.isfinite(st)
            has_tr = np.isfinite(tr)
            eff = np.nan
            reason_stop = EXIT_STOP
            if has_st and has_tr:
                if tr > st:
                    eff = tr
                    reason_stop = EXIT_TRAIL
                else:
                    eff = st
            elif has_st:
                eff = st
            elif has_tr:
                eff = tr
                reason_stop = EXIT_TRAIL
            tg = p_tgt[q]
            px = np.nan
            reason = EXIT_NONE
            if not (entered_today and not p_at_open[q]):
                if np.isfinite(eff) and o <= eff and not entered_today:
                    px = o
                    reason = reason_stop
                elif np.isfinite(tg) and o >= tg and not entered_today:
                    px = o
                    reason = EXIT_TARGET
                elif np.isfinite(eff) and l <= eff:
                    px = eff
                    reason = reason_stop
                elif np.isfinite(tg) and h >= tg:
                    px = tg
                    reason = EXIT_TARGET
                elif np.isfinite(tb[s, i]) and c < tb[s, i]:
                    px = c
                    reason = EXIT_TREND
                elif max_hold > 0 and row[s, i] - row[s, p_eday[q]] >= max_hold:
                    px = c
                    reason = EXIT_TIME
            if reason != EXIT_NONE:
                sh = p_sh[q]
                ev = p_eval[q]
                xv = sh * px
                slip = slip_rate * (ev + xv)
                chg = chg_rate * (ev + xv)
                imp = 0.0
                if slippage_bps > 0.0:
                    a = adv[s, i]
                    if np.isfinite(a) and a > 0.0:
                        r = slippage_bps / 10000.0 * ((ev + xv) / 2.0) / a
                        if r > impact_cap:
                            r = impact_cap
                        imp = r * (ev + xv)
                cash += xv * (1.0 - cost_rate) - imp
                cash_g += xv
                t_sym[n_tr] = s
                t_eday[n_tr] = p_eday[q]
                t_xday[n_tr] = i
                t_epx[n_tr] = p_epx[q]
                t_xpx[n_tr] = px
                t_sh[n_tr] = sh
                t_pnl[n_tr] = (px - p_epx[q]) * sh
                t_slip[n_tr] = slip
                t_chg[n_tr] = chg
                t_imp[n_tr] = imp
                t_bars[n_tr] = row[s, i] - row[s, p_eday[q]]
                t_reason[n_tr] = reason
                if (px - p_epx[q]) * sh - slip - chg - imp > 0.0:
                    profit_today = True
                n_tr += 1
                p_active[q] = False
                in_pos[s] = -1
                exit_day[s] = i
                n_open -= 1
                continue
            if np.isfinite(trail_pct) and c > p_hi[q]:
                p_hi[q] = c
                nt = c * (1.0 - trail_pct / 100.0)
                if not np.isfinite(p_trail[q]) or nt > p_trail[q]:
                    p_trail[q] = nt
            elif np.isfinite(trail_atr_mult):
                # Chandelier: highest close since entry - mult x today's ATR,
                # ratchets up only, effective from the next bar.
                if c > p_hi[q]:
                    p_hi[q] = c
                a = atr[s, i]
                if np.isfinite(a) and a > 0.0:
                    nt = p_hi[q] - trail_atr_mult * a
                    if not np.isfinite(p_trail[q]) or nt > p_trail[q]:
                        p_trail[q] = nt

        # ---- 4) ranked entries ---------------------------------------------
        free = M - n_open
        if skip_profit_day and profit_today:
            free = 0   # no new buys chosen on a day a trade closed in profit
        if free > 0:
            nc = 0
            cand = np.empty(n_syms, dtype=np.int64)
            cs = np.empty(n_syms, dtype=np.float64)
            for s in range(n_syms):
                if entry_at_trigger:
                    # Orders for tomorrow: every stock with a live trigger.
                    if in_pos[s] >= 0 or i + 1 >= n_days or not np.isfinite(trig[s, i + 1]):
                        continue
                    if exit_day[s] >= 0 and i - exit_day[s] < cooldown:
                        continue
                elif in_pos[s] >= 0 or not has_bar[s, i] or not sig[s, i]:
                    continue
                elif exit_day[s] >= 0 and i - exit_day[s] < cooldown:
                    continue
                cand[nc] = s
                cs[nc] = -score[s, i]
                nc += 1
            if nc > 0:
                order = np.argsort(cs[:nc], kind="mergesort")  # stable: ties by ticker
                # equity now (after today's exits, marked at today's close)
                eq_now = cash
                for q in range(M):
                    if p_active[q]:
                        s2 = p_sym[q]
                        eq_now += p_sh[q] * (close[s2, i] if has_bar[s2, i] else last_close[s2])
                taken = 0
                for kk in range(nc):
                    if n_open + n_pend >= M:
                        break
                    s = cand[order[kk]]
                    if entry_at_trigger:
                        pend[n_pend] = s      # buy-stop for tomorrow
                        n_pend += 1
                        continue
                    if buy_limit > 0 and taken >= buy_limit:
                        break   # max new buys a day
                    if not entry_at_close:
                        if i + 1 < n_days:
                            pend[n_pend] = s
                            n_pend += 1
                            taken += 1
                        continue
                    price = close[s, i]
                    a_ref = atr[s, i]
                    if stop_box:
                        lvl = boxstop[s, i]
                        if box_atr_off > 0.0:
                            lvl = lvl - box_atr_off * a_ref if (np.isfinite(a_ref) and a_ref > 0.0) else np.nan
                        if not np.isfinite(lvl) or lvl <= 0.0 or lvl >= price:
                            continue
                        sp_eff = (price - lvl) / price * 100.0
                    elif np.isfinite(stop_atr_mult):
                        if not (np.isfinite(a_ref) and a_ref > 0.0) or price <= 0.0:
                            continue  # ATR stop needs an ATR value
                        sp_eff = stop_atr_mult * a_ref / price * 100.0
                        if sp_eff >= 100.0:
                            continue
                    else:
                        sp_eff = stop_pct
                    if cap_per_trade > 0.0:
                        notional = cap_per_trade
                    elif compound:
                        notional = eq_now / M
                    else:
                        notional = initial_capital / M
                    sh = _nb_shares(price, eq_now, cash, notional, sizing_risk, sp_eff,
                                    risk_mode, risk_amount, risk_per_trade_pct, is_indian, cost_rate)
                    if sh <= 0.0:
                        continue
                    if np.isfinite(tp) and tp < (2.0 * cost_rate * 100.0):
                        continue
                    val = sh * price
                    cash -= val * (1.0 + cost_rate)
                    cash_g -= val
                    slot = -1
                    for q in range(M):
                        if not p_active[q]:
                            slot = q
                            break
                    p_active[slot] = True
                    p_sym[slot] = s
                    p_eday[slot] = i
                    p_epx[slot] = price
                    p_sh[slot] = sh
                    p_eval[slot] = val
                    p_stop[slot] = price * (1.0 - sp_eff / 100.0) if np.isfinite(sp_eff) else np.nan
                    if np.isfinite(trail_atr_mult):
                        p_trail[slot] = price - trail_atr_mult * a_ref if (np.isfinite(a_ref) and a_ref > 0.0) else np.nan
                    else:
                        p_trail[slot] = price * (1.0 - trail_pct / 100.0) if np.isfinite(trail_pct) else np.nan
                    p_tgt[slot] = price * (1.0 + tp / 100.0) if np.isfinite(tp) else np.nan
                    p_hi[slot] = price
                    p_at_open[slot] = False
                    in_pos[s] = slot
                    last_close[s] = price
                    n_open += 1
                    taken += 1

        # ---- 5) mark to market ---------------------------------------------
        eq = cash
        eqg = cash_g
        for q in range(M):
            if p_active[q]:
                s = p_sym[q]
                px = close[s, i] if has_bar[s, i] else last_close[s]
                if not np.isfinite(px):
                    px = p_epx[q]
                eq += p_sh[q] * px
                eqg += p_sh[q] * px
        eq_out[i] = eq
        eqg_out[i] = eqg
        equity_prev = eq

    # open positions at the end: active, sym, entry_day, entry_px, shares,
    # entry_value, stop (max of stop/trail), target
    for q in range(M):
        pos_out[q, 0] = 1.0 if p_active[q] else 0.0
        pos_out[q, 1] = p_sym[q]
        pos_out[q, 2] = p_eday[q]
        pos_out[q, 3] = p_epx[q]
        pos_out[q, 4] = p_sh[q]
        pos_out[q, 5] = p_eval[q]
        st = p_stop[q]
        tr = p_trail[q]
        if np.isfinite(st) and np.isfinite(tr):
            pos_out[q, 6] = st if st > tr else tr
        elif np.isfinite(st):
            pos_out[q, 6] = st
        else:
            pos_out[q, 6] = tr
        pos_out[q, 7] = p_tgt[q]
    for s in range(n_syms):
        last_close_out[s] = last_close[s]
    return n_tr, cash, cash_g


def _atr_values(ind: pd.DataFrame, period: int) -> np.ndarray:
    """Wilder ATR in price units (same smoothing as scanner_base.atr)."""
    h = ind["high"].astype(float)
    l = ind["low"].astype(float)
    pc = ind["close"].astype(float).shift(1)
    tr = pd.concat([h - l, (h - pc).abs(), (l - pc).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1.0 / period, min_periods=period).mean().to_numpy(dtype=float)


def backtest_universe(
    market: str,
    scan: str,
    start_date: str,
    end_date: str,
    initial_capital: float = 500_000.0,
    stop_loss_pct: float = DEFAULT_STOP_LOSS_PCT,
    take_profit_pct: float | None = DEFAULT_TAKE_PROFIT_PCT,
    max_concurrent: int = DEFAULT_MAX_CONCURRENT,
    sizing_mode: str = DEFAULT_SIZING_MODE,
    risk_per_trade_pct: float | None = None,
    trailing_stop_pct: float | None = DEFAULT_TRAILING_STOP_PCT,
    trend_break_lookback: int = DEFAULT_TREND_BREAK_LOOKBACK,
    entry_at_close: bool = DEFAULT_ENTRY_AT_CLOSE,
    entry_at_trigger: bool = False,
    capital_per_trade: float | None = DEFAULT_CAPITAL_PER_TRADE,
    disable_stop_loss: bool = DEFAULT_DISABLE_STOP_LOSS,
    stop_loss_mode: str = DEFAULT_STOP_LOSS_MODE,
    stop_loss_value: float | None = DEFAULT_STOP_LOSS_VALUE,
    trailing_stop_mode: str = DEFAULT_TRAILING_STOP_MODE,
    stop_basis: str = DEFAULT_STOP_BASIS,
    stop_atr_mult: float | None = DEFAULT_STOP_ATR_MULT,
    stop_box_atr: float | None = 0.0,
    trailing_atr_mult: float | None = DEFAULT_TRAILING_ATR_MULT,
    atr_period: int = DEFAULT_ATR_PERIOD,
    slippage_pct: float = DEFAULT_SLIPPAGE_PCT,
    charges_pct: float = DEFAULT_CHARGES_PCT,
    slippage_bps: float = 0.0,
    reentry_cooldown_days: int = 3,
    max_hold_days: int = 0,
    buy_limit: int = 0,
    skip_profit_days: bool = False,
    universe_file: str | None = None,
    scan_params: dict | None = None,
    risk_amount: float | None = None,
    progress_cb: Callable | None = None,
    rank_by: str = "rs",
    compound: bool = False,
    market_indian: bool | None = None,
    check_splits: bool = False,
) -> dict:
    """Run an EOD backtest of `scan` over `market`'s universe.

    Parameters
    ----------
    market : str
        Market name (from data/markets.json or config.json).
    scan : str
        One of VCP, Blue sky, Multi-year base, IPO base, Donchian breakout.
    start_date, end_date : str
        Inclusive date range (YYYY-MM-DD).
    initial_capital : float
        Starting cash.
    stop_loss_pct : float
        Stop-loss as % below entry.
    take_profit_pct : float | None
        Profit target as % above entry (None = disabled).
    max_concurrent : int
        Max open positions at once.
    sizing_mode : str
        "equal_weight" or "risk_based".
    risk_per_trade_pct : float
        % of capital risked per trade (risk_based sizing).
    trailing_stop_pct : float | None
        Trailing stop as % below high-since-entry (None = use stop_loss_pct).
    trend_break_lookback : int
        Bars used for trend-break exit (close below N-day low).
    entry_at_trigger : bool
        Buy-stop entry at the scan's trigger (CAR + Darvas: last week's
        high). Each evening an order is placed for every stock whose trigger
        is live tomorrow, ranked by that day's score; tomorrow it fills if
        the high crosses the trigger, at the trigger or the open if it gaps
        above. Buy Limit caps fills a day; Skip Profit Days skips the orders
        on an evening a trade closed in profit. Overrides entry_at_close.
    entry_at_close : bool
        Enter at close of signal day (True) or next-bar open (False).
    capital_per_trade : float | None
        Fixed dollar amount used as target notional per position. When set
        (not None), overrides the default equal_weight (initial_capital /
        max_concurrent) and risk_based (capital / max_concurrent fallback)
        notional. Must be > 0 to take effect.
    disable_stop_loss : bool
        When True, no stop-loss exit (same as stop_loss_mode="none"). The
        trailing stop, trend-break and profit target still apply.
    stop_loss_mode : str
        "pct", "pct_capital", "amount" or "none". Every mode except "none"
        places the stop at stop_loss_pct % below entry. The mode only picks the
        risk for risk-based sizing: risk_per_trade_pct % of equity ("pct"),
        risk_amount % of equity ("pct_capital") or risk_amount rupees ("amount").
        With pct_capital/amount and a risk_amount > 0, sizing is risk based.
    stop_loss_value : float | None
        Stop-loss % ("pct" mode overrides stop_loss_pct with it).
    trailing_stop_mode : str
        "none", "pct" (trailing_stop_pct % below the highest close since entry)
        or "atr" (highest close since entry - trailing_atr_mult x ATR).
    stop_basis : str
        "pct" (stop at stop % below entry) or "atr" (stop = entry price -
        stop_atr_mult x ATR on the signal day). Ignored when there is no stop.
    stop_atr_mult, trailing_atr_mult : float
        ATR multiples for the ATR stop / ATR trail (defaults 2.0 / 3.0).
    atr_period : int
        ATR length, Wilder smoothing (default 14).
    slippage_pct : float
        Round-trip slippage percentage deducted from each trade's PnL
        (default 0.20 = 0.10% per leg). Set to 0 to disable.
    charges_pct : float
        Round-trip charges percentage (brokerage + exchange-type charges)
        deducted from each trade's PnL on top of slippage. Default 0.10.
        Set to 0 to disable.
    reentry_cooldown_days : int
        Minimum bars to wait before re-entering the same symbol after an exit.
        Default 3. Set to 0 to allow next-bar re-entry.
    max_hold_days : int
        Time exit: sell at the close once a trade has been held this many
        trading days (bars of that stock), if no other exit fired first.
        Default 0 = off.
    buy_limit : int
        Most new buys chosen on one day (best ranked first). Default 0 = no limit.
    universe_file : str | None
        Symbol list CSV in data/symbols to test instead of the market's own
        universe (e.g. "nifty100.csv"). The market still sets the candles'
        country and the benchmark. Default None = market universe.
    skip_profit_days : bool
        When True, no new buys are chosen on a day a trade closes in profit
        (after costs); the next day's signals are used as normal. Default False.
    rank_by : str
        How to rank signals when more fire than free slots: "rs" (highest
        relative strength first), "rvol" (highest volume vs 20-day average
        first), or "none" (universe order). Default "rs".
    compound : bool
        When True, size each position from current equity (equity /
        max_concurrent) instead of initial capital, so position size compounds
        as equity grows. Default False.
    progress_cb : callable | None
        Optional callback invoked periodically during the daily loop with
        (day_index, total_days, pct_phase) where pct_phase is the fraction
        of the backtest phase completed (0.0 to 1.0). Used by callers to
        report incremental progress instead of sitting at a fixed percent.

    Returns
    -------
    dict with keys: market, scan, start_date, end_date, initial_capital,
        metrics, trades (list[dict]), equity (list[dict]), benchmark (dict).
    """
    if scan not in SCAN_REGISTRY:
        raise ValueError(f"Unknown scan '{scan}'. Available: {list(SCAN_REGISTRY)}")

    start_ts = pd.Timestamp(start_date)
    end_ts = pd.Timestamp(end_date)
    if end_ts < start_ts:
        raise ValueError(f"end_date {end_date} is before start_date {start_date}")
    max_concurrent = max(1, int(max_concurrent))
    initial_capital = float(initial_capital)

    # --- Stop-loss ------------------------------------------------------------
    # Every mode except "none" places the stop at stop_pct % below entry. The
    # modes differ only in how risk-based sizing picks the rupee risk:
    #   "pct"          -> risk_per_trade_pct % of equity
    #   "pct_capital"  -> risk_amount % of equity   (UI "Percent Of Capital")
    #   "amount"       -> risk_amount rupees        (UI "Fixed Amount")
    # (The service passes the UI "Stoploss %" as both stop_loss_pct and
    # stop_loss_value.) A rupee distance below a per-share price, as the
    # numba port did, never fires, so it is not used.
    if stop_loss_mode == "none" or disable_stop_loss:
        stop_pct = None
    elif stop_loss_mode == "pct" and stop_loss_value is not None:
        stop_pct = float(stop_loss_value)
    elif stop_loss_pct is not None:
        stop_pct = float(stop_loss_pct)
    elif stop_loss_value is not None:
        stop_pct = float(stop_loss_value)
    else:
        stop_pct = DEFAULT_STOP_LOSS_PCT
    if stop_pct is not None and stop_pct <= 0:
        stop_pct = None

    if stop_loss_mode == "pct_capital":
        risk_mode = RISK_PCT_CAP
    elif stop_loss_mode == "amount":
        risk_mode = RISK_AMOUNT
    else:
        risk_mode = RISK_PCT
    # A risk value with "Percent Of Capital" / "Fixed Amount" means "size each
    # trade so hitting the stop loses that much" -> risk-based sizing.
    if risk_mode != RISK_PCT and risk_amount and float(risk_amount) > 0 and stop_pct:
        sizing_mode = "risk_based"
    rpt = float(risk_per_trade_pct) if risk_per_trade_pct else DEFAULT_RISK_PER_TRADE_PCT_FALLBACK

    # ATR stop: same on/off switch as the % stop (mode "none" = no stop).
    stop_atr = None
    if stop_basis == "atr" and stop_loss_mode != "none" and not disable_stop_loss:
        stop_atr = float(stop_atr_mult) if stop_atr_mult else DEFAULT_STOP_ATR_MULT
        if stop_atr <= 0:
            stop_atr = None
        stop_pct = None   # per-trade stop % comes from ATR inside the loop
        # risk-based sizing still applies: stop distance = mult x ATR
        if risk_mode != RISK_PCT and risk_amount and float(risk_amount) > 0 and stop_atr:
            sizing_mode = "risk_based"

    # Box low stop (Follow The Leaders): stop = the signal's box low minus
    # stop_box_atr x ATR (0 = at the box low). Per trade, like the ATR stop.
    stop_box = stop_basis == "box" and stop_loss_mode != "none" and not disable_stop_loss
    box_atr_off = max(0.0, float(stop_box_atr or 0.0)) if stop_box else 0.0
    if stop_box:
        stop_pct = None
        stop_atr = None
        if risk_mode != RISK_PCT and risk_amount and float(risk_amount) > 0:
            sizing_mode = "risk_based"

    trail_pct = None
    trail_atr = None
    if trailing_stop_mode == "pct":
        trail_pct = float(trailing_stop_pct) if trailing_stop_pct else (stop_pct or DEFAULT_STOP_LOSS_PCT)
        if trail_pct <= 0:
            trail_pct = None
    elif trailing_stop_mode == "atr":
        trail_atr = float(trailing_atr_mult) if trailing_atr_mult else DEFAULT_TRAILING_ATR_MULT
        if trail_atr <= 0:
            trail_atr = None
    atr_period = max(1, int(atr_period or DEFAULT_ATR_PERIOD))
    need_atr = stop_atr is not None or trail_atr is not None or box_atr_off > 0

    tp = float(take_profit_pct) if take_profit_pct else None
    if tp is not None and tp <= 0:
        tp = None

    slippage_pct = float(slippage_pct or 0.0)
    charges_pct = float(charges_pct or 0.0)
    slippage_bps = float(slippage_bps or 0.0)
    cost_rate = (slippage_pct + charges_pct) / 100.0 / 2.0   # per leg
    slip_rate = slippage_pct / 100.0 / 2.0
    chg_rate = charges_pct / 100.0 / 2.0
    impact_cap = DEFAULT_SLIPPAGE_IMPACT_CAP_PCT / 100.0
    is_indian = market_indian if market_indian is not None else _is_indian_market(market)
    trend_break_lookback = int(trend_break_lookback or 0)

    # --- Data -------------------------------------------------------------------
    if universe_file:
        full_candles = _load_market_candles(market, start_date, end_date,
                                            check_splits=check_splits,
                                            universe_file=universe_file)
    else:
        full_candles = _load_market_candles(market, start_date, end_date,
                                            check_splits=check_splits)
    if not full_candles:
        return _empty_result(market, scan, start_date, end_date, initial_capital,
                             reason="no candle data for market in range")
    benchmark_full = _load_benchmark_full(market, universe_file)
    benchmark = _load_benchmark(market, start_date, end_date, universe_file)

    all_dates: set = set()
    for df in full_candles.values():
        idx = df.index
        all_dates.update(idx[(idx >= start_ts) & (idx <= end_ts)].tolist())
    calendar = pd.DatetimeIndex(sorted(all_dates))
    if len(calendar) == 0:
        return _empty_result(market, scan, start_date, end_date, initial_capital,
                             reason="no trading days in range")
    n_days = len(calendar)

    reg_defaults = SCAN_REGISTRY[scan]["defaults"]
    params = {**reg_defaults, **(scan_params or {})}
    ikeys = tuple((k, params.get(k)) for k in _INDICATOR_PARAM_KEYS.get(scan, ()))
    if scan == "Follow The Leaders" and benchmark_full is not None and len(benchmark_full):
        # The index-low anchor and RS divergence read the benchmark.
        ikeys = ikeys + (("_bench", len(benchmark_full), str(benchmark_full.index[-1])),)
    rs_lookback = int(params.get("rs_lookback", reg_defaults["rs_lookback"]))

    sym_list = sorted(full_candles.keys())
    n_syms = len(sym_list)
    O = np.full((n_syms, n_days), np.nan)
    H = np.full((n_syms, n_days), np.nan)
    L = np.full((n_syms, n_days), np.nan)
    C = np.full((n_syms, n_days), np.nan)
    HB = np.zeros((n_syms, n_days), dtype=np.bool_)
    SIG = np.zeros((n_syms, n_days), dtype=np.bool_)
    SCORE = np.zeros((n_syms, n_days))
    TB = np.full((n_syms, n_days), np.nan)
    ADV = np.full((n_syms, n_days), np.nan)
    ROW = np.zeros((n_syms, n_days), dtype=np.int64)
    PREV0 = np.full(n_syms, np.nan)
    ATR = np.full((n_syms, n_days), np.nan)
    TRIG = np.full((n_syms, n_days), np.nan)
    BOXSTOP = np.full((n_syms, n_days), np.nan)
    if entry_at_trigger:
        entry_at_close = False

    ftl_ranks = None
    if scan == "Follow The Leaders":
        from follow_leaders import rs_rank_panel  # type: ignore[import-not-found]
        ftl_ranks = rs_rank_panel({t: d["Close"] for t, d in full_candles.items()},
                                  int(params.get("lead_days", 126)), benchmark_full, params)

    for si, ticker in enumerate(sym_list):
        full_df = full_candles[ticker]
        fp = (len(full_df), str(full_df.index[0]), str(full_df.index[-1]),
              float(full_df["Close"].iloc[-1]))
        cache_key = (ticker, scan, ikeys, fp)
        base = _INDICATOR_CACHE.get(cache_key)
        if base is None:
            base = _indicator_frame(full_df, scan, params,
                                    benchmark_full if scan == "Follow The Leaders" else None)
            with _INDICATOR_CACHE_LOCK:
                if len(_INDICATOR_CACHE) >= _INDICATOR_CACHE_MAX:
                    _INDICATOR_CACHE.clear()
                _INDICATOR_CACHE[cache_key] = base
        ind = base.copy()
        # Indicators, RS, trend-break and rvol all use FULL history (warm-up),
        # then everything is aligned to the backtest calendar.
        ind["rs_pct"] = _fill_rs(ind, full_df["Close"], benchmark_full, rs_lookback)
        if scan == "Follow The Leaders":
            rr = (ftl_ranks[ticker].reindex(ind.index).to_numpy(dtype=float)
                  if ftl_ranks is not None and ticker in ftl_ranks.columns else None)
            _ftl_finish(ind, params, rr)
        sig_full = _signal_series(scan, ind, params)
        vol = ind["volume"]
        rvol = (vol / vol.rolling(20, min_periods=20).mean().where(lambda x: x > 0)).to_numpy(dtype=float)
        if trend_break_lookback > 0:
            tb_full = ind["low"].rolling(trend_break_lookback, min_periods=trend_break_lookback) \
                .min().shift(1).to_numpy(dtype=float)
        adv_full = (ind["close"] * ind["volume"]).rolling(20, min_periods=1).mean().to_numpy(dtype=float)
        if need_atr:
            atr_full = _atr_values(ind, atr_period)

        pos = ind.index.get_indexer(calendar)       # row in the symbol's frame, -1 = no bar
        ok = pos >= 0
        p = pos[ok]
        O[si, ok] = ind["open"].to_numpy(dtype=float)[p]
        H[si, ok] = ind["high"].to_numpy(dtype=float)[p]
        L[si, ok] = ind["low"].to_numpy(dtype=float)[p]
        C[si, ok] = ind["close"].to_numpy(dtype=float)[p]
        HB[si, ok] = True
        SIG[si, ok] = sig_full[p]
        if entry_at_trigger:
            tcol = "live_trigger" if "live_trigger" in ind.columns else "car_live_trigger"
            if tcol not in ind.columns:
                raise ValueError("Entry 'At trigger' needs a scan with a trigger (CAR + Darvas, Follow The Leaders).")
            TRIG[si, ok] = ind[tcol].to_numpy(dtype=float)[p]
        if stop_box:
            if "box_stop" not in ind.columns:
                raise ValueError("Stop type 'Box low' needs the Follow The Leaders scan.")
            BOXSTOP[si, ok] = ind["box_stop"].to_numpy(dtype=float)[p]
        if rank_by == "rs":
            sc = ind["rs_pct"].to_numpy(dtype=float)[p]
        elif rank_by == "rvol":
            sc = rvol[p]
        else:
            sc = np.zeros(len(p))
        SCORE[si, ok] = np.where(np.isfinite(sc), sc, -np.inf)
        if trend_break_lookback > 0:
            TB[si, ok] = tb_full[p]
        ADV[si, ok] = adv_full[p]
        if need_atr:
            ATR[si, ok] = atr_full[p]
        ROW[si, ok] = p
        k0 = int(ind.index.searchsorted(calendar[0])) - 1
        if k0 >= 0:
            PREV0[si] = float(ind["close"].iloc[k0])

    max_trades = n_days * max_concurrent + max_concurrent
    t_sym = np.zeros(max_trades, dtype=np.int64)
    t_eday = np.zeros(max_trades, dtype=np.int64)
    t_xday = np.zeros(max_trades, dtype=np.int64)
    t_epx = np.zeros(max_trades)
    t_xpx = np.zeros(max_trades)
    t_sh = np.zeros(max_trades)
    t_pnl = np.zeros(max_trades)
    t_slip = np.zeros(max_trades)
    t_chg = np.zeros(max_trades)
    t_imp = np.zeros(max_trades)
    t_bars = np.zeros(max_trades, dtype=np.int64)
    t_reason = np.zeros(max_trades, dtype=np.int64)
    eq_out = np.zeros(n_days)
    eqg_out = np.zeros(n_days)
    pos_out = np.zeros((max_concurrent, 8))
    last_close_out = np.zeros(n_syms)

    if progress_cb is not None:
        progress_cb(0, n_days, 0.0)

    cap = float(capital_per_trade) if capital_per_trade and capital_per_trade > 0 else -1.0
    n_tr, cash, cash_g = _nb_day_loop(
        O, H, L, C, HB, SIG, SCORE, TB, ADV, ROW, PREV0, ATR,
        TRIG, bool(entry_at_trigger), BOXSTOP, bool(stop_box), float(box_atr_off),
        initial_capital, max_concurrent, bool(compound),
        stop_pct if stop_pct else np.nan, trail_pct if trail_pct else np.nan, tp if tp else np.nan,
        stop_atr if stop_atr else np.nan, trail_atr if trail_atr else np.nan,
        bool(entry_at_close), int(reentry_cooldown_days or 0), int(max_hold_days or 0),
        int(buy_limit or 0), bool(skip_profit_days),
        cost_rate, slip_rate, chg_rate, slippage_bps, impact_cap,
        sizing_mode == "risk_based", risk_mode,
        float(risk_amount) if risk_amount else np.nan, rpt, cap,
        bool(is_indian),
        t_sym, t_eday, t_xday, t_epx, t_xpx, t_sh, t_pnl, t_slip, t_chg, t_imp,
        t_bars, t_reason, eq_out, eqg_out, pos_out, last_close_out,
    )

    if progress_cb is not None:
        progress_cb(n_days - 1, n_days, 1.0)

    # --- Trades -------------------------------------------------------------------
    trades = []
    for n in range(n_tr):
        ticker = sym_list[int(t_sym[n])]
        ed, xd = calendar[int(t_eday[n])], calendar[int(t_xday[n])]
        epx, xpx, sh = float(t_epx[n]), float(t_xpx[n]), float(t_sh[n])
        pnl, slip, chg, imp = float(t_pnl[n]), float(t_slip[n]), float(t_chg[n]), float(t_imp[n])
        net = pnl - slip - chg - imp
        trades.append({
            "ticker": ticker,
            "scan": scan,
            "entry_date": str(ed.date()),
            "entry_price": round(epx, 4),
            "exit_date": str(xd.date()),
            "exit_price": round(xpx, 4),
            "exit_reason": _EXIT_REASON_NAMES.get(int(t_reason[n]), ""),
            "shares": round(sh, 4),
            "pnl": round(pnl, 4),
            "slippage_cost": round(slip, 4),
            "charges_cost": round(chg, 4),
            "impact_cost": round(imp, 4),
            "slippage_pnl": round(net, 4),
            "return_pct": round((xpx / epx - 1.0) * 100.0, 4),
            "slippage_return_pct": round(net / (epx * sh) * 100.0, 4),
            "bars_held": int(t_bars[n]),
            "days_held": int((xd - ed).days),
        })

    # --- Equity curves ----------------------------------------------------------
    def _curve(arr):
        peak = np.maximum.accumulate(np.maximum(arr, initial_capital))
        dd = np.where(peak > 0, (peak - arr) / peak * 100.0, 0.0)
        return [{"date": str(d.date()), "equity": round(float(e), 4), "drawdown": round(float(x), 4)}
                for d, e, x in zip(calendar, arr, dd)]
    equity_curve = _curve(eq_out)
    equity_curve_gross = _curve(eqg_out)

    # --- Open positions (not force-closed; marked at the last close in range) ---
    last_day = calendar[-1]
    open_positions = []
    open_entry_value = 0.0
    for q in range(max_concurrent):
        if pos_out[q, 0] < 0.5:
            continue
        si = int(pos_out[q, 1])
        ticker = sym_list[si]
        eday = int(pos_out[q, 2])
        epx, sh, ev = float(pos_out[q, 3]), float(pos_out[q, 4]), float(pos_out[q, 5])
        lc = float(last_close_out[si])
        if not np.isfinite(lc):
            lc = epx
        open_entry_value += ev
        row_last = int(ROW[si, :][HB[si, :]].max()) if HB[si, :].any() else int(ROW[si, eday])
        stop_v, tgt_v = float(pos_out[q, 6]), float(pos_out[q, 7])
        open_positions.append({
            "ticker": ticker,
            "entry_date": str(calendar[eday].date()),
            "entry_price": round(epx, 4),
            "shares": round(sh, 4),
            "current_price": round(lc, 4),
            "current_value": round(sh * lc, 4),
            "unrealized_pnl": round(sh * lc - ev, 4),
            "unrealized_pnl_pct": round((lc / epx - 1.0) * 100.0, 4),
            "bars_held": int(row_last - ROW[si, eday]),
            "stop_price": round(stop_v, 4) if np.isfinite(stop_v) else None,
            "target_price": round(tgt_v, 4) if np.isfinite(tgt_v) else None,
        })

    final_capital = float(eq_out[-1])
    final_capital_gross = float(eqg_out[-1])
    final_capital_realized = float(cash) + open_entry_value * (1.0 + cost_rate)

    trades_net = [{**t, "pnl": t["slippage_pnl"], "return_pct": t["slippage_return_pct"]} for t in trades]
    metrics = _compute_metrics(trades_net, equity_curve, initial_capital, final_capital,
                               calendar[0], last_day)
    metrics_gross = _compute_metrics(trades, equity_curve_gross, initial_capital,
                                     final_capital_gross, calendar[0], last_day)

    benchmark_ret = None
    benchmark_series = None
    if benchmark is not None:
        b = benchmark.loc[calendar[0]:last_day].dropna()
        if len(b) >= 2 and float(b.iloc[0]) > 0:
            b0 = float(b.iloc[0])
            benchmark_ret = (float(b.iloc[-1]) / b0 - 1.0) * 100.0
            benchmark_series = [{"date": str(pd.Timestamp(d).date()),
                                 "value": round(initial_capital * float(v) / b0, 2)}
                                for d, v in b.items()]
    for m in (metrics, metrics_gross):
        m["benchmark_return_pct"] = benchmark_ret
        m["open_positions"] = len(open_positions)

    return {
        "market": market,
        "scan": scan,
        "start_date": start_date,
        "end_date": end_date,
        "actual_start_date": str(calendar[0].date()),
        "actual_end_date": str(last_day.date()),
        "initial_capital": round(initial_capital, 4),
        "final_capital": round(final_capital, 4),
        "final_capital_realized": round(final_capital_realized, 4),
        "effective_stop_loss_pct": stop_pct,
        "effective_trailing_stop_pct": trail_pct,
        "stop_basis": "box" if stop_box else ("atr" if stop_atr else ("pct" if stop_pct else "none")),
        "effective_stop_box_atr": box_atr_off if stop_box else None,
        "effective_stop_atr_mult": stop_atr,
        "trailing_stop_mode": trailing_stop_mode if (trail_pct or trail_atr) else "none",
        "effective_trailing_atr_mult": trail_atr,
        "atr_period": atr_period,
        "entry_at_close": bool(entry_at_close),
        "entry_at_trigger": bool(entry_at_trigger),
        "rank_by": rank_by,
        "open_positions": open_positions,
        "metrics": metrics,
        "final_capital_gross": round(final_capital_gross, 4),
        "metrics_gross": metrics_gross,
        "slippage_pct": slippage_pct,
        "charges_pct": charges_pct,
        "slippage_bps": slippage_bps,
        "trades": trades,
        "equity": equity_curve,
        "equity_gross": equity_curve_gross,
        "benchmark": {
            "symbol": _benchmark_for_market(market, universe_file),
            "return_pct": benchmark_ret,
            "series": benchmark_series,
        },
    }


def _empty_result(market, scan, start_date, end_date, initial_capital, reason):
    return {
        "market": market,
        "scan": scan,
        "start_date": start_date,
        "end_date": end_date,
        "initial_capital": round(initial_capital, 4),
        "final_capital": round(initial_capital, 4),
        "error": reason,
        "metrics": {
            "total_return_pct": 0.0, "cagr_pct": 0.0, "max_drawdown_pct": 0.0,
            "sharpe": 0.0, "win_rate_pct": 0.0, "avg_win_pct": 0.0,
            "avg_loss_pct": 0.0, "profit_factor": 0.0, "num_trades": 0,
            "turnover": 0.0, "avg_holding_period_days": 0.0,
            "benchmark_return_pct": None,
        },
        "metrics_gross": None,
        "slippage_pct": 0.0,
        "charges_pct": 0.0,
        "slippage_bps": 0.0,
        "trades": [],
        "open_positions": [],
        "equity": [],
        "equity_gross": None,
        "benchmark": {"symbol": _benchmark_for_market(market), "return_pct": None, "series": None},
    }


def _compute_metrics(trades, equity_curve, initial_capital, final_capital,
                     start_ts, end_ts) -> dict:
    trades_df = pd.DataFrame(trades) if trades else pd.DataFrame()
    num_trades = len(trades_df)

    total_return_pct = ((final_capital / initial_capital - 1.0) * 100.0) if initial_capital > 0 else 0.0

    # CAGR — use the actual data range from the equity curve (first to last
    # trading day with data), not the requested range. The 10y data cutoff can
    # truncate history before the requested start date, which would otherwise
    # understate CAGR by dividing by too many years.
    if equity_curve:
        eq_start = pd.Timestamp(equity_curve[0]["date"])
        eq_end = pd.Timestamp(equity_curve[-1]["date"])
        years = (eq_end - eq_start).days / 365.25
    else:
        years = (end_ts - start_ts).days / 365.25
    if years > 0 and final_capital > 0 and initial_capital > 0:
        cagr_pct = ((final_capital / initial_capital) ** (1.0 / years) - 1.0) * 100.0
    else:
        cagr_pct = 0.0

    # Max drawdown + Sharpe from equity curve.
    max_drawdown_pct = 0.0
    sharpe = 0.0
    if equity_curve:
        eq = pd.Series([e["equity"] for e in equity_curve])
        running_max = eq.cummax()
        dd = (running_max - eq) / running_max * 100.0
        max_drawdown_pct = float(dd.max()) if len(dd) else 0.0
        daily_ret = eq.pct_change().dropna()
        if len(daily_ret) > 1 and daily_ret.std() > 0:
            sharpe = float(daily_ret.mean() / daily_ret.std() * math.sqrt(252))

    win_rate_pct = 0.0
    avg_win_pct = 0.0
    avg_loss_pct = 0.0
    profit_factor = 0.0
    gross_gain = 0.0
    gross_loss = 0.0
    if num_trades:
        winning = trades_df[trades_df["pnl"] > 0]
        losing = trades_df[trades_df["pnl"] <= 0]
        win_rate_pct = float(len(winning) / num_trades * 100.0)
        avg_win_pct = float(winning["return_pct"].mean()) if len(winning) else 0.0
        avg_loss_pct = float(losing["return_pct"].mean()) if len(losing) else 0.0
        gross_gain = float(winning["pnl"].sum()) if len(winning) else 0.0
        gross_loss = abs(float(losing["pnl"].sum())) if len(losing) else 0.0
        profit_factor = (gross_gain / gross_loss) if gross_loss > 0 else (float("inf") if gross_gain > 0 else 0.0)
        if profit_factor == float("inf"):
            profit_factor = 999.0

    avg_holding_period = float(trades_df["bars_held"].mean()) if num_trades else 0.0
    avg_holding_period_bars = float(trades_df["bars_held"].mean()) if num_trades else 0.0

    # Turnover: total exit notional / average equity.
    turnover = 0.0
    if num_trades and equity_curve:
        exit_notional = float((trades_df["exit_price"] * trades_df["shares"]).sum())
        avg_equity = float(pd.Series([e["equity"] for e in equity_curve]).mean())
        turnover = (exit_notional / avg_equity * 100.0) if avg_equity > 0 else 0.0

    return {
        "total_return_pct": round(total_return_pct, 4),
        "cagr_pct": round(cagr_pct, 4),
        "max_drawdown_pct": round(max_drawdown_pct, 4),
        "sharpe": round(sharpe, 4),
        "win_rate_pct": round(win_rate_pct, 4),
        "avg_win_pct": round(avg_win_pct, 4),
        "avg_loss_pct": round(avg_loss_pct, 4),
        "profit_factor": round(profit_factor, 4),
        "num_trades": int(num_trades),
        "turnover": round(turnover, 4),
        "avg_holding_period_days": round(avg_holding_period, 4),
        "avg_holding_period_bars": round(avg_holding_period_bars, 4),
    }


# ---------------------------------------------------------------------------
# Result persistence (atomic JSON) + CLI
# ---------------------------------------------------------------------------
def _json_safe(obj):
    """Recursively sanitize a JSON-serializable object: NaN/Inf floats -> None."""
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    return obj


def save_result(result: dict, out_dir: str | Path, job_id: str | None = None) -> Path:
    """Atomically write the backtest result JSON to out_dir. Returns the path."""
    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    fname = f"{job_id}.json" if job_id else "backtest_result.json"
    target = out_path / fname
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(json.dumps(_json_safe(result), indent=2, allow_nan=False), encoding="utf-8")
    os.replace(tmp, target)
    return target


def _trades_to_records(trades):
    return trades  # already list of dicts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run an EOD backtest of a Stock Patterns scan over local candle data.")
    parser.add_argument("--market", required=True, help='Market name (e.g. "NSE Stocks", "US Stocks")')
    parser.add_argument("--scan", required=True,
                        help=f"Scan name: {', '.join(SCAN_REGISTRY)}")
    parser.add_argument("--start", required=True, help="Start date YYYY-MM-DD")
    parser.add_argument("--end", required=True, help="End date YYYY-MM-DD")
    parser.add_argument("--capital", type=float, default=500_000.0,
                        help="Initial capital (default: 100000)")
    parser.add_argument("--stop-loss", type=float, default=DEFAULT_STOP_LOSS_PCT,
                        help="Stop-loss %% below entry (default: 8)")
    parser.add_argument("--stop-loss-mode", default=DEFAULT_STOP_LOSS_MODE,
                        choices=["pct", "amount", "pct_capital", "none"],
                        help="Stop-loss mode: pct / amount / pct_capital / none (default: pct)")
    parser.add_argument("--stop-loss-value", type=float, default=DEFAULT_STOP_LOSS_VALUE,
                        help="Stop-loss value: %% for pct mode, rupee amount for amount mode")
    parser.add_argument("--take-profit", type=float, default=DEFAULT_TAKE_PROFIT_PCT,
                        help="Profit target %% above entry (default: disabled)")
    parser.add_argument("--max-concurrent", type=int, default=DEFAULT_MAX_CONCURRENT,
                        help="Max concurrent positions (default: 5)")
    parser.add_argument("--sizing", default=DEFAULT_SIZING_MODE,
                        choices=["equal_weight", "risk_based"],
                        help="Position sizing mode (default: equal_weight)")
    parser.add_argument("--risk-per-trade", type=float, default=None,
                        help="%% of capital risked per trade (risk_based; required when sizing=risk_based)")
    parser.add_argument("--risk-amount", type=float, default=None,
                        help="Fixed rupee risk per trade (amount mode; default: risk_per_trade %% of capital)")
    parser.add_argument("--trailing-stop", type=float, default=DEFAULT_TRAILING_STOP_PCT,
                        help="Trailing stop %% below high-since-entry (default: = stop-loss)")
    parser.add_argument("--trailing-stop-mode", default=DEFAULT_TRAILING_STOP_MODE,
                        choices=["none", "pct", "atr"],
                        help="Trailing-stop mode: none / pct / atr (default: none)")
    parser.add_argument("--trailing-atr-mult", type=float, default=DEFAULT_TRAILING_ATR_MULT,
                        help="ATR multiple for --trailing-stop-mode atr (default: 3.0)")
    parser.add_argument("--stop-box-atr", type=float, default=0.0,
                        help="ATRs below the box low for --stop-basis box (default 0)")
    parser.add_argument("--stop-basis", default=DEFAULT_STOP_BASIS, choices=["pct", "atr", "box"],
                        help="Stop placement: pct (stop %% below entry) or atr (default: pct)")
    parser.add_argument("--stop-atr-mult", type=float, default=DEFAULT_STOP_ATR_MULT,
                        help="ATR multiple for --stop-basis atr (default: 2.0)")
    parser.add_argument("--atr-period", type=int, default=DEFAULT_ATR_PERIOD,
                        help="ATR period, Wilder smoothing (default: 14)")
    parser.add_argument("--slippage", type=float, default=DEFAULT_SLIPPAGE_PCT,
                        help="Round-trip slippage %% deducted per trade (default: 0.20)")
    parser.add_argument("--charges", type=float, default=DEFAULT_CHARGES_PCT,
                        help="Round-trip charges %% deducted per trade on top of slippage (default: 0.10)")
    parser.add_argument("--slippage-bps", type=float, default=DEFAULT_SLIPPAGE_BPS,
                        help="Market-impact slippage in bps per trade (default: 0 = off). "
                             "Charges slippage_bps * (notional / adv_dollar_volume) per leg.")
    parser.add_argument("--check-splits", action="store_true", default=False,
                        help="Check local candles for splits against fresh yfinance data "
                             "and rescale if needed (default: off).")
    parser.add_argument("--capital-per-trade", type=float, default=DEFAULT_CAPITAL_PER_TRADE,
                        help="Fixed $ per trade; overrides initial_capital / max_concurrent (default: None)")
    parser.add_argument("--disable-stop-loss", action="store_true", default=DEFAULT_DISABLE_STOP_LOSS,
                        help="Disable stop-loss / trailing / trend-break; hold until profit target or end of history (default: False)")
    parser.add_argument("--trend-break-lookback", type=int, default=DEFAULT_TREND_BREAK_LOOKBACK,
                        help="Trend-break exit lookback in bars (default: 20)")
    parser.add_argument("--max-hold-days", type=int, default=0,
                        help="Sell at the close after N trading days held (default: 0 = off)")
    parser.add_argument("--entry-at-trigger", action="store_true",
                        help="Buy-stop entry at the scan trigger (CAR + Darvas)")
    parser.add_argument("--universe", default=None,
                        help="Symbol list CSV in data/symbols to test instead of the market universe")
    parser.add_argument("--buy-limit", type=int, default=0,
                        help="Most new buys a day (default: 0 = no limit)")
    parser.add_argument("--skip-profit-days", action="store_true",
                        help="No new buys on a day a trade closes in profit")
    parser.add_argument("--entry-at-close", action="store_true", default=DEFAULT_ENTRY_AT_CLOSE,
                        help="Enter at close of signal day (default: next-bar open)")
    parser.add_argument("--entry-at-open", action="store_true",
                        help="Enter at next-bar open (the default)")
    parser.add_argument("--out", default=None,
                        help="Output directory for result JSON (default: data/backtests)")
    parser.add_argument("--job-id", default=None, help="Job id for output filename")
    args = parser.parse_args(argv)

    entry_at_close = args.entry_at_close and not args.entry_at_open

    result = backtest_universe(
        market=args.market,
        scan=args.scan,
        start_date=args.start,
        end_date=args.end,
        initial_capital=args.capital,
        stop_loss_pct=args.stop_loss,
        take_profit_pct=args.take_profit,
        max_concurrent=args.max_concurrent,
        sizing_mode=args.sizing,
        risk_per_trade_pct=args.risk_per_trade,
        risk_amount=args.risk_amount,
        trailing_stop_pct=args.trailing_stop,
        capital_per_trade=args.capital_per_trade,
        trend_break_lookback=args.trend_break_lookback,
        max_hold_days=args.max_hold_days,
        buy_limit=args.buy_limit,
        universe_file=args.universe,
        entry_at_trigger=args.entry_at_trigger,
        skip_profit_days=args.skip_profit_days,
        entry_at_close=entry_at_close,
        disable_stop_loss=args.disable_stop_loss,
        stop_loss_mode=args.stop_loss_mode,
        stop_loss_value=args.stop_loss_value,
        trailing_stop_mode=args.trailing_stop_mode,
        trailing_atr_mult=args.trailing_atr_mult,
        stop_basis=args.stop_basis,
        stop_atr_mult=args.stop_atr_mult,
        stop_box_atr=args.stop_box_atr,
        atr_period=args.atr_period,
        slippage_pct=args.slippage,
        charges_pct=args.charges,
        slippage_bps=args.slippage_bps,
        check_splits=args.check_splits,
    )

    out_dir = args.out or str(DATA_DIR / "backtests")
    saved = save_result(result, out_dir, job_id=args.job_id)

    m = result["metrics"]
    print("\n=== Backtest result ===")
    print(f"Market : {result['market']}")
    print(f"Scan   : {result['scan']}")
    print(f"Range  : {result['start_date']} -> {result['end_date']}")
    print(f"Capital: {result['initial_capital']} -> {result.get('final_capital')}")
    print(f"Trades : {m['num_trades']}  Win rate: {m['win_rate_pct']}%")
    print(f"Return : {m['total_return_pct']}%  CAGR: {m['cagr_pct']}%")
    print(f"Max DD : {m['max_drawdown_pct']}%  Sharpe: {m['sharpe']}")
    print(f"Profit factor: {m['profit_factor']}  Avg hold: {m['avg_holding_period_days']} days")
    print(f"Benchmark return: {m['benchmark_return_pct']}%")
    print(f"Saved: {saved}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
