"""Markets → Indices: daily candle cards for a configurable list of indices.

Config: data/config/indices.json  {"India": [{ticker, name, exchange, nse_name?}], "US": [...]}
Candles: data/candles/<india|us>/<file>.parquet (same files the benchmarks use).

Sources, per index:
  * Yahoo chart API (no yfinance needed) when it has history for the ticker;
  * NSE's daily index file (ind_close_all) for NSE indices Yahoo lacks
    (e.g. Nifty Microcap 250). Day files are cached in <bhav_dir>/indices/.
"""
from __future__ import annotations

import json
import re
import sys
from datetime import date, datetime
from pathlib import Path

import numpy as np
import pandas as pd

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
sys.path.insert(0, str(_HERE.parent / "utilities"))
from scanner_base import DATA_DIR, atomic_write_json  # type: ignore[import-not-found]  # noqa: E402

CONFIG = DATA_DIR / "config" / "indices.json"
KEEP_DAYS = 400          # calendar days kept/fetched for the cards (1Y view + RSI warm-up)
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120 Safari/537.36"}

DEFAULTS = {
    "India": [
        {"ticker": "^NSEI", "name": "Nifty 50", "exchange": "NSE"},
        {"ticker": "^BSESN", "name": "BSE Sensex", "exchange": "BSE"},
        {"ticker": "NIFTYMIDCAP150.NS", "name": "Nifty Midcap 150", "exchange": "NSE"},
        {"ticker": "NIFTYSMLCAP250.NS", "name": "Nifty Smallcap 250", "exchange": "NSE"},
        {"ticker": "NIFTY_MICROCAP250.NS", "name": "Nifty Microcap 250", "exchange": "NSE",
         "nse_name": "Nifty Microcap 250", "source": "nse"},
        {"ticker": "^CRSLDX", "name": "Nifty 500", "exchange": "NSE"},
        {"ticker": "^NSEBANK", "name": "Nifty Bank", "exchange": "NSE"},
        {"ticker": "^INDIAVIX", "name": "India VIX", "exchange": "NSE", "nse_name": "India VIX"},
    ],
    "US": [
        {"ticker": "^GSPC", "name": "S&P 500", "exchange": "S&P"},
        {"ticker": "^IXIC", "name": "Nasdaq Composite", "exchange": "NASDAQ"},
        {"ticker": "^DJI", "name": "Dow Jones Industrial", "exchange": "DJ"},
        {"ticker": "^RUT", "name": "Russell 2000", "exchange": "Russell"},
        {"ticker": "^NDX", "name": "Nasdaq 100", "exchange": "NASDAQ"},
        {"ticker": "^VIX", "name": "CBOE VIX", "exchange": "CBOE"},
    ],
}

# Extra choices for the + picker (besides NSE's full index list and benchmark.json).
US_AVAILABLE = [
    ("^GSPC", "S&P 500", "S&P"), ("^IXIC", "Nasdaq Composite", "NASDAQ"),
    ("^NDX", "Nasdaq 100", "NASDAQ"), ("^DJI", "Dow Jones Industrial", "DJ"),
    ("^RUT", "Russell 2000", "Russell"), ("^VIX", "CBOE VIX", "CBOE"),
    ("^NYA", "NYSE Composite", "NYSE"), ("^SOX", "PHLX Semiconductor", "NASDAQ"),
    ("^SP400", "S&P MidCap 400", "S&P"), ("^SP600", "S&P SmallCap 600", "S&P"),
    ("^DJT", "Dow Jones Transportation", "DJ"), ("^W5000", "Wilshire 5000", "Wilshire"),
]
BSE_AVAILABLE = [("^BSESN", "BSE Sensex", "BSE")]


# ---------------------------------------------------------------- config
def _country(c: str | None) -> str:
    return "US" if str(c or "").strip().lower() in ("us", "usa", "united states") else "India"


def load_config() -> dict:
    cfg = {}
    if CONFIG.exists():
        try:
            cfg = json.loads(CONFIG.read_text(encoding="utf-8")) or {}
        except Exception:
            cfg = {}
    return {k: (cfg.get(k) if isinstance(cfg.get(k), list) else [dict(x) for x in v])
            for k, v in DEFAULTS.items()}


def save_config(country: str, items: list) -> dict:
    cfg = load_config()
    clean = []
    seen = set()
    for it in items or []:
        t = str((it or {}).get("ticker") or "").strip()
        if not t or t in seen:
            continue
        seen.add(t)
        row = {"ticker": t, "name": str(it.get("name") or t).strip(),
               "exchange": str(it.get("exchange") or "").strip()}
        if it.get("nse_name"):
            row["nse_name"] = str(it["nse_name"]).strip()
        if it.get("source") == "nse":
            row["source"] = "nse"
        clean.append(row)
    cfg[_country(country)] = clean
    CONFIG.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(cfg, CONFIG)
    return {"ok": True, "count": len(clean)}


# ---------------------------------------------------------------- files
def _file(ticker: str, country: str) -> Path:
    t = str(ticker)
    if t.upper().endswith((".NS", ".BO")):
        t = t[:-3]
    t = re.sub(r"[^A-Za-z0-9&\-_.^=]", "_", t)
    return DATA_DIR / "candles" / ("us" if _country(country) == "US" else "india") / f"{t}.parquet"


def _read(f: Path) -> pd.DataFrame | None:
    try:
        if f.exists():
            df = pd.read_parquet(f)
            if "Date" in df.columns:
                df = df.set_index("Date")
            idx = pd.to_datetime(df.index)
            df.index = idx.tz_localize(None) if getattr(idx, "tz", None) else idx
            return df.sort_index()
    except Exception:
        pass
    return None


def _merge_save(f: Path, new: pd.DataFrame) -> int:
    old = _read(f)
    df = new if old is None else pd.concat([old[[c for c in ("Open", "High", "Low", "Close", "Volume") if c in old.columns]], new])
    for c in ("Open", "High", "Low"):
        if c not in df.columns:
            df[c] = df["Close"]
    if "Volume" not in df.columns:
        df["Volume"] = 0.0
    df.index = pd.DatetimeIndex(df.index).normalize()
    df.index.name = "Date"
    df = df[~df.index.duplicated(keep="last")].sort_index()
    df = df[df["Close"].notna() & (df["Close"] > 0)][["Open", "High", "Low", "Close", "Volume"]].astype(float)
    f.parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(f)
    return len(df)


# ---------------------------------------------------------------- sources
def _yahoo(ticker: str, rng: str = "2y") -> pd.DataFrame | None:
    import requests
    from urllib.parse import quote
    res = None
    for host in ("query1", "query2"):
        url = f"https://{host}.finance.yahoo.com/v8/finance/chart/{quote(ticker)}?range={rng}&interval=1d"
        try:
            # A plain UA: Yahoo answers 429 to full browser UAs from scripts.
            r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
            if r.status_code == 200:
                res = r.json()["chart"]["result"][0]
                break
        except Exception:
            continue
    if not res:
        return None
    try:
        ts = res.get("timestamp") or []
        q = res["indicators"]["quote"][0]
        off = int((res.get("meta") or {}).get("gmtoffset") or 0)
    except Exception:
        return None
    if not ts:
        return None
    idx = pd.to_datetime(np.array(ts) + off, unit="s").normalize()
    df = pd.DataFrame({"Open": q.get("open"), "High": q.get("high"), "Low": q.get("low"),
                       "Close": q.get("close"), "Volume": q.get("volume")}, index=idx).astype(float)
    df["Volume"] = df["Volume"].fillna(0.0)
    df = df[df["Close"].notna()]
    for c in ("Open", "High", "Low"):
        df[c] = df[c].fillna(df["Close"])
    return df[~df.index.duplicated(keep="last")]


def _bhav_dir() -> Path:
    try:
        from download_candles import _bhav_dir as bd  # type: ignore[import-not-found]
        return bd()
    except Exception:
        return DATA_DIR / "bhav_copy"


def _nse(name: str, since: pd.Timestamp, progress=None) -> pd.DataFrame | None:
    """OHLC of one NSE index from ind_close_all, one day file a session."""
    from bhav_pit import _index_day, _index_row_values  # type: ignore[import-not-found]
    bd = _bhav_dir()
    days = pd.bdate_range(since.normalize(), pd.Timestamp.today().normalize())
    rows = []
    for i, d in enumerate(days, 1):
        day = _index_day(bd, d)
        if day is not None:
            v = _index_row_values(day, name)
            if v:
                rows.append((d, v))
        if progress and i % 25 == 0:
            progress(f"{name}: {i}/{len(days)} days")
    if not rows:
        return None
    return pd.DataFrame([v for _, v in rows], index=pd.DatetimeIndex([d for d, _ in rows]))


def _nse_name_for(it: dict) -> str | None:
    if it.get("nse_name"):
        return it["nse_name"]
    try:
        from bhav_pit import _index_map  # type: ignore[import-not-found]
        return _index_map(DATA_DIR).get(it.get("ticker"))
    except Exception:
        return None


def _last_session() -> pd.Timestamp:
    d = pd.Timestamp.today().normalize()
    if datetime.now().hour < 16:      # today's bar is not final before the close
        d -= pd.Timedelta(days=1)
    while d.weekday() >= 5:
        d -= pd.Timedelta(days=1)
    return d


# ---------------------------------------------------------------- refresh
def refresh(country: str, only: list | None = None, progress=None) -> dict:
    """Bring every configured index of a country up to date."""
    country = _country(country)
    out = {}
    target = _last_session()
    keep_from = pd.Timestamp.today().normalize() - pd.Timedelta(days=KEEP_DAYS)
    for it in load_config()[country]:
        tk = it["ticker"]
        if only and tk not in only:
            continue
        f = _file(tk, country)
        old = _read(f)
        have_hist = old is not None and len(old[old.index >= keep_from]) >= 200
        if have_hist and old.index.max() >= target:
            out[tk] = "fresh"
            continue
        if progress:
            progress(f"Updating {it.get('name') or tk}…")
        nse_name = _nse_name_for(it) if country == "India" else None
        df = None
        if it.get("source") != "nse" or country == "US":
            df = _yahoo(tk, "1mo" if have_hist else "2y")
            if df is not None and not have_hist and len(df) < 20:
                df = None                     # Yahoo has no history for it
        if (df is None or df.empty) and nse_name:
            since = (old.index.max() + pd.Timedelta(days=1)) if have_hist else keep_from
            df = _nse(nse_name, since, progress)
        if df is None or df.empty:
            out[tk] = "no data"
            continue
        out[tk] = f"{_merge_save(f, df)} rows"
    return {"ok": True, "country": country, "results": out}


# ---------------------------------------------------------------- read
def _rsi(close: pd.Series, n: int = 14) -> float | None:
    if len(close) <= n:
        return None
    d = close.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    rs = up.iloc[-1] / dn.iloc[-1] if dn.iloc[-1] > 0 else np.inf
    return round(float(100 - 100 / (1 + rs)), 0)


def get_indices(country: str) -> dict:
    country = _country(country)
    target = _last_session()
    since = pd.Timestamp.today().normalize() - pd.Timedelta(days=372)
    cards, stale = [], []
    for it in load_config()[country]:
        df = _read(_file(it["ticker"], country))
        card = {"ticker": it["ticker"], "name": it.get("name") or it["ticker"],
                "exchange": it.get("exchange") or "", "bars": []}
        for k in ("nse_name", "source"):
            if it.get(k):
                card[k] = it[k]
        if df is None or df.empty:
            stale.append(it["ticker"])
            cards.append(card)
            continue
        if df.index.max() < target or len(df) < 200:
            stale.append(it["ticker"])
        last, prev = df.iloc[-1], (df.iloc[-2] if len(df) > 1 else df.iloc[-1])
        card.update({
            "date": df.index[-1].date().isoformat(),
            "open": float(last["Open"]), "high": float(last["High"]),
            "low": float(last["Low"]), "close": float(last["Close"]),
            "change_pct": round((float(last["Close"]) / float(prev["Close"]) - 1) * 100, 2) if float(prev["Close"]) else 0.0,
            "rsi": _rsi(df["Close"].astype(float)),
            "bars": [[d.date().isoformat(), round(float(r.Open), 2), round(float(r.High), 2),
                      round(float(r.Low), 2), round(float(r.Close), 2)]
                     for d, r in df[df.index >= since].iterrows()],
        })
        cards.append(card)
    return {"ok": True, "country": country, "indices": cards, "stale": stale}


def available(country: str) -> dict:
    """Choices for the + picker: NSE's full index list (India) or a US list,
    plus benchmark.json entries; marks the ones already shown."""
    country = _country(country)
    shown = {it["ticker"] for it in load_config()[country]}
    shown_nse = {(it.get("nse_name") or "").lower() for it in load_config()[country]}
    items: dict[str, dict] = {}

    def add(t, n, ex, nse=None):
        if t and t not in items:
            row = {"ticker": t, "name": n, "exchange": ex}
            if nse:
                row["nse_name"] = nse
                row["source"] = "nse"
            items[t] = row

    if country == "India":
        for t, n, ex in BSE_AVAILABLE:
            add(t, n, ex)
        try:
            from bhav_pit import _index_map  # type: ignore[import-not-found]
            imap = _index_map(DATA_DIR)
        except Exception:
            imap = {}
        by_name = {v.lower(): k for k, v in imap.items()}
        names = _nse_index_names()
        for n in names:
            tk = by_name.get(n.lower())
            if tk:
                add(tk, n, "NSE")
            else:
                add("NSE_" + re.sub(r"[^A-Za-z0-9]+", "_", n).strip("_").upper(), n, "NSE", nse=n)
    else:
        for t, n, ex in US_AVAILABLE:
            add(t, n, ex)
    try:
        b = json.loads((DATA_DIR / "config" / "benchmark.json").read_text(encoding="utf-8"))
        b = b.get("benchmarks", []) if isinstance(b, dict) else b
        for x in b or []:
            t = str(x.get("ticker") or "")
            india = t.upper().endswith(".NS") or str(x.get("market") or "").lower().startswith(("nse", "india", "nifty"))
            if (country == "India") == india and not t.startswith("^TEST"):
                add(t, x.get("name") or t, "NSE" if india else "")
    except Exception:
        pass
    # One row per index name: NSE's list and benchmark.json often name the
    # same index under different tickers (Nifty 100 as NSE_NIFTY_100 and ^CNX100).
    def norm(s):
        return re.sub(r"[^a-z0-9]", "", str(s or "").lower())
    shown_names = {norm(it.get("name")) for it in load_config()[country]}
    best: dict[str, dict] = {}
    for r in items.values():
        r["shown"] = (r["ticker"] in shown
                      or (r.get("nse_name") or "").lower() in shown_nse - {""}
                      or norm(r["name"]) in shown_names)
        k = norm(r["name"])
        cur = best.get(k)
        rank = (r["ticker"] in shown, r.get("source") != "nse")
        if cur is None or rank > (cur["ticker"] in shown, cur.get("source") != "nse"):
            if cur is not None and cur.get("nse_name") and not r.get("nse_name"):
                r["nse_name"] = cur["nse_name"]   # keeps NSE as the fallback source
            best[k] = r
        elif r.get("nse_name") and not cur.get("nse_name"):
            cur["nse_name"] = r["nse_name"]
    out = sorted(best.values(), key=lambda r: r["name"].lower())
    return {"ok": True, "country": country, "indices": out}


def _nse_index_names() -> list[str]:
    """Index names from the newest NSE day file (fetched if none is cached)."""
    from bhav_pit import _index_day  # type: ignore[import-not-found]
    bd = _bhav_dir()
    files = sorted((bd / "indices").glob("ind_close_all_*.csv"),
                   key=lambda p: datetime.strptime(p.stem.split("_")[-1], "%d%m%Y"), reverse=True)
    day = None
    if files:
        d = datetime.strptime(files[0].stem.split("_")[-1], "%d%m%Y")
        day = _index_day(bd, pd.Timestamp(d))
    if day is None:
        d = _last_session()
        for _ in range(7):
            day = _index_day(bd, d)
            if day is not None:
                break
            d -= pd.Timedelta(days=1)
    if day is None:
        return []
    return [n for n in day["Index Name"].astype(str).str.strip().tolist() if n]


if __name__ == "__main__":
    c = sys.argv[1] if len(sys.argv) > 1 else "India"
    print(refresh(c, progress=print))
