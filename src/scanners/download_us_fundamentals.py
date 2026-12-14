"""
download_us_fundamentals.py
---------------------------

Download fundamental data for US stocks from yfinance and store it under
data/fundemental/<us_dir>/<SYMBOL>/, where <us_dir> is the lowercased country
from Settings -> Universe Config.

Per-symbol layout:
    data/fundemental/us/<SYMBOL>/
        company_info.json       # Ticker.info key metrics (price, market cap, P/E, ROE, ...)
        income_statement.csv    # annual income statement
        balance_sheet.csv       # annual balance sheet
        cash_flow.csv           # annual cash flow statement
        quarterly_income_statement.csv
        quarterly_balance_sheet.csv
        quarterly_cash_flow.csv
        major_holders.csv       # insider / institutional ownership
        institutional_holders.csv

Usage (CLI):
    python src/scanners/download_us_fundamentals.py        # all S&P 500
    python src/scanners/download_us_fundamentals.py AAPL,MSFT  # specific symbols

Endpoint:
    POST /download-us-fundamentals  -> starts async job, returns {job_id}
    Poll: GET /group-status/<job_id>
"""

from __future__ import annotations

import csv
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent  # project root (Patterns/)
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import yfinance as yf  # type: ignore[import-untyped]  # noqa: E402
from scanners.scanner_base import CONFIG_PATH, SYMBOLS_DIR, load_config, _fundamentals_dir_names  # type: ignore[import-not-found]  # noqa: E402

# Data directory — user-writable (<app>/data) by default so that
# this data can be written even when the package is installed in read-only
# site-packages. Override with STOCKPATTERNS_DATA_DIR env var.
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


_DATA_DIR_ENV = os.environ.get("STOCKPATTERNS_DATA_DIR")
if _DATA_DIR_ENV:
    DATA_DIR: Path = Path(_DATA_DIR_ENV).resolve()
else:
    _saved = _read_saved_data_dir()
    DATA_DIR = _saved.resolve() if _saved else _DEFAULT_DATA_DIR

# Fundamentals subdirectory name resolved from Settings -> Universe Config
# country field (US -> us), never hardcoded.
_fund_ind, _fund_us = _fundamentals_dir_names()
FUNDAMENTAL_US_DIR = DATA_DIR / "fundemental" / _fund_us
FUNDAMENTAL_US_DIR.mkdir(parents=True, exist_ok=True)

SP500_CSV = SYMBOLS_DIR / "sp500.csv"

# yfinance Ticker.info keys we care about (key metrics snapshot).
INFO_KEYS = [
    "symbol", "shortName", "longName", "sector", "industry",
    "marketCap", "enterpriseValue", "trailingPE", "forwardPE",
    "priceToBook", "bookValue", "dividendYield", "earningsPerShare",
    "profitMargins", "operatingMargins", "returnOnEquity", "returnOnAssets",
    "revenueGrowth", "earningsGrowth", "currentRatio", "debtToEquity",
    "totalRevenue", "grossMargins", "ebitda", "freeCashflow",
    "operatingCashflow", "sharesOutstanding", "heldPercentInsiders",
    "heldPercentInstitutions", "beta", "floatShares", "fiftyTwoWeekHigh",
    "fiftyTwoWeekLow", "averageVolume", "regularMarketPrice",
]

REQUEST_DELAY = 0.5  # seconds between yfinance requests


def _symbol_dir(symbol: str) -> Path:
    return FUNDAMENTAL_US_DIR / symbol.upper().strip()


def _already_scraped(symbol: str, max_age_days: float | None = 7) -> bool:
    """True when this symbol was downloaded less than max_age_days ago.

    max_age_days None keeps the old behaviour (skip anything already on disk);
    0 re-downloads everything.
    """
    f = _symbol_dir(symbol) / "company_info.json"
    if not f.exists():
        return False
    if max_age_days is None:
        return True
    return (time.time() - f.stat().st_mtime) < float(max_age_days) * 86400


def _clean_value(v):
    """Coerce a value to JSON-safe (NaN / inf -> None, Timestamp -> ISO string)."""
    import pandas as pd
    if v is None:
        return None
    if isinstance(v, float):
        if v != v or v in (float("inf"), float("-inf")):  # NaN / inf
            return None
        return v
    if isinstance(v, int):
        return v
    if isinstance(v, str):
        return v
    if isinstance(v, bool):
        return v
    # pd.Timestamp, numpy types, etc.
    try:
        return v.isoformat()
    except AttributeError:
        return str(v)


def _save_dataframe(df, path: Path) -> bool:
    """Save a pandas DataFrame to CSV. Returns True if saved."""
    import pandas as pd
    if df is None or not isinstance(df, pd.DataFrame) or df.empty:
        return False
    df2 = df.copy()
    # Flatten MultiIndex columns if present
    if isinstance(df2.columns, pd.MultiIndex):
        df2.columns = [str(c) for c in df2.columns]
    df2 = df2.where(pd.notna(df2), None)
    df2.to_csv(path, index=True)
    return True


def download_us_fundamentals(
    symbols: list[str] | None = None,
    delay: float = REQUEST_DELAY,
    progress_cb=None,
    max_age_days: float | None = 7,
) -> dict:
    """Download fundamental data for US stocks from yfinance.

    symbols: None -> every US market in Universe Config with Fundamentals on
        (fallback data/symbols/sp500.csv).
    delay: seconds between requests (rate-limiting for yfinance).
    progress_cb: optional callable(job_dict) invoked after each symbol.

    Returns a summary dict.
    """
    if symbols is None:
        # Every Universe Config market in this country with Fundamentals on
        # (e.g. NSE Stocks on nifty500.csv plus Nifty Total on niftytotal.csv).
        try:
            from scanners.scanner_base import fundamentals_universe  # type: ignore[import-not-found]
            symbols = fundamentals_universe("US") or None
        except Exception as exc:
            print(f"[fundamentals] universe lookup failed ({exc}); using sp500.csv")
            symbols = None
    if symbols is None:
        if not SP500_CSV.exists():
            return {
                "ok": False,
                "error": f"symbol list not found: {SP500_CSV}",
                "total": 0,
            }
        symbols = []
        with SP500_CSV.open(newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                sym = (row.get("Symbol") or row.get("symbol") or "").strip()
                if sym:
                    symbols.append(sym.upper())

    total = len(symbols)
    ok = fail = skipped = 0

    for i, symbol in enumerate(symbols, 1):
        if progress_cb:
            progress_cb({
                "step": f"Fetching {symbol}",
                "percent": int((i - 1) / total * 100) if total else 100,
                "symbols_done": i - 1,
                "symbols_total": total,
                "symbols_ok": ok,
                "symbols_fail": fail,
                "symbols_skipped": skipped,
            })

        try:
            if _already_scraped(symbol, max_age_days):
                skipped += 1
                continue

            sdir = _symbol_dir(symbol)
            sdir.mkdir(parents=True, exist_ok=True)

            ticker = yf.Ticker(symbol)

            # --- Key metrics from Ticker.info ---
            info = ticker.info or {}
            info_filtered = {k: _clean_value(info.get(k)) for k in INFO_KEYS if info.get(k) is not None}
            info_filtered["symbol"] = symbol
            info_filtered["downloaded_at"] = datetime.now().isoformat()
            (sdir / "company_info.json").write_text(
                json.dumps(info_filtered, indent=2, ensure_ascii=False), encoding="utf-8"
            )

            # --- Annual statements ---
            _save_dataframe(ticker.income_stmt, sdir / "income_statement.csv")
            _save_dataframe(ticker.balance_sheet, sdir / "balance_sheet.csv")
            _save_dataframe(ticker.cashflow, sdir / "cash_flow.csv")

            # --- Quarterly statements ---
            _save_dataframe(ticker.quarterly_income_stmt, sdir / "quarterly_income_statement.csv")
            _save_dataframe(ticker.quarterly_balance_sheet, sdir / "quarterly_balance_sheet.csv")
            _save_dataframe(ticker.quarterly_cashflow, sdir / "quarterly_cash_flow.csv")

            # --- Holders ---
            try:
                mh = ticker.major_holders
                if mh is not None and not mh.empty:
                    mh.to_csv(sdir / "major_holders.csv", index=True)
            except Exception:
                pass
            try:
                ih = ticker.institutional_holders
                if ih is not None and not ih.empty:
                    ih.to_csv(sdir / "institutional_holders.csv", index=True)
            except Exception:
                pass

            ok += 1
        except Exception as exc:  # network / parse issues, keep going
            print(f"[us-fundamentals] {symbol}: {exc}")
            fail += 1

        # Rate limit: sleep between requests (skip after the last symbol).
        if i < total:
            time.sleep(delay)

    if progress_cb:
        progress_cb({
            "step": f"Complete: {ok} scraped, {skipped} skipped, {fail} failed",
            "percent": 100,
            "symbols_done": total,
            "symbols_total": total,
            "symbols_ok": ok,
            "symbols_fail": fail,
            "symbols_skipped": skipped,
        })

    return {
        "ok": True,
        "total": total,
        "scraped": ok,
        "skipped": skipped,
        "failed": fail,
        "source": "yfinance",
        "dest": str(FUNDAMENTAL_US_DIR),
    }


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(
        description="Download US stock fundamentals from yfinance."
    )
    parser.add_argument("symbols", nargs="?", help="Comma-separated symbols, e.g. AAPL,MSFT")
    parser.add_argument("--delay", type=float, default=REQUEST_DELAY,
                        help=f"Seconds between requests (default: {REQUEST_DELAY})")
    args = parser.parse_args()

    syms = [s.strip().upper() for s in args.symbols.split(",")] if args.symbols else None
    result = download_us_fundamentals(symbols=syms, delay=args.delay)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
