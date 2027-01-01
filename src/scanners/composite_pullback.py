"""
composite_pullback.py
---------------------

Stock Patterns screen: Composite pullback (daily, long only, delivery).

The maths is NOT re-implemented here: indicators() and signals() come from
composite.py (the program Ganesh backtested on ~500 NSE stocks, 2020-2026),
run with the settings he settled on:

  Preset 1d, PULLBACK setup only (use_breakout = False), long only.
  A signal on today's close needs all of:
    ADX(14) >= 22 with +DI > -DI          trend
    MACD histogram > 0                     direction
    RSI(14) dipped into 35-50 within the last 6 bars and now closes back
    above 50 (crossed today), RSI < 70     pullback timing, no chasing
    Close above the 20-day Bollinger mid
    Relative volume >= 1.0 (volume / 20-day average)
    OBV above its 20 EMA

  Universe: Nifty 200 only (data/symbols/nifty200.csv; scans of a bigger
  market keep just its Nifty 200 members).

  Market filter: buy only while NIFTY 50's close (the signal day's close,
  i.e. the last close before the entry day) is above its 100-day average.
  The scan still lists the signals when the filter is off, marked "off".

  Trade plan (from the backtest):
    Entry   next day's open.
    Stop    entry - 2 x ATR(14) (shown here as close - 2 x ATR).
    Exit    20-day-low exit: from the day after entry the stop is raised to
            the lowest low of the last 20 bars (it only moves up). No target.
  Sizing / slots (Recommendations settings): Rs 2,00,000 account, each trade
  10% of current equity (compounding), max 10 open; more signals than free
  slots -> highest 63-day return (RS) first.

Final settings approved by Ganesh 2027-01-01 00:31 IST (MODELLED 2020-2026:
CAGR 12.1%, max DD -10.6%, PF 1.88, 234 trades).

Backtest results are MODELLED (his data, resampled 1-min). Go-live rule:
watch / paper for at least 40-60 trading days before real money.
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd

from composite import PRESETS, Params, indicators, signals  # type: ignore[import-not-found]
from scanner_base import (  # type: ignore[import-not-found]
    get_ticker_history,
    load_local_candles,
    load_symbol_list,
    nifty500_equal_weighted_close,
    relative_strength_vs_index,
)

SCAN_NAME = "Composite pullback"
REGIME_INDEX = "^NSEI"          # NIFTY 50 (the app's local index candles)
REGIME_MA = 100
SYMBOL_LIST = "nifty200"        # data/symbols/<name>.csv; "" = the whole market universe
MIN_BARS = 150                  # MACD/ADX/RSI warm-up


def comp_params(adx_min: float = 22.0, rvol_min: float = 1.0, atr_stop: float = 2.0,
                exit_low_n: int = 20) -> Params:
    """The tested settings: 1d preset, pullback only, long only, 20-day-low exit, no ATR trail."""
    p = Params(**PRESETS["1d"])
    p.use_breakout = False
    p.use_pullback = True
    p.allow_short = False
    p.adx_min = float(adx_min)
    p.rvol_pullback = float(rvol_min)
    p.atr_stop = float(atr_stop)
    p.exit_low_n = int(exit_low_n)
    p.trail_atr = 0.0
    p.target_r = 0.0
    return p


def to_composite_frame(df: pd.DataFrame) -> pd.DataFrame:
    """App candles (Open/High/Low/Close/Volume, DatetimeIndex) -> composite.py's lowercase frame."""
    d = df[["Open", "High", "Low", "Close", "Volume"]].copy()
    idx = pd.DatetimeIndex(d.index)
    if idx.tz is not None:
        idx = idx.tz_convert(None)
    d.index = idx.normalize()
    d = d[~d.index.duplicated(keep="last")].sort_index()
    d.columns = ["open", "high", "low", "close", "volume"]
    d = d.dropna(subset=["open", "high", "low", "close"])
    d["volume"] = d["volume"].fillna(0.0).astype(float)
    return d.astype(float)


def _base(sym: str) -> str:
    return str(sym).upper().replace(".NS", "").replace(".BO", "").strip()


def restrict_universe(universe: list[str], symbol_list: str = SYMBOL_LIST) -> list[str]:
    """Keep the members of data/symbols/<symbol_list>.csv (Nifty 200). Missing list -> universe unchanged."""
    if not symbol_list:
        return list(universe)
    try:
        members = {_base(s) for s in load_symbol_list(symbol_list)}
    except Exception:
        members = set()
    members = {m for m in members if m and not m.startswith("DUMMY")}
    if not members:
        print(f"[composite] symbol list {symbol_list!r} not found: scanning the whole universe")
        return list(universe)
    kept = [t for t in universe if _base(t) in members]
    if len(kept) < len(members):
        print(f"[composite] {symbol_list}: {len(kept)} of {len(members)} members are in this market's universe")
    return kept


def _index_close(regime_index: str, candles: dict | None, market: str | None) -> pd.Series | None:
    df = candles.get(regime_index) if candles else None
    if df is None or df.empty:
        df = load_local_candles(regime_index, market)
    if df is None or df.empty:
        try:  # not downloaded yet: same fallback the other scans use (yfinance)
            df = get_ticker_history(regime_index, period="2y", interval="1d", market=market)
        except Exception:
            df = None
    if df is None or df.empty or "Close" not in df:
        return None
    c = df["Close"].astype(float).dropna()
    idx = pd.DatetimeIndex(c.index)
    if idx.tz is not None:
        idx = idx.tz_convert(None)
    c.index = idx.normalize()
    return c[~c.index.duplicated(keep="last")].sort_index()


def market_regime(on_date=None, regime_index: str = REGIME_INDEX, regime_ma: int = REGIME_MA,
                  candles: dict | None = None, market: str | None = None) -> dict:
    """NIFTY above its regime_ma-day average on the last index close <= on_date.

    Same rule as composite.regime_filter: the close known before the entry
    day (= the signal day's close). state is "on", "off" or "unknown".
    """
    c = _index_close(regime_index, candles, market)
    if c is None or len(c) < regime_ma:
        return {"state": "unknown", "index": regime_index, "ma": regime_ma,
                "note": f"{regime_index}: not enough candles for a {regime_ma}-day average"}
    sma = c.rolling(regime_ma).mean()
    if on_date is not None:
        keep = c.index <= pd.Timestamp(on_date).normalize()
        c, sma = c[keep], sma[keep]
    if c.empty or pd.isna(sma.iloc[-1]):
        return {"state": "unknown", "index": regime_index, "ma": regime_ma, "note": "no index close on or before the signal day"}
    close, ma = float(c.iloc[-1]), float(sma.iloc[-1])
    return {"state": "on" if close > ma else "off", "index": regime_index, "ma": regime_ma,
            "close": round(close, 2), "ma_value": round(ma, 2), "pct": round((close / ma - 1) * 100, 2),
            "date": c.index[-1].date().isoformat()}


def scan_composite(
    universe: list[str],
    period: str = "2y",
    adx_min: float = 22.0,
    rvol_min: float = 1.0,
    atr_stop: float = 2.0,
    exit_low_n: int = 20,
    regime_ma: int = REGIME_MA,
    regime_index: str = REGIME_INDEX,
    symbol_list: str = SYMBOL_LIST,
    benchmark_symbol: str | None = None,
    candles: dict[str, pd.DataFrame] | None = None,
    market: str | None = None,
) -> pd.DataFrame:
    """Every stock with its last-bar diagnostics; `signal` = a pullback long fired on the last close."""
    p = comp_params(adx_min, rvol_min, atr_stop, exit_low_n)
    regime_ma = int(regime_ma)
    universe = restrict_universe(universe, symbol_list)
    benchmark_close = nifty500_equal_weighted_close(universe, period=period, benchmark_symbol=benchmark_symbol)
    idx_close = _index_close(regime_index, candles, market)
    idx_sma = idx_close.rolling(regime_ma).mean() if idx_close is not None else None

    rows = []
    for ticker in universe:
        try:
            if candles is not None and ticker in candles:
                df = candles[ticker]
            else:
                df = get_ticker_history(ticker, period=period, interval="1d", market=market)
            if df is None or df.empty:
                continue
            # Whole history given (the daily run passes up to 10 years), like the
            # backtest, so the EMA/Wilder warm-ups match it.
            d = to_composite_frame(df)
            if len(d) < MIN_BARS:
                continue
            x = signals(indicators(d, p), p)
            last = x.iloc[-1]
            day = x.index[-1]
            close = float(last["close"])
            atr = float(last["atr"]) if pd.notna(last["atr"]) else float("nan")
            fired = int(last["signal"]) == 1 and last["setup"] == "PULLBACK" and not math.isnan(atr)
            low20 = float(x["low"].iloc[-p.exit_low_n:].min())
            rs63 = float(last["rs"]) if pd.notna(last["rs"]) else float("nan")

            regime = "unknown"
            if idx_close is not None and idx_sma is not None:
                upto = idx_close.index <= day
                if upto.any():
                    c_, m_ = idx_close[upto].iloc[-1], idx_sma[upto].iloc[-1]
                    if pd.notna(m_):
                        regime = "on" if c_ > m_ else "off"

            rs_b = (relative_strength_vs_index(x["close"], benchmark_close, 63)
                    if benchmark_close is not None else float("nan"))
            rows.append({
                "ticker": ticker,
                "signal": bool(fired),
                "broke_out": bool(fired),              # a signal is that day's event -> Fresh Breakout
                "criteria_passed": int(abs(last["score"])),
                "comp_score": int(abs(last["score"])),  # 0-6: how many of the six jobs agree
                "close": round(close, 2),
                "signal_date": day.date().isoformat(),
                "atr": round(atr, 2) if not math.isnan(atr) else None,
                "stop_2atr": round(close - p.atr_stop * atr, 2) if not math.isnan(atr) else None,
                "low20": round(low20, 2),
                "donchian_low": round(low20, 2),       # drawn on the chart as the 20-day-low exit
                "rs_63_pct": round(rs63 * 100, 2) if not math.isnan(rs63) else None,
                "rsi": round(float(last["rsi"]), 1) if pd.notna(last["rsi"]) else None,
                "adx": round(float(last["adx"]), 1) if pd.notna(last["adx"]) else None,
                "rvol": round(float(last["rvol"]), 2) if pd.notna(last["rvol"]) else None,
                "regime": regime,
                "rs_vs_nifty_pct": round(rs_b * 100, 2) if pd.notna(rs_b) else None,
            })
        except Exception as exc:  # pragma: no cover - per-ticker issue
            print(f"[composite] {ticker}: {exc}")

    out = pd.DataFrame(rows)
    if out.empty:
        return out
    # RS rank 1-99 of the 63-day return across the whole scanned universe.
    rs = pd.to_numeric(out["rs_63_pct"], errors="coerce")
    out["rs_rank"] = (rs.rank(pct=True) * 98 + 1).round()
    out = out.sort_values(["signal", "rs_63_pct"], ascending=[False, False], na_position="last")
    return out.reset_index(drop=True)


if __name__ == "__main__":
    from scanner_base import default_universe  # type: ignore[import-not-found]

    res = scan_composite(default_universe())
    sig = res[res["signal"]] if not res.empty else res
    print(market_regime())
    print(f"Composite pullback signals: {len(sig)} of {len(res)}")
    if not sig.empty:
        print(sig[["ticker", "close", "stop_2atr", "low20", "rs_63_pct", "rs_rank", "comp_score", "rvol", "regime"]]
              .to_string(index=False))
