"""US point-in-time S&P 500 data from github.com/Johnbrick123/sp500-data.

Builds, from the repo's published release files:
  data/candles/us/<SYMBOL>.parquet   daily OHLCV for every company that was ever
                                     an S&P 500 member (dead ones included, e.g.
                                     "SIVB" or "A-197701"), adjusted for splits,
                                     dividends and spin-offs (the repo's adj_close)
  data/universe/us_pit.parquet       one row per (date, symbol) for the members
                                     on that day: dollar_vol_m, rank, tradable
  data/universe/us_no_trade_days.csv halts/suspensions carried at prior close
  data/universe/us_exit_gaps.csv     removals whose last member day was no trade

Daily use: --update re-downloads the release only when it changed (it is
refreshed weekdays ~6pm Chicago) and rebuilds. Files in candles/us for
tickers that were never members (^GSPC, ETFs...) are never touched.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
from pathlib import Path

import numpy as np
import pandas as pd

RELEASE = "https://github.com/Johnbrick123/sp500-data/releases/download/data/{f}"
API = "https://api.github.com/repos/Johnbrick123/sp500-data"
SOURCE_FILES = ["prices.parquet", "membership_intervals.parquet", "no_trade_days.csv",
                "exit_gaps.csv", "recycled_tickers.csv"]
REQUIRED_FILES = {"prices.parquet", "membership_intervals.parquet"}
SRC_DIR = "us_source"            # data/universe/us_source
META = "us_source_meta.json"
MARKER = ".us_pit_built"
UNIVERSE = "us_pit.parquet"
DEFAULT_START = "2000-01-01"
WINDOW = 60                      # median dollar volume window (sessions)

# Class shares: the repo writes BRK-B / BF-B (Yahoo style), the app's sp500.csv
# uses BRK.B / BF.B. A dead label keeps its -YYYYMM tail (BF-B-199912 -> BF.B-199912).
_CLASS_RE = re.compile(r"^([A-Z]+)-([A-Z])(?=$|-\d{6}$)")


def app_symbol(ticker: str) -> str:
    return _CLASS_RE.sub(r"\1.\2", str(ticker))


# ------------------------------------------------------------------ download
def _get(sess, url: str, tries: int = 4):
    """Streamed GET with retries: GitHub's release CDN returns 502/504 now and then."""
    import time
    for i in range(tries):
        try:
            r = sess.get(url, stream=True, timeout=120)
            if r.status_code < 500 or i == tries - 1:
                r.raise_for_status()
                return r
            r.close()
        except Exception:
            if i == tries - 1:
                raise
        time.sleep(5 * 2 ** i)
    raise RuntimeError(url)


def _remote_stamp(sess, url: str) -> dict | None:
    """Headers of a release asset, or None when the asset is missing (404)."""
    import requests
    # GET + close after the headers: some proxies/CDNs reject HEAD on release assets
    try:
        with _get(sess, url) as r:
            return {"etag": r.headers.get("ETag", ""), "size": r.headers.get("Content-Length", ""),
                    "modified": r.headers.get("Last-Modified", "")}
    except requests.HTTPError as exc:
        if exc.response is not None and exc.response.status_code == 404:
            return None
        raise


def _snapshot_url(sess, name: str) -> str | None:
    """URL of `name` in the newest monthly snapshot-YYYY-MM release that has it."""
    try:
        r = sess.get(f"{API}/releases?per_page=20", timeout=30)
        r.raise_for_status()
        rels = sorted((x for x in r.json() if str(x.get("tag_name", "")).startswith("snapshot-")),
                      key=lambda x: x["tag_name"], reverse=True)
        for rel in rels:
            for a in rel.get("assets", []):
                if a.get("name") == name:
                    return a["browser_download_url"]
    except Exception as exc:  # pragma: no cover - network
        print(f"[us_pit] snapshot lookup failed: {exc}")
    return None


def download_source(data_dir: Path, force: bool = False) -> dict:
    """Fetch the release files into data/universe/us_source when they changed.

    The nightly 'data' release is rebuilt in place, so a file can be missing for a
    while (404). Then: keep the local copy if there is one; otherwise take it from
    the newest monthly snapshot release. top_up() fills recent days from Yahoo.
    Returns {"changed": bool, "files": [...], "warnings": [...]}."""
    import requests

    src = Path(data_dir) / "universe" / SRC_DIR
    src.mkdir(parents=True, exist_ok=True)
    meta_p = src / META
    meta = json.loads(meta_p.read_text(encoding="utf-8")) if meta_p.exists() else {}
    sess = requests.Session()
    sess.headers["User-Agent"] = "Patterns/us_pit"
    changed, warnings = [], []
    for name in SOURCE_FILES:
        url = RELEASE.format(f=name)
        stamp = _remote_stamp(sess, url)
        if stamp is None:
            if (src / name).exists():
                msg = f"{name} missing from the nightly release (being republished?); kept local copy"
                print(f"[us_pit] {msg}")
                warnings.append(msg)
                continue
            url = _snapshot_url(sess, name)
            if url is None:
                if name in REQUIRED_FILES:
                    raise RuntimeError(f"{name} is missing from the sp500-data release and no "
                                       f"snapshot has it; try again later")
                warnings.append(f"{name} not available; skipped")
                continue
            stamp = _remote_stamp(sess, url) or {}
            stamp["url"] = url
            msg = f"{name} missing from the nightly release; using {url.split('/')[-2]}"
            print(f"[us_pit] {msg}")
            warnings.append(msg)
        if not force and (src / name).exists() and meta.get(name) == stamp:
            continue
        tmp = src / (name + ".part")
        with _get(sess, url) as r:
            with open(tmp, "wb") as fh:
                for chunk in r.iter_content(1 << 20):
                    fh.write(chunk)
        tmp.replace(src / name)
        meta[name] = stamp
        changed.append(name)
        print(f"[us_pit] downloaded {name} ({(src / name).stat().st_size / 1e6:.1f} MB)")
    meta_p.write_text(json.dumps(meta, indent=1), encoding="utf-8")
    return {"changed": bool(changed), "files": changed, "warnings": warnings}


# ------------------------------------------------------------------ build
def load_source(src: Path, start: str):
    src = Path(src)
    iv = pd.read_parquet(src / "membership_intervals.parquet")
    iv["start"] = pd.to_datetime(iv["start"])
    iv["end"] = pd.to_datetime(iv["end"])
    recycled = set()
    rp = src / "recycled_tickers.csv"
    if rp.exists():
        r = pd.read_csv(rp)
        if len(r):
            recycled = set(r["ticker"].astype(str))
    members = set(iv["ticker"]) - recycled
    # extra history before `start` so the first universe day has a full volume window
    lo = pd.Timestamp(start) - pd.Timedelta(days=WINDOW * 2)
    px = pd.read_parquet(src / "prices.parquet",
                         columns=["date", "ticker", "open", "high", "low", "close", "volume", "adj_close"],
                         filters=[("date", ">=", lo)])
    px = px[px["ticker"].isin(members)].copy()
    px["date"] = pd.to_datetime(px["date"]).dt.normalize()
    ntd = pd.read_csv(src / "no_trade_days.csv", parse_dates=["date"]) if (src / "no_trade_days.csv").exists() \
        else pd.DataFrame(columns=["ticker", "date", "kind"])
    gaps = pd.read_csv(src / "exit_gaps.csv") if (src / "exit_gaps.csv").exists() else pd.DataFrame()
    return px, iv[iv["ticker"].isin(members)], ntd, gaps, recycled


def adjust_candles(g: pd.DataFrame) -> pd.DataFrame:
    """OHLC scaled by adj_close/close (splits + dividends + spin-offs);
    volume divided by the same factor so dollar volume is unchanged. Missing
    open/high/low (some CRSP days) fall back to the close."""
    c = g["close"].astype(float)
    r = (g["adj_close"].astype(float) / c).replace([np.inf, -np.inf], np.nan).ffill().bfill().fillna(1.0)
    o = g["open"].fillna(c)
    h = g["high"].fillna(np.maximum(o, c))
    lo_ = g["low"].fillna(np.minimum(o, c))
    out = pd.DataFrame({
        "Open": (o * r).round(4),
        "High": (np.maximum(h, np.maximum(o, c)) * r).round(4),
        "Low": (np.minimum(lo_, np.minimum(o, c)) * r).round(4),
        "Close": (c * r).round(4),
        "Volume": (g["volume"].fillna(0) / r).round(0),
    })
    # post-delisting OTC prints can show a 0 low; keep candles strictly positive
    bad = out["Low"] <= 0
    out.loc[bad, "Low"] = out.loc[bad, ["Open", "Close"]].min(axis=1)
    out.index = pd.DatetimeIndex(g["date"].values, name="Date")
    return out


def save_candles(df: pd.DataFrame, path: Path) -> pd.DataFrame:
    df = df[~df.index.duplicated(keep="last")].sort_index()
    df = df[df["Close"].notna() & (df["Close"] > 0)]
    df.to_parquet(path)
    return df


def build_universe(px: pd.DataFrame, iv: pd.DataFrame, ntd: pd.DataFrame, start: str) -> pd.DataFrame:
    """Members on each trading day, ranked by their prior-60-session median
    dollar volume (shift 1, so a day's rank uses only earlier days)."""
    px = px.sort_values(["ticker", "date"])
    dv = (px["close"] * px["volume"].fillna(0)) / 1e6
    px = px.assign(dv=dv)
    px["dollar_vol_m"] = (px.groupby("ticker")["dv"]
                          .transform(lambda s: s.rolling(WINDOW, min_periods=20).median().shift(1)))
    days = pd.DatetimeIndex(sorted(px["date"].unique()))
    days = days[days >= pd.Timestamp(start)]
    rows = []
    for t, a, b in iv[["ticker", "start", "end"]].itertuples(index=False):
        m = np.asarray(days >= a)
        if pd.notna(b):
            m &= np.asarray(days < b)
        if m.any():
            rows.append(pd.DataFrame({"date": days[m], "ticker": t}))
    uni = pd.concat(rows, ignore_index=True)
    # a member with no price row that day is not tradable (indicator via merge)
    uni = uni.merge(px[["date", "ticker", "dollar_vol_m"]].assign(_px=True),
                    on=["date", "ticker"], how="left")
    uni["tradable"] = uni.pop("_px").notna().to_numpy()
    if len(ntd):
        bad = ntd[["date", "ticker"]].assign(date=lambda d: pd.to_datetime(d["date"]).dt.normalize(),
                                              ticker=lambda d: d["ticker"].astype(str), _bad=True)
        uni = uni.merge(bad.drop_duplicates(["date", "ticker"]), on=["date", "ticker"], how="left")
        uni["tradable"] &= uni.pop("_bad").isna().to_numpy()
    uni["rank"] = (uni.groupby("date")["dollar_vol_m"].rank(ascending=False, method="first")
                   .fillna(9999).astype(int))
    uni["sp500"] = True
    uni["symbol"] = uni["ticker"].map(app_symbol)
    uni = uni[["date", "symbol", "dollar_vol_m", "rank", "sp500", "tradable"]]
    return uni.sort_values(["date", "rank"]).reset_index(drop=True)


def _backup_us_candles(data_dir: Path):
    """Copy (not move) existing yfinance US candles aside before the first
    build, so ^GSPC and anything else not in the S&P history stays in place."""
    src = Path(data_dir) / "candles" / "us"
    if src.exists() and any(src.iterdir()):
        dst = src.with_name(f"us_backup_{pd.Timestamp.now():%Y%m%d_%H%M%S}")
        shutil.copytree(src, dst)
        print(f"[us_pit] existing US candles copied to {dst}")
        return str(dst)
    return None


def build(data_dir: Path, start: str = DEFAULT_START, src_dir: Path | None = None) -> dict:
    data = Path(data_dir)
    u = data / "universe"
    src = Path(src_dir) if src_dir else u / SRC_DIR
    first = not (u / MARKER).exists()
    backup = _backup_us_candles(data) if first else None
    px, iv, ntd, gaps, recycled = load_source(src, start)
    out = data / "candles" / "us"
    out.mkdir(parents=True, exist_ok=True)
    lo = pd.Timestamp(start)
    n = 0
    for t, g in px.groupby("ticker", sort=False):
        g = g[g["date"] >= lo].sort_values("date")
        if g.empty:
            continue
        save_candles(adjust_candles(g), out / f"{app_symbol(t)}.parquet")
        n += 1
    uni = build_universe(px, iv, ntd, start)
    u.mkdir(parents=True, exist_ok=True)
    uni.to_parquet(u / UNIVERSE, index=False)
    ntd.assign(symbol=ntd["ticker"].map(app_symbol)).to_csv(u / "us_no_trade_days.csv", index=False)
    if len(gaps):
        gaps.assign(symbol=gaps["ticker"].map(app_symbol)).to_csv(u / "us_exit_gaps.csv", index=False)
    last = uni["date"].max()
    cur = set(uni.loc[uni["date"] == last, "symbol"])
    sp = data / "symbols" / "sp500.csv"
    listed = set(pd.read_csv(sp)["Symbol"].astype(str)) if sp.exists() else set()
    (u / MARKER).write_text(pd.Timestamp.now().isoformat(), encoding="utf-8")
    res = {
        "ok": True, "first_build": first, "backup": backup,
        "symbols": n, "past_members": int(px["ticker"].nunique() - iv.loc[iv["end"].isna(), "ticker"].nunique()),
        "first": f"{uni['date'].min():%Y-%m-%d}", "last": f"{last:%Y-%m-%d}",
        "sessions": int(uni["date"].nunique()), "members_last": len(cur),
        "not_in_sp500_csv": sorted(cur - listed) if listed else [],
        "in_sp500_csv_not_member": sorted(listed - cur) if listed else [],
        "recycled_excluded": sorted(recycled),
    }
    print(f"[us_pit] {n} candle files, {res['sessions']} sessions {res['first']}..{res['last']}, "
          f"{res['members_last']} members on {res['last']}")
    return res


def _last_us_session():
    """Latest completed NYSE session per Yahoo's SPY daily bars."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    import yfinance as yf
    h = yf.Ticker("SPY").history(period="10d", interval="1d", auto_adjust=False)
    if h is None or h.empty:
        return None
    days = [pd.Timestamp(d).tz_localize(None).normalize() if pd.Timestamp(d).tz is not None
            else pd.Timestamp(d).normalize() for d in h.index]
    now = datetime.now(ZoneInfo("America/New_York"))
    today = pd.Timestamp(now.date())
    done_today = now.hour * 60 + now.minute >= 16 * 60 + 15
    days = [d for d in days if d < today or (d == today and done_today)]
    return max(days) if days else None


def _yahoo_symbol(sym: str) -> str:
    return str(sym).replace(".", "-")


def top_up(data_dir: Path) -> dict:
    """The release can lag a session or two (e.g. when Yahoo served a null
    close). Append the missing recent days from Yahoo for today's members;
    the next release rebuild overwrites them."""
    data = Path(data_dir)
    try:
        target = _last_us_session()
    except Exception as exc:
        return {"topped_up": 0, "error": f"session check failed: {exc}"}
    if target is None:
        return {"topped_up": 0}
    uni = pd.read_parquet(data / "universe" / UNIVERSE, columns=["date", "symbol"])
    members = sorted(set(uni.loc[uni["date"] == uni["date"].max(), "symbol"]))
    out = data / "candles" / "us"
    behind = {}
    for sym in members:
        p = out / f"{sym}.parquet"
        if not p.exists():
            continue
        try:
            last = pd.read_parquet(p, columns=["Close"]).index.max()
        except Exception:
            continue
        if pd.Timestamp(last).normalize() < target:
            behind[sym] = pd.Timestamp(last).normalize()
    if not behind:
        return {"topped_up": 0, "session": f"{target:%Y-%m-%d}"}
    print(f"[us_pit] {len(behind)} members end before {target:%Y-%m-%d}; topping up from Yahoo")

    import yfinance as yf

    def _naive(idx):
        idx = pd.DatetimeIndex(idx)
        if idx.tz is not None:
            idx = idx.tz_convert("America/New_York").tz_localize(None)
        return idx

    start = min(behind.values()) + pd.Timedelta(days=1)
    ymap = {_yahoo_symbol(s): s for s in behind}
    ysyms = list(ymap)
    n = 0
    for i in range(0, len(ysyms), 100):   # batched: a few requests, not one per ticker
        chunk = ysyms[i:i + 100]
        try:
            d = yf.download(chunk, start=start.strftime("%Y-%m-%d"), interval="1d",
                            auto_adjust=False, group_by="ticker", threads=True, progress=False)
        except Exception as exc:
            print(f"[us_pit] top-up batch failed: {exc}")
            continue
        if d is None or d.empty:
            continue
        hourly = None
        for ys in chunk:
            sym = ymap[ys]
            try:
                g = d[ys] if isinstance(d.columns, pd.MultiIndex) else d
                g = g[["Open", "High", "Low", "Close", "Volume"]].copy()
                g.index = _naive(g.index).normalize()
                g.index.name = "Date"
                last = behind[sym]
                g = g[(g.index > last) & (g.index <= target) & g["Open"].notna()]
                if g.empty:
                    continue
                if g["Close"].isna().any():   # Yahoo's null close: use the session's last hourly close
                    if hourly is None:
                        hourly = yf.download(chunk, start=g.index.min().strftime("%Y-%m-%d"), interval="1h",
                                             auto_adjust=False, group_by="ticker", threads=True, progress=False)
                    hc = hourly[ys]["Close"].dropna() if hourly is not None and not hourly.empty else pd.Series(dtype=float)
                    if not hc.empty:
                        hc.index = _naive(hc.index)
                        lastc = hc.groupby(hc.index.normalize()).last()
                        miss = g["Close"].isna()
                        g.loc[miss, "Close"] = lastc.reindex(g.index[miss]).values
                        g["High"] = g[["High", "Close"]].max(axis=1)
                        g["Low"] = g[["Low", "Close"]].min(axis=1)
                g = g[g["Close"].notna()].round(4)
                if g.empty:
                    continue
                p = out / f"{sym}.parquet"
                old = pd.read_parquet(p)
                save_candles(pd.concat([old, g[old.columns.intersection(g.columns)]]), p)
                n += 1
            except Exception as exc:
                print(f"[us_pit] top-up {sym}: {exc}")
    print(f"[us_pit] topped up {n} of {len(behind)} to {target:%Y-%m-%d}")
    return {"topped_up": n, "behind": len(behind), "session": f"{target:%Y-%m-%d}"}


def update(data_dir: Path, start: str = DEFAULT_START, force: bool = False) -> dict:
    data = Path(data_dir)
    dl = download_source(data, force=force)
    if not dl["changed"] and (data / "universe" / MARKER).exists() and not force:
        uni = pd.read_parquet(data / "universe" / UNIVERSE, columns=["date"])
        res = {"ok": True, "changed": False, "last": f"{uni['date'].max():%Y-%m-%d}"}
    else:
        res = build(data, start)
        res["changed"] = True
    tu = top_up(data)
    res["top_up"] = tu
    if dl.get("warnings"):
        res["warnings"] = dl["warnings"]
    if tu.get("topped_up"):
        res["changed"] = True
    return res


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--data-dir", default="data")
    ap.add_argument("--start", default=DEFAULT_START, help="first candle/universe date (default 2000-01-01)")
    ap.add_argument("--update", action="store_true", help="download the release if it changed, then rebuild")
    ap.add_argument("--force", action="store_true", help="re-download and rebuild even if unchanged")
    ap.add_argument("--source-dir", default=None, help="build from local release files instead of downloading")
    a = ap.parse_args(argv)
    try:
        if a.source_dir:
            res = build(Path(a.data_dir), a.start, Path(a.source_dir))
        else:
            res = update(Path(a.data_dir), a.start, a.force)
    except Exception as exc:
        res = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    print("RESULT " + json.dumps(res))
    raise SystemExit(0 if res.get("ok") else 1)


if __name__ == "__main__":
    main()
