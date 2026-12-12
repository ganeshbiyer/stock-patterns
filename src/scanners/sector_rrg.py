"""
Relative Rotation Graph (RRG) for sectors, built from price series.

For every sector an equal-weighted index is built from its constituents'
daily closes (mean of daily returns, chained). Each sector index is compared
with the market benchmark:

    rs        = 100 * sector_index / benchmark,   rs_s = EMA(rs, 3)
    RS-Ratio  = 100 + (rs_s - SMA(rs_s, N)) / STD(rs_s, N)    (trend of relative strength)
    roc       = 100 * (RS-Ratio / RS-Ratio[-1] - 1),  roc_s = EMA(roc, 3)
    RS-Mom    = 100 + (roc_s - SMA(roc_s, N)) / STD(roc_s, N) (rate of change of RS-Ratio)

N = 14 periods (days on the daily view, weeks on the weekly view). Both axes
are centred on 100, so the quadrants are:

    Leading   RS-Ratio >= 100, RS-Mom >= 100   (top right)
    Weakening RS-Ratio >= 100, RS-Mom <  100   (bottom right)
    Lagging   RS-Ratio <  100, RS-Mom <  100   (bottom left)
    Improving RS-Ratio <  100, RS-Mom >= 100   (top left)

This is the open z-score approximation of the JdK RS-Ratio / RS-Momentum;
the exact JdK formula is proprietary, so values differ from StockCharts.

The daily sector-index table is cached in data/market_data/sector_rrg/ and
rebuilt only when the benchmark gets a newer candle or the sector map changes.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from scanner_base import (  # type: ignore[import-not-found]  # noqa: E402
    DATA_DIR,
    load_local_candles,
    _is_indian_market,
    _benchmark_for_market,
)
from sector_performance import (  # type: ignore[import-not-found]  # noqa: E402
    COMBINED_CSV,
    US_INDUSTRIES_CSV,
    _load_sector_symbols,
)

CACHE_DIR = DATA_DIR / "market_data" / "sector_rrg"
LOOKBACK_DAYS = 3 * 365          # daily history kept for the index table
WINDOW = 14                      # normalisation window (periods)
SMOOTH = 3                       # EMA span applied to RS and to the ratio's ROC
MIN_MEMBERS = 3                  # sectors with fewer priced members are skipped
TAILS = (3, 5, 8, 12)


def _quadrant(x: float, y: float) -> str:
    if x >= 100 and y >= 100:
        return "Leading"
    if x >= 100:
        return "Weakening"
    if y >= 100:
        return "Improving"
    return "Lagging"


def _load_benchmark(market: str) -> tuple[str, pd.Series | None]:
    tried = [_benchmark_for_market(market)]
    tried += ["^NSEI", "^CRSLDX"] if _is_indian_market(market) else ["^GSPC"]
    for sym in dict.fromkeys(t for t in tried if t):
        df = load_local_candles(sym, market=market)
        if df is not None and not df.empty:
            s = df["Close"].astype(float)
            s.index = pd.DatetimeIndex(s.index).normalize()
            return sym, s[~s.index.duplicated(keep="last")]
    return tried[0], None


def _cache_paths(market: str) -> tuple[Path, Path]:
    safe = market.replace(" ", "_").lower()
    return CACHE_DIR / f"{safe}.parquet", CACHE_DIR / f"{safe}.meta.json"


def _sector_indices(market: str, bench: pd.Series, bench_sym: str) -> tuple[pd.DataFrame, dict]:
    """Daily equal-weighted index per sector (columns), aligned to benchmark dates."""
    csv_path = COMBINED_CSV if _is_indian_market(market) else US_INDUSTRIES_CSV
    sector_symbols = _load_sector_symbols(csv_path)
    if not sector_symbols:
        return pd.DataFrame(), {}

    last_date = str(bench.index[-1].date())
    try:
        map_mtime = csv_path.stat().st_mtime
    except OSError:
        map_mtime = 0.0
    data_path, meta_path = _cache_paths(market)
    if data_path.exists() and meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if (meta.get("last_date") == last_date and meta.get("benchmark") == bench_sym
                    and meta.get("map_mtime") == map_mtime):
                return pd.read_parquet(data_path), meta.get("members", {})
        except Exception:
            pass

    start = bench.index[-1] - pd.Timedelta(days=LOOKBACK_DAYS)
    dates = bench.index[bench.index >= start]
    closes: dict[str, pd.Series] = {}
    all_syms = {s.strip() for syms in sector_symbols.values() for s in syms if s.strip()}
    for sym in all_syms:
        df = load_local_candles(sym, market=market)
        if df is None or df.empty:
            continue
        c = df["Close"].astype(float)
        c.index = pd.DatetimeIndex(c.index).normalize()
        c = c[~c.index.duplicated(keep="last")]
        c = c[c.index >= start - pd.Timedelta(days=10)]
        if len(c) < 30:
            continue
        closes[sym] = c

    out: dict[str, pd.Series] = {}
    members: dict[str, int] = {}
    for sector, syms in sector_symbols.items():
        cols = [closes[s.strip()] for s in syms if s.strip() in closes]
        if len(cols) < MIN_MEMBERS:
            continue
        px = pd.concat(cols, axis=1).reindex(dates).ffill(limit=5)
        rets = px.pct_change(fill_method=None)
        # Clip single-day moves beyond +-40% (bad ticks / unadjusted actions).
        rets = rets.where(rets.abs() <= 0.40)
        mean_ret = rets.mean(axis=1, skipna=True).fillna(0.0)
        out[sector] = 100.0 * (1.0 + mean_ret).cumprod()
        members[sector] = len(cols)

    table = pd.DataFrame(out, index=dates)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        table.to_parquet(data_path)
        meta_path.write_text(json.dumps({
            "last_date": last_date, "benchmark": bench_sym,
            "map_mtime": map_mtime, "members": members,
        }), encoding="utf-8")
    except Exception:
        pass
    return table, members


def _zscore(s: pd.Series, n: int) -> pd.Series:
    m = s.rolling(n).mean()
    sd = s.rolling(n).std()
    return (s - m) / sd.replace(0, np.nan)


def rrg_series(sector: pd.Series, bench: pd.Series, n: int = WINDOW) -> pd.DataFrame:
    rs = 100.0 * sector / bench
    # Light EMA smoothing (span SMOOTH) on RS and on the ratio's rate of
    # change keeps the tails readable instead of zig-zagging on noise.
    ratio = 100.0 + _zscore(rs.ewm(span=SMOOTH, adjust=False).mean(), n)
    roc = 100.0 * (ratio / ratio.shift(1) - 1.0)
    mom = 100.0 + _zscore(roc.ewm(span=SMOOTH, adjust=False).mean(), n)
    return pd.DataFrame({"rs": rs, "x": ratio, "y": mom})


def run_sector_rrg(market: str, timeframe: str = "weekly", tail: int = 5) -> dict:
    timeframe = "daily" if str(timeframe).lower().startswith("d") else "weekly"
    try:
        tail = int(tail)
    except (TypeError, ValueError):
        tail = 5
    tail = max(1, min(tail, 26))

    bench_sym, bench = _load_benchmark(market)
    if bench is None or len(bench) < 60:
        return {"ok": False, "market": market,
                "error": f"Benchmark {bench_sym} has no candles. Run Download Candle Data for {market}."}

    table, members = _sector_indices(market, bench, bench_sym)
    if table.empty:
        return {"ok": False, "market": market,
                "error": "No sector data. Build data/sectors (Download Sector Symbols) and candles first."}

    b = bench.reindex(table.index).ffill()
    if timeframe == "weekly":
        table = table.resample("W-FRI").last().dropna(how="all")
        b = b.resample("W-FRI").last().reindex(table.index)
        # Label the current, possibly incomplete, week with its last real date.
        last_real = bench.index[-1]
        idx = list(table.index)
        if idx and idx[-1] > last_real:
            idx[-1] = last_real
            table.index = pd.DatetimeIndex(idx)
            b.index = table.index

    sectors: list[dict] = []
    trails: dict[str, list[dict]] = {}
    dates: list[str] = []
    for sector in table.columns:
        r = rrg_series(table[sector], b).dropna()
        if len(r) < tail + 1:
            continue
        seg = r.iloc[-tail - 1:]          # tail+1 points: tail segments
        pts = [{"date": str(d.date()), "x": round(float(row.x), 2), "y": round(float(row.y), 2)}
               for d, row in seg.iterrows()]
        trails[sector] = pts
        if len(seg.index) > len(dates):
            dates = [str(d.date()) for d in seg.index]
        head, first = seg.iloc[-1], seg.iloc[0]
        dx, dy = float(head.x - first.x), float(head.y - first.y)
        heading = float(np.degrees(np.arctan2(dy, dx)))   # 0 = right, 90 = up
        sectors.append({
            "sector": sector,
            "rs_ratio": round(float(head.x), 2),
            "rs_momentum": round(float(head.y), 2),
            "quadrant": _quadrant(float(head.x), float(head.y)),
            "prev_quadrant": _quadrant(float(seg.iloc[-2].x), float(seg.iloc[-2].y)),
            "heading_deg": round(heading, 1),
            # Sector vs benchmark over the tail, in % (relative performance).
            "rs_change_pct": round(float(head.rs / first.rs - 1.0) * 100.0, 2),
            "members": int(members.get(sector, 0)),
        })

    if not trails:
        return {"ok": False, "market": market,
                "error": "Not enough history to draw the RRG (needs about 30 periods of candles)."}

    return {
        "ok": True,
        "market": market,
        "benchmark": bench_sym,
        "timeframe": timeframe,
        "tail": tail,
        "window": WINDOW,
        "date": dates[-1] if dates else None,
        "dates": dates,
        "trails": trails,
        "sectors": sectors,
    }


if __name__ == "__main__":
    m = sys.argv[1] if len(sys.argv) > 1 else "NSE Stocks"
    res = run_sector_rrg(m, sys.argv[2] if len(sys.argv) > 2 else "weekly")
    if not res["ok"]:
        print(res["error"]); sys.exit(1)
    for s in sorted(res["sectors"], key=lambda s: s["quadrant"]):
        print(f"{s['sector']:<30} {s['quadrant']:<10} {s['rs_ratio']:>7} {s['rs_momentum']:>7} {s['rs_change_pct']:>6}%")
