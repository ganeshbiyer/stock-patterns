"""Composite indicator: RSI + Bollinger Bands + MACD + ATR + ADX + volume, each doing one job.

  ADX     trend-strength gate      pullback: ADX >= adx_min and +DI/-DI agree; breakout: ADX >= adx_breakout_min
                                   and rising over adx_rise_bars (a squeeze starts with a low ADX)
  MACD    direction                histogram > 0 (long) / < 0 (short)
  BB      volatility squeeze       bandwidth in the lowest bw_pct of the last bw_lookback bars within the last
                                   squeeze_recent bars, then a close outside the band in the MACD direction
  RSI     pullback timing          in a trend, RSI dipped into [pb_lo, pb_hi] (long) in the last pb_bars and now
                                   closes back above pb_trigger; never enter long above rsi_max / short below rsi_min
  ATR     risk                     stop = atr_stop x ATR from entry, chandelier trail = trail_atr x ATR from the
                                   best price, size = risk_per_trade / stop distance (capped by capital)
  Volume  confirmation             relative volume (volume / rvol_len-bar average) >= rvol_breakout on a breakout
                                   (>= rvol_pullback on a pullback) and OBV above its EMA (long) / below (short)

Two setups: BREAKOUT (squeeze -> band break) and PULLBACK (trend -> RSI dip -> resume).
Signals are taken on the bar's close and filled at the NEXT bar's open (no look-ahead). Stop/target/trail are
checked inside later bars (stop first when one bar touches both). Intraday presets exit at eod_exit and never
enter after last_entry. Costs: NSE equity (intraday MIS or delivery CNC) + slippage in basis points.

Usage: see README.md.  python composite.py --csv RELIANCE_5m.csv --preset 5m
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from dataclasses import dataclass, field, asdict

import numpy as np
import pandas as pd

# ---------------------------------------------------------------- parameters
@dataclass
class Params:
    # indicator lengths
    rsi_len: int = 14
    bb_len: int = 20
    bb_k: float = 2.0
    macd_fast: int = 12
    macd_slow: int = 26
    macd_sig: int = 9
    atr_len: int = 14
    adx_len: int = 14
    rvol_len: int = 20
    obv_ema: int = 20
    rs_len: int = 63                # relative-strength look-back (bars) used for ranking
    # ADX gate
    adx_min: float = 20.0
    adx_rise_bars: int = 3          # ADX higher than N bars ago (0 = no rising check)
    adx_breakout_min: float = 15.0  # a squeeze breakout may start with a low ADX, but it must be rising
    # squeeze
    bw_lookback: int = 120
    bw_pct: float = 20.0            # squeeze = bandwidth in the lowest 20% of the lookback
    squeeze_recent: int = 10        # a squeeze within the last N bars arms the breakout
    # RSI pullback
    pb_lo: float = 35.0
    pb_hi: float = 50.0
    pb_trigger: float = 50.0
    pb_bars: int = 6
    rsi_max: float = 70.0           # no long entries above this (no chasing); short mirror = 100 - value
    # volume
    rvol_breakout: float = 1.5
    rvol_pullback: float = 1.0
    use_obv: bool = True
    # setups / sides
    use_breakout: bool = True
    use_pullback: bool = True
    allow_long: bool = True
    allow_short: bool = True
    # risk and exits
    atr_stop: float = 1.5
    trail_atr: float = 2.0
    target_r: float = 0.0           # 0 = no fixed target (trail only)
    exit_low_n: int = 0             # > 0: channel exit, stop at the lowest low of the last N bars (shorts: highest high)
    exit_on_opposite: bool = True   # opposite signal closes the trade
    max_bars: int = 0               # 0 = no time limit
    capital: float = 500000.0
    risk_per_trade: float = 5000.0
    position_value: float = 0.0     # > 0: fixed rupees per trade (qty = position_value / price), else risk sizing
    # session (intraday presets)
    intraday: bool = False
    first_entry: str = "09:30"
    last_entry: str = "14:45"
    eod_exit: str = "15:15"
    # costs
    product: str = "MIS"            # MIS (intraday) or CNC (delivery)
    slippage_bps: float = 3.0


PRESETS = {
    "5m": dict(intraday=True, product="MIS", adx_min=20, atr_stop=1.5, trail_atr=2.0, bw_lookback=150,
               squeeze_recent=12, rvol_breakout=1.5, last_entry="14:45", slippage_bps=3, allow_short=True),
    "15m": dict(intraday=True, product="MIS", adx_min=20, atr_stop=1.5, trail_atr=2.0, bw_lookback=100,
                squeeze_recent=8, rvol_breakout=1.5, last_entry="14:30", slippage_bps=3, allow_short=True),
    "1h": dict(intraday=False, product="CNC", adx_min=22, atr_stop=2.0, trail_atr=3.0, bw_lookback=120,
               squeeze_recent=8, rvol_breakout=1.3, slippage_bps=5, allow_short=False, max_bars=0),
    "1d": dict(intraday=False, product="CNC", adx_min=22, atr_stop=2.0, trail_atr=3.0, bw_lookback=120,
               squeeze_recent=6, rvol_breakout=1.3, slippage_bps=5, allow_short=False, max_bars=0),
}
YF_INTERVAL = {"5m": "5m", "15m": "15m", "1h": "60m", "1d": "1d"}
FY_RES = {"5m": "5", "15m": "15", "1h": "60", "1d": "D"}


# ---------------------------------------------------------------- indicators (Wilder where the original is Wilder)
def rma(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(alpha=1.0 / n, adjust=False).mean()


def indicators(df: pd.DataFrame, p: Params) -> pd.DataFrame:
    d = df.copy()
    c, h, l, v = d["close"], d["high"], d["low"], d["volume"].astype(float)
    # RSI
    ch = c.diff()
    up, dn = rma(ch.clip(lower=0), p.rsi_len), rma((-ch).clip(lower=0), p.rsi_len)
    d["rsi"] = 100 - 100 / (1 + up / dn.replace(0, np.nan))
    d.loc[dn == 0, "rsi"] = 100
    d.iloc[:p.rsi_len, d.columns.get_loc("rsi")] = np.nan          # warm-up
    # Bollinger
    mid = c.rolling(p.bb_len).mean()
    sd = c.rolling(p.bb_len).std(ddof=0)
    d["bb_mid"], d["bb_up"], d["bb_lo"] = mid, mid + p.bb_k * sd, mid - p.bb_k * sd
    d["bb_bw"] = (d["bb_up"] - d["bb_lo"]) / mid
    d["bw_rank"] = d["bb_bw"].rolling(p.bw_lookback).rank(pct=True) * 100
    d["squeeze"] = d["bw_rank"] <= p.bw_pct
    d["squeeze_recent"] = d["squeeze"].astype(float).rolling(p.squeeze_recent).max().fillna(0).astype(bool)
    # MACD
    macd = c.ewm(span=p.macd_fast, adjust=False).mean() - c.ewm(span=p.macd_slow, adjust=False).mean()
    d["macd"], d["macd_sig"] = macd, macd.ewm(span=p.macd_sig, adjust=False).mean()
    d["macd_hist"] = d["macd"] - d["macd_sig"]
    # ATR
    pc = c.shift()
    tr = pd.concat([h - l, (h - pc).abs(), (l - pc).abs()], axis=1).max(axis=1)
    d["atr"] = rma(tr, p.atr_len)
    # ADX
    upm, dnm = h.diff(), -l.diff()
    pdm = pd.Series(np.where((upm > dnm) & (upm > 0), upm, 0.0), index=d.index)
    ndm = pd.Series(np.where((dnm > upm) & (dnm > 0), dnm, 0.0), index=d.index)
    atr_a = rma(tr, p.adx_len)
    d["pdi"] = 100 * rma(pdm, p.adx_len) / atr_a
    d["ndi"] = 100 * rma(ndm, p.adx_len) / atr_a
    dx = 100 * (d["pdi"] - d["ndi"]).abs() / (d["pdi"] + d["ndi"]).replace(0, np.nan)
    d["adx"] = rma(dx.fillna(0), p.adx_len)
    d["adx_rising"] = d["adx"] > d["adx"].shift(p.adx_rise_bars) if p.adx_rise_bars else True
    # volume
    d["rvol"] = v / v.rolling(p.rvol_len).mean().shift(1)
    obv = (np.sign(c.diff()).fillna(0) * v).cumsum()
    d["obv"], d["obv_ema"] = obv, obv.ewm(span=p.obv_ema, adjust=False).mean()
    d["rs"] = c / c.shift(p.rs_len) - 1                 # momentum over rs_len bars (ranking only)
    return d


def signals(d: pd.DataFrame, p: Params) -> pd.DataFrame:
    """signal: +1 buy / -1 sell / 0, setup: BREAKOUT/PULLBACK, score 0-6 (how many of the six jobs agree)."""
    c = d["close"]
    # pullback trend gate: ADX strong enough (ADX usually dips during a pullback, so no rising check here;
    # the rising check gates breakouts)
    trend_up = (d["adx"] >= p.adx_min) & (d["pdi"] > d["ndi"])
    trend_dn = (d["adx"] >= p.adx_min) & (d["ndi"] > d["pdi"])
    dir_up, dir_dn = d["macd_hist"] > 0, d["macd_hist"] < 0
    obv_up = (d["obv"] > d["obv_ema"]) if p.use_obv else True
    obv_dn = (d["obv"] < d["obv_ema"]) if p.use_obv else True
    # BREAKOUT: armed by a recent squeeze, close outside the band, MACD agrees, ADX awake and rising, volume
    adx_ok_b = (d["adx"] >= p.adx_breakout_min) & d["adx_rising"]
    bo_long = d["squeeze_recent"].shift(1, fill_value=False) & (c > d["bb_up"]) & dir_up & adx_ok_b \
        & (d["rvol"] >= p.rvol_breakout) & obv_up & (d["rsi"] < 100 - (100 - p.rsi_max) / 2)
    bo_short = d["squeeze_recent"].shift(1, fill_value=False) & (c < d["bb_lo"]) & dir_dn & adx_ok_b \
        & (d["rvol"] >= p.rvol_breakout) & obv_dn & (d["rsi"] > (100 - p.rsi_max) / 2)
    # PULLBACK: trend + direction, RSI dipped into the zone, now back through the trigger, not stretched
    rmin = d["rsi"].rolling(p.pb_bars).min().shift(1)
    rmax = d["rsi"].rolling(p.pb_bars).max().shift(1)
    pb_long = trend_up & dir_up & (rmin >= p.pb_lo) & (rmin <= p.pb_hi) & (d["rsi"] > p.pb_trigger) \
        & (d["rsi"].shift(1) <= p.pb_trigger) & (d["rsi"] < p.rsi_max) & (c > d["bb_mid"]) \
        & (d["rvol"] >= p.rvol_pullback) & obv_up
    s_lo, s_hi, s_tr = 100 - p.pb_hi, 100 - p.pb_lo, 100 - p.pb_trigger
    pb_short = trend_dn & dir_dn & (rmax >= s_lo) & (rmax <= s_hi) & (d["rsi"] < s_tr) \
        & (d["rsi"].shift(1) >= s_tr) & (d["rsi"] > 100 - p.rsi_max) & (c < d["bb_mid"]) \
        & (d["rvol"] >= p.rvol_pullback) & obv_dn
    long_ = (bo_long & p.use_breakout) | (pb_long & p.use_pullback)
    short_ = (bo_short & p.use_breakout) | (pb_short & p.use_pullback)
    if not p.allow_long:
        long_ &= False
    if not p.allow_short:
        short_ &= False
    d = d.copy()
    d["signal"] = np.where(long_, 1, np.where(short_, -1, 0))
    d.loc[long_ & short_, "signal"] = 0
    bo_on = (bo_long | bo_short) & p.use_breakout
    pb_on = (pb_long | pb_short) & p.use_pullback
    d["setup"] = np.where(bo_on, "BREAKOUT", np.where(pb_on, "PULLBACK", ""))
    d.loc[d["signal"] == 0, "setup"] = ""
    up_score = (d["adx"] >= p.adx_min).astype(int) + dir_up.astype(int) + d["squeeze_recent"].astype(int) \
        + ((d["rsi"] > 50) & (d["rsi"] < p.rsi_max)).astype(int) + (d["rvol"] >= 1).astype(int) \
        + (d["obv"] > d["obv_ema"]).astype(int)
    dn_score = (d["adx"] >= p.adx_min).astype(int) + dir_dn.astype(int) + d["squeeze_recent"].astype(int) \
        + ((d["rsi"] < 50) & (d["rsi"] > 100 - p.rsi_max)).astype(int) + (d["rvol"] >= 1).astype(int) \
        + (d["obv"] < d["obv_ema"]).astype(int)
    d["score"] = np.where(dir_dn, -dn_score, up_score)        # +6 strongest long ... -6 strongest short
    return d


# ---------------------------------------------------------------- costs
def charges(buy_v: float, sell_v: float, product: str) -> float:
    """NSE equity, Rs 20 per order (2 orders). MIS: STT 0.025% sell, stamp 0.003% buy.
    CNC: STT 0.1% both sides, stamp 0.015% buy. NSE txn 0.00297%, SEBI Rs 10/crore, GST 18% on brokerage+txn+SEBI."""
    brok = 2 * min(20.0, 0.0003 * max(buy_v, sell_v)) if product == "MIS" else 40.0
    turn = buy_v + sell_v
    stt = 0.00025 * sell_v if product == "MIS" else 0.001 * turn
    txn, sebi = 0.0000297 * turn, 0.000001 * turn
    stamp = (0.00003 if product == "MIS" else 0.00015) * buy_v
    return brok + stt + txn + sebi + stamp + 0.18 * (brok + txn + sebi)


# ---------------------------------------------------------------- backtest
def _hm(ts) -> str:
    return ts.strftime("%H:%M")


def backtest(d: pd.DataFrame, p: Params, symbol: str = "") -> tuple:
    """Returns (trades DataFrame, equity Series). One position at a time."""
    rows, pos = [], None
    idx = d.index
    O, H, L, C = d["open"].values, d["high"].values, d["low"].values, d["close"].values
    ATR, SIG, SETUP = d["atr"].values, d["signal"].values, d["setup"].values
    SCORE = d["score"].values if "score" in d else np.zeros(len(d))
    RVOL = d["rvol"].values if "rvol" in d else np.zeros(len(d))
    RS = d["rs"].values if "rs" in d else np.zeros(len(d))
    ADX = d["adx"].values if "adx" in d else np.zeros(len(d))
    slip = p.slippage_bps / 10000.0
    eq, eq_t = 0.0, []

    def close(i, px, why):
        nonlocal pos, eq
        side = pos["side"]
        fill = px * (1 - slip) if side > 0 else px * (1 + slip)
        q = pos["qty"]
        buy_v, sell_v = (pos["fill"] * q, fill * q) if side > 0 else (fill * q, pos["fill"] * q)
        gross = side * (fill - pos["fill"]) * q
        ch = charges(buy_v, sell_v, p.product)
        rows.append({"symbol": symbol, "side": "LONG" if side > 0 else "SHORT", "setup": pos["setup"],
                     "entry_time": idx[pos["i"]], "entry": round(pos["fill"], 2), "stop0": round(pos["stop0"], 2),
                     "exit_time": idx[i], "exit": round(fill, 2), "qty": q, "bars": i - pos["i"], "reason": why,
                     "gross": round(gross, 2), "charges": round(ch, 2), "net": round(gross - ch, 2),
                     "R": round((side * (fill - pos["fill"])) / pos["risk_ps"], 2) if pos["risk_ps"] else 0.0,
                     "score": pos["score"], "rvol": pos["rvol"], "rs": pos["rs"], "adx": pos["adx"]})
        eq += gross - ch
        pos = None

    for i in range(1, len(d)):
        t = idx[i]
        new_day = t.date() != idx[i - 1].date()
        # 1) intraday: a position left from yesterday (data gap) is closed at this open
        if pos and p.intraday and new_day:
            close(i, O[i], "EOD (gap)")
        # 2) manage the open position inside bar i
        if pos:
            side = pos["side"]
            # gap through the stop at the open
            if (side > 0 and O[i] <= pos["stop"]) or (side < 0 and O[i] >= pos["stop"]):
                close(i, O[i], "Stop (gap)")
            else:
                hit_stop = (L[i] <= pos["stop"]) if side > 0 else (H[i] >= pos["stop"])
                hit_tgt = pos["tgt"] is not None and ((H[i] >= pos["tgt"]) if side > 0 else (L[i] <= pos["tgt"]))
                if hit_stop:
                    close(i, pos["stop"], "Trail stop" if pos["trailed"] else "Stop")
                elif hit_tgt:
                    close(i, pos["tgt"], "Target")
        if pos:
            side = pos["side"]
            # trail on the bar's close (used from the next bar)
            pos["best"] = max(pos["best"], H[i]) if side > 0 else min(pos["best"], L[i])
            if p.exit_low_n > 0 and i - pos["i"] >= 0:
                lo_ = i - p.exit_low_n + 1
                if lo_ >= 0:
                    ch = L[lo_:i + 1].min() if side > 0 else H[lo_:i + 1].max()
                    if (side > 0 and ch > pos["stop"]) or (side < 0 and ch < pos["stop"]):
                        pos["stop"], pos["trailed"] = ch, True
            if p.trail_atr > 0 and not math.isnan(ATR[i]):
                tr = pos["best"] - p.trail_atr * ATR[i] if side > 0 else pos["best"] + p.trail_atr * ATR[i]
                if (side > 0 and tr > pos["stop"]) or (side < 0 and tr < pos["stop"]):
                    pos["stop"], pos["trailed"] = tr, True
            last_bar_of_day = i + 1 >= len(d) or idx[i + 1].date() != t.date()
            if p.intraday and (_hm(t) >= p.eod_exit or last_bar_of_day):
                close(i, C[i], "EOD")
            elif p.max_bars and i - pos["i"] >= p.max_bars:
                close(i, C[i], "Time")
            elif p.exit_on_opposite and SIG[i] == -side:
                close(i + 1 if i + 1 < len(d) else i, O[i + 1] if i + 1 < len(d) else C[i], "Opposite signal")
        # 3) new entry: signal on bar i's close, filled at bar i+1's open
        if pos is None and SIG[i] != 0 and i + 1 < len(d) and not math.isnan(ATR[i]):
            if p.intraday:
                if not (p.first_entry <= _hm(t) <= p.last_entry) or idx[i + 1].date() != t.date():
                    eq_t.append((t, eq))
                    continue
            side = int(SIG[i])
            o = O[i + 1]
            fill = o * (1 + slip) if side > 0 else o * (1 - slip)
            stop = fill - side * p.atr_stop * ATR[i]
            risk_ps = abs(fill - stop)
            if p.position_value > 0:
                qty = int(p.position_value // fill)
            else:
                qty = int(min(p.risk_per_trade / risk_ps if risk_ps > 0 else 0, p.capital / fill))
            if qty >= 1:
                pos = {"i": i + 1, "side": side, "fill": fill, "stop": stop, "stop0": stop, "risk_ps": risk_ps,
                       "tgt": fill + side * p.target_r * risk_ps if p.target_r > 0 else None, "qty": qty,
                       "best": fill, "trailed": False, "setup": SETUP[i], "score": int(abs(SCORE[i])),
                       "rvol": round(float(RVOL[i]), 2) if not math.isnan(RVOL[i]) else 0.0,
                       "rs": round(float(RS[i]), 4) if not math.isnan(RS[i]) else -9.0,
                       "adx": round(float(ADX[i]), 1) if not math.isnan(ADX[i]) else 0.0}
                # the entry bar itself (i+1) is managed in the next loop step
        eq_t.append((t, eq))
    if pos:
        close(len(d) - 1, C[-1], "End of data")
    tr = pd.DataFrame(rows)
    eqs = pd.Series([e for _, e in eq_t], index=[t for t, _ in eq_t], name="equity")
    return tr, eqs


def stats(tr: pd.DataFrame, p: Params) -> dict:
    if tr.empty:
        return {"trades": 0}
    w, l = tr[tr.net > 0], tr[tr.net <= 0]
    cum = tr.net.cumsum()
    dd = (cum - cum.cummax()).min()
    return {"trades": int(len(tr)), "win_rate_pct": round(100 * len(w) / len(tr), 1),
            "profit_factor": round(w.net.sum() / -l.net.sum(), 2) if l.net.sum() < 0 else None,
            "gross": round(tr.gross.sum(), 0), "charges": round(tr.charges.sum(), 0), "net": round(tr.net.sum(), 0),
            "avg_net_per_trade": round(tr.net.mean(), 0), "avg_R": round(tr.R.mean(), 3),
            "max_drawdown": round(dd, 0), "return_on_capital_pct": round(100 * tr.net.sum() / p.capital, 2),
            "long_trades": int((tr.side == "LONG").sum()), "short_trades": int((tr.side == "SHORT").sum()),
            "breakout_trades": int((tr.setup == "BREAKOUT").sum()), "pullback_trades": int((tr.setup == "PULLBACK").sum()),
            "exits": tr.reason.value_counts().to_dict()}


# ---------------------------------------------------------------- data
def load_csv(path: str) -> pd.DataFrame:
    d = pd.read_csv(path)
    d.columns = [c.strip().lower() for c in d.columns]
    tcol = next((c for c in ("datetime", "date", "timestamp", "time") if c in d.columns), d.columns[0])
    t = d[tcol]
    if np.issubdtype(t.dtype, np.number):            # epoch seconds (Fyers style)
        t = pd.to_datetime(t, unit="s", utc=True).dt.tz_convert("Asia/Kolkata")
    else:
        t = pd.to_datetime(t)
    if getattr(t.dt, "tz", None) is not None:
        t = t.dt.tz_convert("Asia/Kolkata").dt.tz_localize(None)
    d.index = t
    d = d.rename(columns={"vol": "volume"})
    need = ["open", "high", "low", "close", "volume"]
    miss = [c for c in need if c not in d.columns]
    if miss:
        raise SystemExit(f"{path}: missing columns {miss} (need datetime, open, high, low, close, volume)")
    return d[need].astype(float).sort_index().loc[lambda x: ~x.index.duplicated()]


def load_yf(symbol: str, preset: str, period: str = None) -> pd.DataFrame:
    import yfinance as yf
    tk = symbol if "." in symbol or symbol.startswith("^") else symbol + ".NS"
    per = period or {"5m": "60d", "15m": "60d", "1h": "730d", "1d": "10y"}[preset]
    d = yf.download(tk, period=per, interval=YF_INTERVAL[preset], progress=False, auto_adjust=False)
    if d.empty:
        raise SystemExit(f"yfinance returned nothing for {tk}")
    if isinstance(d.columns, pd.MultiIndex):
        d.columns = d.columns.get_level_values(0)
    d.columns = [c.lower() for c in d.columns]
    if d.index.tz is not None:
        d.index = d.index.tz_convert("Asia/Kolkata").tz_localize(None)
    return d[["open", "high", "low", "close", "volume"]].astype(float)


def load_fyers(symbol: str, preset: str, start: str, end: str) -> pd.DataFrame:
    """Fyers /history (needs FYERS_CLIENT_ID + FYERS_ACCESS_TOKEN in the environment, or Ganesh's
    modules.ftoken.FyersApp next to this file). Intraday in 100-day chunks, daily in 365-day chunks."""
    try:
        import modules.ftoken as tk                     # Ganesh's local login helper (dwndta.py style)
        fy = tk.FyersApp().get_fyers_obj()
    except Exception:
        from fyers_apiv3 import fyersModel
        cid, tok = os.environ.get("FYERS_CLIENT_ID"), os.environ.get("FYERS_ACCESS_TOKEN")
        if not (cid and tok):
            raise SystemExit("Fyers: set FYERS_CLIENT_ID and FYERS_ACCESS_TOKEN, or put modules/ftoken.py next to this file")
        fy = fyersModel.FyersModel(client_id=cid, token=tok, is_async=False, log_path="")
    sym = symbol if ":" in symbol else f"NSE:{symbol}-EQ"
    a, b = pd.Timestamp(start), pd.Timestamp(end)
    step = pd.Timedelta(days=365 if preset == "1d" else 100)
    rows = []
    while a <= b:
        e = min(b, a + step - pd.Timedelta(days=1))
        r = fy.history({"symbol": sym, "resolution": FY_RES[preset], "date_format": "1",
                        "range_from": a.strftime("%Y-%m-%d"), "range_to": e.strftime("%Y-%m-%d"), "cont_flag": "1"})
        rows += (r or {}).get("candles") or []
        a = e + pd.Timedelta(days=1)
    if not rows:
        raise SystemExit(f"Fyers returned no candles for {sym}")
    d = pd.DataFrame(rows, columns=["t", "open", "high", "low", "close", "volume"])
    d.index = pd.to_datetime(d["t"], unit="s", utc=True).dt.tz_convert("Asia/Kolkata").dt.tz_localize(None)
    return d[["open", "high", "low", "close", "volume"]].astype(float).sort_index().loc[lambda x: ~x.index.duplicated()]


SPLIT_RATIOS = [1/2, 1/3, 2/3, 1/4, 3/4, 1/5, 2/5, 1/10, 1/20, 1/50, 1/100, 4/5, 2, 3, 4, 5, 10]


def split_adjust(d: pd.DataFrame):
    """Back-adjust unadjusted data (your GitHub 1-min files are not split-adjusted): a day whose open /
    previous close is outside 0.6-1.67 and within 4% of a split/bonus ratio scales every earlier bar by
    that ratio (volume by its inverse). Other big jumps are left alone and reported."""
    day = d.index.normalize()
    jump = (d["open"].groupby(day).first() / d["close"].groupby(day).last().shift(1)).dropna()
    fixes, odd = [], []
    for dt, r in jump[(jump < 0.6) | (jump > 1.67)].items():
        k = min(SPLIT_RATIOS, key=lambda x: abs(r / x - 1))
        if abs(r / k - 1) <= 0.04:
            fixes.append((dt, k))
            m = d.index < dt
            d.loc[m, ["open", "high", "low", "close"]] *= k
            d.loc[m, "volume"] /= k
        else:
            odd.append((dt, r))
    return d, fixes, odd


def load_parquet_1m(paths: list) -> pd.DataFrame:
    """Your 1-min parquet (Date/datetime column or index, OHLC, Volume). Several files of one stock
    (2018-2025 + 2026 folders) are merged; duplicates dropped (last wins); 09:15-15:29 only."""
    fr = []
    for f in paths:
        d = pd.read_parquet(f)
        if not any(str(c).lower() in ("date", "datetime", "timestamp", "time") for c in d.columns):
            d = d.reset_index()
        d.columns = [str(c).lower() for c in d.columns]
        dc = next(c for c in ("date", "datetime", "timestamp", "time", "index") if c in d.columns)
        x = d[dc]
        if pd.api.types.is_numeric_dtype(x):
            x = pd.to_datetime(x, unit="ms" if x.max() > 1e11 else "s", utc=True)
        x = pd.to_datetime(x)
        if getattr(x.dt, "tz", None) is not None:
            x = x.dt.tz_convert("Asia/Kolkata").dt.tz_localize(None)
        d["dt"] = x
        if "volume" not in d.columns:
            d["volume"] = 0.0
        fr.append(d[["dt", "open", "high", "low", "close", "volume"]])
    d = pd.concat(fr).drop_duplicates("dt", keep="last").set_index("dt").sort_index()
    t = d.index.hour * 60 + d.index.minute
    return d[(t >= 555) & (t <= 929)].astype(float)


def resample_1m(m1: pd.DataFrame, preset: str) -> pd.DataFrame:
    """1-min -> 5m / 15m / 1h (bars anchored at 09:15: 09:15-10:15 ... 15:15-15:30) / 1d."""
    o = {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
    if preset == "1d":
        g = m1.groupby(m1.index.normalize()).agg(o)
        return g.dropna(subset=["close"])
    rule = {"5m": "5min", "15m": "15min", "1h": "60min"}[preset]
    return m1.resample(rule, origin="start_day", offset="15min", label="left", closed="left").agg(o).dropna(subset=["close"])


def parquet_jobs(paths: list, symbols: list = None) -> dict:
    """{SYMBOL: [files]} from files and/or folders; same file name in several folders = one stock."""
    import glob
    out = {}
    for p_ in paths:
        files = sorted(glob.glob(os.path.join(p_, "*.parquet"))) if os.path.isdir(p_) else [p_]
        for f in files:
            out.setdefault(os.path.splitext(os.path.basename(f))[0].upper(), []).append(f)
    if symbols:
        want = {x.upper() for x in symbols}
        out = {k: v for k, v in out.items() if k in want}
    return dict(sorted(out.items()))


def session_only(d: pd.DataFrame) -> pd.DataFrame:
    hm = d.index.strftime("%H:%M")
    return d[(hm >= "09:15") & (hm < "15:30")]


# ---------------------------------------------------------------- CLI
def build_params(preset: str, overrides: list, json_path: str = None) -> Params:
    p = Params(**PRESETS[preset])
    if json_path:
        for k, v in json.load(open(json_path)).items():
            setattr(p, k, v)
    for kv in overrides or []:
        k, v = kv.split("=", 1)
        cur = getattr(p, k)                 # AttributeError for an unknown name: on purpose
        setattr(p, k, (v.lower() in ("1", "true", "yes")) if isinstance(cur, bool) else type(cur)(v))
    return p


def run_one(d: pd.DataFrame, p: Params, name: str, out: str, preset: str, write_signals: bool = True):
    if p.intraday:
        d = session_only(d)
    x = signals(indicators(d, p), p)
    tr, _ = backtest(x, p, name)
    os.makedirs(os.path.join(out, preset), exist_ok=True)
    base = os.path.join(out, preset, f"{name}_{preset}")
    if write_signals:
        x[x["signal"] != 0][["open", "high", "low", "close", "volume", "signal", "setup", "score", "rsi", "adx",
                         "macd_hist", "bw_rank", "rvol", "atr"]].round(3).to_csv(base + "_signals.csv")
    tr.to_csv(base + "_trades.csv", index=False)
    s = stats(tr, p)
    s.pop("exits", None)
    s.update(symbol=name, preset=preset, bars=len(x), first=str(x.index[0]), last=str(x.index[-1]))
    return s, tr


RANKS = {"score": ["score", "rvol"], "rs": ["rs", "score"], "adx": ["adx", "score"], "rvol": ["rvol", "score"]}


def portfolio(t: pd.DataFrame, capital: float, per_trade: float, max_open: int, rank: str = "score",
              compound_pct: float = 0.0, product: str = "CNC", slippage_bps: float = 0.0) -> tuple:
    """Replay every stock's trades as ONE account: a trade is taken only when fewer than max_open are open
    and free cash >= its cost. Signals at the same entry time are ranked by score, then relative volume.
    Cash is released (with the trade's net P&L) at its exit. Equity is realised P&L (closed trades).
    compound_pct > 0: each trade is compound_pct % of realised equity at its entry (qty, P&L and charges
    recomputed at that size from the trade's own entry and exit prices) instead of a fixed per_trade.
    Approximation: each stock's trade list assumed every signal was taken; a skipped trade does not let
    that stock take a different trade during the same window."""
    t = t.copy()
    t["entry_time"], t["exit_time"] = pd.to_datetime(t["entry_time"]), pd.to_datetime(t["exit_time"])
    t["cost_in"] = t["entry"] * t["qty"]
    for col in ("score", "rvol", "rs", "adx"):
        if col not in t:
            t[col] = 0.0
    keys = RANKS[rank]
    t = t.sort_values(["entry_time"] + keys, ascending=[True, False, False]).reset_index(drop=True)
    import heapq
    open_h, cash, taken, skipped_slots, skipped_cash = [], capital, [], 0, 0
    realised = capital
    resized = {}
    for r in t.itertuples():
        while open_h and open_h[0][0] <= r.entry_time:
            ex_t, _, back, pnl = heapq.heappop(open_h)
            cash += back
            realised += pnl
        if len(open_h) >= max_open:
            skipped_slots += 1
            continue
        if compound_pct > 0:
            size_ = realised * compound_pct / 100.0
            q = int(size_ // r.entry)
            if q < 1:
                skipped_cash += 1
                continue
            sgn = 1 if r.side == "LONG" else -1
            gross = sgn * (r.exit - r.entry) * q
            bv, sv = (r.entry * q, r.exit * q) if sgn > 0 else (r.exit * q, r.entry * q)
            ch = charges(bv, sv, product)
            cost_in, net = r.entry * q, gross - ch
            resized[r.Index] = (q, round(gross, 2), round(ch, 2), round(net, 2))
        else:
            cost_in, net = r.cost_in, r.net
            if cost_in > per_trade * 1.0001:
                skipped_cash += 1
                continue
        if cost_in > cash:
            skipped_cash += 1
            continue
        cash -= cost_in
        heapq.heappush(open_h, (r.exit_time, r.Index, cost_in + net, net))
        taken.append(r.Index)
    for col in ("gross", "charges", "net"):
        t[col] = t[col].astype(float)
    for i_, (q, g, c_, n_) in resized.items():
        t.loc[i_, ["qty", "gross", "charges", "net"]] = [q, g, c_, n_]
    pt = t.loc[taken].sort_values("exit_time").reset_index(drop=True)
    eq = capital + pt.net.cumsum()
    peak = eq.cummax()
    dd = (eq - peak)
    days = max(1.0, (pt.exit_time.max() - pt.entry_time.min()).days) if len(pt) else 1.0
    final = capital + pt.net.sum()
    w, l = pt[pt.net > 0], pt[pt.net <= 0]
    st = {"rank": rank, "capital": capital, "per_trade": f"{compound_pct:g}% of equity" if compound_pct > 0 else per_trade, "max_open": max_open, "signals": int(len(t)),
          "taken": int(len(pt)), "skipped_full": skipped_slots, "skipped_cash": skipped_cash,
          "win_rate_pct": round(100 * len(w) / len(pt), 1) if len(pt) else 0,
          "profit_factor": round(w.net.sum() / -l.net.sum(), 2) if len(l) and l.net.sum() < 0 else None,
          "gross": round(pt.gross.sum(), 0), "charges": round(pt.charges.sum(), 0), "net": round(pt.net.sum(), 0),
          "final_equity": round(final, 0), "return_pct": round(100 * (final / capital - 1), 1),
          "cagr_pct": round(100 * ((final / capital) ** (365.25 / days) - 1), 1) if final > 0 else None,
          "max_drawdown": round(dd.min(), 0) if len(pt) else 0,
          "max_drawdown_pct": round(100 * (dd / peak).min(), 1) if len(pt) else 0,
          "avg_hold_bars": round(pt.bars.mean(), 1) if len(pt) else 0,
          "by_year": {int(k): round(v, 0) for k, v in pt.net.groupby(pt.exit_time.dt.year).sum().items()},
          "by_setup": {k: {"trades": int(len(g)), "win_rate_pct": round(100 * (g.net > 0).mean(), 1),
                           "net": round(g.net.sum(), 0)} for k, g in pt.groupby("setup")}}
    return pt, st


def load_regime(spec: str, parquet_paths: list = None) -> pd.Series:
    """Daily close of the index used as the market filter. spec = a file (.parquet 1-min or daily, or .csv)
    or a file name found in the --parquet folders (e.g. NIFTY50-INDEX)."""
    path = spec if os.path.exists(spec) else None
    if path is None and parquet_paths:
        hit = parquet_jobs(parquet_paths, [spec])
        if hit:
            files = list(hit.values())[0]
            m = load_parquet_1m(files)
            return m["close"].groupby(m.index.normalize()).last().dropna()
    if path is None:
        raise SystemExit(f"--regime: {spec} not found (give a file path or a file name in the --parquet folders)")
    if path.endswith(".parquet"):
        m = load_parquet_1m([path])
    else:
        m = load_csv(path)
    return m["close"].groupby(m.index.normalize()).last().dropna()


def regime_filter(t: pd.DataFrame, close: pd.Series, ma: int) -> pd.DataFrame:
    """Keep longs only when the index's last close BEFORE the entry day is above its ma-day average
    (shorts only when below). No look-ahead: the day of the entry itself is never used."""
    sma = close.rolling(ma).mean()
    up = (close > sma).where(sma.notna())
    up.index = pd.to_datetime(up.index)
    ent = pd.to_datetime(t["entry_time"]).dt.normalize()
    prev = up.shift(1)                                  # value known before each date's session
    state = prev.reindex(prev.index.union(ent.unique())).ffill().reindex(ent).values
    ok = np.where(t["side"].values == "LONG", state == True, state == False)  # noqa: E712
    return t[ok]


def _work(job):
    """One stock, every requested preset. Returns (name, [stats], {preset: trades DataFrame}, log)."""
    name, kind, arg, presets, cfg = job
    out, log, stats_, trades = cfg["out"], [], [], {}
    try:
        if kind == "parquet":
            m1 = load_parquet_1m(arg)
            if len(m1) < 1000:
                return name, [], {}, f"{name}: skipped (too little data, {len(m1)} 1-min rows)"
            if m1["volume"].fillna(0).sum() == 0:
                return name, [], {}, f"{name}: skipped (index / no volume, not tradable as a stock)"
            if not cfg["no_split_adjust"]:
                m1, fixes, odd = split_adjust(m1)
                if fixes or odd:
                    log.append(f"{name}: split-adjusted {[(str(d_.date()), round(k, 3)) for d_, k in fixes]}"
                               + (f", UNEXPLAINED jumps {[(str(d_.date()), round(k, 2)) for d_, k in odd]}" if odd else ""))
        for pr in presets:
            if kind == "parquet":
                d = resample_1m(m1, pr)
            elif kind == "csv":
                d = load_csv(arg)
            elif kind == "yf":
                d = load_yf(arg, pr)
            else:
                d = load_fyers(arg, pr, cfg["start"] or str((pd.Timestamp.today() - pd.Timedelta(days=365)).date()),
                               cfg["end"] or str(pd.Timestamp.today().date()))
            if cfg["start"]:
                d = d[d.index >= pd.Timestamp(cfg["start"])]
            if cfg["end"]:
                d = d[d.index < pd.Timestamp(cfg["end"]) + pd.Timedelta(days=1)]
            if len(d) < 200:
                log.append(f"{name} {pr}: skipped (only {len(d)} bars)")
                continue
            p = build_params(pr, cfg["set"], cfg["params"])
            s, tr = run_one(d, p, name, out, pr, cfg["signals"])
            stats_.append(s)
            trades[pr] = tr
            log.append(f"{name:>14} {pr:>3}: trades {s.get('trades', 0):>4}  win {s.get('win_rate_pct', '-')}%  "
                       f"PF {s.get('profit_factor', '-')}  net Rs {s.get('net', 0):,.0f}  maxDD Rs {s.get('max_drawdown', 0):,.0f}")
    except BaseException as e:                       # noqa: BLE001  one bad file never stops the run
        log.append(f"{name}: skipped ({e})")
    return name, stats_, trades, "\n".join(log)


def main():
    ap = argparse.ArgumentParser(description="Composite RSI/BB/MACD/ATR/ADX/volume signals + backtest")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--csv", nargs="+", help="OHLCV CSV file(s): datetime,open,high,low,close,volume")
    src.add_argument("--yf", nargs="+", help="NSE symbols via yfinance (RELIANCE, TCS ...; 5m/15m = last 60 days)")
    src.add_argument("--fyers", nargs="+", help="NSE symbols via Fyers history (RELIANCE or NSE:RELIANCE-EQ)")
    src.add_argument("--parquet", nargs="+", help="your 1-min parquet files or folders (e.g. the 2018-2025 and 2026 "
                                                  "folders together); every stock in them, resampled to each preset")
    ap.add_argument("--symbols", nargs="*", help="with --parquet: only these stocks (file names)")
    ap.add_argument("--symbols-file", help="with --parquet: a list of stocks to use, e.g. nifty200.csv (NSE index "
                                           "file with a Symbol column) or a text file with one symbol per line")
    ap.add_argument("--exclude", nargs="*", default=[], help="with --parquet: file names to leave out")
    ap.add_argument("--no-split-adjust", action="store_true", help="with --parquet: data is already split-adjusted")
    ap.add_argument("--preset", nargs="+", required=True, choices=list(PRESETS) + ["all"],
                    help="5m / 15m intraday, 1h / 1d swing, several, or all")
    ap.add_argument("--start", default=None, help="start YYYY-MM-DD")
    ap.add_argument("--end", default=None, help="end YYYY-MM-DD")
    ap.add_argument("--set", nargs="*", default=[], help="override parameters, e.g. adx_min=25 atr_stop=2 allow_short=false")
    ap.add_argument("--params", help="JSON file of parameter overrides")
    ap.add_argument("--portfolio", nargs=3, type=float, metavar=("CAPITAL", "PER_TRADE", "MAX_OPEN"),
                    help="one-account test, e.g. --portfolio 250000 15000 10: each trade = PER_TRADE rupees, at most "
                         "MAX_OPEN open, needs free cash")
    ap.add_argument("--regime", help="index file or name for the market filter, e.g. NIFTY50-INDEX (portfolio test)")
    ap.add_argument("--compound", type=float, default=0.0, metavar="PCT",
                    help="with --portfolio: each trade = PCT %% of current (realised) equity, e.g. 10, instead of PER_TRADE")
    ap.add_argument("--rank", nargs="+", default=["score"], choices=list(RANKS),
                    help="how the portfolio picks when more signals than free slots: score, rs (relative strength), "
                         "adx, rvol; several = one PORTFOLIO line each")
    ap.add_argument("--regime-ma", nargs="+", type=int, default=[200], help="index moving averages to test, e.g. 100 200")
    ap.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) - 1), help="parallel stocks")
    ap.add_argument("--no-signals", action="store_true", help="skip the per-stock signals CSVs (faster for 500 stocks)")
    ap.add_argument("--out", default="results", help="output folder")
    ap.add_argument("--show-params", action="store_true")
    a = ap.parse_args()
    presets = list(PRESETS) if "all" in a.preset else list(dict.fromkeys(a.preset))
    if a.portfolio:                                   # fixed rupees per trade for every stock
        a.set = list(a.set) + [f"position_value={a.portfolio[1]}", f"capital={a.portfolio[0]}"]
    if a.show_params:
        for pr in presets:
            print(pr, json.dumps(asdict(build_params(pr, a.set, a.params))))
    cfg = {"out": a.out, "start": a.start, "end": a.end, "set": a.set, "params": a.params,
           "no_split_adjust": a.no_split_adjust, "signals": not a.no_signals}
    if a.csv:
        jobs = [(os.path.splitext(os.path.basename(f))[0], "csv", f, presets, cfg) for f in a.csv]
    elif a.yf:
        jobs = [(s, "yf", s, presets, cfg) for s in a.yf]
    elif a.fyers:
        jobs = [(s.split(":")[-1].replace("-EQ", ""), "fyers", s, presets, cfg) for s in a.fyers]
    else:
        if a.symbols_file:
            if a.symbols_file.lower().endswith(".csv"):
                sf = pd.read_csv(a.symbols_file)
                col = next((c for c in sf.columns if c.strip().lower() == "symbol"), sf.columns[0])
                lst = [str(x).strip() for x in sf[col].dropna()]
            else:
                lst = [ln.strip() for ln in open(a.symbols_file) if ln.strip()]
            a.symbols = (a.symbols or []) + lst
        ex = {x.upper() for x in a.exclude}
        found = parquet_jobs(a.parquet, a.symbols)
        if a.symbols:
            miss = sorted({x.upper() for x in a.symbols} - set(found))
            print(f"{len(found)} of {len({x.upper() for x in a.symbols})} listed stocks found in the folders"
                  + (f"; missing: {', '.join(miss[:20])}{' ...' if len(miss) > 20 else ''}" if miss else ""))
        idx = [s for s in found if "INDEX" in s or s.startswith(("NIFTY", "INDIAVIX", "SENSEX", "BANKNIFTY", "FINNIFTY"))]
        if idx:
            print(f"ignoring {len(idx)} index files: {', '.join(idx[:12])}{' ...' if len(idx) > 12 else ''}")
        jobs = [(s, "parquet", f, presets, cfg) for s, f in found.items() if s not in ex and s not in idx]
        if not jobs:
            raise SystemExit("no .parquet files found")
    os.makedirs(a.out, exist_ok=True)
    print(f"{len(jobs)} stocks x {presets}, {a.workers} workers")
    allstats, alltr = [], {pr: [] for pr in presets}
    if a.workers > 1 and len(jobs) > 1:
        from concurrent.futures import ProcessPoolExecutor, as_completed
        with ProcessPoolExecutor(a.workers) as ex:
            futs = [ex.submit(_work, j) for j in jobs]
            for n, f in enumerate(as_completed(futs), 1):
                name, st, trs, log = f.result()
                print(f"[{n}/{len(jobs)}] " + log if log else f"[{n}/{len(jobs)}] {name}", flush=True)
                allstats += st
                for pr, t in trs.items():
                    alltr[pr].append(t)
    else:
        for n, j in enumerate(jobs, 1):
            name, st, trs, log = _work(j)
            print(f"[{n}/{len(jobs)}] " + log, flush=True)
            allstats += st
            for pr, t in trs.items():
                alltr[pr].append(t)
    summary = {}
    for pr in presets:
        ts = [t for t in alltr[pr] if not t.empty]
        if not ts:
            continue
        t = pd.concat(ts, ignore_index=True).sort_values("exit_time").reset_index(drop=True)
        t.to_csv(os.path.join(a.out, f"ALL_{pr}_trades.csv"), index=False)
        p = build_params(pr, a.set, a.params)
        summary[pr] = stats(t, p)
        summary[pr]["by_setup"] = {k: {"trades": int(len(g)), "win_rate_pct": round(100 * (g.net > 0).mean(), 1),
                                       "net": round(g.net.sum(), 0)} for k, g in t.groupby("setup")}
        summary[pr]["by_side"] = {k: {"trades": int(len(g)), "net": round(g.net.sum(), 0)} for k, g in t.groupby("side")}
        y = pd.to_datetime(t.exit_time).dt.year
        summary[pr]["by_year"] = {int(k): round(v, 0) for k, v in t.net.groupby(y).sum().items()}
        print(f"\nALL {pr}:", json.dumps(summary[pr], default=str))
        if a.portfolio:
            cap, per, mx = a.portfolio
            runs = [("", t)]
            if a.regime:
                rc = load_regime(a.regime, a.parquet)
                runs += [(f"_MA{m}", regime_filter(t, rc, m)) for m in a.regime_ma]
            runs = [(tag + (f"_{rk}" if len(a.rank) > 1 else ""), tt, rk) for tag, tt in runs for rk in a.rank]
            for tag, tt, rk in runs:
                pp = build_params(pr, a.set, a.params)
                pt, pst = portfolio(tt, cap, per, int(mx), rk, a.compound, pp.product)
                pt.to_csv(os.path.join(a.out, f"PORTFOLIO_{pr}{tag}_trades.csv"), index=False)
                eq = (cap + pt.net.cumsum()).rename("equity")
                pd.DataFrame({"exit_time": pt.exit_time, "equity": eq}).to_csv(
                    os.path.join(a.out, f"PORTFOLIO_{pr}{tag}_equity.csv"), index=False)
                summary[pr]["portfolio" + tag] = pst
                ma_ = tag.split("_")[1][2:] if tag.startswith("_MA") else ""
                label = (f" (index above {ma_}-day average" if ma_ else " (") + f"{', ' if ma_ else ''}rank by {rk})"
                print(f"\nPORTFOLIO {pr}{tag}{label}:", json.dumps(pst, default=str))
    pd.DataFrame(allstats).to_csv(os.path.join(a.out, "per_stock_summary.csv"), index=False)
    json.dump({"presets": presets, "params": {pr: asdict(build_params(pr, a.set, a.params)) for pr in presets},
               "all": summary}, open(os.path.join(a.out, "summary.json"), "w"), indent=1, default=str)


if __name__ == "__main__":
    main()
