"""
momentum_scanner.py
-------------------

Monthly momentum scanner for the Patterns dashboard.

Composite momentum score (adapted from your Trade_with_Fyers scanner):
    1M Momentum        5%  (short-term confirmation)
    3M Momentum       20%  (quarterly earnings drift)
    6M Momentum       25%  (medium-term structural trend)
    12M Momentum      20%  (long-term institutional momentum)
    Risk Adjusted     10%  (Sharpe & Sortino)
    Trend Quality     10%  (linear slope * R² & ADX)
    Consistency        4%  (positive trading days)
    Drawdown           4%  (capital preservation)
    Volume             2%  (volume expansion)
    TOTAL             100%

Trend qualification gate:
    Price > EMA50 AND Price > EMA200 AND EMA50 > EMA200
    (stocks in a primary downtrend are excluded from Top-N selection)

Rebalance rules:
    Hold while rank <= exit_rank (default 15)
    Sell if rank > exit_rank
    Fill to Top-N (default 10) from next-best qualified stocks

Input:
    Local daily candles from data/candles/<ticker>.csv
    Universe from data/config.json + data/symbols/<market>.csv

Output:
    data/momentum/<market>.json   (ranked list + rebalance actions)
    data/momentum/<market>.csv    (full ranking)

Usage:
    python scanners/momentum_scanner.py "Indian Stocks"     # full market universe
    python scanners/momentum_scanner.py "US Stocks"         # full market universe
    python scanners/momentum_scanner.py "Indian ETFs" --top-n 10 --exit-rank 15 --list nifty50   # with filters + symbol list
    python scanners/momentum_scanner.py "Indian Stocks" --sector   # with sector performance tilt
"""

from __future__ import annotations

import json
import os
import sys
from datetime import date
from typing import Any

import numpy as np
import pandas as pd
import pandas_ta_classic as ta
from scipy.stats import linregress

from scanner_base import (  # type: ignore[import-not-found]
    DATA_DIR,
    SCANNER_LISTS_PATH,
    atomic_write_csv,
    atomic_write_json,
    download_ticker_candles,
    load_config,
    load_markets,
    load_symbol_list,
    load_universe,
    load_local_candles,
    normalize_close_series,
    quarantine_rows,
    validate_dataframe,
    _is_indian_market,
    _benchmark_for_market,
)
from sector_performance import (  # type: ignore[import-not-found]  # noqa: E402
    get_sector_performance_map,
    get_stock_to_sector_map,
    compute_sector_tilt,
)

# ---------------------------------------------------------------------------
# Configuration (env-overridable)
# ---------------------------------------------------------------------------
TOP_N = int(os.environ.get("MOMENTUM_TOP_N", "10"))
EXIT_RANK = int(os.environ.get("MOMENTUM_EXIT_RANK", "15"))
DATA_PERIOD = os.environ.get("MOMENTUM_DATA_PERIOD", "14mo")
RISK_FREE_RATE = float(os.environ.get("MOMENTUM_RISK_FREE", "0.065"))
TRADING_DAYS = 252

STATE_DIR = DATA_DIR / "momentum"


def _default_market() -> str:
    """First India market from Settings -> Universe Config, with fallback."""
    try:
        for m in load_markets():
            if str(m.get("country", "")).strip().lower() == "india":
                return m.get("name", "Indian Stocks")
    except Exception:
        pass
    return "Indian Stocks"


def _market_benchmark(market: str):
    """Return the (benchmark, nifty) tickers for the market.

    Benchmark is resolved from data/benchmark.json (keyed by market name),
    falling back to a country-based default (^NSEI for India, ^GSPC for US)
    via scanner_base._benchmark_for_market. Nifty is ^NSEI for Indian markets
    and ^GSPC otherwise — driven by the configured country, not hardcoded names.
    """
    benchmark = _benchmark_for_market(market)
    nifty = "^NSEI" if _is_indian_market(market) else "^GSPC"
    return benchmark, nifty


def _period_return(close: pd.Series, periods: int) -> float:
    """Return close[-1] / close[-periods-1] - 1, or NaN if insufficient history."""
    if len(close) <= periods:
        return np.nan
    return float(close.iloc[-1] / close.iloc[-periods - 1] - 1.0)


def _max_drawdown(close: pd.Series) -> float:
    running_max = close.cummax()
    drawdown = close / running_max - 1.0
    return float(drawdown.min())


def _trend_metrics(close: pd.Series, periods: int = 63):
    """Annualized log-price slope and R² over the last `periods` closes."""
    data = close.tail(periods)
    if len(data) < 20:
        return np.nan, np.nan
    y = np.log(data.values.astype(float))
    x = np.arange(len(y), dtype=float)
    res = linregress(x, y)
    annualized_slope = float(np.exp(res.slope * TRADING_DAYS) - 1.0)
    r_squared = float(res.rvalue ** 2)
    return annualized_slope, r_squared


def _safe_divide(numerator, denominator):
    if denominator is None or pd.isna(denominator) or abs(denominator) < 1e-10:
        return np.nan
    return numerator / denominator


def _calc_indicators(df: pd.DataFrame) -> dict:
    """EMA20/50/200, RSI, ADX, ATR, distances from EMAs."""
    latest = df.iloc[-1]

    ema20 = ta.ema(df["Close"], length=20)
    ema50 = ta.ema(df["Close"], length=50)
    ema200 = ta.ema(df["Close"], length=200)

    rsi = ta.rsi(df["Close"], length=14)
    rsi_val = float(rsi.iloc[-1]) if rsi is not None and not rsi.dropna().empty else np.nan

    adx_df = ta.adx(df["High"], df["Low"], df["Close"], length=14)
    adx_val = np.nan
    if adx_df is not None and not adx_df.empty:
        adx_col = [c for c in adx_df.columns if c.upper().startswith("ADX")]
        if adx_col:
            adx_val = float(adx_df[adx_col[0]].iloc[-1])

    atr_series = ta.atr(df["High"], df["Low"], df["Close"], length=14)
    atr_val = float(atr_series.iloc[-1]) if atr_series is not None and not atr_series.dropna().empty else np.nan

    close = float(latest["Close"])
    ema20_last = float(ema20.iloc[-1]) if ema20 is not None and not ema20.dropna().empty else np.nan
    ema50_last = float(ema50.iloc[-1]) if ema50 is not None and not ema50.dropna().empty else np.nan
    ema200_last = float(ema200.iloc[-1]) if ema200 is not None and not ema200.dropna().empty else np.nan

    return {
        "ema20": ema20_last,
        "ema50": ema50_last,
        "ema200": ema200_last,
        "rsi": rsi_val,
        "adx": adx_val,
        "atr": atr_val,
        "ema20_distance": (close / ema20_last - 1.0) if ema20_last and ema20_last > 0 else np.nan,
        "ema50_distance": (close / ema50_last - 1.0) if ema50_last and ema50_last > 0 else np.nan,
        "ema200_distance": (close / ema200_last - 1.0) if ema200_last and ema200_last > 0 else np.nan,
        "ema20_above_50": int(ema20_last > ema50_last) if (ema20_last and ema50_last) else 0,
        "ema50_above_200": int(ema50_last > ema200_last) if (ema50_last and ema200_last) else 0,
        "atr_pct": (atr_val / close) if (atr_val and close > 0) else np.nan,
    }


def calculate_metrics(symbol: str, df: pd.DataFrame, benchmark_close: pd.Series) -> dict | None:
    """Compute all momentum metrics for a single symbol."""
    stock_close = normalize_close_series(df)

    if len(stock_close) < 200:
        return None

    # Align dates across stock / benchmark
    combined = pd.concat(
        [
            stock_close.rename("stock"),
            normalize_close_series(benchmark_close).rename("benchmark"),
        ],
        axis=1,
        join="inner",
    ).dropna()

    if len(combined) < 252:
        return None

    sc = combined["stock"]
    bc = combined["benchmark"]

    stock_returns = sc.pct_change().dropna()
    benchmark_returns = bc.pct_change().dropna()

    # ---- Returns over multiple horizons ----
    r_1w = _period_return(sc, 5)
    r_2w = _period_return(sc, 10)
    r_1m = _period_return(sc, 21)
    r_3m = _period_return(sc, 63)
    r_6m = _period_return(sc, 126)
    r_12m = _period_return(sc, 252)

    # 12-1 momentum: skip the latest month (closes ~21 days ago) to avoid
    # short-term reversal. Measure from close 22 days ago.
    sc_lag1 = float(sc.iloc[-22]) if len(sc) > 22 else np.nan
    r_12m_121 = sc_lag1 / float(sc.iloc[-253]) - 1 if len(sc) > 252 else np.nan
    r_6m_121 = sc_lag1 / float(sc.iloc[-127]) - 1 if len(sc) > 126 else np.nan

    b_1m = _period_return(bc, 21)
    b_3m = _period_return(bc, 63)
    b_6m = _period_return(bc, 126)
    b_12m = _period_return(bc, 252)

    excess_1m = r_1m - b_1m
    excess_3m = r_3m - b_3m
    excess_6m = r_6m - b_6m
    excess_12m = r_12m - b_12m
    excess_6m_121 = r_6m_121 - b_6m
    excess_12m_121 = r_12m_121 - b_12m

    # ---- Volatility / risk ----
    recent_ret = stock_returns.tail(63)
    volatility = float(recent_ret.std() * np.sqrt(TRADING_DAYS))

    max_dd = _max_drawdown(sc.tail(126))

    # ---- Beta / Alpha / Correlation / IR ----
    aligned = pd.concat([stock_returns.rename("stock"), benchmark_returns.rename("benchmark")], axis=1).dropna().tail(126)
    cov = float(aligned["stock"].cov(aligned["benchmark"]))
    bm_var = float(aligned["benchmark"].var())
    beta = _safe_divide(cov, bm_var)

    stock_ann = float(aligned["stock"].mean() * TRADING_DAYS)
    bm_ann = float(aligned["benchmark"].mean() * TRADING_DAYS)
    alpha = float(stock_ann - (RISK_FREE_RATE + beta * (bm_ann - RISK_FREE_RATE))) if not pd.isna(beta) else np.nan

    correlation = float(aligned["stock"].corr(aligned["benchmark"]))

    active_ret = aligned["stock"] - aligned["benchmark"]
    tracking_error = float(active_ret.std() * np.sqrt(TRADING_DAYS))
    information_ratio = float(active_ret.mean() / active_ret.std() * np.sqrt(TRADING_DAYS)) if active_ret.std() > 0 else np.nan

    # ---- Indicators ----
    ind = _calc_indicators(df)

    # ---- Consistency / volume ----
    positive_days = float(recent_ret.gt(0).mean())
    trend_slope, trend_r2 = _trend_metrics(sc, 63)
    trend_score = float(trend_slope * trend_r2) if (trend_slope and trend_r2 and not pd.isna(trend_slope) and not pd.isna(trend_r2)) else np.nan

    volume = df["Volume"].dropna().astype(float)
    avg_vol_20 = float(volume.tail(20).mean()) if len(volume) >= 20 else np.nan
    avg_vol_5 = float(volume.tail(5).mean()) if len(volume) >= 5 else np.nan
    rel_vol = _safe_divide(avg_vol_5, avg_vol_20)
    volume_trend = float(volume.tail(10).mean() / volume.iloc[-20:-10].mean() - 1.0) if len(volume) >= 20 else np.nan

    current_price = float(df["Close"].iloc[-1])

    # 52-week high proximity: close / max high over 252 days. Higher = closer to 52w high.
    high_52w = float(df["High"].rolling(252).max().iloc[-1]) if len(df) > 252 else np.nan
    px_52wh = current_price / high_52w if high_52w and high_52w > 0 else np.nan

    # Volatility-adjusted momentum: 6-1 return per unit of volatility.
    return_6m_vol_adj = r_6m_121 / volatility if volatility and volatility > 0 else np.nan

    # 20-day average traded value (price x volume), for liquidity filtering.
    traded_value_20d = current_price * avg_vol_20 if avg_vol_20 and avg_vol_20 > 0 else np.nan

    # ---- Upper circuit detection (last 5 days) ----
    # NSE upper circuit: stock closes at/near day's high on a large up move.
    is_upper_circuit = False
    if len(df) >= 6:
        recent = df.tail(6)
        for i in range(1, len(recent)):
            row = recent.iloc[i]
            prev = recent.iloc[i - 1]
            if row["Close"] >= row["High"] * 0.999 and row["Close"] > prev["Close"] * 1.05:
                is_upper_circuit = True
                break

    return {
        "ticker": symbol,
        "price": current_price,
        "return_1m": r_1m,
        "return_3m": r_3m,
        "return_6m": r_6m,
        "return_12m": r_12m,
        "return_6m_121": r_6m_121,
        "return_12m_121": r_12m_121,
        "return_6m_vol_adj": return_6m_vol_adj,
        "px_52wh": px_52wh,
        "traded_value_20d": traded_value_20d,
        "is_upper_circuit": bool(is_upper_circuit),
        "benchmark_1m": b_1m,
        "benchmark_3m": b_3m,
        "benchmark_6m": b_6m,
        "benchmark_12m": b_12m,
        "excess_1m": excess_1m,
        "excess_3m": excess_3m,
        "excess_6m": excess_6m,
        "excess_12m": excess_12m,
        "excess_6m_121": excess_6m_121,
        "excess_12m_121": excess_12m_121,
        "volatility": volatility,
        "max_drawdown": max_dd,
        "beta": beta,
        "alpha": alpha,
        "correlation": correlation,
        "tracking_error": tracking_error,
        "information_ratio": information_ratio,
        "ema20": ind["ema20"],
        "ema50": ind["ema50"],
        "ema200": ind["ema200"],
        "ema20_distance": ind["ema20_distance"],
        "ema50_distance": ind["ema50_distance"],
        "ema200_distance": ind["ema200_distance"],
        "ema20_above_50": ind["ema20_above_50"],
        "ema50_above_200": ind["ema50_above_200"],
        "rsi": ind["rsi"],
        "adx": ind["adx"],
        "atr": ind["atr"],
        "atr_pct": ind["atr_pct"],
        "positive_days": positive_days,
        "trend_slope": trend_slope,
        "trend_r2": trend_r2,
        "trend_score": trend_score,
        "avg_volume_20": avg_vol_20,
        "relative_volume": rel_vol,
        "volume_trend": volume_trend,
    }


def _compute_composite_score(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()

    # ---- Trend qualification gate ----
    trend_qualified = (
        (df["ema50_distance"] > 0)
        & (df["ema200_distance"] > 0)
        & (df["ema50_above_200"] == 1)
    )
    df["trend_qualified"] = trend_qualified.astype(int)

    # ---- Multi-horizon momentum scores (percentile rank of excess returns) ----
    # 12-1 momentum: measure from close 22 days ago to skip the reversal-prone latest month.
    df["score_3m"] = df["excess_3m"].rank(pct=True).fillna(0.5)
    df["score_6m"] = df["excess_6m_121"].rank(pct=True).fillna(0.5)
    df["score_12m"] = df["excess_12m_121"].rank(pct=True).fillna(0.5)

    # ---- Volatility-adjusted momentum (return per unit of risk) ----
    df["score_risk_adj_mom"] = df["return_6m_vol_adj"].rank(pct=True).fillna(0.5)

    # ---- 52-week high proximity (closer to 52w high = stronger) ----
    df["score_52wh"] = df["px_52wh"].rank(pct=True).fillna(0.5)

    # ---- Trend quality ----
    df["score_trend"] = df["trend_score"].rank(pct=True) * 0.70 + df["adx"].rank(pct=True) * 0.30
    df["score_trend"] = df["score_trend"].fillna(0.5)

    # ---- Drawdown (higher = better, -5% ranks above -20%) ----
    df["score_drawdown"] = df["max_drawdown"].rank(pct=True).fillna(0.5)

    # ---- Consistency ----
    df["score_consistency"] = df["positive_days"].rank(pct=True).fillna(0.5)

    # ---- Composite (weights sum to 100%) ----
    # 1M dropped (reversal-prone), volume folded into 52WH, Sharpe/Sortino replaced by vol-adjusted momentum.
    df["momentum_score"] = (
        df["score_3m"] * 0.20
        + df["score_6m"] * 0.25
        + df["score_12m"] * 0.20
        + df["score_52wh"] * 0.07
        + df["score_risk_adj_mom"] * 0.10
        + df["score_trend"] * 0.10
        + df["score_consistency"] * 0.04
        + df["score_drawdown"] * 0.04
    ) * 100.0

    # Sort: trend-qualified first, then by momentum score
    df = df.sort_values(by=["trend_qualified", "momentum_score"], ascending=[False, False]).reset_index(drop=True)
    df["rank"] = np.arange(1, len(df) + 1)
    return df


# Measures to exclude on. 100 = not under the measure; anything else = flagged.
ASM_GSM_EXCLUDE_ON = [
    "GSM",
    "Long_Term_Additional_Surveillance_Measure (Long Term ASM)",
    "Short_Term_Additional_Surveillance_Measure (Short Term ASM)",
    "ESM",
    "Insolvency_Resolution_Process(IRP)",
    "Under BZ/SZ Series",
]


def _flagged_surveillance_symbols(df: pd.DataFrame) -> set[str]:
    """Return symbols flagged under any ASM/GSM/ESM measure.

    A symbol is flagged when at least one surveillance column has a value
    other than 100 (100 = not under that measure). Returns uppercase symbols.
    """
    d = df.copy()
    d.columns = d.columns.str.strip()
    cols = [c for c in ASM_GSM_EXCLUDE_ON if c in d.columns]
    if not cols:
        return set()
    flags = d[cols].apply(pd.to_numeric, errors="coerce").fillna(100)
    flagged = flags.ne(100)
    out = d.loc[flagged.any(axis=1)].copy()
    if out.empty:
        return set()
    sym_col = next(
        (c for c in out.columns if c.strip().lower() in ("symbol", "ticker", "security")),
        None,
    )
    if sym_col is None:
        return set()
    return set(out[sym_col].astype(str).str.strip().str.upper()) - {""}


def _load_asm_gsm_symbols() -> set[str]:
    """Load NSE ASM/GSM surveillance symbols to exclude.

    Only symbols actually under a surveillance measure (any column != 100) are
    excluded — symbols present in the file but with all measures at 100 are
    not flagged and remain eligible.

    Tries, in order:
    1. Local cache: DATA_DIR/symbols/asm_gsm.csv
       — returned as-is if it was modified today (fresh cache)
    2. Download from NSE (refreshes the cache for next run)
    3. Stale cache fallback — if the NSE download fails (e.g. weekend, no new
       publish), return whatever cached flagged symbols we have rather than none
    4. Empty set if neither works (scan proceeds without ASM/GSM filtering)

    Returns a set of uppercase ticker symbols (without .NS suffix).
    """
    asm_path = DATA_DIR / "symbols" / "asm_gsm.csv"
    today = date.today()

    # ---- Step 1: read existing cache (even if stale) as our fallback ----
    cached_symbols: set[str] = set()
    cache_is_fresh = False
    if asm_path.exists():
        try:
            mtime_date = date.fromtimestamp(asm_path.stat().st_mtime)
            cache_is_fresh = mtime_date == today
        except Exception:
            cache_is_fresh = False
        try:
            df = pd.read_csv(asm_path)
            cached_symbols = _flagged_surveillance_symbols(df)
        except Exception:  # pragma: no cover - bad cache file
            pass

    # Fresh cache from today — no need to hit NSE.
    if cache_is_fresh and cached_symbols:
        return cached_symbols

    # ---- Step 2: try downloading from NSE to refresh ----
    try:
        import nsepython  # type: ignore[import-untyped]
        # NSE publishes ASM/GSM lists; try the MCP endpoint first
        data = nsepython.nse_mcp_cm_get_equity_stocks()
        if isinstance(data, dict) and "data" in data:
            rows = data["data"]
        elif isinstance(data, list):
            rows = data
        else:
            rows = []
        symbols = set()
        for row in rows:
            if isinstance(row, dict):
                sym = row.get("symbol") or row.get("Symbol") or row.get("security")
                if sym:
                    symbols.add(str(sym).strip().upper())
        if symbols:
            # Cache for next run (refreshes mtime so tomorrow's run re-downloads)
            asm_path.parent.mkdir(parents=True, exist_ok=True)
            pd.DataFrame({"symbol": sorted(symbols)}).to_csv(asm_path, index=False)
            return symbols
    except Exception:  # pragma: no cover - network or API issue
        pass

    # ---- Step 3: NSE download failed — fall back to stale cache if we have it ----
    # (Weekends: NSE publishes nothing, so yesterday's list is the best available.)
    if cached_symbols:
        return cached_symbols

    return set()


def run_momentum(market: str, top_n: int | None = None, exit_rank: int | None = None,
                 current_portfolio: list[str] | None = None, symbol_list: str | None = None,
                 sector_perf: bool = False, benchmark: str | None = None,
                 output_key: str | None = None) -> dict:
    """
    Run the monthly momentum scan for `market`.

    Args:
        market: Market name (key from config.json).
        top_n: Number of top stocks to select.
        exit_rank: Rank threshold below which positions are sold.
        current_portfolio: List of currently held tickers (for rebalance logic).
        symbol_list: Optional symbol list name (from data/symbols/). If given,
            the scan runs against this list instead of the full market universe.
        sector_perf: If True, apply sector performance as a ranking tilt
            (weightage ~15%) to the composite momentum score.
        benchmark: Optional benchmark ticker override. When given, it takes
            precedence over the market-level benchmark mapping so the user's
            selected benchmark from Settings is used for RS calculations.
        output_key: Optional unique scan-set key. When given, results are
            written to data/momentum/<output_key>.json/.csv instead of the
            market-based filename, so multiple scan sets sharing a market do
            not collide/overwrite each other's results.

    Returns a dict with the full ranking, top-N selection, and rebalance actions.
    """
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    top_n = top_n or TOP_N
    exit_rank = exit_rank or EXIT_RANK

    config = load_config()
    if symbol_list:
        # Symbols are stored clean (no .NS / .BO). Suffixes are added only
        # at the yfinance boundary inside download_ticker_candles().
        universe = load_symbol_list(symbol_list)
        if not universe:
            print(f"[momentum] symbol list '{symbol_list}' empty; falling back to market universe for '{market}'")
            universe = load_universe(markets=[market], config_data=config)
    else:
        universe = load_universe(markets=[market], config_data=config)
    if not universe:
        return {
            "ok": False,
            "error": f"No symbols found for market '{market}'",
            "market": market,
            "ranked": [],
            "selected": [],
            "rebalance": [],
        }

    # ---- ASM/GSM surveillance filter (Indian markets only) ----
    is_indian = market.lower().startswith("indian") or market.lower().startswith("nse")
    asm_gsm_set = _load_asm_gsm_symbols() if is_indian else set()
    if asm_gsm_set:
        universe = [s for s in universe if s not in asm_gsm_set]
        print(f"[momentum] {market}: excluded {len(asm_gsm_set)} ASM/GSM surveillance symbols")

    benchmark_ticker = benchmark or _market_benchmark(market)[0]

    # Load benchmark candles once; download if missing, then fall back to a
    # market-level benchmark if the specific one is unavailable.
    bench_df = load_local_candles(benchmark_ticker, market)
    if bench_df is None or bench_df.empty:
        print(f"[momentum] {market}: benchmark {benchmark_ticker} not local — downloading…")
        ok = download_ticker_candles(benchmark_ticker, period="14mo", interval="1d", market=market)
        if ok:
            bench_df = load_local_candles(benchmark_ticker, market)
    if bench_df is None or bench_df.empty:
        fallback = "^NSEI" if is_indian else "^GSPC"
        if benchmark_ticker != fallback:
            print(f"[momentum] {market}: {benchmark_ticker} unavailable — falling back to {fallback}")
            bench_df = load_local_candles(fallback, market)
            if bench_df is None or bench_df.empty:
                ok = download_ticker_candles(fallback, period="14mo", interval="1d", market=market)
                if ok:
                    bench_df = load_local_candles(fallback, market)
        if bench_df is None or bench_df.empty:
            return {
                "ok": False,
                "error": f"Benchmark data unavailable ({benchmark_ticker})",
                "market": market,
                "ranked": [],
                "selected": [],
                "rebalance": [],
            }
    benchmark_close = bench_df["Close"].astype(float)
    benchmark_last_date = bench_df.index[-1]

    # ---- Calculate metrics for every symbol ----
    records = []
    for symbol in universe:
        df = load_local_candles(symbol, market=market)
        if df is None or df.empty:
            continue
        # Skip stocks with stale data (last trade older than benchmark's last date)
        if df.index[-1] < benchmark_last_date:
            continue
        try:
            m = calculate_metrics(symbol, df, benchmark_close)
            if m is None:
                continue
            # Skip stocks in upper circuit (can't enter/exit easily)
            if m.get("is_upper_circuit"):
                continue
            # Liquidity filter: require 20-day average traded value >= ₹5 crore
            tv = m.get("traded_value_20d")
            if tv is not None and not pd.isna(tv) and tv < 50_000_000:
                continue
            records.append(m)
        except Exception as exc:  # pragma: no cover - skip bad symbol
            print(f"[momentum] {symbol}: {exc}")
            continue

    if not records:
        return {
            "ok": False,
            "error": "No valid metrics calculated",
            "market": market,
            "ranked": [],
            "selected": [],
            "rebalance": [],
        }

    results = _compute_composite_score(pd.DataFrame(records))

    # ---- Price filter: exclude stocks too expensive for allocated capital ----
    # Applies to all configured markets (capital looked up by market-derived key
    # in scanner_lists.json momentum_capital). Buffer of 2%: a stock is eligible
    # only if price <= capital_per_stock * 1.02.
    try:
        if SCANNER_LISTS_PATH.exists():
            lists_data = json.loads(SCANNER_LISTS_PATH.read_text(encoding="utf-8"))
            momentum_capital = lists_data.get("momentum_capital", {}) if isinstance(lists_data, dict) else {}
            # Derive the scanner_lists key from the market name instead of a
            # hardcoded name->key map, so any Universe Config market name
            # resolves without touching code.
            key = market.strip().lower().replace(" ", "_").replace("-", "_")
            capital = momentum_capital.get(key)
            if capital is None:
                print(f"[momentum] {market}: price filter skipped (no capital configured for '{key}')")
            else:
                try:
                    capital_amount = float(capital)
                except (TypeError, ValueError):
                    print(f"[momentum] {market}: price filter skipped (unparseable capital '{capital}' for '{key}')")
                    capital_amount = None
                if capital_amount and capital_amount > 0:
                    # momentum_capital stores capital per stock (Settings:
                    # "Capital / Stock"), not total capital. Do not divide
                    # by Top N — the value entered is already per-stock.
                    capital_per_stock = capital_amount
                    max_price = capital_per_stock * 1.02
                    before_count = len(results)
                    results = results[results["price"] <= max_price].reset_index(drop=True)
                    # Re-rank after filtering
                    results["rank"] = np.arange(1, len(results) + 1)
                    print(f"[momentum] {market}: price filter (capital={capital_amount}, max_price={max_price:.2f}) "
                          f"removed {before_count - len(results)} stocks, {len(results)} remaining")
    except Exception as exc:  # pragma: no cover - config read issue
        print(f"[momentum] {market}: price filter skipped ({exc})")

    # ---- Sector performance tilt (ranking parameter) ----
    if sector_perf:
        # Blend sector returns across 3M / 6M / 12M (20% / 25% / 20%),
        # normalized to sum to 1.0 using only periods that have data for a
        # given sector. More stable than a single short-rotation period.
        SECTOR_TILT_PERIODS = {"3m": 0.20, "6m": 0.25, "12m": 0.20}
        sector_maps = {
            p: get_sector_performance_map(market, p) for p in SECTOR_TILT_PERIODS
        }
        stock_sector_map = get_stock_to_sector_map(market)
        if stock_sector_map and any(sector_maps.values()):
            # Symbols are clean (no .NS / .BO); stock_sector_map keys are
            # also clean, so we can look up directly.
            tilt_count = 0
            for idx, row in results.iterrows():
                ticker = row["ticker"]
                sector = stock_sector_map.get(ticker)
                if not sector:
                    continue
                # Blend return_pct across periods that have data for this sector.
                blended_ret = 0.0
                weight_sum = 0.0
                for p, w in SECTOR_TILT_PERIODS.items():
                    smap = sector_maps.get(p, {})
                    sinfo = smap.get(sector)
                    if sinfo is None:
                        continue
                    sret = sinfo.get("return_pct")
                    if sret is None:
                        continue
                    blended_ret += sret * w
                    weight_sum += w
                if weight_sum == 0.0:
                    continue
                sector_ret = blended_ret / weight_sum
                tilt = compute_sector_tilt(sector_ret, weightage=0.15)
                if tilt != 0.0:
                    results.at[idx, "momentum_score"] = float(row["momentum_score"]) + tilt
                    tilt_count += 1
            # Re-rank after sector tilt
            results = results.sort_values(["trend_qualified", "momentum_score"], ascending=[False, False]).reset_index(drop=True)
            results["rank"] = np.arange(1, len(results) + 1)
            print(f"[momentum] {market}: sector tilt applied to {tilt_count} stocks (weightage=15%, periods=3m/6m/12m)")

    # ---- Top-N selection (trend-qualified first) ----
    qualified = results[results["trend_qualified"] == 1]
    if not qualified.empty:
        selected = qualified.head(top_n).copy()
    else:
        selected = results.head(top_n).copy()

    # ---- Rebalance actions ----
    current_portfolio_set = set(current_portfolio or [])
    ranking = dict(zip(results["ticker"], results["rank"]))
    qualified_set = set(results[results["trend_qualified"] == 1]["ticker"])

    sell = set()
    hold: set[str] = set()
    for symbol in current_portfolio_set:
        rank = ranking.get(symbol)
        is_qualified = symbol in qualified_set
        if rank is not None and rank <= exit_rank and is_qualified:
            # Hold: still ranked within exit threshold and trend-qualified
            hold.add(symbol)
        else:
            # Sell: either dropped out of the ranking entirely (rank is None),
            # fell below the exit_rank threshold, or is no longer trend-qualified
            sell.add(symbol)

    slots_available = top_n - len(hold)

    buy = []
    if slots_available > 0:
        for symbol in results[results["trend_qualified"] == 1]["ticker"]:
            if symbol not in hold:
                buy.append(symbol)
            if len(buy) >= slots_available:
                break

    final_portfolio = hold | set(buy)

    # Normalize tickers to clean form (no .NS / .BO) before saving. The .NS
    # suffix is only needed at yfinance download time; local candle loading
    # already strips it via _strip_suffix, so results, portfolio and candle
    # filenames all stay consistent with clean tickers.
    results["ticker"] = results["ticker"].astype(str).str.replace(r"\.(NS|BO)$", "", regex=True)

    price_map = dict(zip(results["ticker"], results["price"]))
    rank_map = dict(zip(results["ticker"], results["rank"]))

    rebalance_records = []
    for symbol in sorted(current_portfolio_set | final_portfolio):
        if symbol in sell:
            action = "SELL"
        elif symbol in buy:
            action = "BUY"
        else:
            action = "HOLD"
        rebalance_records.append({
            "ticker": symbol,
            "rank": rank_map.get(symbol),
            "action": action,
            "price": round(price_map.get(symbol, 0), 2),
        })

    # Schema for momentum ranking rows.
    MOMENTUM_SCHEMA = {
        "ticker": str,
        "rank": (int, np.integer, type(None)),
        "price": (float, int, type(None)),
        "momentum_score": (float, int, type(None)),
        "return_1m": (float, int, type(None)),
        "return_3m": (float, int, type(None)),
        "return_6m": (float, int, type(None)),
        "return_12m": (float, int, type(None)),
        "excess_1m": (float, int, type(None)),
        "excess_3m": (float, int, type(None)),
        "excess_6m": (float, int, type(None)),
        "excess_12m": (float, int, type(None)),
        "excess_6m_121": (float, int, type(None)),
        "excess_12m_121": (float, int, type(None)),
        "return_6m_121": (float, int, type(None)),
        "return_12m_121": (float, int, type(None)),
        "return_6m_vol_adj": (float, int, type(None)),
        "px_52wh": (float, int, type(None)),
        "traded_value_20d": (float, int, type(None)),
        "is_upper_circuit": (bool, np.bool_, type(None)),
        "trend_qualified": (int, bool, np.integer, type(None)),
    }
    MOMENTUM_REQUIRED = ["ticker"]

    safe_market = market.replace(" ", "_").lower()

    # Validate + quarantine bad momentum rows.
    valid_momentum, rejected_momentum = validate_dataframe(
        results,
        MOMENTUM_SCHEMA,
        MOMENTUM_REQUIRED,
    )
    # ---- Save artifacts ----
    safe_market = market.replace(" ", "_").lower()
    stem = output_key or safe_market
    results_path = STATE_DIR / f"{stem}.csv"
    snapshot_path = STATE_DIR / f"{stem}.json"

    if rejected_momentum:
        for r in rejected_momentum:
            r = dict(r)
            quarantine_rows([r], results_path, "momentum schema validation failure")

    if valid_momentum.empty:
        valid_momentum = pd.DataFrame(columns=list(MOMENTUM_SCHEMA.keys()))
    for c in valid_momentum.columns:
        if valid_momentum[c].dtype == np.float64:
            valid_momentum[c] = valid_momentum[c].round(4)
    atomic_write_csv(valid_momentum, results_path, index=False)

    snapshot: dict[str, Any] = {
        "scan_key": output_key or market,
        "market": market,
        "top_n": top_n,
        "exit_rank": exit_rank,
        "scan_date": date.today().isoformat(),
        "total_ranked": len(results),
        "ranked": results[["ticker", "rank", "price", "momentum_score", "return_1m", "return_3m", "return_6m", "return_12m", "excess_1m", "excess_3m", "excess_6m", "excess_12m", "traded_value_20d", "trend_qualified"]]
        .round(4)
        .to_dict(orient="records"),
        "selected": selected[["ticker", "rank", "price", "momentum_score"]].round(4).to_dict(orient="records"),
        "rebalance": rebalance_records,
    }
    for r in snapshot["ranked"] + snapshot["selected"]:
        for k, v in r.items():
            if isinstance(v, (np.floating,)):
                r[k] = float(v)
            elif isinstance(v, (np.integer,)):
                r[k] = int(v)
            elif pd.isna(v):
                r[k] = None
    for r in snapshot["rebalance"]:
        for k, v in r.items():
            if isinstance(v, (np.floating,)):
                r[k] = float(v)
            elif isinstance(v, (np.integer,)):
                r[k] = int(v)
            elif pd.isna(v):
                r[k] = None

    atomic_write_json(snapshot, snapshot_path)

    return {
        "ok": True,
        "scan_key": output_key or market,
        "market": market,
        "top_n": top_n,
        "exit_rank": exit_rank,
        "scan_date": date.today().isoformat(),
        "total_ranked": len(results),
        "ranked": snapshot["ranked"],
        "selected": snapshot["selected"],
        "rebalance": snapshot["rebalance"],
    }


def main() -> None:
    import argparse
    parser = argparse.ArgumentParser(description="Monthly momentum scanner")
    parser.add_argument("market", help="Market name (key from config.json)")
    parser.add_argument("--top-n", type=int, default=None, help="Number of top stocks to select")
    parser.add_argument("--exit-rank", type=int, default=None, help="Rank threshold below which positions are sold")
    parser.add_argument("--list", dest="symbol_list", default=None, help="Symbol list name (from data/symbols/)")
    parser.add_argument("--sector", action="store_true", default=False, help="Apply sector performance tilt")
    parser.add_argument("--benchmark", dest="benchmark", default=None, help="Benchmark ticker override (e.g. ^CRSLDX)")
    parser.add_argument("--output-key", dest="output_key", default=None, help="Unique scan-set key for result filenames")
    args = parser.parse_args()

    # Load current portfolio for rebalance context
    current_portfolio = []
    portfolio_path = DATA_DIR / "portfolio" / "portfolio.json"
    if portfolio_path.exists():
        try:
            portfolios = json.loads(portfolio_path.read_text(encoding="utf-8"))
            market_data = portfolios.get(args.market, {})
            holdings = market_data.get("holdings", [])
            for h in holdings:
                ticker = h.get("ticker", "")
                if not ticker:
                    continue
                # Portfolio stores clean tickers (no .NS), consistent with
                # momentum results and candle filenames (.NS is only added at
                # yfinance download time).
                current_portfolio.append(ticker)
        except Exception:
            current_portfolio = []

    result = run_momentum(
        args.market,
        top_n=args.top_n,
        exit_rank=args.exit_rank,
        current_portfolio=current_portfolio,
        symbol_list=args.symbol_list,
        sector_perf=args.sector,
        benchmark=args.benchmark,
        output_key=args.output_key,
    )
    if result["ok"]:
        print(f"Momentum scan complete for {args.market} ({result['total_ranked']} symbols ranked).")
        print(f"Top {result['top_n']}:")
        for r in result["selected"]:
            score = r.get('momentum_score')
            score_str = f"{score:.2f}" if score is not None else 'N/A'
            print(f"  #{r['rank']}  {r['ticker']}  score={score_str}  price={r['price']}")
        sells = [r for r in result["rebalance"] if r["action"] == "SELL"]
        buys = [r for r in result["rebalance"] if r["action"] == "BUY"]
        if sells:
            print(f"SELL ({len(sells)}): " + ", ".join(f"{r['ticker']}(#{r['rank']})" for r in sells))
        if buys:
            print(f"BUY ({len(buys)}): " + ", ".join(f"{r['ticker']}(#{r['rank']})" for r in buys))
    else:
        print(f"Error: {result['error']}")
        sys.exit(1)


if __name__ == "__main__":
    main()
