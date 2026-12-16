"""
stockpatterns_scanner
======================

Stock Patterns scanner — screens (VCP, Blue sky, Multi-year base, IPO base, Donchian breakout)
Source: https://bananapatterns.com/screens

Each screen module:
    08_idea_vcp.py          - VCP (volatility contraction)
    11_screen_blue_sky.py   - Blue sky (at/near ATH, no overhead resistance)
    12_screen_multi_year_base.py - Multi-year base
    13_screen_ipo_base.py   - IPO base

Daily runner:
    run_daily_screens.py    - stateful daily scan (forming → breakout → played_out)

DISCLAIMER
----------
This code is for educational purposes only. It is NOT investment advice.
yfinance is an unofficial, third-party library that fetches Yahoo Finance data;
it is not affiliated with NSE/BSE, and data may be delayed or incomplete.
The source site itself is not registered with SEBI as an investment
adviser or research analyst. Do not trade real money based on this code.
"""

from __future__ import annotations

import csv
import json
import os
import time
from functools import lru_cache
from collections import defaultdict
from datetime import datetime, timedelta
from datetime import datetime, time as dtime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from typing import cast

import pandas as pd
from pandas import DatetimeIndex
import numpy as np
import yfinance as yf  # type: ignore[import-untyped]

import os

# Project data directory — real folder (not symlink).
# Defaults to a user-writable location (<app>/data) so that candle
# downloads, scan results, and state files can be written even when the
# package is installed in read-only site-packages. Override with the
# STOCKPATTERNS_DATA_DIR environment variable to use a custom location.
# Must stay consistent with serve.py's DATA_DIR default.
# The data-folder choice is stored per installation in <app>/.data_dir (the
# Setup page writes it); with none, data lives in <app>/data. The old per-user
# ~/.stockpatterns_data_dir is honoured only when it points inside this app
# folder, so a fresh copy of the app never picks up another install's data.
_APP_ROOT = next((p for p in Path(__file__).resolve().parents if (p / "serve.py").exists()),
                 Path(__file__).resolve().parent)
_PREFS_FILE = _APP_ROOT / ".data_dir"
_LEGACY_PREFS_FILE = Path.home() / ".stockpatterns_data_dir"
_DEFAULT_DATA_DIR = _APP_ROOT / "data"


def _read_saved_data_dir() -> Path | None:
    """The data folder saved for this installation, if it exists."""
    for prefs, inside_app_only in ((_PREFS_FILE, False), (_LEGACY_PREFS_FILE, True)):
        try:
            if not prefs.exists():
                continue
            saved = Path(prefs.read_text(encoding="utf-8").strip()).expanduser()
            if not saved.is_absolute() or not saved.exists():
                continue
            if inside_app_only:
                try:
                    saved.resolve().relative_to(_APP_ROOT)
                except ValueError:
                    continue
            return saved
        except Exception:
            pass
    return None


def _prompt_data_dir() -> Path:
    """Prompt the user to choose a data directory on first run.

    Shows a GUI folder picker (tkinter) pre-filled with the default path,
    falling back to text input when tkinter is unavailable (headless).
    """
    default_dir = _DEFAULT_DATA_DIR

    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        chosen = filedialog.askdirectory(
            title="Choose Stock Patterns data directory",
            initialdir=str(default_dir),
        )
        root.destroy()
        if chosen:
            return Path(chosen)
    except Exception:
        pass

    print("\n" + "=" * 60)
    print("Stock Patterns — First Run Setup")
    print("=" * 60)
    print(f"\nDefault data directory: {default_dir}")
    print("This is where candle downloads, scan results, watchlists,")
    print("and other app data will be stored.")
    print("\nYou can choose a different location (e.g. inside your project folder).")
    try:
        user_input = input(f"\nData directory [{default_dir}]: ").strip()
    except (EOFError, KeyboardInterrupt):
        print("\nUsing default data directory.")
        return default_dir

    if not user_input:
        return default_dir
    return Path(user_input)


class Config:
    """Holds resolved data-directory paths, injected instead of import-time
    module-level globals.

    Safe to construct at import time: it never prompts the GUI. If no env var
    and no saved prefs exist, it falls back to <app>/data.
    """

    def __init__(self, data_dir: str | Path | None = None):
        self.data_dir = Path(data_dir or _resolve_data_dir())
        self.candles_dir = self.data_dir / "candles"
        self.symbols_dir = self.data_dir / "symbols"
        self.rejected_dir = self.data_dir / "scanner" / "rejected"

    # Config files live in data/config/ (scanner_lists.json in data/scanner/),
    # which is where serve.py seeds and saves them. Older installs kept them in
    # the data root, so fall back to that copy when the new one is missing.
    # Resolved on every access so a long-running server sees files that the
    # Setup page creates after startup.
    def _pick(self, new_rel: str, old_rel: str) -> Path:
        new = self.data_dir / new_rel
        if new.exists():
            return new
        old = self.data_dir / old_rel
        return old if old.exists() else new

    @property
    def config_path(self) -> Path:
        return self._pick("config/config.json", "config.json")

    @property
    def markets_path(self) -> Path:
        return self._pick("config/markets.json", "markets.json")

    @property
    def benchmarks_path(self) -> Path:
        return self._pick("config/benchmark.json", "benchmark.json")

    @property
    def universe_benchmarks_path(self) -> Path:
        return self._pick("config/universe_benchmarks.json", "universe_benchmarks.json")

    @property
    def countries_path(self) -> Path:
        return self._pick("config/countries.json", "countries.json")

    @property
    def scanner_lists_path(self) -> Path:
        return self._pick("scanner/scanner_lists.json", "scanner_lists.json")


def _resolve_data_dir() -> Path:
    """Resolve the data directory without prompting the GUI.

    Order of precedence:
      1. STOCKPATTERNS_DATA_DIR environment variable
      2. Saved prefs file (<app>/.data_dir)
      3. Default: <app>/data
    """
    env = os.environ.get("STOCKPATTERNS_DATA_DIR")
    if env:
        return Path(env).resolve()
    saved = _read_saved_data_dir()
    if saved:
        return saved
    return _DEFAULT_DATA_DIR


def configure(data_dir: str | Path | None = None) -> None:
    """Re-initialize the module config and update all path aliases.

    Safe to call at any time; does not prompt the GUI.
    """
    global config, DATA_DIR, CANDLES_DIR, SYMBOLS_DIR
    global CONFIG_PATH, MARKETS_PATH, BENCHMARKS_PATH, COUNTRIES_PATH
    global SCANNER_LISTS_PATH, REJECTED_DIR
    config = Config(data_dir)
    DATA_DIR = config.data_dir
    CANDLES_DIR = config.candles_dir
    SYMBOLS_DIR = config.symbols_dir
    CONFIG_PATH = config.config_path
    MARKETS_PATH = config.markets_path
    BENCHMARKS_PATH = config.benchmarks_path
    COUNTRIES_PATH = config.countries_path
    SCANNER_LISTS_PATH = config.scanner_lists_path
    REJECTED_DIR = config.rejected_dir


config = Config()
DATA_DIR = config.data_dir
CANDLES_DIR = config.candles_dir
SYMBOLS_DIR = config.symbols_dir
CONFIG_PATH = config.config_path
MARKETS_PATH = config.markets_path
BENCHMARKS_PATH = config.benchmarks_path
COUNTRIES_PATH = config.countries_path
SCANNER_LISTS_PATH = config.scanner_lists_path

# Rejected-row quarantine directory for schema-validation failures.
REJECTED_DIR = config.rejected_dir

# Accepted status values for scanner state files.
SCANNER_STATUSES = {"forming", "fresh_breakout", "played_out"}


def _is_missing(v) -> bool:
    """Return True if a value is missing/NaN/None/empty-string."""
    if v is None:
        return True
    try:
        if pd.isna(v):
            return True
    except (TypeError, ValueError):
        pass
    if isinstance(v, str) and v.strip() == "":
        return True
    return False


def validate_row(row: dict, schema: dict, required: list[str] | None = None) -> tuple[bool, list[str]]:
    """Validate a single row dict against a column-type schema.

    Args:
        row: dict of column -> value.
        schema: {col_name: type or tuple of acceptable types}.
        required: column names that must be present and non-missing.

    Returns:
        (is_valid, list_of_error_messages).
    """
    errors: list[str] = []
    required = required or []

    for col in required:
        if col not in row or _is_missing(row[col]):
            errors.append(f"missing required column '{col}'")

    def _type_name(expected) -> str:
        """Return a readable name for a schema type, handling tuples of types."""
        if isinstance(expected, tuple):
            return " or ".join(_type_name(t) for t in expected)
        return getattr(expected, "__name__", str(expected))

    for col, val in row.items():
        if col not in schema:
            continue  # extra columns are allowed
        expected = schema[col]
        if _is_missing(val):
            # Missing values in optional columns are valid (e.g. NaN diagnostics
            # from a scan that couldn't compute a value). Only required columns
            # are flagged above.
            continue
        # Normalize numpy scalar types to Python natives so isinstance checks
        # work correctly (e.g. np.int64 is not a subclass of bool).
        if isinstance(val, np.bool_):
            val = bool(val)
        elif isinstance(val, np.integer):
            val = int(val)
        elif isinstance(val, np.floating):
            val = float(val)
        if not isinstance(val, expected):
            # Try numeric coercion for common scanner numeric types.
            if expected in (int, float) and isinstance(val, (str,)):
                try:
                    float(val)
                except (TypeError, ValueError):
                    errors.append(f"column '{col}' expected {_type_name(expected)}, got {type(val).__name__} ({val!r})")
            else:
                errors.append(f"column '{col}' expected {_type_name(expected)}, got {type(val).__name__} ({val!r})")

    return (len(errors) == 0), errors


def validate_dataframe(
    df: pd.DataFrame,
    schema: dict,
    required: list[str] | None = None,
) -> tuple[pd.DataFrame, list[dict]]:
    """Validate every row of a DataFrame against a schema.

    Returns:
        (valid_df, rejected_rows) where rejected_rows is a list of dicts with
        an added "__reject_reason__" key.
    """
    required = required or []
    valid_rows: list[dict] = []
    rejected_rows: list[dict] = []

    for _, r in df.iterrows():
        row = r.to_dict()
        ok, errors = validate_row(row, schema, required)
        if ok:
            valid_rows.append(row)
        else:
            row["__reject_reason__"] = "; ".join(errors)
            rejected_rows.append(row)

    if valid_rows:
        valid_df = pd.DataFrame(valid_rows)
        # Preserve original column order where possible.
        cols = [c for c in df.columns if c in valid_df.columns]
        valid_df = valid_df[cols]
    else:
        valid_df = pd.DataFrame(columns=list(df.columns))

    return valid_df, rejected_rows


def atomic_write_csv(df: pd.DataFrame, path: Path, index: bool = False, **kwargs) -> None:
    """Write a DataFrame to CSV atomically via temp file + os.replace().

    Writes to a sibling temp file first, then atomically replaces the target so
    readers never see a half-written file.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    df.to_csv(tmp_path, index=index, encoding="utf-8", **kwargs)
    os.replace(tmp_path, path)


def atomic_write_json(obj: dict, path: Path, **kwargs) -> None:
    """Write a JSON object atomically via temp file + os.replace()."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(obj, indent=2, allow_nan=False, **kwargs), encoding="utf-8")
    os.replace(tmp_path, path)


def quarantine_rows(rows: list[dict], path: Path, reason: str) -> None:
    """Append rejected rows to data/scanner/rejected/<filename> for inspection.

    Each row gets an additional "__rejected_at__" and "__reject_reason__" field.
    """
    if not rows:
        return
    config.rejected_dir.mkdir(parents=True, exist_ok=True)
    out_path = config.rejected_dir / path.name
    existing: list[dict] = []
    if out_path.exists():
        try:
            existing = json.loads(out_path.read_text(encoding="utf-8"))
            if not isinstance(existing, list):
                existing = []
        except (json.JSONDecodeError, OSError):
            existing = []
    now = datetime.now(timezone.utc).isoformat()
    for r in rows:
        r = dict(r)
        # Replace NaN/Infinity with None so JSON serialization (allow_nan=False)
        # does not raise on float diagnostics that could not be computed.
        for k, v in list(r.items()):
            if isinstance(v, float) and (pd.isna(v) or v in (float("inf"), float("-inf"))):
                r[k] = None
        r["__rejected_at__"] = now
        r["__reject_reason__"] = reason
        existing.append(r)
    out_path.write_text(json.dumps(existing, indent=2, allow_nan=False), encoding="utf-8")


def _strip_suffix(ticker: str) -> str:
    """Remove .NS / .BO suffix for local file matching."""
    return ticker[:-3] if ticker.endswith((".NS", ".BO")) else ticker


def _is_indian(ticker: str, market: str | None = None) -> bool:
    """Return True if the ticker is an Indian market ticker.

    When ``market`` is provided it takes precedence over suffix-based
    detection (e.g. clean symbols like "RELIANCE" route correctly).
    Otherwise falls back to suffix / prefix detection: Indian tickers
    carry a .NS / .BO suffix (NSE / BSE stocks) or a ^NSE prefix
    (NSE index benchmarks like ^NSEI for Nifty 50). US indices such
    as ^GSPC (S&P 500) also start with ^ but are not Indian.
    """
    if market:
        # Country from Markets Config, so names like "Nifty 500" route right.
        country = _market_country(market)
        if country is not None:
            return country.lower() == "india"
        m = market.lower()
        if m.startswith("indian") or m.startswith("nse"):
            return True
        if m.startswith("us"):
            return False
    if ticker.endswith((".NS", ".BO")):
        return True
    if ticker.startswith("^NSE"):
        return True
    return False


def _market_country(market: str) -> str | None:
    """Look up the configured ``country`` for a market from data/markets.json.

    Returns None when the market isn't configured (e.g. before Universe Config
    has been set up), so callers can fall back to prefix/suffix detection.
    """
    try:
        for m in load_markets():
            if m.get("name") == market:
                return m.get("country")
    except Exception:
        pass
    return None


def _market_entry(market: str) -> dict | None:
    """Return the full markets.json dict (country, name, universe, source, ...)
    for a configured market name, or None when not configured."""
    try:
        for m in load_markets():
            if m.get("name") == market:
                return m
    except Exception:
        pass
    return None


def _market_universe(market: str) -> str | None:
    """Return the universe CSV filename for a configured market name."""
    entry = _market_entry(market)
    if entry:
        return entry.get("universe")
    return None


def fundamentals_universe(country: str) -> list[str]:
    """Symbols to download fundamentals for in one country.

    Union of the universe CSVs of every Universe Config market in that
    country with showFundamentals on (ETF markets have it off). Empty when
    none is configured, so callers fall back to their default list.
    """
    target = str(country).strip().lower()
    out: list[str] = []
    seen: set[str] = set()
    try:
        markets = load_markets()
    except Exception:
        markets = []
    for m in markets:
        if str(m.get("country", "")).strip().lower() != target:
            continue
        if not m.get("showFundamentals", True) or not m.get("universe"):
            continue
        for t in _load_symbols_from_csv(config.symbols_dir / str(m["universe"]), suffix=""):
            if isinstance(t, str):
                t = t.strip().upper()
                if t and t not in seen:
                    seen.add(t)
                    out.append(t)
    return out


def _market_first_by_country(country: str) -> dict | None:
    """Return the first markets.json entry whose ``country`` matches (case-insensitive)."""
    try:
        target = str(country).strip().lower()
        for m in load_markets():
            if str(m.get("country", "")).strip().lower() == target:
                return m
    except Exception:
        pass
    return None


def load_benchmarks() -> list[dict]:
    """Settings → Benchmark: [{ticker, name}, ...] from data/config/benchmark.json."""
    try:
        if config.benchmarks_path.exists():
            data = json.loads(config.benchmarks_path.read_text(encoding="utf-8"))
            items = data.get("benchmarks", []) if isinstance(data, dict) else []
            return [b for b in items if isinstance(b, dict) and b.get("ticker")]
    except Exception as exc:
        print(f"[benchmarks] failed to read {config.benchmarks_path}: {exc}")
    return []


def _uni_key(name) -> str:
    n = Path(str(name or "")).name.strip().lower()
    if n and not n.endswith(".csv"):
        n += ".csv"
    return n


def load_universe_benchmarks() -> list[dict]:
    """Settings → Universe Mapping: [{universe, benchmark}, ...].

    Read from data/config/universe_benchmarks.json. When the file does not
    exist yet, the mapping is seeded from the old layout: each Markets Config
    entry's own benchmark, else the first benchmark.json entry tagged with
    that market name.
    """
    p = config.universe_benchmarks_path
    if p.exists():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            items = data.get("mappings", []) if isinstance(data, dict) else []
            return [m for m in items if isinstance(m, dict) and m.get("universe") and m.get("benchmark")]
        except Exception as exc:
            print(f"[benchmarks] failed to read {p}: {exc}")
            return []
    seeded: list[dict] = []
    seen: set[str] = set()
    bms = load_benchmarks()
    try:
        markets = load_markets()
    except Exception:
        markets = []
    for m in markets:
        uni = m.get("universe")
        if not uni or _uni_key(uni) in seen:
            continue
        bm = m.get("benchmark") or next((b["ticker"] for b in bms if b.get("market") == m.get("name")), "")
        if bm:
            seen.add(_uni_key(uni))
            seeded.append({"universe": uni, "benchmark": bm})
    return seeded


def benchmark_for_universe(universe_file) -> str | None:
    """Benchmark mapped to a symbol list CSV in Settings → Universe Mapping."""
    key = _uni_key(universe_file)
    if not key:
        return None
    for m in load_universe_benchmarks():
        if _uni_key(m.get("universe")) == key:
            return str(m.get("benchmark") or "").strip() or None
    return None


def benchmark_market(ticker: str) -> str | None:
    """Market a benchmark's candles live under (candles/indian or candles/us).

    From the old ``market`` tag when present, else the first market whose
    universe maps to this benchmark, else by ticker shape (^NSE*, ^CNX*,
    ^CRSLDX, NIFTY*, .NS → first India market; otherwise first US market).
    """
    t = str(ticker or "").strip()
    for b in load_benchmarks():
        if b.get("ticker") == t and b.get("market"):
            return b["market"]
    try:
        markets = load_markets()
    except Exception:
        markets = []
    mapped = {_uni_key(m.get("universe")) for m in load_universe_benchmarks() if m.get("benchmark") == t}
    for m in markets:
        if _uni_key(m.get("universe")) in mapped:
            return m.get("name")
    up = t.upper()
    indian = (up.endswith((".NS", ".BO")) or up.startswith(("^NSE", "^CNX", "^CRSLDX", "^BSE", "NIFTY")))
    first = _market_first_by_country("India" if indian else "US")
    return first.get("name") if first else None


def _benchmark_for_market(market: str, universe_file: str | None = None) -> str:
    """Benchmark ticker for a market, or for the symbol list being run.

    Order: Settings → Universe Mapping for ``universe_file`` (a symbol list
    picked on the Backtest page), else for the market's own universe CSV;
    then the market's own benchmark field (older configs); then the first
    benchmark.json entry tagged with the market (older configs); then ^NSEI
    for India / ^GSPC for US.
    """
    if universe_file:
        b = benchmark_for_universe(universe_file)
        if b:
            return b
    entry = _market_entry(market) or {}
    b = benchmark_for_universe(entry.get("universe"))
    if b:
        return b
    if entry.get("benchmark"):
        return str(entry["benchmark"])
    for bm in load_benchmarks():
        if bm.get("market") == market:
            return bm.get("ticker", "")
    return "^NSEI" if _is_indian_market(market) else "^GSPC"


def _default_markets() -> list[str]:
    """Return the default market names to use when none is specified.

    Resolves to the first India market and first US market from Settings ->
    Universe Config (data/markets.json), falling back to the seeded defaults
    when the config is absent. This keeps default market selection data-driven
    instead of hardcoded.
    """
    markets = load_markets()
    india = next((m.get("name") for m in markets if str(m.get("country", "")).strip().lower() == "india"), None)
    us = next((m.get("name") for m in markets if str(m.get("country", "")).strip().lower() == "us"), None)
    result = [m for m in (india, us) if m]
    if not result:
        result = ["Indian Stocks", "US Stocks"]
    return result


def _fundamentals_dir_names() -> tuple[str, str]:
    """Resolve fundamentals subdirectory names from Universe Config country field.

    Returns ``(india_dir, us_dir)``: the lowercased country of the first
    India market and of the first US market in Settings → Universe Config.
    Picked by country, not by position, so adding a second India market
    (Nifty 100 ...) never sends US fundamentals into the India folder.
    Falls back to ``"india"`` / ``"us"``.
    """
    try:
        countries = [str(m.get("country", "")).strip().lower() for m in load_markets()]
        india = next((c for c in countries if c.startswith("ind")), "india")
        us = next((c for c in countries if c in ("us", "usa", "united states")), "us")
        return india, us
    except Exception:
        return "india", "us"


def _is_indian_market(market: str | None) -> bool:
    """Return True if the configured market's country is India.

    Uses the Universe Config ``country`` field when available, falling back to
    the market-name prefix match otherwise. Used for yfinance suffix routing
    and market-hours timezone selection.
    """
    if market:
        country = _market_country(market)
        if country is not None:
            return country.lower() == "india"
        m = market.lower()
        if m.startswith("indian") or m.startswith("nse"):
            return True
        if m.startswith("us"):
            return False
    return False


def _candle_subfolder(ticker: str, market: str | None = None) -> str:
    """Return the candle subfolder name for a ticker.

    When ``market`` is provided, the subfolder is derived from the market's
    configured ``country`` (lowercased) in Settings -> Universe Config, e.g.
    "India" -> ``india``, "US" -> ``us``. This keeps the candle path always
    based on settings instead of hardcoded name matching. Falls back to
    prefix-based routing when the market isn't configured, and to suffix-based
    detection when no market is given.
    """
    if market:
        country = _market_country(market)
        if country:
            return country.lower()
        m = market.lower()
        if m.startswith("indian") or m.startswith("nse"):
            return "india"
        return "us"
    return "india" if _is_indian(ticker) else "us"


def local_candle_path(ticker: str, market: str | None = None) -> Path:
    """Return the path to the local candle CSV for a ticker.

    Indian tickers (.NS / .BO) live under data/candles/indian/ and US tickers
    under data/candles/us/, so same-symbol tickers from different markets
    (e.g. IEX.NS vs IEX) never collide.

    When ``market`` is provided it is used to pick the subfolder instead of
    the ticker suffix, so clean symbols (no .NS) resolve correctly.
    """
    return config.candles_dir / _candle_subfolder(ticker, market) / f"{_strip_suffix(ticker)}.parquet"


@lru_cache(maxsize=None)
def load_local_candles(ticker: str, market: str | None = None) -> pd.DataFrame | None:
    """Load daily candles from the local data/candles folder.

    Tries the Parquet file first, then falls back to a sibling CSV during the
    CSV→Parquet transition. Returns a DataFrame with a DatetimeIndex and
    columns Open, High, Low, Close, Volume — matching yfinance output — or
    None if the local file is missing.
    """
    path = local_candle_path(ticker, market)
    csv_path = path.with_suffix(".csv")
    if not path.exists() and not csv_path.exists():
        return None
    try:
        if path.exists():
            # Parquet stores the DatetimeIndex natively — no Date column to parse/set.
            df = pd.read_parquet(path)
        else:
            df = pd.read_csv(csv_path, parse_dates=["Date"])
            df = df.set_index("Date")
        df = df.sort_index()
        # Drop duplicate index labels (keeps last/revised value). Incremental
        # re-downloads can produce overlapping dates; plain drop_duplicates()
        # on full rows would keep both if OHLCV differ.
        df = df[~df.index.duplicated(keep="last")]
        # Benchmark CSVs may only have a Close column; fill missing OHLCV from Close.
        for col in ("Open", "High", "Low"):
            if col not in df.columns:
                df[col] = df["Close"]
        if "Volume" not in df.columns:
            df["Volume"] = 0.0
        df = df[["Open", "High", "Low", "Close", "Volume"]]
        return df
    except Exception as exc:  # pragma: no cover - file read issue
        print(f"[local] failed to read {path}: {exc}")
        return None


def normalize_close_series(df_or_series) -> pd.Series:
    """Normalize a candle DataFrame/Series Close to date-only index, deduplicated.

    yfinance downloads can carry intraday timestamps; normalizing to date-only
    can create duplicate labels when multiple timestamps fall on the same day.
    This keeps the last entry per date so downstream concat/join operations
    never hit 'cannot reindex on an axis with duplicate labels'.
    """
    if isinstance(df_or_series, pd.DataFrame):
        close = df_or_series["Close"].astype(float)
    else:
        close = df_or_series.astype(float)
    close.index = cast(DatetimeIndex, close.index).normalize()
    close = close[~close.index.duplicated(keep="last")]
    return close


def _local_last_date(ticker: str):
    """Return the last date available in the local candle CSV, or None."""
    df = load_local_candles(ticker)
    if df is None or df.empty:
        return None
    return df.index[-1]


def repair_splits(stored: pd.DataFrame, fresh: pd.DataFrame, overlap: int = 10) -> pd.DataFrame:
    """Rescale stored history if a split/bonus changed past prices.

    `fresh` is a new yfinance download (auto_adjust=True) covering the last
    few weeks. If the overlapping closes differ by a constant ratio, the
    stored file predates a corporate action: rescale it, then append.
    Returns the (possibly rescaled) stored DataFrame.
    """
    common = stored.index.intersection(fresh.index)[-overlap:]
    if len(common) < 3:
        return stored
    ratio = (fresh.loc[common, "Close"] / stored.loc[common, "Close"]).median()
    if abs(ratio - 1) > 0.01:  # >1% gap = split, bonus or big dividend
        cols = ["Open", "High", "Low", "Close"]
        stored = stored.copy()
        stored[cols] = stored[cols] * ratio
        stored["Volume"] = stored["Volume"] / ratio
        print(f"[candles] rescaled history by {ratio:.4f}")
    return stored


def _is_market_open(ticker: str, market: str | None = None) -> bool:
    """Return True if the market for `ticker` is currently open.

    When ``market`` is provided it takes precedence over suffix-based
    detection. Indian: Asia/Kolkata, 09:15–16:00, Mon–Fri.
    US: US/Eastern, 09:30–16:00, Mon–Fri.
    """
    now = datetime.now()
    if _is_indian(ticker, market=market):
        tz = ZoneInfo("Asia/Kolkata")
        now_local = now.astimezone(tz)
        if now_local.weekday() >= 5:  # Sat / Sun
            return False
        return dtime(9, 15) <= now_local.time() <= dtime(16, 0)
    else:
        tz = ZoneInfo("US/Eastern")
        now_local = now.astimezone(tz)
        if now_local.weekday() >= 5:
            return False
        return dtime(9, 30) <= now_local.time() <= dtime(16, 0)


def _normalize_index(df):
    """Strip timezone from a DatetimeIndex so CSV storage and comparisons stay naive.

    Uses tz_localize(None) (keep wall-clock time) rather than tz_convert(None)
    (convert to UTC). For Indian tickers yfinance returns midnight IST, which
    tz_convert(None) would shift back to 18:30 UTC the *previous* day — silently
    moving the latest candle one day earlier and causing it to dedupe away.
    """
    if df is None or df.empty:
        return df
    idx = df.index
    if hasattr(idx, "tz") and idx.tz is not None:
        idx = idx.tz_localize(None)
    df = df.copy()
    df.index = idx
    return df


def _fill_null_last_close(df, tk):
    """Yahoo sometimes returns the latest daily bar with Close = NaN while
    its meta carries the session's price (regularMarketPrice). Fill that
    one bar from the meta when the meta's trading day matches the bar."""
    try:
        if df is None or df.empty or not pd.isna(df["Close"].iloc[-1]):
            return df
        meta = getattr(tk, "history_metadata", None) or {}
        price = meta.get("regularMarketPrice")
        mtime = meta.get("regularMarketTime")
        if not price or not mtime:
            return df
        tzname = meta.get("exchangeTimezoneName") or "US/Eastern"
        if isinstance(mtime, (int, float)):
            mday = datetime.fromtimestamp(int(mtime), ZoneInfo(tzname)).date()
        else:
            mt = pd.Timestamp(mtime)
            mt = mt.tz_localize("UTC") if mt.tz is None else mt
            mday = mt.tz_convert(tzname).date()
        last_idx = df.index[-1]
        if pd.Timestamp(last_idx).date() != mday:
            return df
        df = df.copy()
        col = df.columns.get_loc("Close")
        df.iloc[-1, col] = float(price)
        for c in ("Open", "High", "Low"):
            if pd.isna(df[c].iloc[-1]):
                df.iloc[-1, df.columns.get_loc(c)] = float(price)
        df.iloc[-1, df.columns.get_loc("High")] = max(df["High"].iloc[-1], float(price))
        df.iloc[-1, df.columns.get_loc("Low")] = min(df["Low"].iloc[-1], float(price))
    except Exception as exc:  # pragma: no cover - defensive
        print(f"[download] null-close fill skipped ({exc})")
    return df


def download_ticker_candles(
    ticker: str,
    period: str = "10y",
    interval: str = "1d",
    force: bool = False,
    max_retries: int = 3,
    base_delay: float = 0.5,
    market: str | None = None,
) -> bool:
    """Download candles for a single ticker from yfinance and save to CSV.

    If a local CSV already exists, only incremental data since the last stored
    date is downloaded and appended. Today's incomplete candle is dropped if
    the market is still open (so Low/High/Close are never from a live session).
    Returns True if data was saved, False if skipped or failed.

    Retries with exponential backoff on transient yfinance failures:
      attempt 1 -> base_delay (e.g. 0.5s)
      attempt 2 -> base_delay * 2 (e.g. 1.0s)
      attempt 3 -> base_delay * 4 (e.g. 2.0s)

    ``market`` (e.g. "Indian Stocks", "US Stocks") overrides suffix-based
    subfolder routing, so clean symbols like ^CRSLDX go to the correct
    candles/india or candles/us folder.

    The .NS / .BO suffix is added ONLY here, right before the yfinance call,
    based on ``market``'s configured country (India). Everywhere else the
    ticker stays clean.
    """
    # --- yfinance boundary: add .NS / .BO only here for Indian markets ---
    yf_ticker = ticker
    # Index tickers (^ prefix, e.g. ^NSEI, ^CRSLDX) are already in yfinance
    # format and must NOT get .NS / .BO appended.
    if not ticker.startswith("^") and market and _is_indian_market(market):
        if not ticker.endswith((".NS", ".BO")):
            yf_ticker = ticker + ".NS"

    path = local_candle_path(ticker, market)

    # Load existing data if present (and not forcing a full re-download).
    existing_df = None
    if path.exists() and not force:
        existing_df = load_local_candles(ticker, market)
        # Yahoo sometimes serves the latest daily bar with a null close.
        # Drop such rows so the next update fetches that day again.
        if existing_df is not None and not existing_df.empty and "Close" in existing_df:
            existing_df = existing_df[existing_df["Close"].notna()]

    # If we have existing data, check for splits/bonuses by comparing
    # adjusted (auto_adjust=True) recent history against stored closes.
    # A constant ratio >1% means a corporate action predates the stored file.
    rescaled = False
    if existing_df is not None and not existing_df.empty:
        try:
            tk = yf.Ticker(yf_ticker)
            fresh = tk.history(period="1mo", interval="1d", auto_adjust=True)
            if fresh is not None and not fresh.empty:
                fresh = fresh[["Open", "High", "Low", "Close", "Volume"]]
                fresh = fresh.round(2)
                fresh = _normalize_index(fresh)
                before = existing_df
                existing_df = repair_splits(existing_df, fresh)
                rescaled = existing_df is not before
        except Exception as exc:  # pragma: no cover - network issue
            print(f"[download] {ticker}: split check failed ({exc}); proceeding with stored data")

    last_exc: Exception | None = None
    for attempt in range(1, max_retries + 1):
        try:
            tk = yf.Ticker(yf_ticker)
            if existing_df is not None and not existing_df.empty:
                last_date = existing_df.index[-1]
                if hasattr(last_date, "tz") and last_date.tz is not None:
                    last_date = last_date.tz_convert(None)
                # If we already have today's candle and market is closed, nothing new.
                today = pd.Timestamp.now().normalize()
                if last_date == today and not _is_market_open(ticker, market=market):
                    # Already up to date, but persist any split/bonus rescaling
                    # we just discovered so it isn't lost on the next run.
                    if rescaled:
                        path.parent.mkdir(parents=True, exist_ok=True)
                        existing_df = existing_df[~existing_df.index.duplicated(keep="last")].sort_index()
                        existing_df.to_parquet(path)
                        print(f"[download] {ticker}: saved rescaled history ({len(existing_df)} rows)")
                    return False  # already up to date
                start = (last_date + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
                df = tk.history(start=start, interval=interval, auto_adjust=False)
            else:
                df = tk.history(period=period, interval=interval, auto_adjust=False)
            break  # success — exit retry loop
        except Exception as exc:  # pragma: no cover - network issue
            last_exc = exc
            if attempt < max_retries:
                delay = base_delay * (2 ** (attempt - 1))
                print(f"[download] {ticker}: {exc} — retry {attempt}/{max_retries} in {delay}s")
                time.sleep(delay)
            else:
                print(f"[download] {ticker}: {exc} — failed after {max_retries} attempts")
                return False

    if df is None or df.empty:
        # No new data from yfinance. If we have existing data, still apply
        # market-hours cleanup (in case today's candle was previously saved).
        if existing_df is not None and not existing_df.empty:
            df = existing_df
        else:
            print(f"[download] {ticker}: no data returned")
            return False
    else:
        df = df[["Open", "High", "Low", "Close", "Volume"]]
        df = _fill_null_last_close(df, tk)
        df = df[df["Close"].notna()]
        df = df.round(2)
        df = _normalize_index(df)
        if existing_df is not None and not existing_df.empty:
            df = pd.concat([existing_df, df]).sort_index()
            df = df[~df.index.duplicated(keep="last")]

    # Market-hours cleanup: drop today's incomplete candle if market is open.
    if not df.empty and _is_market_open(ticker, market=market):
        last_idx = df.index[-1]
        if hasattr(last_idx, "tz") and last_idx.tz is not None:
            last_idx = last_idx.tz_localize(None)
        # Today's date in the market's local timezone (compare dates only, so an
        # intraday timestamp still matches its calendar day).
        if _is_indian(ticker, market=market):
            today_naive = datetime.now(ZoneInfo("Asia/Kolkata")).replace(tzinfo=None)
        else:
            today_naive = datetime.now(ZoneInfo("US/Eastern")).replace(tzinfo=None)
        today = pd.Timestamp(today_naive).normalize()
        if last_idx.normalize() == today:
            df = df.iloc[:-1]
            print(f"[download] {ticker}: dropped incomplete today's candle (market open)")

    if df.empty:
        print(f"[download] {ticker}: no data after filtering")
        return False

    # Deduplicate by date (keep last) so every saved CSV has unique dates.
    df = df[~df.index.duplicated(keep="last")].sort_index()

    path.parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(path)
    print(f"[download] {ticker}: saved {len(df)} rows to {path}")
    return True


def ensure_candles_for_universe(
    tickers: list[str],
    period: str = "10y",
    interval: str = "1d",
    delay: float = 0.3,
    max_retries: int = 3,
    base_delay: float = 0.5,
    market: str | None = None,
) -> list[str]:
    """Ensure local candle CSVs exist for every ticker in `tickers`.

    Downloads any missing candles from yfinance with a small delay between
    requests to avoid rate limiting. Failed tickers are retried with
    exponential backoff inside `download_ticker_candles`. Tickers that still
    lack data after all retries are logged to
    `data/market_data/download_errors.json` for manual retry.

    Returns the list of tickers that still lack data after the attempt.
    """
    missing: list[str] = []
    downloaded = 0
    skipped = 0
    errors: list[dict] = []

    for ticker in tickers:
        ok = download_ticker_candles(
            ticker, period=period, interval=interval,
            max_retries=max_retries, base_delay=base_delay,
            market=market,
        )
        if ok:
            downloaded += 1
        else:
            # Could be up-to-date already or genuinely missing.
            path = local_candle_path(ticker)
            if path.exists():
                skipped += 1
            else:
                missing.append(ticker)
                errors.append({
                    "ticker": ticker,
                    "error": "no data returned after retries",
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                })
        time.sleep(delay)

    # Persist download errors so they can be retried manually later.
    if errors:
        error_log_path = config.data_dir / "market_data" / "download_errors.json"
        error_log_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            existing = []
            if error_log_path.exists():
                existing = json.loads(error_log_path.read_text(encoding="utf-8"))
                if not isinstance(existing, list):
                    existing = []
            existing.extend(errors)
            error_log_path.write_text(
                json.dumps(existing, indent=2), encoding="utf-8"
            )
        except Exception as exc:
            print(f"[candles] failed to write error log: {exc}")

    print(
        f"[candles] checked {len(tickers)} tickers: "
        f"{skipped} cached, {downloaded} downloaded, {len(missing)} missing"
    )
    return missing


def get_history(
    ticker: str,
    period: str = "6mo",
    interval: str = "1d",
    use_local: bool = True,
    market: str | None = None,
) -> pd.DataFrame:
    """Get price history for a ticker, preferring local candles.

    If `use_local` is True and a local candle CSV exists, it is returned
    (filtered to the requested `period` lookback). Otherwise falls back
    to yfinance.

    ``market`` is used to add the .NS / .BO suffix at the yfinance boundary
    only (Indian markets), and to route local candle lookups to the right
    subfolder.
    """
    if use_local:
        local = load_local_candles(ticker, market)
        if local is not None and not local.empty:
            lookback_days = {"1d": 1, "5d": 5, "1mo": 30, "3mo": 90,
                             "6mo": 180, "1y": 365, "2y": 730, "5y": 1825,
                             "10y": 3650, "max": None}.get(period, 180)
            cutoff = (pd.Timestamp.now() - pd.Timedelta(days=lookback_days)) if lookback_days else None
            idx = cast(DatetimeIndex, local.index)
            if idx.tz is not None:
                idx = idx.tz_convert(None)
            if cutoff is not None:
                local = local.loc[idx >= cutoff]
            return local
    # yfinance fallback for symbols without local candles — add .NS / .BO
    # only here, based on market.
    yf_ticker = ticker
    if market and _is_indian_market(market):
        if not ticker.endswith((".NS", ".BO")):
            yf_ticker = ticker + ".NS"
    tk = yf.Ticker(yf_ticker)
    return tk.history(period=period, interval=interval, auto_adjust=True)


def load_all_candles(
    tickers: list[str],
    period: str = "6mo",
    market: str | None = None,
) -> dict[str, pd.DataFrame]:
    """Load local candle CSVs for many tickers into a dict, once each.

    Returns {ticker: DataFrame} for tickers that have local candle data.
    Missing/unreadable files are silently skipped. Each CSV is read exactly
    once regardless of how many scans consume it.

    ``market`` is passed through to ``load_local_candles`` so clean symbols
    route to the correct candle subfolder.
    """
    out: dict[str, pd.DataFrame] = {}
    lookback_days = {"1d": 1, "5d": 5, "1mo": 30, "3mo": 90,
                     "6mo": 180, "1y": 365, "2y": 730, "5y": 1825,
                     "10y": 3650, "max": None}.get(period, 180)
    cutoff = (pd.Timestamp.now() - pd.Timedelta(days=lookback_days)) if lookback_days else None
    for ticker in tickers:
        try:
            local = load_local_candles(ticker, market)
            if local is None or local.empty:
                continue
            idx = cast(DatetimeIndex, local.index)
            if idx.tz is not None:
                idx = idx.tz_convert(None)
            if cutoff is not None:
                local = local.loc[idx >= cutoff]
            if not local.empty:
                out[ticker] = local
        except Exception:
            continue
    return out


# ---------------------------------------------------------------------------
# Symbol universe loading from data/symbols/ (driven by data/config.json)
# ---------------------------------------------------------------------------

# Default Indian-equities universe (NSE). Edit or extend as needed.
# Symbols are stored clean (no .NS / .BO). Suffixes are added only at the
# yfinance boundary inside download_ticker_candles().
FALLBACK_UNIVERSE: list[str] = [
    "RELIANCE",
    "TCS",
    "HDFCBANK",
    "INFY",
    "ICICIBANK",
    "HINDUNILVR",
    "ITC",
    "SBIN",
    "BHARTIARTL",
    "BAJFINANCE",
    "KOTAKBANK",
    "LT",
    "AXISBANK",
    "ASIANPAINT",
    "HCLTECH",
    "MARUTI",
    "SUNPHARMA",
    "TITAN",
    "NTPC",
    "POWERGRID",
]


# Symbols starting with these prefixes are excluded from the universe.
# DUMMY* entries are placeholder/test symbols that have no real market data.
EXCLUDED_SYMBOL_PREFIXES: tuple[str, ...] = ("DUMMY",)

# Cache for load_universe() results, keyed by tuple(markets). Avoids re-reading
# config.json + universe CSVs from disk on every call (e.g. repeated backtests
# in the same server session). Populated lazily on first call per market set.
_UNIVERSE_CACHE: dict[tuple[str, ...], list[str]] = {}


def load_config() -> dict:
    """Load data/config.json mapping market names to symbol CSV filenames.

    Returns an empty dict if the file is missing.
    """
    if not config.config_path.exists():
        print(f"[config] {config.config_path} not found; using defaults.")
        return {}
    try:
        with config.config_path.open(encoding="utf-8") as f:
            return json.load(f)
    except Exception as exc:
        print(f"[config] failed to read {config.config_path}: {exc}")
        return {}


@lru_cache(maxsize=1)
def load_markets() -> list[dict]:
    """Load the market universe list from data/markets.json.

    Each entry is a dict with keys:
        country       - display group (e.g. "India", "US")
        name          - market name (becomes a Markets tab label)
        universe      - symbol CSV filename in data/symbols/ (e.g. "nifty500.csv")
        source        - optional data source string (e.g. "screener.in", "yfinance")
        showNews      - whether the News tab is shown for this market (default true)
        showSectorData- whether Sector tabs are shown for this market (default true)
        showFundamentals- whether the Fundamentals tab is shown for this market (default true)

    Returns a seeded default list if the file is missing, so the Settings page
    and Markets page always have something to render.
    """
    defaults = [
        {"country": "India", "name": "NSE Stocks", "universe": "nifty500.csv", "source": "screener.in",
         "showNews": True, "showSectorData": True, "showFundamentals": True, "benchmark": "^NSEI"},
        {"country": "India", "name": "NSE ETFs", "universe": "indian_etfs.csv", "source": None,
         "showNews": False, "showSectorData": False, "showFundamentals": False, "benchmark": "^NSEI"},
        {"country": "US", "name": "US Stocks", "universe": "sp500.csv", "source": None,
         "showNews": True, "showSectorData": True, "showFundamentals": True, "benchmark": "^GSPC"},
        {"country": "US", "name": "US ETFs", "universe": "us_etfs.csv", "source": None,
         "showNews": False, "showSectorData": False, "showFundamentals": False, "benchmark": "^GSPC"},
    ]
    if not config.markets_path.exists():
        print(f"[markets] {config.markets_path} not found; using seeded defaults.")
        return defaults
    try:
        with config.markets_path.open(encoding="utf-8") as f:
            data = json.load(f)
        markets = data.get("markets", [])
        if not isinstance(markets, list):
            print(f"[markets] 'markets' is not a list; using defaults.")
            return defaults
        return sort_markets_by_seq(markets)
    except Exception as exc:
        print(f"[markets] failed to read {config.markets_path}: {exc}")
        return defaults


def sort_markets_by_seq(markets: list) -> list:
    """Order markets by their ``seq`` (Settings → Universe Config → Seq).

    Entries without a valid seq keep their file position. Ties keep file
    order. The order drives the Markets tabs and every market list.
    """
    def _key(item):
        i, m = item
        try:
            return (float(m.get("seq")), i) if isinstance(m, dict) and m.get("seq") is not None else (float(i + 1), i)
        except (TypeError, ValueError):
            return (float(i + 1), i)
    return [m for _, m in sorted(enumerate(markets), key=_key)]


def load_countries() -> list[str]:
    """Load the canonical country list from data/countries.json.

    Returns a seeded default list if the file is missing, so the Settings page
    Country dropdown always has something to render.
    """
    defaults = ["India", "US"]
    if not config.countries_path.exists():
        print(f"[countries] {config.countries_path} not found; using seeded defaults.")
        return defaults
    try:
        with config.countries_path.open(encoding="utf-8") as f:
            data = json.load(f)
        countries = data.get("countries", [])
        if not isinstance(countries, list):
            print(f"[countries] 'countries' is not a list; using defaults.")
            return defaults
        return [str(c) for c in countries]
    except Exception as exc:
        print(f"[countries] failed to read {config.countries_path}: {exc}")
        return defaults


def _load_symbols_from_csv(
    csv_path: Path,
    suffix: str = "",
    series_filter: str | None = "EQ",
) -> list[str]:
    """Load ticker symbols from a symbol CSV.

    Expected columns (from nifty500.csv / us_symbols.csv):
        ,Company Name,Industry,Symbol,Series,ISIN Code

    Args:
        csv_path: Path to the symbols CSV.
        suffix: Suffix to append to each symbol (e.g. ".NS" for NSE).
            Defaults to "" since symbols are stored clean.
        series_filter: If set, only rows with this Series value are included.

    Returns a list of tickers (clean by default; suffix only if requested).
    """
    if not csv_path.exists():
        print(f"[universe] CSV not found at {csv_path}; skipping.")
        return []

    tickers: list[str] = []
    try:
        with csv_path.open(newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            fieldnames = reader.fieldnames or []
            has_series = "Series" in fieldnames
            for row in reader:
                symbol = (row.get("Symbol") or "").strip()
                if not symbol:
                    continue
                if series_filter is not None and has_series:
                    series = (row.get("Series") or "").strip()
                    if series != series_filter:
                        continue
                if any(symbol.upper().startswith(p) for p in EXCLUDED_SYMBOL_PREFIXES):
                    continue
                tickers.append(f"{symbol}{suffix}")
    except Exception as exc:
        print(f"[universe] failed to read {csv_path}: {exc}")

    return tickers


def load_universe(
    markets: list[str] | None = None,
    config_data: dict | None = None,
) -> list[str]:
    """Load the combined universe from symbol CSVs listed in config.json.

    Args:
        markets: List of market names (keys from config.json) to include.
                 If None or empty, all markets in config.json are used.
        config_data: Parsed config.json dict. If None, loads from disk.

    Returns a sorted list of clean tickers (no market suffix).
    Falls back to FALLBACK_UNIVERSE if nothing can be loaded.

    Results are cached per ``tuple(markets)`` so repeated calls (e.g. multiple
    backtests in the same server session) do not re-read config.json and the
    universe CSVs from disk every time.
    """
    # --- cache lookup ------------------------------------------------------
    cache_key = tuple(markets) if markets else None
    if cache_key is not None and cache_key in _UNIVERSE_CACHE:
        return list(_UNIVERSE_CACHE[cache_key])

    if config_data is None:
        config_data = load_config()

    if not config_data:
        print("[universe] no config; using fallback universe.")
        return list(FALLBACK_UNIVERSE)

    # Determine which markets to load.
    if markets:
        selected = {m: config_data[m] for m in markets if m in config_data}
        # Resolve any names that aren't config.json keys via the Universe
        # Config (data/markets.json): each entry maps name -> universe CSV
        # filename. This lets the Markets tabs use whatever NAME the user
        # configured in Settings -> Universe Config instead of being locked
        # to config.json's hardcoded keys.
        unresolved = [m for m in markets if m not in config_data]
        if unresolved:
            markets_cfg = load_markets()
            name_to_universe = {
                m["name"]: m["universe"]
                for m in markets_cfg
                if m.get("name") and m.get("universe")
            }
            for m in unresolved:
                if m in name_to_universe:
                    selected[m] = name_to_universe[m]
    else:
        selected = dict(config_data)

    if not selected:
        print("[universe] no matching markets in config; using fallback universe.")
        return list(FALLBACK_UNIVERSE)

    all_tickers: list[str] = []
    for market_name, filename in selected.items():
        csv_path = config.symbols_dir / filename
        # Symbols are stored clean (no .NS / .BO). Suffixes are added only
        # at the yfinance boundary inside download_ticker_candles().
        tickers = _load_symbols_from_csv(csv_path, suffix="")
        print(f"[universe] {market_name}: {len(tickers)} symbols from {filename}")
        all_tickers.extend(tickers)

    # Deduplicate while preserving order.
    seen: set[str] = set()
    unique: list[str] = []
    for t in all_tickers:
        if t not in seen:
            seen.add(t)
            unique.append(t)

    if not unique:
        print("[universe] no symbols loaded from config; using fallback universe.")
        return list(FALLBACK_UNIVERSE)

    print(f"[universe] total {len(unique)} symbols across {len(selected)} market(s)")

    # --- cache store -------------------------------------------------------
    if cache_key is not None:
        _UNIVERSE_CACHE[cache_key] = list(unique)

    return unique


def load_symbol_list(list_name: str, suffix: str = "") -> list[str]:
    """Load ticker symbols from a specific symbol list CSV in data/symbols/.

    Args:
        list_name: Name of the list (filename stem, e.g. "nifty50", "nifty100").
        suffix: Market suffix to append (e.g. ".NS" for NSE). Defaults to ""
            because symbols are stored clean; suffixes are added only at the
            yfinance boundary inside download_ticker_candles().

    Returns a list of tickers with the suffix applied.
    """
    csv_path = config.symbols_dir / f"{list_name}.csv"
    return _load_symbols_from_csv(csv_path, suffix=suffix)


@lru_cache(maxsize=1)
def default_universe() -> list[str]:
    return load_universe()


# ---------- NSE index symbol downloader ----------
# Source: https://archives.nseindia.com/content/indices
# Each entry: display name -> (url, filename to save under data/symbols/)
NSE_INDEXES: dict[str, tuple[str, str]] = {
    "Nifty50": ("https://archives.nseindia.com/content/indices/ind_nifty50list.csv", "nifty50.csv"),
    "NiftyNext50": ("https://archives.nseindia.com/content/indices/ind_niftynext50list.csv", "niftynext50.csv"),
    "Nifty100": ("https://archives.nseindia.com/content/indices/ind_nifty100list.csv", "nifty100.csv"),
    "Nifty200": ("https://archives.nseindia.com/content/indices/ind_nifty200list.csv", "nifty200.csv"),
    "Nifty500": ("https://archives.nseindia.com/content/indices/ind_nifty500list.csv", "nifty500.csv"),
    "NiftyTotal": ("https://archives.nseindia.com/content/indices/ind_niftytotalmarket_list.csv", "niftytotal.csv"),
    "NiftyMidcap150": ("https://archives.nseindia.com/content/indices/ind_niftymidcap150list.csv", "niftymidcap150.csv"),
    "NiftyMidcap50": ("https://archives.nseindia.com/content/indices/ind_niftymidcap50list.csv", "niftymidcap50.csv"),
    "NiftySmallCap50": ("https://archives.nseindia.com/content/indices/ind_niftysmallcap50list.csv", "niftysmallcap50.csv"),
    "NiftyLargeMidCap250": ("https://archives.nseindia.com/content/indices/ind_niftylargemidcap250list.csv", "niftylargemidcap250.csv"),
    "NSE ETFs": ("https://nsearchives.nseindia.com/content/equities/eq_etfseclist.csv", "indian_etfs.csv"),
}


def download_nse_index_symbols() -> dict[str, dict]:
    """Download NSE index symbol lists from archives.nseindia.com.

    Saves each index CSV into data/symbols/ using its target filename.

    Returns a dict keyed by index name with:
        {"ok": bool, "path": str|None, "count": int|None, "error": str|None}
    """
    results: dict[str, dict] = {}
    config.symbols_dir.mkdir(parents=True, exist_ok=True)

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0 Safari/537.36",
        "Accept": "text/csv,application/csv,text/plain,*/*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://www.nseindia.com/",
    }

    import requests

    for name, (url, filename) in NSE_INDEXES.items():
        out_path = config.symbols_dir / filename
        entry: dict = {"ok": False, "path": str(out_path), "count": None, "error": None}
        try:
            resp = requests.get(url, headers=headers, timeout=30)
            resp.raise_for_status()
            text = resp.text
            # Basic validation: must look like a NSE symbols CSV (has a Symbol column)
            first_line = text.splitlines()[0] if text.splitlines() else ""
            if "Symbol" not in first_line:
                entry["error"] = "unexpected CSV header (no Symbol column)"
                results[name] = entry
                continue
            out_path.write_text(text, encoding="utf-8")
            count = sum(1 for _ in csv.DictReader(text.splitlines()))
            entry["ok"] = True
            entry["count"] = count

            # Enrich Indian ETFs: add Close_Price/Traded_Volume/Value from the
            # latest candle data, drop DEBT ETFs, keep only the best-performing
            # ETF per Underlying Key, and save back in place as indian_etfs.csv.
            if filename == "indian_etfs.csv":
                try:
                    _enrich_and_dedup_indian_etfs(out_path)
                    entry["count"] = sum(
                        1 for _ in csv.DictReader(out_path.open(newline="", encoding="utf-8"))
                    )
                    # Also create indian_mom_etfs.csv: top 10 ETFs by Value,
                    # listed more than 5 years ago, excluding commodities.
                    mom_path = config.symbols_dir / "indian_mom_etfs.csv"
                    try:
                        mom_count = _create_mom_etfs_list(out_path, mom_path)
                        entry["mom_etfs_count"] = mom_count
                    except Exception as exc:  # pragma: no cover - filesystem
                        entry["error"] = (
                            (entry["error"] + "; ") if entry["error"] else ""
                        ) + f"mom etfs list failed: {exc}"
                except Exception as exc:  # pragma: no cover - filesystem
                    entry["error"] = (
                        (entry["error"] + "; ") if entry["error"] else ""
                    ) + f"enrichment failed: {exc}"
        except Exception as exc:  # pragma: no cover - network
            entry["error"] = str(exc)
        results[name] = entry

    return results


# ---------- Indian ETF enrichment ----------
_ETF_MARKET = "NSE Stocks"  # ETF candles live in the India candle folder


def _latest_candle_close_volume(symbol: str) -> tuple[float | None, float | None]:
    """Return (latest close, 20-day average volume) for an Indian ETF.

    Symbols are clean (no .NS), so the India market must be passed or the
    lookup lands in the US candle folder and finds nothing. Missing candles
    are downloaded (2 years) so a fresh install still gets real values.
    The 20-day average volume replaces the single last-day volume, which
    swings a lot for thinly traded ETFs.
    """
    if not local_candle_path(symbol, _ETF_MARKET).exists() and not local_candle_path(
        symbol, _ETF_MARKET
    ).with_suffix(".csv").exists():
        try:
            download_ticker_candles(symbol, period="2y", interval="1d", market=_ETF_MARKET)
        except Exception as exc:  # pragma: no cover - network
            print(f"[etf] {symbol}: candle download failed ({exc})")
        load_local_candles.cache_clear()
    df = load_local_candles(symbol, _ETF_MARKET)
    if df is None or df.empty:
        return None, None
    vol = df["Volume"].dropna().astype(float).tail(20)
    if vol.empty:
        return None, None
    return float(df["Close"].iloc[-1]), float(vol.mean())


def _enrich_and_dedup_indian_etfs(etf_path: Path) -> None:
    """Enrich indian_etfs.csv with Close_Price/Traded_Volume/Value, drop DEBT
    ETFs, and keep only the highest-Value ETF per Underlying Key.

    Value = Close_Price * Traded_Volume using the latest local candle data.
    The file is overwritten in place with the enriched, deduplicated rows.
    """
    with open(etf_path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        fieldnames = list(reader.fieldnames or [])
        rows = list(reader)

    out_fields = list(fieldnames)
    for col in ("Close_Price", "Traded_Volume", "Value"):
        if col not in out_fields:
            out_fields.append(col)

    enriched: list[dict] = []
    for row in rows:
        symbol = (row.get("Symbol") or "").strip()
        close, volume = _latest_candle_close_volume(symbol)
        if close is not None and volume is not None:
            row["Close_Price"] = f"{close:.2f}"
            row["Traded_Volume"] = f"{volume:.0f}"
            row["Value"] = f"{close * volume:.2f}"
        else:
            row["Close_Price"] = ""
            row["Traded_Volume"] = ""
            row["Value"] = ""
        enriched.append(row)

    # Drop debt ETFs (ETF Underlying == "DEBT").
    non_debt = [r for r in enriched if (r.get("ETF Underlying") or "").strip() != "DEBT"]

    # Dedup by Underlying Key (case-insensitive), keeping the highest Value.
    groups: dict[str, list[dict]] = defaultdict(list)
    for r in non_debt:
        groups[(r.get("Underlying Key") or "").strip().lower()].append(r)

    kept: list[dict] = []
    for group in groups.values():
        kept.append(max(group, key=lambda r: float(r.get("Value") or 0)))

    kept.sort(key=lambda r: (r.get("Symbol") or "").lower())

    with open(etf_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=out_fields)
        writer.writeheader()
        writer.writerows(kept)


def _create_mom_etfs_list(src_path: Path, dst_path: Path) -> int:
    """Create indian_mom_etfs.csv: top 10 ETFs by Value, listed >5 years ago,
    excluding commodity ETFs. Value = latest close x 20-day average volume.

    Reads the enriched indian_etfs.csv, filters to ETFs whose DateofListing is
    more than 5 years ago and whose ETF Underlying is not COMMODITY, sorts by
    Value (Close_Price * Traded_Volume) descending, and writes the top 10 to
    dst_path. Returns the number of rows written.
    """
    with open(src_path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        fieldnames = list(reader.fieldnames or [])
        rows = list(reader)

    today = datetime.now()
    cutoff = today - timedelta(days=5 * 365)

    qualified = []
    for row in rows:
        listed_raw = (row.get("DateofListing") or "").strip()
        try:
            listed = datetime.strptime(listed_raw, "%d-%b-%y")
        except ValueError:
            continue
        if listed >= cutoff:
            continue  # listed within the last 5 years
        if (row.get("ETF Underlying") or "").strip() == "COMMODITY":
            continue  # ignore commodity ETFs (GOLD, SILVER)
        try:
            value = float(row.get("Value") or 0)
        except ValueError:
            value = 0.0
        row["_value"] = value
        qualified.append(row)

    qualified.sort(key=lambda r: r["_value"], reverse=True)
    top10 = qualified[:10]
    if sum(1 for r in top10 if r["_value"] > 0) < len(top10) or not top10:
        # No traded value for some ETFs (candles missing): the sort would be
        # meaningless (alphabetical), so keep the existing list instead.
        missing = [r.get("Symbol") for r in top10 if r["_value"] <= 0]
        raise RuntimeError(
            "no traded value for " + ", ".join(m for m in missing if m)
            + "; kept the existing indian_mom_etfs.csv"
        )

    dst_path.parent.mkdir(parents=True, exist_ok=True)
    with open(dst_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for row in top10:
            row.pop("_value", None)
            writer.writerow(row)

    return len(top10)


# ---------- US index symbol downloader ----------
# Source: Wikipedia (free, no API key). S&P 200 has no standard public US
# constituents page, so only S&P 100 and S&P 500 are offered.
US_INDEXES: dict[str, tuple[str, str]] = {
    "S&P 100": ("https://en.wikipedia.org/wiki/S%26P_100", "sp100.csv"),
    "S&P 500": ("https://en.wikipedia.org/wiki/List_of_S%26P_500_companies", "sp500.csv"),
}


def download_us_index_symbols() -> dict[str, dict]:
    """Download US index symbol lists from Wikipedia.

    Saves each index CSV into data/symbols/ using its target filename, with
    columns: Symbol, Company Name, Industry.

    Returns a dict keyed by index name with:
        {"ok": bool, "path": str|None, "count": int|None, "error": str|None}
    """
    results: dict[str, dict] = {}
    config.symbols_dir.mkdir(parents=True, exist_ok=True)

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "en-US,en;q=0.9",
    }

    import requests
    from bs4 import BeautifulSoup

    for name, (url, filename) in US_INDEXES.items():
        out_path = config.symbols_dir / filename
        entry: dict = {"ok": False, "path": str(out_path), "count": None, "error": None}
        try:
            resp = requests.get(url, headers=headers, timeout=30)
            resp.raise_for_status()
            soup = BeautifulSoup(resp.text, "html.parser")
            tables = soup.find_all("table")

            # Pick the first table whose header row contains a Symbol column.
            symbol_table = None
            for t in tables:
                rows = t.find_all("tr")
                if not rows:
                    continue
                header_cells = [c.get_text(strip=True) for c in rows[0].find_all(["th", "td"])]
                if "Symbol" in header_cells:
                    symbol_table = t
                    break

            if symbol_table is None:
                entry["error"] = "no table with a Symbol column found"
                results[name] = entry
                continue

            symbols = []
            for row in symbol_table.find_all("tr")[1:]:
                cells = row.find_all(["td", "th"])
                if not cells:
                    continue
                symbol = cells[0].get_text(strip=True)
                # Strip trailing footnote markers like "AAPL†"
                symbol = symbol.split("†")[0].split("*")[0].strip()
                if not symbol:
                    continue
                company = cells[1].get_text(strip=True) if len(cells) > 1 else ""
                industry = cells[2].get_text(strip=True) if len(cells) > 2 else ""
                symbols.append((symbol, company, industry))

            if not symbols:
                entry["error"] = "no symbols parsed"
                results[name] = entry
                continue

            lines = ["Symbol,Company Name,Industry"]
            for symbol, company, industry in symbols:
                lines.append(f'{symbol},"{company}","{industry}"')
            out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            entry["ok"] = True
            entry["count"] = len(symbols)
        except Exception as exc:  # pragma: no cover - network
            entry["error"] = str(exc)
        results[name] = entry

    # Auto-generate sp100.csv from sp500.csv (top 100) so the S&P 100 list
    # always exists even if the Wikipedia S&P 100 page is unreachable.
    sp500_path = config.symbols_dir / "sp500.csv"
    sp100_path = config.symbols_dir / "sp100.csv"
    if sp500_path.exists():
        try:
            import csv
            with sp500_path.open(newline="", encoding="utf-8") as f:
                reader = csv.DictReader(f)
                top100 = [row for _, row in zip(range(100), reader)]
            if top100:
                fieldnames = top100[0].keys()
                with sp100_path.open("w", newline="", encoding="utf-8") as f:
                    writer = csv.DictWriter(f, fieldnames=fieldnames)
                    writer.writeheader()
                    writer.writerows(top100)
                if "S&P 100" in results:
                    results["S&P 100"]["ok"] = True
                    results["S&P 100"]["path"] = str(sp100_path)
                    results["S&P 100"]["count"] = len(top100)
                    results["S&P 100"]["error"] = None
        except Exception as exc:  # pragma: no cover - file issue
            if "S&P 100" in results:
                results["S&P 100"]["error"] = f"auto-gen from sp500 failed: {exc}"

    return results


def download_history(
    tickers: list[str],
    period: str = "6mo",
    interval: str = "1d",
) -> pd.DataFrame:
    """Download adjusted close/volume history for a list of tickers.

    Prefers local candle CSVs (data/candles/) and only falls back to yfinance
    for symbols not available locally.

    Returns a DataFrame with a MultiIndex column (ticker, field) so each
    ticker can be sliced independently. Missing/failed tickers are skipped.
    """
    frames: dict[str, pd.DataFrame] = {}
    missing: list[str] = []

    for ticker in tickers:
        local = load_local_candles(ticker)
        if local is not None and not local.empty:
            lookback_days = {"1d": 1, "5d": 5, "1mo": 30, "3mo": 90,
                             "6mo": 180, "1y": 365, "2y": 730, "5y": 1825,
                             "10y": 3650, "max": None}.get(period, 180)
            cutoff = (pd.Timestamp.now() - pd.Timedelta(days=lookback_days)) if lookback_days else None
            idx = cast(DatetimeIndex, local.index)
            if idx.tz is not None:
                idx = idx.tz_convert(None)
            frames[ticker] = local.loc[idx >= cutoff]
        else:
            missing.append(ticker)

    # yfinance fallback only for symbols without local candles.
    if missing:
        try:
            remote = yf.download(
                missing,
                period=period,
                interval=interval,
                group_by="ticker",
                auto_adjust=True,
                progress=False,
                threads=True,
            )
            if isinstance(remote.columns, pd.MultiIndex):
                for ticker in missing:
                    if ticker in remote.columns.levels[0]:
                        frames[ticker] = remote[ticker]
            else:
                # single ticker returned as flat frame
                if missing and not remote.empty:
                    frames[missing[0]] = remote
        except Exception as exc:  # pragma: no cover - network issue
            print(f"[download] yfinance fallback failed: {exc}")

    if not frames:
        return pd.DataFrame()

    # Build MultiIndex (ticker, field) frame matching the old yfinance layout.
    out: dict[tuple[str, str], pd.Series] = {}
    for ticker, df in frames.items():
        for field in ["Open", "High", "Low", "Close", "Volume"]:
            if field in df.columns:
                out[(ticker, field)] = df[field]
    if not out:
        return pd.DataFrame()
    return pd.DataFrame(out)


def get_ticker_history(ticker: str, period: str = "6mo", interval: str = "1d",
                       market: str | None = None) -> pd.DataFrame:
    """Get history for a single ticker, preferring local candles.

    Falls back to yfinance when no local candle file exists.

    ``market`` is used to add the .NS / .BO suffix at the yfinance boundary
    only (Indian markets).
    """
    return get_history(ticker, period=period, interval=interval, use_local=True, market=market)


def close_series(data: pd.DataFrame, ticker: str) -> pd.Series:
    """Extract the Close series for one ticker from a multi-ticker download."""
    if isinstance(data.columns, pd.MultiIndex):
        return data[ticker]["Close"]
    return data["Close"]


def volume_series(data: pd.DataFrame, ticker: str) -> pd.Series:
    """Extract the Volume series for one ticker from a multi-ticker download."""
    if isinstance(data.columns, pd.MultiIndex):
        return data[ticker]["Volume"]
    return data["Volume"]


def atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """Average True Range (Wilder's smoothing) for an OHLCV DataFrame."""
    high = df["High"]
    low = df["Low"]
    close = df["Close"]
    prev_close = close.shift(1)
    tr = pd.concat(
        [
            high - low,
            (high - prev_close).abs(),
            (low - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    return tr.ewm(alpha=1 / period, min_periods=period).mean()


def atr_pct(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """ATR as a percentage of close."""
    return atr(df, period) / df["Close"] * 100


def relative_strength_vs_index(
    ticker_close: pd.Series, index_close: pd.Series, lookback: int = 90
) -> float:
    """Relative return of ticker vs index over `lookback` bars.

    Positive = ticker outperformed the index over the window.
    If fewer than `lookback` bars are available, uses all available bars.
    """
    n = min(len(ticker_close), len(index_close))
    if n < 2:
        return float("nan")
    lb = min(lookback, n - 1)
    t_ret = float(ticker_close.iloc[-1] / ticker_close.iloc[-lb - 1] - 1)
    i_ret = float(index_close.iloc[-1] / index_close.iloc[-lb - 1] - 1)
    return t_ret - i_ret


def nifty500_equal_weighted_close(
    universe: list[str], period: str = "6mo", benchmark_symbol: str | None = None,
    market: str | None = None,
) -> pd.Series | None:
    """Equal-weighted close of all symbols in `universe`, or a single benchmark symbol.

    When `benchmark_symbol` is given (e.g. "^NSEI" for Nifty 50), downloads only that
    symbol and returns its close series — useful as a common benchmark across markets
    (e.g. Nifty as the RS benchmark while scanning US stocks).
    Otherwise falls back to equal-weighting the given universe.

    ``market`` is passed to ``get_ticker_history`` so the .NS / .BO suffix is
    added only at the yfinance boundary.
    """
    if benchmark_symbol:
        try:
            df = get_ticker_history(benchmark_symbol, period=period, interval="1d", market=market)
            if df is None or df.empty:
                return None
            close = df["Close"].dropna()
            close = close[~close.index.duplicated(keep="last")]
            if len(close) < 10:
                return None
            return close.rename(benchmark_symbol)
        except Exception:
            return None

    closes: list[pd.Series] = []
    for ticker in universe:
        try:
            df = get_ticker_history(ticker, period=period, interval="1d", market=market)
            if df is None or df.empty:
                continue
            close = df["Close"].dropna()
            if len(close) < 10:
                continue
            # Drop duplicate index labels (US data can have repeated dates;
            # Indian data typically does not, which is why IN scans work).
            close = close[~close.index.duplicated(keep="last")]
            closes.append(close.rename(ticker))
        except Exception:  # pragma: no cover - per-ticker issue
            continue
    if not closes:
        return None
    # Align on common dates and average.
    combined = pd.concat(closes, axis=1).dropna(how="all")
    if combined.empty:
        return None
    return combined.mean(axis=1)


def sma(series: pd.Series, period: int) -> pd.Series:
    """Simple moving average."""
    return series.rolling(period).mean()


def slope_pct(series: pd.Series, lookback: int) -> float:
    """Percent slope over `lookback` bars: (last - first) / first * 100."""
    if len(series) < lookback + 1:
        return float("nan")
    first = float(series.iloc[-lookback - 1])
    last = float(series.iloc[-1])
    if first == 0:
        return float("nan")
    return (last / first - 1) * 100
