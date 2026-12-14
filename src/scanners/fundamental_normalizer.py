"""
fundamental_normalizer.py
-------------------------

Normalize Indian (screener.in) and US (yfinance) fundamental data into a
common, market-agnostic schema so the UI can display consistent fields
regardless of market.

Common output schema (all values JSON-safe, percents stored as fractions
e.g. 0.10 = 10%):
    symbol, name, market, source, downloaded_at,
    current_price, market_cap, pe, eps, book_value,
    dividend_yield, roe, roce, profit_margin, operating_margin,
    revenue_growth, earnings_growth, current_ratio, debt_to_equity,
    gross_margin, ebitda, free_cashflow, operating_cashflow,
    shares_insider_pct, shares_institution_pct, beta,
    fifty_two_week_high, fifty_two_week_low, sector, industry,
    tables: { profit_loss, balance_sheet, cash_flow, ... }
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

# Data directory — user-writable (<app>/data) by default so that
# fundamentals can be written even when the package is installed in read-only
# site-packages. Override with STOCKPATTERNS_DATA_DIR env var.

# Import load_markets lazily inside helper functions to avoid any circular
# import risk with scanner_base (scanner_base does not import this module).
def _load_markets() -> list[dict]:
    try:
        from scanner_base import load_markets as _lm  # type: ignore[import-not-found]
        return _lm()
    except Exception:
        return []


def _fundamentals_dir_names() -> tuple[str, str]:
    """Resolve fundamentals subdirectory names from Universe Config country field.

    Delegates to scanner_base._fundamentals_dir_names() so folder names always
    follow Settings → Universe Config → Country, never hardcoded strings.
    """
    try:
        from scanner_base import _fundamentals_dir_names as _fdn  # type: ignore[import-not-found]
        return _fdn()
    except Exception:
        return "india", "us"


def _resolve_market_names() -> tuple[str, str]:
    """Resolve India/US market names from Settings → Universe Config.

    Returns (india_market_name, us_market_name). Falls back to the legacy
    defaults "Indian Stocks" / "US Stocks" when Universe Config is absent or
    incomplete, keeping existing data labels backward compatible.
    """
    markets = _load_markets()
    india_entries = [m for m in markets if str(m.get("country", "")).lower() == "india"]
    us_entries = [m for m in markets if str(m.get("country", "")).lower() == "us"]

    def pick(entries: list[dict], default: str) -> str:
        non_etf = [m for m in entries if "etf" not in str(m.get("name", "")).lower()]
        chosen = (non_etf or entries)[0] if entries else None
        return chosen.get("name", default) if chosen else default

    return pick(india_entries, "Indian Stocks"), pick(us_entries, "US Stocks")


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
_fund_in, _fund_us = _fundamentals_dir_names()
FUNDAMENTAL_IN_DIR = DATA_DIR / "fundemental" / _fund_in
FUNDAMENTAL_US_DIR = DATA_DIR / "fundemental" / _fund_us


def _to_float(v: Any) -> float | None:
    """Coerce a value to float, returning None if not parseable."""
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
        if f != f or f in (float("inf"), float("-inf")):  # NaN / inf
            return None
        return f
    except (TypeError, ValueError):
        return None


def _to_percent_fraction(v: Any) -> float | None:
    """yfinance returns fractions (0.276 = 27.6%). Return as-is, already a fraction."""
    return _to_float(v)


def _to_percent_whole(raw: Any) -> float | None:
    """screener.in returns whole numbers with % (10.3 % = 10.3%). Divide by 100."""
    if raw is None:
        return None
    s = str(raw).strip()
    if s in ("", "-", "nan", "NaN", "None"):
        return None
    # Remove currency symbols, commas, percent signs, plus signs
    s = s.replace("₹", "").replace(",", "").replace("%", "").replace("+", "")
    try:
        f = float(s)
        if f != f or f in (float("inf"), float("-inf")):
            return None
        return f / 100.0
    except ValueError:
        return None


def _clean_str(v: Any) -> str | None:
    """Coerce a value to a cleaned string, or None."""
    if v is None:
        return None
    s = str(v).strip()
    if s in ("", "-", "nan", "NaN", "None"):
        return None
    return s


def _load_json(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Indian normalizer (screener.in)
# ---------------------------------------------------------------------------

def _parse_indian_number(raw: Any) -> float | None:
    """Parse a screener.in cell like '18,72,091' or '10.3 %' to a float."""
    if raw is None:
        return None
    s = str(raw).strip()
    if s in ("", "-", "nan", "NaN", "None"):
        return None
    s = s.replace("₹", "").replace(",", "").replace("%", "").replace("+", "")
    try:
        f = float(s)
        if f != f or f in (float("inf"), float("-inf")):
            return None
        return f
    except ValueError:
        return None


def normalize_indian(symbol: str) -> dict | None:
    """Normalize screener.in scraped data for a symbol into the common schema."""
    sdir = FUNDAMENTAL_IN_DIR / symbol.upper().strip()
    info_path = sdir / "company_info.json"
    if not info_path.exists():
        return None

    info = _load_json(info_path)
    if not info:
        return None

    key_metrics = info.get("key_metrics") or {}

    def _metric(label: str) -> dict | None:
        return key_metrics.get(label) or {}

    def _raw(label: str) -> str | None:
        m = _metric(label)
        return m.get("raw") if m else None

    def _number(label: str) -> float | None:
        """Use the 'number' field (cleaned numeric string) from key_metrics."""
        m = _metric(label)
        if not m:
            return None
        return _parse_indian_number(m.get("number"))

    # Current price from "Current Price" number field
    current_price = _number("Current Price")

    # Market Cap: number is in Crores (e.g. "18,72,091"), convert to raw units
    market_cap_cr = _number("Market Cap")
    market_cap = market_cap_cr * 10_000_000 if market_cap_cr is not None else None

    pe = _number("Stock P/E")
    book_value = _number("Book Value")

    # Percent fields: screener.in stores whole numbers (10.3 % = 10.3%)
    dividend_yield = _to_percent_whole(_raw("Dividend Yield"))
    roe = _to_percent_whole(_raw("ROE"))
    roce = _to_percent_whole(_raw("ROCE"))

    india_market, us_market = _resolve_market_names()

    name = info.get("name") or symbol
    nse_symbol = info.get("nse_symbol") or symbol

    return {
        "symbol": symbol.upper(),
        "name": name,
        "market": india_market,
        "source": "screener.in",
        "nse_symbol": nse_symbol,
        "bse_code": info.get("bse_code") or "",
        "downloaded_at": info.get("downloaded_at") or "",
        # Price
        "current_price": current_price,
        # Valuation
        "market_cap": market_cap,
        "pe": pe,
        "eps": None,  # screener.in key_metrics doesn't expose EPS directly
        "book_value": book_value,
        # Returns / margins
        "dividend_yield": dividend_yield,
        "roe": roe,
        "roce": roce,
        "profit_margin": None,
        "operating_margin": None,
        # Growth
        "revenue_growth": None,
        "earnings_growth": None,
        # Balance sheet / liquidity
        "current_ratio": None,
        "debt_to_equity": None,
        # More margins
        "gross_margin": None,
        "ebitda": None,
        "free_cashflow": None,
        "operating_cashflow": None,
        # Ownership
        "shares_insider_pct": None,
        "shares_institution_pct": None,
        "beta": None,
        # 52-week
        "fifty_two_week_high": None,
        "fifty_two_week_low": None,
        # Sector / industry
        "sector": None,
        "industry": None,
        # Table file pointers (lazy-loaded by caller if needed)
        "tables": {
            "profit_loss": str(sdir / "profit_loss.csv"),
            "balance_sheet": str(sdir / "balance_sheet.csv"),
            "cash_flow": str(sdir / "cash_flow.csv"),
            "ratios": str(sdir / "ratios.csv"),
            "quarterly_income_statement": str(sdir / "quarterly_results.csv"),
            "quarterly_balance_sheet": None,
            "quarterly_cash_flow": None,
            "major_holders": None,
            "institutional_holders": None,
            "shareholding_quarterly": str(sdir / "shareholding_quarterly.csv"),
            "shareholding_yearly": str(sdir / "shareholding_yearly.csv"),
        },
    }


# ---------------------------------------------------------------------------
# US normalizer (yfinance)
# ---------------------------------------------------------------------------

def normalize_us(symbol: str) -> dict | None:
    """Normalize yfinance data for a symbol into the common schema."""
    sdir = FUNDAMENTAL_US_DIR / symbol.upper().strip()
    info_path = sdir / "company_info.json"
    if not info_path.exists():
        return None

    info = _load_json(info_path)
    if not info:
        return None

    # yfinance returns market cap as raw units, PE as ratio, margins as fractions
    market_cap = _to_float(info.get("marketCap"))
    current_price = _to_float(info.get("regularMarketPrice"))
    pe = _to_float(info.get("trailingPE"))
    eps = _to_float(info.get("earningsPerShare"))
    book_value = _to_float(info.get("bookValue"))
    # yfinance returns fractions (0.276 = 27.6%) — keep as-is
    dividend_yield = _to_percent_fraction(info.get("dividendYield"))
    roe = _to_percent_fraction(info.get("returnOnEquity"))
    profit_margin = _to_percent_fraction(info.get("profitMargins"))
    operating_margin = _to_percent_fraction(info.get("operatingMargins"))
    gross_margin = _to_percent_fraction(info.get("grossMargins"))
    revenue_growth = _to_percent_fraction(info.get("revenueGrowth"))
    earnings_growth = _to_percent_fraction(info.get("earningsGrowth"))
    current_ratio = _to_float(info.get("currentRatio"))
    debt_to_equity = _to_float(info.get("debtToEquity"))
    ebitda = _to_float(info.get("ebitda"))
    free_cashflow = _to_float(info.get("freeCashflow"))
    operating_cashflow = _to_float(info.get("operatingCashflow"))
    shares_insider_pct = _to_percent_fraction(info.get("heldPercentInsiders"))
    shares_institution_pct = _to_percent_fraction(info.get("heldPercentInstitutions"))
    beta = _to_float(info.get("beta"))
    fifty_two_week_high = _to_float(info.get("fiftyTwoWeekHigh"))
    fifty_two_week_low = _to_float(info.get("fiftyTwoWeekLow"))

    india_market, us_market = _resolve_market_names()

    return {
        "symbol": symbol.upper(),
        "name": info.get("longName") or info.get("shortName") or symbol,
        "market": us_market,
        "source": "yfinance",
        "nse_symbol": None,
        "bse_code": None,
        "downloaded_at": info.get("downloaded_at") or "",
        # Price
        "current_price": current_price,
        # Valuation
        "market_cap": market_cap,
        "pe": pe,
        "eps": eps,
        "book_value": book_value,
        # Returns / margins
        "dividend_yield": dividend_yield,
        "roe": roe,
        "roce": None,  # yfinance doesn't expose ROCE directly
        "profit_margin": profit_margin,
        "operating_margin": operating_margin,
        # Growth
        "revenue_growth": revenue_growth,
        "earnings_growth": earnings_growth,
        # Balance sheet / liquidity
        "current_ratio": current_ratio,
        "debt_to_equity": debt_to_equity,
        # More margins
        "gross_margin": gross_margin,
        "ebitda": ebitda,
        "free_cashflow": free_cashflow,
        "operating_cashflow": operating_cashflow,
        # Ownership
        "shares_insider_pct": shares_insider_pct,
        "shares_institution_pct": shares_institution_pct,
        "beta": beta,
        # 52-week
        "fifty_two_week_high": fifty_two_week_high,
        "fifty_two_week_low": fifty_two_week_low,
        # Sector / industry
        "sector": _clean_str(info.get("sector")),
        "industry": _clean_str(info.get("industry")),
        # Table file pointers
        "tables": {
            "profit_loss": str(sdir / "income_statement.csv"),
            "balance_sheet": str(sdir / "balance_sheet.csv"),
            "cash_flow": str(sdir / "cash_flow.csv"),
            "ratios": None,
            "quarterly_income_statement": str(sdir / "quarterly_income_statement.csv"),
            "quarterly_balance_sheet": str(sdir / "quarterly_balance_sheet.csv"),
            "quarterly_cash_flow": str(sdir / "quarterly_cash_flow.csv"),
            "major_holders": str(sdir / "major_holders.csv"),
            "institutional_holders": str(sdir / "institutional_holders.csv"),
            "shareholding_quarterly": None,
            "shareholding_yearly": None,
        },
    }


# ---------------------------------------------------------------------------
# Unified entry point
# ---------------------------------------------------------------------------

def normalize(symbol: str, market: str | None = None) -> dict | None:
    """Normalize fundamental data for a symbol into the common schema.

    market: market name (e.g. "NSE Stocks", "S&P 500"). If None, tries US first
    then Indian. Market-to-country mapping comes from Settings → Universe Config.
    """
    symbol = symbol.upper().strip()

    india_market, us_market = _resolve_market_names()

    if market == india_market:
        return normalize_indian(symbol)

    if market == us_market:
        return normalize_us(symbol)

    # Another configured market (Nifty 100, Nifty Total...): use its country.
    if market:
        try:
            from scanner_base import _market_country  # type: ignore[import-not-found]
            c = (_market_country(market) or "").strip().lower()
        except Exception:
            c = ""
        if c == "india":
            return normalize_indian(symbol)
        if c == "us":
            return normalize_us(symbol)

    # market is None or unrecognized: try US first, then Indian
    us_result = normalize_us(symbol)
    if us_result is not None:
        return us_result

    in_result = normalize_indian(symbol)
    if in_result is not None:
        return in_result

    return None


def list_available_symbols() -> list[dict]:
    """Return all symbols with fundamental data, with market and source info."""
    results: list[dict] = []

    india_market, us_market = _resolve_market_names()

    if FUNDAMENTAL_IN_DIR.exists():
        for d in sorted(FUNDAMENTAL_IN_DIR.iterdir()):
            if d.is_dir() and (d / "company_info.json").exists():
                results.append({
                    "symbol": d.name,
                    "market": india_market,
                    "source": "screener.in",
                })

    if FUNDAMENTAL_US_DIR.exists():
        for d in sorted(FUNDAMENTAL_US_DIR.iterdir()):
            if d.is_dir() and (d / "company_info.json").exists():
                results.append({
                    "symbol": d.name,
                    "market": us_market,
                    "source": "yfinance",
                })

    results.sort(key=lambda r: (r["market"], r["symbol"]))
    return results
