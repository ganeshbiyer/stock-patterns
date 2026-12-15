"""Build survivorship-free NSE candles and a point-in-time universe from bhavcopy.

Input: daily ``bhavcopy_YYYYMMDD.csv`` files (sec_bhavdata_full format, as saved by
Ganesh's ``get_bhav_copy``): SYMBOL, SERIES, DATE1, PREV_CLOSE, OPEN_PRICE,
HIGH_PRICE, LOW_PRICE, LAST_PRICE, CLOSE_PRICE, AVG_PRICE, TTL_TRD_QNTY,
TURNOVER_LACS, NO_OF_TRADES, DELIV_QTY, DELIV_PER.

Output:
  data/candles/india/<SYMBOL>.parquet   DatetimeIndex, Open/High/Low/Close/Volume,
                                        split/bonus adjusted, includes dead names.
  data/universe/nse_pit.parquet         date, symbol, rank, turnover_cr: the top-N
                                        by trailing median turnover, using data up
                                        to the PREVIOUS trading day only.

Split/bonus adjustment: NSE's bhavcopy PREV_CLOSE is NOT adjusted on an ex-date
(checked: INFY 2018-09-04, RELIANCE 2024-10-28), so factors come from NSE's
corporate-actions list (Bonus a:b, Face Value Split, Consolidation), cached in
data/universe/nse_corp_actions.csv. A listed action is applied only when the
price gap on that day agrees with it; others are logged to
corporate_actions_skipped.csv. Unexplained overnight moves of 40%+ are logged
to price_gaps_unexplained.csv for review.

Renames: pass NSE's symbol-change file (``--symbol-changes``, columns
old_symbol,new_symbol,date) so an old ticker's history joins the new one.

Usage:
  python bhav_pit.py --bhav-dir <BHAVCOPY_PATH> --data-dir data [--top 500 150]
"""
from __future__ import annotations

import argparse
import re
from pathlib import Path

import numpy as np
import pandas as pd

KEEP_SERIES = ("EQ", "BE", "BZ")
# Rights entitlements (AIRTEL-RE, ABIN-RE1, ...) trade for a few days in EQ;
# they are not stocks, so they never get candles or a universe slot.
RIGHTS_RE = re.compile(r"-RE\d*$")

# ETFs trade in the EQ series too, so they must be dropped from the universe by
# name. Current ETFs come from NSE's list (cached in data/universe/); this
# pattern catches old ones that have since closed (KOTAKGOLD, SETFNIF50, M50 ...).
# Checked against NSE's EQUITY_L.csv (2026-12-10): no stock matches it.
ETF_LIST_URL = "https://nsearchives.nseindia.com/content/equities/eq_etfseclist.csv"
ETF_LIST_FILE = "nse_etf_list.csv"
ETF_RE = re.compile(
    r"(BEES$|ETF(\d{4})?$|IETF|BETF|^NETF|^SETF|^LIQUID|^GOLDSHARE$|(GOLD|SILVER)(BETA|CASE|ADD)$"
    r"|^(AXIS|KOTAK|REL|HDFC|SBI|TATA|ICICI|UTI|QUANTUM|BIRLA|BSL|IDBI|IIFL|NIP|MIRAE|DSP|EDEL|ABSL"
    r"|MOTILAL|ZERODHA|GROWW|BANDHAN|LIC|INVESCO|AONE|E)?"
    r"(GOLD|SILVER|SILV|SLVR|NIFTY|NIF50|NIFBK|NIFTY50|LIQ|LIQUID|GETS)\d*$"
    r"|^(M50|N100|M100|MON100|MAFANG|MAHKTECH|ICICIB22|AXISILVER)$)")


def load_etf_symbols(data_dir: Path, max_age_days: int = 30) -> set:
    """Symbols to keep out of the universe: NSE's ETF list (refreshed monthly,
    cache used when NSE can't be reached) plus ``exclude_symbols`` from
    data/config/bhav.json. Names matching ETF_RE are dropped separately."""
    import json
    import time
    data_dir = Path(data_dir)
    path = data_dir / "universe" / ETF_LIST_FILE
    stale = (not path.exists()) or (time.time() - path.stat().st_mtime > max_age_days * 86400)
    if stale:
        try:
            import requests
            r = requests.get(ETF_LIST_URL, timeout=20, headers={
                "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                              "(KHTML, like Gecko) Chrome/120 Safari/537.36"})
            if r.status_code == 200 and r.text.lstrip().lower().startswith("symbol"):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(r.text, encoding="utf-8")
        except Exception as exc:
            print(f"[bhav] ETF list download failed ({exc}); using cache/pattern")
    out = set()
    if path.exists():
        try:
            df = pd.read_csv(path)
            col = [c for c in df.columns if c.strip().lower() == "symbol"][0]
            out |= set(df[col].astype(str).str.strip())
        except Exception:
            pass
    cfg = data_dir / "config" / "bhav.json"
    if cfg.exists():
        try:
            out |= {str(x).strip().upper() for x in (json.loads(cfg.read_text(encoding="utf-8")) or {}).get("exclude_symbols") or []}
        except Exception:
            pass
    return out


def is_excluded(symbol: str, etfs=()) -> bool:
    return symbol in etfs or bool(ETF_RE.search(str(symbol)))
COLS = ["SYMBOL", "SERIES", "DATE1", "PREV_CLOSE", "OPEN_PRICE", "HIGH_PRICE",
        "LOW_PRICE", "CLOSE_PRICE", "TTL_TRD_QNTY", "TURNOVER_LACS"]


def read_bhav_dir(bhav_dir: Path) -> pd.DataFrame:
    files = sorted(Path(bhav_dir).glob("bhavcopy_*.csv"))
    if not files:
        raise SystemExit(f"no bhavcopy_*.csv files in {bhav_dir}")
    return read_bhav_dir_files(files)


def read_bhav_dir_files(files) -> pd.DataFrame:
    frames = []
    for f in files:
        try:
            df = pd.read_csv(f, usecols=lambda c: c.strip() in COLS)
        except Exception as exc:
            print(f"[bhav] skip {f.name}: {exc}")
            continue
        df.columns = df.columns.str.strip()
        frames.append(df)
    if not frames:
        raise SystemExit("no readable bhavcopy files")
    df = pd.concat(frames, ignore_index=True)  # one concat, not per file
    for c in ("SYMBOL", "SERIES"):
        df[c] = df[c].astype(str).str.strip()
    df = df[df["SERIES"].isin(KEEP_SERIES)]
    df = df[~df["SYMBOL"].str.contains(RIGHTS_RE)]
    df["DATE"] = pd.to_datetime(df["DATE1"].astype(str).str.strip(), format="%d-%b-%Y")
    for c in COLS[3:]:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df[df["CLOSE_PRICE"] > 0]
    # A symbol can trade in EQ and BE on different days but not both on one day;
    # if it does, keep the higher-volume row.
    df = (df.sort_values("TTL_TRD_QNTY")
            .drop_duplicates(["SYMBOL", "DATE"], keep="last"))
    return df.drop(columns=["DATE1"])


def apply_symbol_changes(df: pd.DataFrame, changes_csv: Path | None) -> pd.DataFrame:
    """Rename old tickers to their current name (chains like A->B->C resolved)."""
    if not changes_csv:
        return df
    ch = pd.read_csv(changes_csv)
    ch.columns = [c.strip().lower() for c in ch.columns]
    old_col = next(c for c in ch.columns if "old" in c)
    new_col = next(c for c in ch.columns if "new" in c)
    mapping = dict(zip(ch[old_col].str.strip(), ch[new_col].str.strip()))

    def final(s, seen=None):
        seen = seen or set()
        while s in mapping and s not in seen:
            seen.add(s)
            s = mapping[s]
        return s

    df = df.copy()
    df["SYMBOL"] = df["SYMBOL"].map(final)
    return df.drop_duplicates(["SYMBOL", "DATE"], keep="last")


def save_candles(df: pd.DataFrame, path: Path) -> pd.DataFrame:
    """Write candles with one row per date: index normalised and sorted,
    duplicate dates collapsed (last one wins), rows without a close dropped."""
    df = df.copy()
    df.index = pd.DatetimeIndex(df.index).tz_localize(None) if getattr(df.index, "tz", None) else pd.DatetimeIndex(df.index)
    df.index = df.index.normalize()
    df.index.name = "Date"
    df = df[~df.index.duplicated(keep="last")].sort_index()
    df = df[df["Close"].notna() & (df["Close"] > 0)]
    df = df[["Open", "High", "Low", "Close", "Volume"]]
    df.to_parquet(path)
    return df


def save_universe(uni: pd.DataFrame, path: Path) -> pd.DataFrame:
    """One row per (date, symbol), sorted by date then rank."""
    uni = uni.drop_duplicates(["date", "symbol"], keep="last").sort_values(["date", "rank"])
    uni.to_parquet(path, index=False)
    return uni


CA_API = ("https://www.nseindia.com/api/corporates-corporateActions"
          "?index=equities&from_date={a:%d-%m-%Y}&to_date={b:%d-%m-%Y}")
CA_FILE = "nse_corp_actions.csv"


def parse_ca_factor(subject: str):
    """Price multiplier for history before the ex-date, or None if not a split/bonus.

    Bonus a:b (a new for every b held) -> b/(a+b). Face value split / consolidation
    from X to Y -> Y/X. Combined subjects multiply. Bonus debentures / preference
    shares / NCRPS do not change the share count and are ignored.
    """
    import re
    s = " ".join(str(subject).lower().split())
    if re.search(r"debenture|ncrp|preference|pref\.? share", s):
        return None
    f = 1.0
    hit = False
    for a, b in re.findall(r"bonus\s*(?:issue|shares in the ratio of)?\s*-?\s*(\d+)\s*:\s*(\d+)", s):
        a, b = int(a), int(b)
        if a > 0 and b > 0:
            f *= b / (a + b)
            hit = True
    for x, y in re.findall(r"(?:split|sub-?division|consolidation)[^0-9]*?(?:rs|re)\.?\s*(\d+(?:\.\d+)?)"
                           r"[^0-9]*?to\s*(?:rs|re)\.?\s*(\d+(?:\.\d+)?)", s):
        x, y = float(x), float(y)
        if x > 0 and y > 0 and x != y:
            f *= y / x
            hit = True
    return f if hit and abs(f - 1) > 1e-9 else None


def fetch_corp_actions(data_dir: Path, start="2010-01-01", end=None) -> pd.DataFrame:
    """Splits/bonuses from NSE, cached in data/universe/nse_corp_actions.csv.

    Re-fetches from 90 days before the last cached ex-date to 90 days ahead
    (ex-dates are announced in advance). If NSE can't be reached the cache is
    used; with no cache this raises, so candles are never built unadjusted.
    """
    import time
    import requests
    path = Path(data_dir) / "universe" / CA_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    cache = pd.read_csv(path, parse_dates=["ex_date"]) if path.exists() else None
    today = pd.Timestamp.now(tz="Asia/Kolkata").normalize().tz_localize(None)
    a = pd.Timestamp(start)
    if cache is not None and len(cache):
        a = max(a, cache["ex_date"].max() - pd.Timedelta(days=90))
    b = pd.Timestamp(end) if end else today + pd.Timedelta(days=90)
    sess = requests.Session()
    sess.headers.update({"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                         "(KHTML, like Gecko) Chrome/120 Safari/537.36", "Accept": "*/*",
                         "Referer": "https://www.nseindia.com/companies-listing/corporate-filings-actions"})
    rows, failed = [], False
    for y0 in pd.date_range(a, b, freq="YS").union([a]):
        lo, hi = max(y0, a), min(pd.Timestamp(year=y0.year, month=12, day=31), b)
        if lo > hi:
            continue
        # NSE's bot filter returns 403 now and then (more often after many
        # bhavcopy requests): refresh cookies and retry before giving up.
        for attempt in range(4):
            try:
                r = sess.get(CA_API.format(a=lo, b=hi), timeout=60)
                r.raise_for_status()
                rows += r.json()
                break
            except Exception as exc:
                if attempt == 3:
                    print(f"[bhav] corporate actions {lo:%Y-%m-%d}..{hi:%Y-%m-%d} failed: {exc}")
                    failed = True
                    break
                print(f"[bhav] corporate actions {lo:%Y-%m-%d}..{hi:%Y-%m-%d}: {exc}; retrying")
                time.sleep(5 * (attempt + 1))
                try:
                    sess.cookies.clear()
                    sess.get("https://www.nseindia.com/companies-listing/corporate-filings-actions", timeout=30)
                except Exception:
                    pass
    new = []
    for x in rows:
        f = parse_ca_factor(x.get("subject", ""))
        if f is not None and str(x.get("series", "EQ")).strip() in KEEP_SERIES + ("",):
            new.append({"symbol": str(x["symbol"]).strip(), "ex_date": pd.to_datetime(x["exDate"], format="%d-%b-%Y"),
                        "factor": f, "subject": " ".join(str(x["subject"]).split())})
    new = pd.DataFrame(new, columns=["symbol", "ex_date", "factor", "subject"])
    if failed and cache is None and new.empty:
        raise RuntimeError("Could not download NSE corporate actions and no cached "
                           f"{CA_FILE}; refusing to build unadjusted candles.")
    out = pd.concat([cache, new]) if cache is not None else new
    out = out.drop_duplicates(["symbol", "ex_date"], keep="last").sort_values(["ex_date", "symbol"])
    out.to_csv(path, index=False)
    print(f"[bhav] corporate actions: {len(out)} splits/bonuses cached" + (" (NSE fetch partly failed)" if failed else ""))
    return out


def _ca_map(ca: pd.DataFrame, symbol_changes=None) -> dict:
    """{symbol: [(ex_date, factor), ...]} with renamed tickers mapped like the bhav rows."""
    if ca is None or ca.empty:
        return {}
    ca = ca.rename(columns={"symbol": "SYMBOL"}).assign(DATE=ca["ex_date"])
    ca = apply_symbol_changes(ca, symbol_changes) if symbol_changes else ca
    out = {}
    for r in ca.itertuples(index=False):
        out.setdefault(r.SYMBOL, []).append((pd.Timestamp(r.ex_date), float(r.factor)))
    return out


def _gap_agrees(prev_close, ex_close, ex_open, factor) -> bool:
    """True when the raw move into the ex-date looks like this split/bonus.

    The adjusted move must be smaller than the raw one, judged on the open and
    the close, so a listed action on a day with no matching gap is not applied.
    """
    if not (prev_close > 0):
        return False
    lf = abs(np.log(factor))
    for px in (ex_open, ex_close):
        if px > 0:
            raw = np.log(px / prev_close)
            if abs(raw - np.log(factor)) < abs(raw) and abs(raw) > 0.5 * lf:
                return True
    return False


def adjust_symbol(g: pd.DataFrame, actions=(), gap_log=0.4):
    """Back-adjust one symbol's OHLCV with NSE corporate actions.

    Returns (frame, applied[(date, factor)], skipped[(ex_date, factor, why)],
    gaps[(date, move)]) where gaps are unexplained overnight moves >= gap_log.
    """
    g = g.sort_values("DATE")
    dates = pd.DatetimeIndex(g["DATE"].to_numpy())
    close = g["CLOSE_PRICE"].to_numpy(float)
    opn = g["OPEN_PRICE"].to_numpy(float)
    factor = np.ones(len(g))
    applied, skipped = [], []
    for ex, f in sorted(actions):
        i = dates.searchsorted(ex)  # first session on/after the ex-date
        if i == 0 or i >= len(dates):
            continue  # nothing before it, or not reached yet
        if (dates[i] - ex).days > 10:
            skipped.append((ex, f, "no session near ex-date"))
            continue
        if _gap_agrees(close[i - 1], close[i], opn[i], f):
            factor[:i] *= f
            applied.append((dates[i], f))
        else:
            skipped.append((ex, f, "price gap does not match"))
    out = pd.DataFrame({
        "Open": opn * factor,
        "High": g["HIGH_PRICE"].to_numpy(float) * factor,
        "Low": g["LOW_PRICE"].to_numpy(float) * factor,
        "Close": close * factor,
        "Volume": g["TTL_TRD_QNTY"].to_numpy(float) / factor,
    }, index=pd.DatetimeIndex(dates, name="Date"))
    gaps = []
    c = out["Close"].to_numpy()
    if len(c) > 1:
        mv = np.log(np.where(c[:-1] > 0, c[1:] / np.where(c[:-1] > 0, c[:-1], 1), 1.0))
        near = np.diff(dates.values).astype("timedelta64[D]").astype(int) <= 10
        for j in np.where((np.abs(mv) >= gap_log) & near)[0]:
            gaps.append((dates[j + 1], float(np.exp(mv[j]) - 1)))
    return out, applied, skipped, gaps


def build_universe(df: pd.DataFrame, tops=(500, 150), window=60, min_days=20,
                   exclude=None) -> pd.DataFrame:
    """Top-N by trailing median daily turnover (Rs crore), known at the open.

    The ranking on date t uses turnover from the ``window`` sessions ending at
    t-1, so a stock never enters the universe on information from day t.
    A symbol that has stopped trading drops out once its last session leaves
    the window (it can no longer be a member after it is delisted).
    ETFs (``exclude`` set or ETF_RE) are never members; pass exclude=False to keep them.
    """
    if exclude is not False:
        etfs = set(exclude or ())
        syms = df["SYMBOL"].unique()
        drop = {s for s in syms if is_excluded(s, etfs)}
        if drop:
            df = df[~df["SYMBOL"].isin(drop)]
    t = (df.pivot(index="DATE", columns="SYMBOL", values="TURNOVER_LACS") / 100.0)
    min_days = min(min_days, window)
    med = t.rolling(window, min_periods=min_days).median().shift(1)
    traded_recently = t.notna().rolling(5, min_periods=1).sum().shift(1) > 0
    med = med.where(traded_recently)
    long = med.stack().rename("turnover_cr").reset_index()
    long.columns = ["date", "symbol", "turnover_cr"]
    long = long.dropna(subset=["turnover_cr"])  # newer pandas stack() keeps NaN
    long["rank"] = long.groupby("date")["turnover_cr"].rank(ascending=False, method="first").astype(int)
    long = long[long["rank"] <= max(tops)].sort_values(["date", "rank"])
    for n in tops:
        long[f"top{n}"] = long["rank"] <= n
    return long.reset_index(drop=True)


NSE_URL = "https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_{d:%d%m%Y}.csv"
NUMERIC = ["PREV_CLOSE", "OPEN_PRICE", "HIGH_PRICE", "LOW_PRICE", "LAST_PRICE", "CLOSE_PRICE",
           "AVG_PRICE", "TTL_TRD_QNTY", "TURNOVER_LACS", "NO_OF_TRADES", "DELIV_QTY", "DELIV_PER"]


# sec_bhavdata_full starts on 2020-01-01. Earlier sessions come from the old
# CM bhavcopy zip, converted to the same columns (no delivery data).
LEGACY_URL = ("https://nsearchives.nseindia.com/content/historical/EQUITIES/"
              "{d:%Y}/{mon}/cm{d:%d}{mon}{d:%Y}bhav.csv.zip")
SEC_FULL_START = pd.Timestamp("2020-01-01")


def _legacy_to_full(df: pd.DataFrame) -> pd.DataFrame:
    """Old CM bhavcopy -> sec_bhavdata_full column layout."""
    df = df.loc[:, ~df.columns.str.startswith("Unnamed")]
    out = pd.DataFrame({
        "SYMBOL": df["SYMBOL"], "SERIES": df["SERIES"],
        "DATE1": pd.to_datetime(df["TIMESTAMP"], format="%d-%b-%Y").dt.strftime("%d-%b-%Y"),
        "PREV_CLOSE": df["PREVCLOSE"], "OPEN_PRICE": df["OPEN"], "HIGH_PRICE": df["HIGH"],
        "LOW_PRICE": df["LOW"], "LAST_PRICE": df["LAST"], "CLOSE_PRICE": df["CLOSE"],
        "AVG_PRICE": pd.to_numeric(df["TOTTRDVAL"], errors="coerce")
                     / pd.to_numeric(df["TOTTRDQTY"], errors="coerce").replace(0, pd.NA),
        "TTL_TRD_QNTY": df["TOTTRDQTY"],
        "TURNOVER_LACS": pd.to_numeric(df["TOTTRDVAL"], errors="coerce") / 1e5,
        "NO_OF_TRADES": df["TOTALTRADES"] if "TOTALTRADES" in df.columns else 0,
        "DELIV_QTY": 0, "DELIV_PER": 0,
    })
    return out


def _fetch_day(sess, d):
    """Return a sec_bhavdata_full-shaped DataFrame for session d, or (None, reason)."""
    import io
    import zipfile
    if d < SEC_FULL_START:
        url = LEGACY_URL.format(d=d, mon=d.strftime("%b").upper())
        r = sess.get(url, timeout=30)
        if r.status_code != 200 or not r.content.startswith(b"PK"):
            return None, f"no file ({r.status_code}), holiday"
        with zipfile.ZipFile(io.BytesIO(r.content)) as z:
            df = pd.read_csv(z.open(z.namelist()[0]))
        df.columns = df.columns.str.strip()
        for c in df.select_dtypes(include=["object", "string"]).columns:
            df[c] = df[c].astype(str).str.strip()
        return _legacy_to_full(df), None
    r = sess.get(NSE_URL.format(d=d), timeout=30)
    if r.status_code != 200 or not r.content.strip():
        return None, f"no file ({r.status_code}), holiday or not yet published"
    df = pd.read_csv(io.StringIO(r.text))
    df.columns = df.columns.str.strip()
    for c in df.select_dtypes(include=["object", "string"]).columns:
        df[c] = df[c].astype(str).str.strip()
    return df, None


def _last_bhav_date(bhav_dir: Path):
    files = sorted(Path(bhav_dir).glob("bhavcopy_*.csv"))
    if not files:
        return None
    return pd.Timestamp(files[-1].stem.split("_")[1])


def download_bhav(bhav_dir: Path, start, end=None, pause=0.4) -> list:
    """Fetch bhavcopy for each weekday in [start, end]; return dates saved.

    From 2020 on: sec_bhavdata_full. Before 2020: the old CM bhavcopy zip,
    converted to the same columns (DELIV_QTY/DELIV_PER = 0).

    NSE sometimes serves the previous session's file for a holiday URL, so a
    file is kept only when its DATE1 equals the requested date. Saved in the
    same cleaned format as get_bhav_copy (stripped headers/values, '-' -> 0).
    """
    import io
    import time
    import requests

    bhav_dir = Path(bhav_dir)
    bhav_dir.mkdir(parents=True, exist_ok=True)
    end = pd.Timestamp(end or pd.Timestamp.now(tz="Asia/Kolkata").date())
    sess = requests.Session()
    sess.headers.update({"User-Agent": "Mozilla/5.0", "Accept": "text/csv,*/*"})
    saved = []
    for d in pd.bdate_range(pd.Timestamp(start), end):
        out = bhav_dir / f"bhavcopy_{d:%Y%m%d}.csv"
        if out.exists():
            continue
        try:
            df, why = _fetch_day(sess, d)
        except Exception as exc:
            print(f"[bhav] {d:%Y-%m-%d} request failed: {exc}")
            continue
        if df is None:
            print(f"[bhav] {d:%Y-%m-%d} {why}")
            continue
        if "DATE1" not in df.columns or pd.to_datetime(df["DATE1"].iloc[0], format="%d-%b-%Y") != d:
            print(f"[bhav] {d:%Y-%m-%d} NSE returned another day's file (holiday), skipped")
            continue
        for c in NUMERIC:
            if c in df.columns:
                df[c] = pd.to_numeric(df[c].replace("-", pd.NA), errors="coerce").fillna(0)
        df.to_csv(out, index=False)
        saved.append(d)
        print(f"[bhav] saved {out.name} ({len(df)} rows)")
        time.sleep(pause)
    return saved


def _refresh_delivery(bhav_dir: Path, data_dir: Path, force: bool = False) -> dict:
    """Keep data/market_data/delivery/nse_delivery.parquet (last 60 sessions)
    in step with the archive. Never fails the update."""
    try:
        import sys as _sys
        _here = str(Path(__file__).resolve().parent)
        if _here not in _sys.path:
            _sys.path.insert(0, _here)
        import delivery  # type: ignore[import-not-found]
        if not force and delivery.store_path(data_dir).exists():
            return {"ok": True, "skipped": True}
        return delivery.refresh(bhav_dir, data_dir)
    except Exception as exc:
        print(f"[bhav] delivery refresh failed: {exc}")
        return {"ok": False, "error": str(exc)}


def update(bhav_dir: Path, data_dir: Path, tops=(500, 150), window=60, tol=0.03,
           symbol_changes=None) -> dict:
    """Daily action: download new bhavcopy, append to candles, extend the universe.

    Candles: each new session is appended to data/candles/india/<SYM>.parquet.
    The stored series is adjusted up to its last row; when NSE lists a split or
    bonus between that row and the new session and the price gap agrees, the
    stored history is rescaled first.
    Universe: rebuilt only for the new dates, from the last window+10 files.
    """
    bhav_dir, data_dir = Path(bhav_dir), Path(data_dir)
    last = _last_bhav_date(bhav_dir)
    if last is None:
        return {"ok": False, "code": "no_archive", "bhav_dir": str(bhav_dir), "error": f"No bhavcopy files in {bhav_dir}. Point the app at your archive "
                "(set bhav_dir in data/config/bhav.json or STOCKPATTERNS_BHAV_DIR), "
                "or backfill with: bhav_pit.py --download-from 2010-01-01"}
    new_dates = download_bhav(bhav_dir, last + pd.Timedelta(days=1))
    _restore_index_files(data_dir)  # self-heal installs that lost ^NSEI etc.
    try:
        idx_added = update_indices(bhav_dir, data_dir)
    except Exception as exc:  # never fail the stock update over an index file
        print(f"[bhav] index update failed: {exc}")
        idx_added = {}
    if not (data_dir / "universe" / ".bhav_built").exists():
        # First run: build everything from the archive (dead names included),
        # keeping the old India candles as a backup instead of mixing sources.
        backup = _backup_india_candles(data_dir)
        info = full_build(bhav_dir, data_dir, tops, window, tol, symbol_changes)
        _restore_index_files(data_dir)
        info["delivery"] = _refresh_delivery(bhav_dir, data_dir, force=True)
        return {"ok": True, "first_build": True, "backup": backup,
                "new_sessions": len(new_dates), "dates": [f"{d:%Y-%m-%d}" for d in new_dates],
                "symbols_updated": info["symbols"], "adjustments": [],
                "last": f"{(new_dates[-1] if new_dates else last):%Y-%m-%d}", **info}
    candles = data_dir / "candles" / "india"
    candles.mkdir(parents=True, exist_ok=True)
    rights_removed = _remove_rights_files(candles)
    uni_path = data_dir / "universe" / "nse_pit.parquet"
    etf_fix = _drop_etfs_from_universe(bhav_dir, data_dir, tops, window, symbol_changes)
    if not new_dates and uni_path.exists():
        return {"ok": True, "new_sessions": 0, "message": "already up to date", "last": f"{last:%Y-%m-%d}",
                "rights_removed": rights_removed, "indices_updated": idx_added, "etfs_removed": etf_fix,
                "delivery": _refresh_delivery(bhav_dir, data_dir)}

    try:
        cmap = _ca_map(fetch_corp_actions(data_dir), symbol_changes)
    except RuntimeError as exc:
        return {"ok": False, "error": str(exc)}
    ca, skipped, appended = [], [], 0
    for d in new_dates:
        day = read_bhav_dir_files([bhav_dir / f"bhavcopy_{d:%Y%m%d}.csv"])
        day = apply_symbol_changes(day, symbol_changes)
        for row in day.itertuples(index=False):
            f = candles / f"{row.SYMBOL}.parquet"
            new = pd.DataFrame({"Open": [row.OPEN_PRICE], "High": [row.HIGH_PRICE],
                                "Low": [row.LOW_PRICE], "Close": [row.CLOSE_PRICE],
                                "Volume": [float(row.TTL_TRD_QNTY)]},
                               index=pd.DatetimeIndex([d], name="Date"))
            if f.exists():
                old = pd.read_parquet(f)
                old = old[old.index < d]
                if len(old):
                    last_d = old.index[-1]
                    for ex, k in cmap.get(row.SYMBOL, ()):
                        if last_d < ex <= d:
                            if _gap_agrees(old["Close"].iloc[-1], row.CLOSE_PRICE, row.OPEN_PRICE, k):
                                old = old.copy()
                                old[["Open", "High", "Low", "Close"]] *= k
                                old["Volume"] /= k
                                ca.append((row.SYMBOL, f"{d:%Y-%m-%d}", round(k, 6)))
                            else:
                                skipped.append((row.SYMBOL, f"{ex:%Y-%m-%d}", round(k, 6), "price gap does not match"))
                new = pd.concat([old, new])
            save_candles(new, f)
            appended += 1

    # Universe for the new dates only (or a first full build).
    files = sorted(bhav_dir.glob("bhavcopy_*.csv"))
    etfs = load_etf_symbols(data_dir)
    if uni_path.exists() and new_dates:
        hist = apply_symbol_changes(read_bhav_dir_files(files[-(window + 10 + len(new_dates)):]), symbol_changes)
        add = build_universe(hist, tops, window, exclude=etfs)
        add = add[add["date"].isin(new_dates)]
        uni = pd.read_parquet(uni_path)
        uni = pd.concat([uni[~uni["date"].isin(new_dates)], add], ignore_index=True)
    else:
        uni = build_universe(apply_symbol_changes(read_bhav_dir_files(files), symbol_changes), tops, window,
                             exclude=etfs)
    uni_path.parent.mkdir(parents=True, exist_ok=True)
    save_universe(uni, uni_path)
    for rows, name, cols in ((ca, "corporate_actions_applied.csv", ["symbol", "ex_date", "factor"]),
                             (skipped, "corporate_actions_skipped.csv", ["symbol", "ex_date", "factor", "reason"])):
        if rows:
            log = data_dir / "universe" / name
            pd.DataFrame(rows, columns=cols).to_csv(log, mode="a", header=not log.exists(), index=False)
    deliv = _refresh_delivery(bhav_dir, data_dir, force=bool(new_dates))
    return {"ok": True, "new_sessions": len(new_dates), "rights_removed": rights_removed,
            "indices_updated": idx_added, "etfs_removed": etf_fix,
            "delivery": deliv,
            "dates": [f"{d:%Y-%m-%d}" for d in new_dates],
            "symbols_updated": appended, "adjustments": ca, "skipped": skipped,
            "last": f"{(new_dates[-1] if new_dates else last):%Y-%m-%d}"}


def _remove_rights_files(cdir: Path) -> int:
    """Delete candle files of rights entitlements left by older builds."""
    n = 0
    for f in Path(cdir).glob("*.parquet"):
        if RIGHTS_RE.search(f.stem):
            f.unlink(missing_ok=True)
            n += 1
    if n:
        print(f"[bhav] removed {n} rights-entitlement candle files (-RE, -RE1, ...)")
    return n


def rebuild_universe(bhav_dir: Path, data_dir: Path, tops=(500, 150), window=60,
                     symbol_changes=None) -> dict:
    """Rebuild data/universe/nse_pit.parquet from the whole archive (candles untouched)."""
    data_dir = Path(data_dir)
    df = apply_symbol_changes(read_bhav_dir(Path(bhav_dir)), symbol_changes)
    uni = build_universe(df, tuple(tops), window, exclude=load_etf_symbols(data_dir))
    path = data_dir / "universe" / "nse_pit.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    save_universe(uni, path)
    return {"rows": int(len(uni)), "first": f"{uni['date'].min():%Y-%m-%d}",
            "last": f"{uni['date'].max():%Y-%m-%d}"}


def _drop_etfs_from_universe(bhav_dir, data_dir, tops, window, symbol_changes) -> int:
    """One-time fix for universes built before ETFs were excluded: if the
    stored file holds any ETF, rebuild it from the archive. Returns how many
    ETF symbols were removed (0 = nothing to do)."""
    path = Path(data_dir) / "universe" / "nse_pit.parquet"
    if not path.exists():
        return 0
    try:
        syms = pd.read_parquet(path, columns=["symbol"])["symbol"].unique()
    except Exception:
        return 0
    etfs = load_etf_symbols(data_dir)
    bad = [s for s in syms if is_excluded(s, etfs)]
    if not bad:
        return 0
    print(f"[bhav] universe holds {len(bad)} ETFs ({', '.join(sorted(bad)[:8])}...); rebuilding it")
    rebuild_universe(bhav_dir, data_dir, tops, window, symbol_changes)
    return len(bad)


def full_build(bhav_dir: Path, data_dir: Path, tops=(500, 150), window=60, tol=0.03,
               symbol_changes=None, write_candles=True) -> dict:
    df = apply_symbol_changes(read_bhav_dir(Path(bhav_dir)), symbol_changes)
    data = Path(data_dir)
    print(f"[bhav] {df['DATE'].nunique()} sessions, {df['SYMBOL'].nunique()} symbols")
    (data / "universe").mkdir(parents=True, exist_ok=True)
    uni = build_universe(df, tuple(tops), window, exclude=load_etf_symbols(data))
    save_universe(uni, data / "universe" / "nse_pit.parquet")
    n_ca = 0
    if write_candles:
        ca = _ca_map(fetch_corp_actions(data, start=f"{df['DATE'].min():%Y-%m-%d}"), symbol_changes)
        out_dir = data / "candles" / "india"
        out_dir.mkdir(parents=True, exist_ok=True)
        app, skip, gaps = [], [], []
        for sym, g in df.groupby("SYMBOL"):
            adj, a1, s1, g1 = adjust_symbol(g, ca.get(sym, ()))
            app += [(sym, f"{d:%Y-%m-%d}", round(f, 6)) for d, f in a1]
            skip += [(sym, f"{d:%Y-%m-%d}", round(f, 6), why) for d, f, why in s1]
            gaps += [(sym, f"{d:%Y-%m-%d}", round(m, 4)) for d, m in g1]
            save_candles(adj, out_dir / f"{sym}.parquet")
        u = data / "universe"
        pd.DataFrame(app, columns=["symbol", "ex_date", "factor"]).to_csv(u / "corporate_actions_applied.csv", index=False)
        pd.DataFrame(skip, columns=["symbol", "ex_date", "factor", "reason"]).to_csv(u / "corporate_actions_skipped.csv", index=False)
        pd.DataFrame(gaps, columns=["symbol", "date", "move"]).to_csv(u / "price_gaps_unexplained.csv", index=False)
        old = u / "corporate_actions_detected.csv"
        if old.exists():
            old.unlink()
        (u / ".bhav_built").write_text(pd.Timestamp.now().isoformat(), encoding="utf-8")
        n_ca = len(app)
        print(f"[bhav] wrote {df['SYMBOL'].nunique()} candle files, {n_ca} splits/bonuses applied, "
              f"{len(skip)} skipped, {len(gaps)} unexplained 40%+ moves logged")
    return {"sessions": int(df["DATE"].nunique()), "symbols": int(df["SYMBOL"].nunique()),
            "first": f"{df['DATE'].min():%Y-%m-%d}", "adjustments_found": n_ca}


# NSE index file (one per session) -> our index candle files. Only files that
# already exist in candles/india are updated; extend via data/config/bhav.json
# {"index_map": {"^NIFTYIT": "Nifty IT"}}.
INDEX_MAP = {
    "^NSEI": "Nifty 50",
    "^CRSLDX": "Nifty 500",
    "^NSEMDCP50": "Nifty Midcap 50",
    "NIFTYMIDCAP150.NS": "Nifty Midcap 150",
    "^CNXSC": "Nifty Smallcap 100",
    "^NSEBANK": "Nifty Bank",
    # Yahoo has no history for these; seed_benchmarks builds them from NSE.
    "NIFTY_LARGEMID250.NS": "Nifty LargeMidcap 250",
    "NIFTYSMLCAP50.NS": "Nifty Smallcap 50",
    "NIFTYSMLCAP250.NS": "Nifty Smallcap 250",
    "NIFTY_MIDCAP_100.NS": "Nifty Midcap 100",
}
IND_URL = "https://nsearchives.nseindia.com/content/indices/ind_close_all_{d:%d%m%Y}.csv"


def _index_map(data_dir: Path) -> dict:
    m = dict(INDEX_MAP)
    try:
        import json
        cfg = Path(data_dir) / "config" / "bhav.json"
        if cfg.exists():
            m.update((json.loads(cfg.read_text(encoding="utf-8")) or {}).get("index_map") or {})
    except Exception:
        pass
    return m


def _idx_file_name(tk: str) -> str:
    """Same file name as scanner_base.local_candle_path (.NS/.BO stripped)."""
    t = str(tk)
    if t.upper().endswith((".NS", ".BO")):
        t = t[:-3]
    return f"{t}.parquet"


def _index_row_values(day: pd.DataFrame, name: str) -> dict | None:
    """OHLC of one index from an ind_close_all frame ('-' OHLC -> close)."""
    row = day[day["Index Name"].str.lower() == name.lower()]
    if row.empty:
        return None
    r = row.iloc[0]
    vals = {}
    for col, src in (("Open", "Open Index Value"), ("High", "High Index Value"),
                     ("Low", "Low Index Value"), ("Close", "Closing Index Value")):
        try:
            vals[col] = float(str(r[src]).replace(",", ""))
        except ValueError:
            vals[col] = np.nan
    if not np.isfinite(vals["Close"]) or vals["Close"] <= 0:
        return None
    for col in ("Open", "High", "Low"):
        if not np.isfinite(vals[col]) or vals[col] <= 0:
            vals[col] = vals["Close"]
    vals["Volume"] = 0.0
    return vals


def _configured_india_benchmarks(data_dir: Path) -> dict:
    """{ticker: NSE index name} for benchmark.json entries that belong to an
    India market. Name comes from INDEX_MAP / bhav.json index_map, else the
    benchmark's own Name (so 'Nifty Smallcap 50' works without a code change)."""
    import json
    out = {}
    try:
        f = Path(data_dir) / "config" / "benchmark.json"
        items = json.loads(f.read_text(encoding="utf-8")) if f.exists() else []
        if isinstance(items, dict):
            items = items.get("benchmarks") or []
    except Exception:
        items = []
    imap = _index_map(data_dir)
    for b in items:
        t = str((b or {}).get("ticker") or "").strip()
        if not t:
            continue
        india = t.upper().endswith(".NS") or t in imap
        if not india and t.startswith("^"):
            india = str(b.get("market") or "").lower().startswith(("nse", "india", "nifty"))
        if india:
            out[t] = imap.get(t) or str(b.get("name") or "").strip()
    return {t: n for t, n in out.items() if n}


def seed_benchmarks(bhav_dir: Path, data_dir: Path, min_rows: int = 200,
                    years: int = 10, only: list | None = None) -> dict:
    """Build India benchmark candles from NSE's daily index file when the file
    is missing or short (Yahoo has no history for e.g. Nifty LargeMidcap 250).
    Uses the bhavcopy session dates (weekdays when there are none) of the last
    `years` years; ind_close_all files are cached in <bhav_dir>/indices/, so
    the first seed is slow (one request a session) and later ones are fast."""
    bhav_dir, data_dir = Path(bhav_dir), Path(data_dir)
    cdir = data_dir / "candles" / "india"
    todo = {}
    for tk, name in _configured_india_benchmarks(data_dir).items():
        if only and tk not in only:
            continue
        f = cdir / _idx_file_name(tk)
        try:
            n = len(pd.read_parquet(f)) if f.exists() else 0
        except Exception:
            n = 0
        if n < min_rows:
            todo[tk] = (name, f)
    if not todo:
        return {}
    start = pd.Timestamp.today().normalize() - pd.Timedelta(days=int(365.25 * years))
    sessions = sorted(pd.Timestamp(x.stem.split("_")[1]) for x in bhav_dir.glob("bhavcopy_*.csv"))
    sessions = [d for d in sessions if d >= start] or list(pd.bdate_range(start, pd.Timestamp.today().normalize()))
    print(f"[bhav] seeding {len(todo)} benchmark(s) from NSE index files "
          f"({sessions[0]:%Y-%m-%d} to {sessions[-1]:%Y-%m-%d}): {', '.join(todo)}", flush=True)
    rows = {tk: [] for tk in todo}
    for i, d in enumerate(sessions, 1):
        day = _index_day(bhav_dir, d)
        if day is not None:
            for tk, (name, _) in todo.items():
                v = _index_row_values(day, name)
                if v:
                    rows[tk].append((d, v))
        if i % 250 == 0:
            print(f"[bhav] benchmark seed: {i}/{len(sessions)} sessions", flush=True)
    done = {}
    cdir.mkdir(parents=True, exist_ok=True)
    for tk, (name, f) in todo.items():
        if len(rows[tk]) < 20:
            print(f"[bhav] {tk}: '{name}' not found in NSE index files ({len(rows[tk])} rows)")
            continue
        df = pd.DataFrame([v for _, v in rows[tk]], index=pd.DatetimeIndex([d for d, _ in rows[tk]], name="Date"))
        save_candles(df, f)
        done[tk] = len(df)
    if done:
        print(f"[bhav] benchmarks seeded from NSE: {done}")
    return done


def _index_day(bhav_dir: Path, d: pd.Timestamp) -> pd.DataFrame | None:
    """NSE ind_close_all for one session, cached in <bhav_dir>/indices/."""
    cache = Path(bhav_dir) / "indices" / f"ind_close_all_{d:%d%m%Y}.csv"
    if not cache.exists():
        import requests
        try:
            r = requests.get(IND_URL.format(d=d), headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
        except Exception:
            return None
        if r.status_code != 200 or not r.text.startswith("Index Name"):
            return None
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(r.text, encoding="utf-8")
    try:
        df = pd.read_csv(cache)
    except Exception:
        return None
    df.columns = [c.strip() for c in df.columns]
    df["Index Name"] = df["Index Name"].astype(str).str.strip()
    return df


def update_indices(bhav_dir: Path, data_dir: Path) -> dict:
    """Append NSE index closes (^NSEI, ^CRSLDX, ...) for every bhavcopy session
    after each index file's last date. Same source and calendar as the stock
    candles, so RS never compares against a stale benchmark."""
    bhav_dir, data_dir = Path(bhav_dir), Path(data_dir)
    try:
        seed_benchmarks(bhav_dir, data_dir)  # missing/short benchmarks first
    except Exception as exc:
        print(f"[bhav] benchmark seed failed: {exc}")
    cdir = data_dir / "candles" / "india"
    sessions = sorted(pd.Timestamp(f.stem.split("_")[1]) for f in bhav_dir.glob("bhavcopy_*.csv"))
    targets = {}
    for tk, name in {**_configured_india_benchmarks(data_dir), **_index_map(data_dir)}.items():
        f = cdir / _idx_file_name(tk)
        if f.exists():
            targets[tk] = (name, f)
    if not targets or not sessions:
        return {}
    frames = {tk: pd.read_parquet(f) for tk, (_, f) in targets.items()}
    oldest_last = min(df.index.max() for df in frames.values())
    added = {tk: 0 for tk in targets}
    for d in [x for x in sessions if x > oldest_last]:
        day = None
        for tk, (name, f) in targets.items():
            df = frames[tk]
            if d <= df.index.max():
                continue
            if day is None:
                day = _index_day(bhav_dir, d)
                if day is None:
                    break
            row = day[day["Index Name"].str.lower() == name.lower()]
            if row.empty:
                continue
            r = row.iloc[0]
            vals = {}
            for col, src in (("Open", "Open Index Value"), ("High", "High Index Value"),
                             ("Low", "Low Index Value"), ("Close", "Closing Index Value")):
                try:
                    vals[col] = float(str(r[src]).replace(",", ""))
                except ValueError:
                    vals[col] = np.nan
            if not np.isfinite(vals["Close"]):
                continue
            for col in ("Open", "High", "Low"):
                if not np.isfinite(vals[col]) or vals[col] <= 0:
                    vals[col] = vals["Close"]  # some indices publish '-' for OHLC
            vals["Volume"] = 0.0
            new = pd.DataFrame([vals], index=pd.DatetimeIndex([d], name=df.index.name or "Date"))
            frames[tk] = pd.concat([df, new[[c for c in df.columns if c in new.columns]]])
            added[tk] += 1
    for tk, n in added.items():
        if n:
            save_candles(frames[tk], targets[tk][1])
    added = {k: v for k, v in added.items() if v}
    if added:
        print(f"[bhav] index candles updated: {added}")
    return added


def _restore_index_files(data_dir: Path) -> list[str]:
    """Copy index/benchmark candles (^NSEI, ^CRSLDX, ...) back from the backup.

    Bhavcopy holds equities only, so the first build must not lose the index
    files that the old yfinance folder had: RS, the "i" panel and momentum all
    read them. Copies only files that are missing from candles/india.
    """
    import shutil
    cdir = Path(data_dir) / "candles"
    dst = cdir / "india"
    restored: list[str] = []
    if not cdir.exists():
        return restored
    backups = sorted(cdir.glob("india_backup_*"), reverse=True)  # newest first
    for b in backups:
        for f in b.glob("^*"):
            if f.suffix not in (".parquet", ".csv"):
                continue
            if (dst / f.with_suffix(".parquet").name).exists() or (dst / f.with_suffix(".csv").name).exists():
                continue
            dst.mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, dst / f.name)
            restored.append(f.name)
    if restored:
        print(f"[bhav] restored index candles from backup: {', '.join(sorted(restored))}")
    return restored


def _backup_india_candles(data_dir: Path):
    """Move pre-bhavcopy (yfinance) India candles aside before the first build."""
    src = Path(data_dir) / "candles" / "india"
    if src.exists() and any(src.iterdir()):
        dst = src.with_name(f"india_backup_{pd.Timestamp.now():%Y%m%d_%H%M%S}")
        src.rename(dst)
        print(f"[bhav] existing India candles moved to {dst}")
        return str(dst)
    return None


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--bhav-dir", default=None, help="default: <data-dir>/bhav_copy")
    ap.add_argument("--data-dir", default="data")
    ap.add_argument("--symbol-changes", default=None)
    ap.add_argument("--top", nargs="+", type=int, default=[500, 150])
    ap.add_argument("--window", type=int, default=60)
    ap.add_argument("--ca-tol", type=float, default=0.03)
    ap.add_argument("--write-candles", action="store_true",
                    help="write per-symbol Parquet into data/candles/india (overwrites)")
    ap.add_argument("--restore-indices", action="store_true",
                    help="copy ^NSEI/^CRSLDX/... candles back from candles/india_backup_*")
    ap.add_argument("--rebuild-universe", action="store_true",
                    help="rebuild data/universe/nse_pit.parquet from the archive (ETFs excluded), candles untouched")
    ap.add_argument("--update", action="store_true",
                    help="daily: download new bhavcopy, append candles, extend universe")
    ap.add_argument("--download-from", default=None,
                    help="backfill bhavcopy from this date (YYYY-MM-DD) before building")
    ap.add_argument("--download-to", default=None,
                    help="last date to backfill (default today); existing files are skipped")
    a = ap.parse_args(argv)
    if not a.bhav_dir:
        # Same resolution as the app: env, then data/config/bhav.json, then data/bhav_copy.
        import json
        import os
        a.bhav_dir = os.environ.get("STOCKPATTERNS_BHAV_DIR")
        cfg = Path(a.data_dir) / "config" / "bhav.json"
        if not a.bhav_dir and cfg.exists():
            try:
                a.bhav_dir = (json.loads(cfg.read_text(encoding="utf-8")) or {}).get("bhav_dir")
            except Exception:
                pass
        a.bhav_dir = a.bhav_dir or str(Path(a.data_dir) / "bhav_copy")

    if getattr(a, "restore_indices", False):
        print(_restore_index_files(Path(a.data_dir)))
        print(update_indices(Path(a.bhav_dir), Path(a.data_dir)))
        raise SystemExit(0)
    if a.rebuild_universe:
        print(rebuild_universe(Path(a.bhav_dir), Path(a.data_dir), tuple(a.top), a.window, a.symbol_changes))
        raise SystemExit(0)
    if a.update:
        import json
        res = update(Path(a.bhav_dir), Path(a.data_dir), tuple(a.top), a.window, a.ca_tol, a.symbol_changes)
        print("RESULT " + json.dumps(res))
        raise SystemExit(0 if res.get("ok") else 1)
    if a.download_from:
        download_bhav(Path(a.bhav_dir), a.download_from, a.download_to)

    if a.write_candles:
        _backup_india_candles(Path(a.data_dir))
    full_build(Path(a.bhav_dir), Path(a.data_dir), tuple(a.top), a.window, a.ca_tol,
               a.symbol_changes, write_candles=a.write_candles)
    if a.write_candles:
        _restore_index_files(Path(a.data_dir))


if __name__ == "__main__":
    main()
