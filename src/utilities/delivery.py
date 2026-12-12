"""NSE delivery data (DELIV_QTY / DELIV_PER) for the scanner research panel.

Builds data/market_data/delivery/nse_delivery.parquet from the newest
bhavcopy_*.csv files in the bhav archive (sec_bhavdata_full carries delivery
from late 2019; older files have 0 and are ignored). Keeps the last KEEP
sessions; refreshed after every bhav --update and lazily on first use.

Columns: date, symbol, traded_qty, deliv_qty, deliv_pct (raw, unadjusted).

summary(symbol, candles) compares today's delivery with the stock's own
recent history. Delivery qty is put on the candle's split-adjusted basis
(deliv_pct x adjusted Volume) so a split inside the window does not fake a
spike.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pandas as pd

KEEP = 60          # sessions stored
AVG = 20           # baseline window (sessions before today)
SERIES = ("EQ", "BE", "BZ")
_COLS = ["SYMBOL", "SERIES", "DATE1", "TTL_TRD_QNTY", "DELIV_QTY", "DELIV_PER"]


def bhav_dir_for(data_dir: Path) -> Path:
    """Same resolution as the app: env, data/config/bhav.json, data/bhav_copy."""
    env = os.environ.get("STOCKPATTERNS_BHAV_DIR")
    if env:
        return Path(env).expanduser()
    cfg = Path(data_dir) / "config" / "bhav.json"
    if cfg.exists():
        try:
            val = (json.loads(cfg.read_text(encoding="utf-8")) or {}).get("bhav_dir")
            if val:
                return Path(val).expanduser()
        except ValueError:
            pass
    return Path(data_dir) / "bhav_copy"


def store_path(data_dir: Path) -> Path:
    return Path(data_dir) / "market_data" / "delivery" / "nse_delivery.parquet"


def _read_day(f: Path) -> pd.DataFrame | None:
    try:
        df = pd.read_csv(f, usecols=lambda c: c.strip() in _COLS)
    except Exception:
        return None
    df.columns = df.columns.str.strip()
    if not set(_COLS) <= set(df.columns):
        return None
    for c in ("SYMBOL", "SERIES", "DATE1"):
        df[c] = df[c].astype(str).str.strip()
    df = df[df["SERIES"].isin(SERIES)]
    for c in ("TTL_TRD_QNTY", "DELIV_QTY", "DELIV_PER"):
        df[c] = pd.to_numeric(df[c].replace("-", pd.NA), errors="coerce")
    if not (df["DELIV_QTY"].fillna(0) > 0).any():
        return None  # pre-delivery file (old cm bhavcopy converted, all 0)
    df["date"] = pd.to_datetime(df["DATE1"], format="%d-%b-%Y", errors="coerce")
    df = df.dropna(subset=["date"])
    df = df.sort_values("TTL_TRD_QNTY").drop_duplicates(["SYMBOL", "date"], keep="last")
    return pd.DataFrame({
        "date": df["date"], "symbol": df["SYMBOL"],
        "traded_qty": df["TTL_TRD_QNTY"].astype(float),
        "deliv_qty": df["DELIV_QTY"].astype(float),
        "deliv_pct": df["DELIV_PER"].astype(float),
    })


def refresh(bhav_dir: Path, data_dir: Path, keep: int = KEEP) -> dict:
    """Rebuild the store from the newest `keep` bhav files that carry delivery."""
    files = sorted(Path(bhav_dir).glob("bhavcopy_*.csv"))
    frames = []
    for f in reversed(files):
        day = _read_day(f)
        if day is None or day.empty:
            if frames:      # reached files older than delivery data
                break
            continue
        frames.append(day)
        if len(frames) >= keep:
            break
    out = store_path(data_dir)
    if not frames:
        return {"ok": False, "sessions": 0, "error": f"no bhavcopy with delivery data in {bhav_dir}"}
    df = pd.concat(frames[::-1], ignore_index=True)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp")
    df.to_parquet(tmp, index=False)
    os.replace(tmp, out)
    _cache.clear()
    return {"ok": True, "sessions": len(frames), "first": f"{df['date'].min():%Y-%m-%d}",
            "last": f"{df['date'].max():%Y-%m-%d}", "rows": len(df)}


_cache: dict = {}


def _load(data_dir: Path) -> pd.DataFrame | None:
    p = store_path(data_dir)
    if not p.exists():
        try:
            refresh(bhav_dir_for(data_dir), data_dir)
        except Exception:
            return None
        if not p.exists():
            return None
    mt = p.stat().st_mtime
    hit = _cache.get(str(p))
    if hit and hit[0] == mt:
        return hit[1]
    df = pd.read_parquet(p)
    _cache.clear()
    _cache[str(p)] = (mt, df)
    return df


def summary(symbol: str, data_dir: Path, candles: pd.DataFrame | None = None) -> dict | None:
    """Delivery read-out for one symbol, or None when there is no data."""
    store = _load(data_dir)
    if store is None:
        return None
    g = store[store["symbol"] == symbol].sort_values("date")
    if g.empty:
        return None
    g = g.set_index("date")
    # Adjusted delivery qty: deliv % of the candle's split-adjusted volume.
    adj = g["deliv_qty"].copy()
    if candles is not None and "Volume" in candles:
        vol = candles["Volume"].reindex(g.index)
        ok = vol.notna() & (g["traded_qty"] > 0)
        adj[ok] = g.loc[ok, "deliv_pct"] / 100.0 * vol[ok]
    def read_at(k: int):
        """Signal for session k (positional) against the AVG sessions before it."""
        day = g.iloc[k]
        prev = g.iloc[:k].tail(AVG)
        prev_adj = adj.iloc[:k].tail(AVG)
        avg_pct = float(prev["deliv_pct"].mean()) if len(prev) else None
        avg_qty = float(prev_adj.mean()) if len(prev_adj) else None
        qty_ratio = (float(adj.iloc[k]) / avg_qty) if avg_qty else None
        vol_ratio = None
        day_chg = None
        if candles is not None and day.name in candles.index:
            j = candles.index.get_loc(day.name)
            if isinstance(j, int):
                if "Volume" in candles and j > 0:
                    base = candles["Volume"].iloc[max(0, j - AVG):j].mean()
                    if base and base > 0:
                        vol_ratio = float(candles["Volume"].iloc[j] / base)
                if j > 0:
                    day_chg = float(candles["Close"].iloc[j] / candles["Close"].iloc[j - 1] - 1)
        pct = float(day["deliv_pct"])
        high = qty_ratio is not None and qty_ratio >= 1.5 and avg_pct is not None and pct >= avg_pct
        if high and day_chg is not None and day_chg < 0:
            sig, why = "Distribution?", "heavy delivery on a down day"
        elif high:
            sig, why = "Strong", "delivery qty and % both above normal"
        elif vol_ratio is not None and vol_ratio >= 1.5 and avg_pct is not None and pct < 0.8 * avg_pct:
            sig, why = "Churn", "high volume but low delivery %"
        else:
            sig, why = "Normal", "in line with recent sessions"
        return dict(sig=sig, why=why, prev=prev, avg_pct=avg_pct, qty_ratio=qty_ratio,
                    vol_ratio=vol_ratio, pct=pct)

    today = g.iloc[-1]
    now = read_at(len(g) - 1)
    prev, avg_pct, qty_ratio, vol_ratio, pct = now["prev"], now["avg_pct"], now["qty_ratio"], now["vol_ratio"], now["pct"]
    signal, why = now["sig"], now["why"]
    # Accumulation hint: last 10 sessions' delivery % vs the sessions before.
    trend = None
    if len(g) >= 30:
        trend = float(g["deliv_pct"].tail(10).mean() - g["deliv_pct"].iloc[:-10].mean())

    if len(prev) < 10:
        why += f" (only {len(prev)} sessions of history)"

    r = lambda x, n=2: None if x is None or pd.isna(x) else round(float(x), n)  # noqa: E731
    return {
        "date": f"{today.name:%Y-%m-%d}",
        "deliv_qty": int(today["deliv_qty"]) if pd.notna(today["deliv_qty"]) else None,
        "traded_qty": int(today["traded_qty"]) if pd.notna(today["traded_qty"]) else None,
        "deliv_pct": r(pct),
        "avg_pct_20": r(avg_pct),
        "qty_ratio_20": r(qty_ratio),
        "vol_ratio_20": r(vol_ratio),
        "pct_trend_10": r(trend),
        "sessions": int(len(g)),
        "signal": signal,
        "why": why,
        # Each bar carries its own signal, read against the sessions before it.
        "history": [{"date": f"{g.index[k]:%Y-%m-%d}", "pct": r(g["deliv_pct"].iloc[k], 1),
                     "signal": signal if k == len(g) - 1 else read_at(k)["sig"]}
                    for k in range(max(0, len(g) - AVG), len(g))],
    }
