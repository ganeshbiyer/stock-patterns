"""Recommendations: Swing and Positional picks per country, built from the
latest scan results (data/scanner/screen_state/<market>/) and local candles.

Each pick carries a score, the reasons behind it, entry / stop / target,
the two nearest supports and resistances, and the next corporate event.

    Swing       days to ~3 weeks. A fresh signal (last 3 bars) or a setup
                within 3% of its trigger from Donchian breakout, VCP,
                Follow The Leaders or CAR + Darvas. Close above the 20 and
                50 DMA, RVOL >= 1.2 (best of the last 3 bars), R:R >= 2.
                Levels from daily swing points.
    Positional  weeks to months. Blue sky, Multi-year base, Cycle-high
                breakout or IPO base, or an RS leader (RS rank >= 90).
                Close above a rising 200 DMA, RS rank >= 80, fundamentals
                not Weak. Levels from weekly swing points.

    Composite   (India) today's Composite pullback signals (composite.py,
                the settings Ganesh backtested): entry next open, stop
                entry - 2 x ATR, exit on the 20-day low, no target. Ranked
                by 63-day return (RS).
                Nifty 200 only, NIFTY 50 > 100 DMA. Each trade comp_pct % of
                current equity (comp_equity, compounding), at most
                comp_max_open open.

India drops ASM/GSM stocks from Swing/Positional; events come from the NSE calendar
(data/market_data/events/events.json). US events are earnings dates from
yfinance, cached once a day.

Output: data/market_data/recommendations/<country>.json. Rebuilt at the end
of every scan run, by the Rebuild button, or when a scan file is newer.
Settings (top_n and thresholds): data/config/recommendations.json.

CLI:  python src/scanners/recommendations.py india|us
"""
from __future__ import annotations

import json
import math
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from scanner_base import (  # type: ignore[import-not-found]  # noqa: E402
    DATA_DIR,
    atomic_write_json,
    load_local_candles,
    load_markets,
    load_universe,
)

OUT_DIR = DATA_DIR / "market_data" / "recommendations"
STATE_DIR = DATA_DIR / "scanner" / "screen_state"
CONFIG_PATH = DATA_DIR / "config" / "recommendations.json"

SWING_SCANS = ("Donchian breakout", "VCP", "Follow The Leaders", "CAR + Darvas")
POS_SCANS = ("Blue sky", "Multi-year base", "Cycle-high breakout", "IPO base")
COMP_SCAN = "Composite pullback"

DEFAULTS = {
    "top_n": 10,
    "swing_fresh_bars": 3,
    "swing_near_trigger_pct": 3.0,
    "swing_min_rvol": 1.2,
    "swing_min_rr": 2.0,
    "pos_min_rs": 80,
    "rs_leader": 90,
    "event_warn_days": 5,
    # Composite pullback (approved 2027-01-01: Rs 2 lakh, 10% of current equity a trade, max 10 open)
    "comp_equity": 200000.0,
    "comp_pct": 10.0,
    "comp_max_open": 10,
}


def load_settings() -> dict:
    s = dict(DEFAULTS)
    try:
        if CONFIG_PATH.exists():
            s.update({k: v for k, v in json.loads(CONFIG_PATH.read_text(encoding="utf-8")).items() if k in DEFAULTS})
    except Exception:
        pass
    return s


def save_settings(values: dict) -> dict:
    s = load_settings()
    for k, v in (values or {}).items():
        if k in DEFAULTS:
            try:
                s[k] = type(DEFAULTS[k])(v)
            except (TypeError, ValueError):
                pass
    s["top_n"] = max(1, min(int(s["top_n"]), 50))
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(s, CONFIG_PATH)
    return {"ok": True, "settings": s}


# ---------------------------------------------------------------- helpers

def _country_key(country: str) -> str:
    return "india" if str(country).strip().lower() in ("india", "in", "nse") else "us"


def _markets_for(country: str) -> list[dict]:
    key = _country_key(country)
    out = []
    for m in load_markets():
        c = _country_key(m.get("country", ""))
        if c == key and m.get("showInScanners", True) and m.get("name"):
            out.append(m)
    return out


def _num(v):
    try:
        f = float(v)
        return None if math.isnan(f) or math.isinf(f) else f
    except (TypeError, ValueError):
        return None


def _r(v, d=2):
    v = _num(v)
    return None if v is None else round(v, d)


def _clean_index(df: pd.DataFrame) -> pd.DataFrame:
    idx = pd.DatetimeIndex(df.index)
    if idx.tz is not None:
        idx = idx.tz_convert(None)
    df = df.copy()
    df.index = idx.normalize()
    df = df[~df.index.duplicated(keep="last")]
    return df.dropna(subset=["Open", "High", "Low", "Close"])


def _atr(df: pd.DataFrame, n: int = 14) -> pd.Series:
    pc = df["Close"].shift()
    tr = pd.concat([df["High"] - df["Low"], (df["High"] - pc).abs(), (df["Low"] - pc).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / n, adjust=False).mean()


def _pivots(df: pd.DataFrame, k: int) -> tuple[list[float], list[float]]:
    """Swing highs and lows: a bar whose high (low) is the extreme of k bars each side."""
    h, l = df["High"].values, df["Low"].values
    highs, lows = [], []
    for i in range(k, len(df) - k):
        if h[i] == h[i - k:i + k + 1].max():
            highs.append(float(h[i]))
        if l[i] == l[i - k:i + k + 1].min():
            lows.append(float(l[i]))
    return highs, lows


def _cluster(levels: list[float], tol_pct: float) -> list[tuple[float, int]]:
    """Merge levels within tol_pct of each other: [(level, touches)]."""
    out: list[list[float]] = []
    for v in sorted(levels):
        if out and abs(v / (sum(out[-1]) / len(out[-1])) - 1) * 100 <= tol_pct:
            out[-1].append(v)
        else:
            out.append([v])
    return [(sum(g) / len(g), len(g)) for g in out]


def support_resistance(df: pd.DataFrame, weekly: bool) -> dict:
    """Two nearest supports below and resistances above the last close."""
    d = df
    if weekly:
        d = df.resample("W-FRI").agg({"Open": "first", "High": "max", "Low": "min", "Close": "last"}).dropna()
        d = d.tail(156)
        k = 3
    else:
        d = d.tail(250)
        k = 5
    close = float(df["Close"].iloc[-1])
    atr_pct = float(_atr(df).iloc[-1] / close * 100) if len(df) > 20 else 2.0
    tol = max(1.0, min(atr_pct * (1.0 if weekly else 0.6), 4.0))
    highs, lows = _pivots(d, k)
    levels = _cluster(highs + lows, tol)
    sup = sorted([(v, t) for v, t in levels if v < close * 0.995], key=lambda x: -x[0])[:2]
    res = sorted([(v, t) for v, t in levels if v > close * 1.005], key=lambda x: x[0])[:2]
    # Moving averages as extra supports when no pivot sits close by.
    mas = []
    for n in (50, 200):
        if len(df) >= n:
            ma = float(df["Close"].rolling(n).mean().iloc[-1])
            if ma < close:
                mas.append((ma, f"{n} DMA"))
    sup_out = [{"level": round(v, 2), "touches": t, "kind": "swing"} for v, t in sup]
    for ma, lab in mas:
        if len(sup_out) < 2 or ma > sup_out[-1]["level"]:
            if all(abs(ma / s["level"] - 1) * 100 > tol for s in sup_out):
                sup_out.append({"level": round(ma, 2), "touches": 0, "kind": lab})
    sup_out = sorted(sup_out, key=lambda s: -s["level"])[:2]
    res_out = [{"level": round(v, 2), "touches": t, "kind": "swing"} for v, t in res]
    ath = float(df["High"].max())
    if len(res_out) < 2 and ath > close * 1.005 and all(abs(ath / r["level"] - 1) * 100 > tol for r in res_out):
        res_out.append({"level": round(ath, 2), "touches": 1, "kind": "ATH"})
    blue_sky = close >= ath * 0.97 and not res_out
    return {"supports": sup_out, "resistances": res_out, "blue_sky": blue_sky, "ath": round(ath, 2)}


def _rs_scores(closes: dict[str, pd.Series]) -> dict[str, float]:
    """RS rank 1-99: percentile of 0.4*3M + 0.2*6M + 0.2*9M + 0.2*12M return."""
    raw = {}
    for s, c in closes.items():
        if len(c) < 130:
            continue
        def ret(n):
            n = min(n, len(c) - 1)
            return float(c.iloc[-1] / c.iloc[-1 - n] - 1)
        raw[s] = 0.4 * ret(63) + 0.2 * ret(126) + 0.2 * ret(189) + 0.2 * ret(252)
    if not raw:
        return {}
    ser = pd.Series(raw)
    return (ser.rank(pct=True) * 98 + 1).round().to_dict()


def _load_state(market: str) -> pd.DataFrame:
    frames = []
    for name in ("fresh_breakouts.csv", "forming.csv"):
        p = STATE_DIR / market / name
        if p.exists():
            try:
                df = pd.read_csv(p)
                df["market"] = market
                frames.append(df)
            except Exception:
                pass
    if not frames:
        return pd.DataFrame()
    return pd.concat(frames, ignore_index=True)


def _asm_gsm() -> set[str]:
    """Symbols under an ASM/GSM measure (same rule as the momentum scan), from the cached file."""
    p = DATA_DIR / "symbols" / "asm_gsm.csv"
    try:
        if p.exists():
            from momentum_scanner import _flagged_surveillance_symbols  # type: ignore[import-not-found]
            return {str(x).upper() for x in _flagged_surveillance_symbols(pd.read_csv(p))}
    except Exception:
        pass
    return set()


def _india_events() -> dict[str, dict]:
    try:
        from events_calendar import load_events  # type: ignore[import-not-found]
        ev = load_events()
    except Exception:
        return {}
    out: dict[str, dict] = {}
    for e in ev.get("events", []) if ev.get("ok") else []:
        s = str(e.get("symbol", "")).upper()
        if s and s not in out:  # events are sorted by date: keep the next one
            out[s] = {"date": e.get("date"), "what": e.get("purpose") or e.get("category") or "Event"}
    return out


def _us_earnings(symbols: list[str]) -> dict[str, dict]:
    """Next earnings date per symbol via yfinance, cached for the day."""
    cache_p = OUT_DIR / "us_earnings.json"
    today = date.today().isoformat()
    cache: dict = {}
    try:
        if cache_p.exists():
            cache = json.loads(cache_p.read_text(encoding="utf-8"))
    except Exception:
        cache = {}
    if cache.get("day") != today:
        cache = {"day": today, "rows": {}}
    rows = cache.setdefault("rows", {})
    missing = [s for s in symbols if s not in rows]
    if missing:
        try:
            import yfinance as yf  # type: ignore[import-untyped]
            for s in missing:
                d = None
                try:
                    cal = yf.Ticker(s).calendar
                    ed = cal.get("Earnings Date") if isinstance(cal, dict) else None
                    if isinstance(ed, (list, tuple)) and ed:
                        ed = ed[0]
                    if ed is not None:
                        d = pd.Timestamp(ed).date().isoformat()
                except Exception:
                    d = None
                rows[s] = d
            OUT_DIR.mkdir(parents=True, exist_ok=True)
            atomic_write_json(cache, cache_p)
        except Exception:
            pass
    return {s: {"date": rows.get(s), "what": "Earnings"} for s in symbols if rows.get(s) and rows.get(s) >= today}


def _fundamentals(country: str) -> dict[str, dict]:
    try:
        from fundamental_analysis import read_summary  # type: ignore[import-not-found]
        return {str(r.get("symbol", "")).upper(): r for r in read_summary(_country_key(country))}
    except Exception:
        return {}


def _sector_info(market: str) -> tuple[dict[str, str], dict[str, dict]]:
    try:
        from sector_performance import get_sector_performance_map, get_stock_to_sector_map  # type: ignore[import-not-found]
        return get_stock_to_sector_map(market), get_sector_performance_map(market, "3m")
    except Exception:
        return {}, {}


def _trigger(row: pd.Series) -> float | None:
    for col in ("donchian_high", "car_trigger", "base_high", "resistance"):
        v = _num(row.get(col))
        if v:
            return v
    return None


def _bars_since(df: pd.DataFrame, d) -> int | None:
    if not isinstance(d, str) or not d:
        return None
    try:
        ts = pd.Timestamp(d)
    except Exception:
        return None
    return int((df.index > ts).sum())


def _comp_regime_ma(market: str) -> int:
    """The scan's regime_ma (Criteria sidebar override, else composite_pullback.REGIME_MA)."""
    try:
        from composite_pullback import REGIME_MA  # type: ignore[import-not-found]
        ma = REGIME_MA
    except Exception:
        ma = 100
    try:
        p = DATA_DIR / "scanner" / "scanner_criteria.json"
        if p.exists():
            v = json.loads(p.read_text(encoding="utf-8")).get(market, {}).get(COMP_SCAN, {}).get("regime_ma")
            if v not in (None, ""):
                ma = int(float(v))
    except Exception:
        pass
    return ma


def _composite_picks(key: str, scans: pd.DataFrame, markets: list[dict], last_day, st: dict,
                     sec_map: dict, excluded: set) -> tuple[list[dict], dict]:
    """Today's Composite pullback signals as trade plans, ranked by 63-day return (RS).

    Rows come from the scan state (the scan runs composite.py's indicators()
    and signals()); only signals on the latest candle date count.
    """
    per_trade = float(st["comp_equity"]) * float(st["comp_pct"]) / 100.0
    regime_ma = _comp_regime_ma(markets[0]["name"] if markets else "")
    info = {"per_trade": round(per_trade), "equity": st["comp_equity"], "pct": st["comp_pct"],
            "max_open": st["comp_max_open"], "universe": "Nifty 200", "regime_ma": regime_ma,
            "rank_by": "63-day return (RS)", "entry": "Next day's open",
            "stop": "Entry - 2 x ATR(14)", "exit": "20-day low (lowest low of the last 20 bars, only moves up); no target",
            "regime": None, "note": None}
    if key != "india":
        info["note"] = "Composite pullback was tested on NSE stocks only."
        return [], info
    try:
        from composite_pullback import market_regime  # type: ignore[import-not-found]
        info["regime"] = market_regime(on_date=last_day, regime_ma=regime_ma,
                                       market=markets[0]["name"] if markets else None)
    except Exception as exc:
        info["regime"] = {"state": "unknown", "note": f"market filter: {exc}"}
    if scans.empty or "scan" not in scans:
        info["note"] = "Run the scans to get Composite pullback signals."
        return [], info
    rows = scans[(scans["scan"] == COMP_SCAN) & (scans["status"] == "fresh_breakout")].copy()
    day = last_day.date().isoformat()
    if "signal_date" in rows:
        stale = rows[rows["signal_date"].astype(str) != day]
        rows = rows[rows["signal_date"].astype(str) == day]
        if rows.empty and not stale.empty:
            info["note"] = f"No signals on {day}; the last scan's signals are from an older candle date. Run the scans."
    rows = rows.drop_duplicates("ticker")
    regime_state = (info["regime"] or {}).get("state", "unknown")
    picks = []
    for _, r in rows.iterrows():
        t = str(r["ticker"])
        base = t.upper().replace(".NS", "").replace(".BO", "")
        close = _num(r.get("close"))
        atr = _num(r.get("atr"))
        if not close or atr is None:
            continue
        stop = close - 2.0 * atr
        low20 = _num(r.get("low20"))
        qty = int(per_trade // close) if close > 0 else 0
        rs63 = _num(r.get("rs_63_pct"))
        status = {"on": "Buy next open", "off": f"Skip: Nifty < {regime_ma} DMA"}.get(regime_state, "Check Nifty data")
        reasons = [
            "Pullback: RSI dipped to 35-50 and closed back above 50" + (f" (RSI {r.get('rsi')})" if _num(r.get('rsi')) else ""),
            f"ADX {r.get('adx')} with +DI > -DI, MACD histogram > 0" if _num(r.get("adx")) else "ADX trend, MACD histogram > 0",
            "Close above the 20-day Bollinger mid, OBV above its 20 EMA",
            f"RVOL {_r(r.get('rvol'), 2)}",
            f"63-day return {rs63:+.1f}%" if rs63 is not None else "63-day return n/a",
        ]
        if base in excluded:
            reasons.append("Under ASM/GSM (the backtest did not exclude these)")
        picks.append({
            "symbol": base, "ticker": t, "market": r.get("market"), "close": _r(close),
            "status": status, "signal_date": day,
            "entry": None, "entry_text": "Next open",
            "stop": _r(stop), "risk_pct": _r(2.0 * atr / close * 100, 1), "atr": _r(atr),
            "low20": _r(low20), "target": None,
            "qty": qty, "value": _r(qty * close, 0),
            "rs_63_pct": _r(rs63, 2), "rs_rank": _num(r.get("rs_rank")),
            "comp_score": _num(r.get("comp_score")), "rvol": _r(r.get("rvol"), 2),
            "rsi": _num(r.get("rsi")), "adx": _num(r.get("adx")),
            "sector": sec_map.get(base) or sec_map.get(t), "asm_gsm": base in excluded,
            "reasons": reasons,
        })
    picks.sort(key=lambda x: -(x["rs_63_pct"] if x["rs_63_pct"] is not None else -1e9))
    for i, p in enumerate(picks, 1):
        p["rank"] = i
        p["in_slots"] = i <= int(st["comp_max_open"])
    return picks, info


# ---------------------------------------------------------------- build

def build(country: str) -> dict:
    key = _country_key(country)
    st = load_settings()
    markets = _markets_for(key)
    if not markets:
        return {"ok": False, "country": key, "error": f"No {key.upper()} market is set to show in Scanners."}

    # Scan rows, one market at a time; a ticker keeps its first market.
    rows = []
    ticker_market: dict[str, str] = {}
    universe: dict[str, str] = {}
    for m in markets:
        name = m["name"]
        df = _load_state(name)
        if not df.empty:
            rows.append(df)
            for t in df["ticker"].astype(str):
                ticker_market.setdefault(t, name)
        try:
            for t in load_universe([name]):
                universe.setdefault(str(t), name)
        except Exception:
            pass
    scans = pd.concat(rows, ignore_index=True) if rows else pd.DataFrame(columns=["ticker", "scan", "status"])
    for t, mk in ticker_market.items():
        universe.setdefault(t, mk)

    # Candles for the whole universe (RS ranks), kept for scan tickers.
    candles: dict[str, pd.DataFrame] = {}
    closes: dict[str, pd.Series] = {}
    for t, mk in universe.items():
        df = load_local_candles(t, mk)
        if df is None or df.empty:
            continue
        df = _clean_index(df)
        if len(df) < 60:
            continue
        closes[t] = df["Close"].astype(float).tail(260)
        if t in ticker_market:
            candles[t] = df
    rs = _rs_scores(closes)
    if not closes:
        return {"ok": False, "country": key, "error": "No candles found. Run Download Candle Data first."}
    last_day = max(c.index[-1] for c in closes.values())

    excluded = _asm_gsm() if key == "india" else set()
    funds = _fundamentals(key)
    sec_map, sec_perf = {}, {}
    for m in markets:
        a, b = _sector_info(m["name"])
        sec_map.update({k: v for k, v in a.items() if k not in sec_map})
        sec_perf.update({k: v for k, v in b.items() if k not in sec_perf})
    n_sectors = max(1, len(sec_perf))

    by_ticker: dict[str, list[dict]] = {}
    for _, r in scans.iterrows():
        by_ticker.setdefault(str(r["ticker"]), []).append(r.to_dict())

    swing, positional = [], []
    # RS leaders with no positional scan still count as Positional candidates.
    leaders = [t for t, v in rs.items() if v >= st["rs_leader"]]
    cand = set(by_ticker) | set(leaders)

    for t in cand:
        base = t.upper().replace(".NS", "").replace(".BO", "")
        if base in excluded:
            continue
        df = candles.get(t)
        if df is None:
            mk = universe.get(t)
            df = load_local_candles(t, mk) if mk else None
            if df is None or df.empty:
                continue
            df = _clean_index(df)
            candles[t] = df
        if len(df) < 60 or (last_day - df.index[-1]).days > 7:
            continue  # stale or too short
        c = df["Close"].astype(float)
        close = float(c.iloc[-1])
        sma20, sma50 = c.rolling(20).mean(), c.rolling(50).mean()
        sma200 = c.rolling(200).mean() if len(c) >= 200 else None
        atr = float(_atr(df).iloc[-1])
        vol = df["Volume"].astype(float)
        rvol_s = vol / vol.rolling(50, min_periods=20).mean().shift(1)
        rvol3 = _num(rvol_s.tail(3).max()) or 0.0
        rsr = rs.get(t)
        sector = sec_map.get(base) or sec_map.get(t)
        sp = sec_perf.get(sector) if sector else None
        srank = sp.get("rank") if sp else None
        f = funds.get(base) or {}
        fgrade = f.get("grade") or None
        fverdict = None
        fs = _num(f.get("score"))
        if fs is not None:
            fverdict = "Strong" if fs >= 65 else ("Weak" if fs < 40 else "OK")
        hits = by_ticker.get(t, [])
        mk = ticker_market.get(t) or universe.get(t)

        common_reasons = []
        if rsr is not None:
            common_reasons.append(f"RS rank {int(rsr)}")
        if srank is not None and srank <= max(3, n_sectors // 3):
            common_reasons.append(f"Sector {sector} #{srank} (3M)")
        if fverdict:
            common_reasons.append(f"Fundamentals {fverdict}" + (f" ({fs:.0f})" if fs is not None else ""))

        def _score(n_scans, fresh):
            """Total (max 100) and its parts, so the page can show how it was made."""
            parts = {
                "Scans": min(n_scans, 3) * 12,
                "RS": round((rsr or 50) * 0.30, 1),
                "Sector": (10 if srank <= max(3, n_sectors // 3) else (4 if srank <= n_sectors // 2 else 0)) if srank is not None else 0,
                "RVOL": round(min(rvol3, 3.0) / 3.0 * 10, 1),
                "Fundamentals": round(max(0.0, min(fs, 100.0)) / 10, 1) if fs is not None else 0,
                "Fresh": 8 if fresh else 0,
            }
            return round(min(sum(parts.values()), 100.0), 1), parts

        # ---------- Swing
        sw_hits = [h for h in hits if h.get("scan") in SWING_SCANS]
        if sw_hits and close > float(sma20.iloc[-1]) and close > float(sma50.iloc[-1]) and rvol3 >= st["swing_min_rvol"]:
            best = None
            for h in sw_hits:
                trig = _trigger(pd.Series(h))
                bars = _bars_since(df, h.get("date_breakout")) if h.get("status") == "fresh_breakout" else None
                fresh = bars is not None and bars < st["swing_fresh_bars"]
                near = (trig is not None and h.get("status") == "forming"
                        and 0 <= (trig / close - 1) * 100 <= st["swing_near_trigger_pct"])
                if fresh and trig and (close / trig - 1) * 100 > st["swing_near_trigger_pct"] + 2:
                    fresh = False  # already extended
                if fresh or near:
                    cand_h = dict(h, _trig=trig, _fresh=fresh, _bars=bars)
                    if best is None or (fresh and not best["_fresh"]):
                        best = cand_h
            if best is not None:
                lv = support_resistance(df, weekly=False)
                entry = close if best["_fresh"] else (best["_trig"] or close)
                s1 = lv["supports"][0]["level"] if lv["supports"] else None
                stop = None
                if s1 is not None and entry - s1 <= 2.5 * atr:
                    stop = s1 - 0.25 * atr
                if stop is None or stop >= entry:
                    stop = entry - 1.5 * atr
                risk = entry - stop
                r1 = next((r["level"] for r in lv["resistances"] if r["level"] > entry * 1.01), None)
                target = r1 if r1 else entry + 3 * risk
                rr = (target - entry) / risk if risk > 0 else 0
                if rr >= st["swing_min_rr"]:
                    reasons = []
                    names = sorted({h["scan"] for h in sw_hits})
                    if best["_fresh"]:
                        when = "today" if best["_bars"] == 0 else f"{best['_bars']} bar{'s' if best['_bars'] > 1 else ''} ago"
                        lab = best['scan'] if best['scan'].endswith('breakout') else best['scan'] + ' breakout'
                        reasons.append(f"{lab} {when}")
                    else:
                        reasons.append(f"{best['scan']} setup, {((best['_trig'] / close - 1) * 100):.1f}% below trigger")
                    others = [n for n in names if n != best["scan"]]
                    if others:
                        reasons.append("Also " + ", ".join(others))
                    reasons.append(f"RVOL {rvol3:.1f}")
                    reasons.append("Above 20 and 50 DMA")
                    if lv["blue_sky"]:
                        reasons.append("Blue sky (near all-time high)")
                    swing.append({
                        "symbol": base, "ticker": t, "market": mk, "close": _r(close),
                        "score": (sc := _score(len(names), best["_fresh"]))[0], "score_parts": sc[1],
                        "status": "Breakout" if best["_fresh"] else "Near trigger",
                        "scans": names, "reasons": reasons + common_reasons,
                        "entry": _r(entry), "stop": _r(stop), "target": _r(target), "rr": _r(rr, 1),
                        "risk_pct": _r(risk / entry * 100, 1),
                        "supports": lv["supports"], "resistances": lv["resistances"], "blue_sky": lv["blue_sky"],
                        "rs_rank": rsr, "sector": sector, "rvol": _r(rvol3, 1), "fund": fverdict,
                    })

        # ---------- Positional
        pos_hits = [h for h in hits if h.get("scan") in POS_SCANS]
        is_leader = rsr is not None and rsr >= st["rs_leader"]
        if (pos_hits or is_leader) and sma200 is not None and not math.isnan(float(sma200.iloc[-1])):
            ma200 = float(sma200.iloc[-1])
            ma200_prev = float(sma200.iloc[-21]) if len(sma200) > 220 else float("nan")
            rising = not math.isnan(ma200_prev) and ma200 > ma200_prev
            if close > ma200 and rising and (rsr or 0) >= st["pos_min_rs"] and fverdict != "Weak":
                lv = support_resistance(df, weekly=True)
                s1 = lv["supports"][0]["level"] if lv["supports"] else None
                stop = s1 * 0.98 if s1 is not None and s1 > ma200 * 0.9 else ma200 * 0.97
                if stop >= close:
                    stop = close - 3 * atr
                names = sorted({h["scan"] for h in pos_hits})
                fresh = any(h.get("status") == "fresh_breakout" for h in pos_hits)
                reasons = []
                if names:
                    st_lab = "breakout" if fresh else "setup"
                    reasons.append(", ".join(n.replace(" breakout", "") for n in names) + f" {st_lab}")
                if is_leader:
                    reasons.append("RS leader")
                reasons.append(f"Above rising 200 DMA (+{(close / ma200 - 1) * 100:.0f}%)")
                if lv["blue_sky"]:
                    reasons.append("Blue sky (near all-time high)")
                r1 = lv["resistances"][0]["level"] if lv["resistances"] else None
                positional.append({
                    "symbol": base, "ticker": t, "market": mk, "close": _r(close),
                    "score": (sc := _score(len(names) + (1 if is_leader and not names else 0), fresh))[0], "score_parts": sc[1],
                    "status": "Breakout" if fresh else ("Leader" if not names else "Setup"),
                    "scans": names, "reasons": reasons + common_reasons,
                    "entry": _r(close), "stop": _r(stop), "target": _r(r1) if r1 else None, "rr": None,
                    "risk_pct": _r((close - stop) / close * 100, 1),
                    "supports": lv["supports"], "resistances": lv["resistances"], "blue_sky": lv["blue_sky"],
                    "rs_rank": rsr, "sector": sector, "rvol": _r(rvol3, 1), "fund": fverdict,
                })

    swing = sorted(swing, key=lambda x: -x["score"])[: st["top_n"]]
    positional = sorted(positional, key=lambda x: -x["score"])[: st["top_n"]]
    composite, comp_info = _composite_picks(key, scans, markets, last_day, st, sec_map, excluded)

    # Events for the picks only.
    picks_syms = sorted({p["symbol"] for p in swing + positional + composite})
    events = _india_events() if key == "india" else _us_earnings(picks_syms)
    today = date.today()
    for p in swing + positional + composite:
        e = events.get(p["symbol"])
        p["event"] = None
        if e and e.get("date"):
            try:
                days = (date.fromisoformat(e["date"]) - today).days
            except ValueError:
                continue
            if days >= 0:
                p["event"] = {"date": e["date"], "what": e["what"], "days": days,
                              "warn": days <= st["event_warn_days"]}

    result = {
        "ok": True, "country": key,
        "built_at": datetime.now().isoformat(timespec="seconds"),
        "data_date": last_day.date().isoformat(),
        "markets": [m["name"] for m in markets],
        "settings": st,
        "swing": swing, "positional": positional,
        "composite": composite, "composite_info": comp_info,
    }
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    atomic_write_json(result, OUT_DIR / f"{key}.json")
    return result


def _state_mtime(key: str) -> float:
    mt = 0.0
    for m in _markets_for(key):
        d = STATE_DIR / m["name"]
        for p in d.glob("*.csv") if d.exists() else []:
            mt = max(mt, p.stat().st_mtime)
    return mt


def get(country: str) -> dict:
    """Cached result; rebuilt when missing or older than the scan files."""
    key = _country_key(country)
    p = OUT_DIR / f"{key}.json"
    try:
        if p.exists():
            newest = _state_mtime(key)
            if CONFIG_PATH.exists():
                newest = max(newest, CONFIG_PATH.stat().st_mtime)
            if p.stat().st_mtime >= newest:
                return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        pass
    return build(key)


def countries_for(markets: list[str] | None) -> list[str]:
    out = []
    for m in load_markets():
        if markets and m.get("name") not in markets:
            continue
        k = _country_key(m.get("country", ""))
        if m.get("showInScanners", True) and k not in out:
            out.append(k)
    return out


if __name__ == "__main__":
    arg = sys.argv[1] if len(sys.argv) > 1 else "india"
    res = build(arg)
    print(json.dumps({k: res.get(k) for k in ("ok", "country", "data_date", "error")}),
          len(res.get("swing", [])), "swing,", len(res.get("positional", [])), "positional,",
          len(res.get("composite", [])), "composite")
