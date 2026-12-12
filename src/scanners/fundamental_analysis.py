"""
fundamental_analysis.py
-----------------------

Turns the saved fundamentals tables into an analysis for the Fundamentals page.

Seven sections, each with a verdict (Strong / OK / Weak / No data), a 0-100
score, a one-line reason, rows of numbers and small trend series:

    growth         Sales / operating profit / net profit CAGR 3-5-10y,
                   accelerating or slowing, recent quarters vs history
    profitability  OPM, ROE, ROCE over time and how steady they are
    quality        Earnings quality: cumulative CFO vs net profit, FCF,
                   CFO/EBITDA, receivable / inventory build-up
                   (banks: asset quality from Gross / Net NPA)
    balance        Debt/equity, interest coverage, cash vs borrowings
                   (banks: equity / assets, deposit growth)
    working        Debtor, inventory, payable days, cash conversion cycle,
                   asset turnover (not used for banks)
    valuation      P/E, P/B, EV/EBITDA, PEG, dividend yield against the
                   stock's own 5y / 10y bands and industry peers, plus the
                   inputs for the page's DCF calculator. Uses the latest
                   candle close, so the page recomputes it on open.
    redflags       CWIP build-up, dilution, profit without cash, promoter
                   selling, debtor-day jumps, tax oddities, other-income
                   dependence, debt racing ahead of sales.

Storage (written by the fundamentals download, or rebuilt any time from the
saved CSVs without downloading again):

    data/fundemental/<country>/<SYMBOL>/analysis.json
    data/fundemental/<country>/analysis_summary.csv   (one row per stock;
                   feeds the score column and the peer medians)

Rebuild from the command line:

    python src/scanners/fundamental_analysis.py --market india
    python src/scanners/fundamental_analysis.py --market us
    python src/scanners/fundamental_analysis.py --market india --symbols TCS,INFY

India data is Screener.in (values in Rs crore). US data is yfinance (values
converted to $ million). Screener's public page has no contingent liabilities
and folds cash into Other Assets, so India uses Investments as the cash proxy.
"""

from __future__ import annotations

import csv
import json
import math
import re
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

SRC = Path(__file__).resolve().parent.parent
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
_SCAN = Path(__file__).resolve().parent
if str(_SCAN) not in sys.path:
    sys.path.insert(0, str(_SCAN))

VERSION = 1
ANALYSIS_FILE = "analysis.json"
SUMMARY_FILE = "analysis_summary.csv"

STRONG, OK, WEAK, NA = "Strong", "OK", "Weak", "No data"

# Weights of each section in the overall score (sections with no data are
# left out and the rest re-weighted).
WEIGHTS = {
    "growth": 20,
    "profitability": 20,
    "quality": 15,
    "balance": 15,
    "working": 10,
    "valuation": 10,
    "redflags": 10,
}
TITLES = {
    "growth": "Growth & Trend",
    "profitability": "Profitability & Capital Efficiency",
    "quality": "Earnings Quality & Cash Flow",
    "balance": "Balance Sheet & Solvency",
    "working": "Working Capital & Asset Efficiency",
    "valuation": "Valuation & Peers",
    "redflags": "Red Flags & Governance",
}
BANK_TITLES = {
    "quality": "Asset Quality",
    "balance": "Balance Sheet & Capital",
}

SUMMARY_COLS = [
    "symbol", "name", "industry", "sector", "is_bank", "score", "grade",
    "growth", "profitability", "quality", "balance", "working", "valuation", "redflags",
    "valuation_label", "flags", "price", "mcap", "pe", "pb", "ev_ebitda", "peg",
    "roce5", "roe5", "sales_cagr3", "sales_cagr5", "profit_cagr3", "profit_cagr5",
    "de", "built_at",
]


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _num(v) -> float | None:
    """Parse '94,648', '+16%', '26%', '-124', '' -> float (None when empty)."""
    if v is None:
        return None
    if isinstance(v, (int, float, np.floating)):
        f = float(v)
        return None if math.isnan(f) or math.isinf(f) else f
    s = str(v).strip().replace(",", "").replace("%", "").replace("+", "").replace("₹", "").strip()
    if s in ("", "-", "nan", "None", "NaN", "--"):
        return None
    try:
        f = float(s)
    except ValueError:
        return None
    return None if math.isnan(f) or math.isinf(f) else f


def _f(v) -> float | None:
    """NaN-safe float."""
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) or math.isinf(f) else f


def _lin(x, lo, hi) -> float | None:
    """Map x linearly from [lo, hi] onto [0, 100], clipped."""
    x = _f(x)
    if x is None:
        return None
    if hi == lo:
        return 100.0 if x >= hi else 0.0
    return max(0.0, min(100.0, (x - lo) / (hi - lo) * 100.0))


def _blend(parts) -> float | None:
    """Weighted mean of (score, weight) pairs, skipping None scores."""
    num = den = 0.0
    for s, w in parts:
        if s is None:
            continue
        num += s * w
        den += w
    return num / den if den else None


def _verdict(score) -> str:
    if score is None:
        return NA
    return STRONG if score >= 65 else (OK if score >= 40 else WEAK)


def _grade(score) -> str:
    if score is None:
        return "-"
    return "A" if score >= 75 else "B" if score >= 60 else "C" if score >= 45 else "D"


def _p(v, d=1, sign=False) -> str:
    v = _f(v)
    if v is None:
        return "-"
    return f"{v:+.{d}f}%" if sign else f"{v:.{d}f}%"


def _x(v, d=1, suffix="") -> str:
    v = _f(v)
    return "-" if v is None else f"{v:,.{d}f}{suffix}"


def _cagr(s: pd.Series | None, years: int) -> float | None:
    """CAGR between the last value and the one `years` periods before it."""
    if s is None or len(s) < years + 1:
        return None
    a, b = _f(s.iloc[-(years + 1)]), _f(s.iloc[-1])
    if a is None or b is None or a <= 0 or b <= 0:
        return None
    return ((b / a) ** (1.0 / years) - 1.0) * 100.0


def _last(s: pd.Series | None):
    if s is None:
        return None
    d = s.dropna()
    return _f(d.iloc[-1]) if len(d) else None


def _ago(s: pd.Series | None, n: int):
    """Value n periods before the last period (positional, NaN-aware)."""
    if s is None or len(s) <= n:
        return None
    return _f(s.iloc[-(n + 1)])


def _mean(s: pd.Series | None, n: int):
    if s is None:
        return None
    d = s.iloc[-n:].dropna()
    return _f(d.mean()) if len(d) else None


def _spark(name: str, s: pd.Series | None, unit: str = "") -> dict | None:
    if s is None:
        return None
    d = s.dropna()
    if len(d) < 2:
        return None
    return {"name": name, "unit": unit, "periods": [str(i) for i in d.index],
            "values": [round(float(v), 2) for v in d.values]}


def _section(key: str, score, why: str, rows: list, spark=None, is_bank=False, **extra) -> dict:
    title = (BANK_TITLES.get(key) if is_bank else None) or TITLES[key]
    out = {
        "key": key,
        "title": title,
        "verdict": _verdict(score) if score is not None else NA,
        "score": None if score is None else round(float(score)),
        "why": why,
        "rows": rows,
        "spark": [s for s in (spark or []) if s],
    }
    out.update(extra)
    return out


def _na(key: str, why: str, is_bank=False) -> dict:
    return _section(key, None, why, [], is_bank=is_bank)


_MONTH_RE = re.compile(r"^[A-Z][a-z]{2} \d{4}( \d{1,2}m)?$")   # "Mar 2025 10m" = part year


def _year_end_price(close: pd.Series | None, label: str) -> float | None:
    """Close on or just before the end of the month named by 'Mar 2019'."""
    if close is None or close.empty:
        return None
    try:
        end = pd.Timestamp(str(label)[:8]) + pd.offsets.MonthEnd(0)
    except Exception:
        return None
    s = close[close.index <= end]
    if s.empty or (end - s.index[-1]).days > 12:
        return None
    return float(s.iloc[-1])


# ---------------------------------------------------------------------------
# Financials container
# ---------------------------------------------------------------------------

class Fin:
    """Annual / TTM / quarterly series for one company, market-neutral."""

    def __init__(self, symbol: str, kind: str):
        self.symbol = symbol
        self.kind = kind                    # "india" | "us"
        self.unit = "₹ cr" if kind == "india" else "$ M"
        self.cur = "₹" if kind == "india" else "$"
        self.name = symbol
        self.industry = ""
        self.sector = ""
        self.is_bank = False
        self.periods: list[str] = []
        self.a: dict[str, pd.Series] = {}   # annual, indexed by periods
        self.ttm: dict[str, float | None] = {}
        self.q: dict[str, pd.Series] = {}   # quarterly, oldest -> newest
        self.shp: dict[str, pd.Series] = {}
        self.km: dict[str, float | None] = {}
        self.cash_label = "Investments" if kind == "india" else "Cash & ST investments"
        self.downloaded_at = ""
        self.mtime = 0.0

    def s(self, key: str) -> pd.Series | None:
        v = self.a.get(key)
        if v is None or v.dropna().empty:
            return None
        return v


# --- India (Screener.in) ----------------------------------------------------

def _read_screener(sdir: Path, name: str) -> pd.DataFrame | None:
    p = sdir / f"{name}.csv"
    if not p.exists():
        return None
    try:
        df = pd.read_csv(p, dtype=str)
    except Exception:
        return None
    if df.empty:
        return None
    first = df.columns[0]
    df[first] = df[first].astype(str).str.replace(r"\s*\+\s*$", "", regex=True).str.strip()
    df = df.drop_duplicates(subset=[first]).set_index(first)
    return df


def _srow(df: pd.DataFrame | None, *labels: str) -> pd.Series | None:
    """Numeric row by exact label first, then by prefix."""
    if df is None:
        return None
    idx = list(df.index)
    for lab in labels:
        if lab in idx:
            return df.loc[lab].map(_num).astype(float)
    for lab in labels:
        hits = [i for i in idx if str(i).startswith(lab)]
        if hits:
            return df.loc[hits[0]].map(_num).astype(float)
    return None


def load_india(symbol: str, sdir: Path) -> Fin | None:
    info_p = sdir / "company_info.json"
    if not info_p.exists():
        return None
    try:
        info = json.loads(info_p.read_text(encoding="utf-8")) or {}
    except Exception:
        info = {}
    f = Fin(symbol, "india")
    f.name = info.get("name") or symbol
    f.downloaded_at = info.get("downloaded_at") or ""
    f.mtime = info_p.stat().st_mtime
    km = info.get("key_metrics") or {}

    def kmn(label, field="number"):
        return _num((km.get(label) or {}).get(field))

    f.km = {
        "price": kmn("Current Price"),
        "mcap": kmn("Market Cap"),            # Rs crore
        "pe": kmn("Stock P/E"),
        "bv": kmn("Book Value"),
        "dy": kmn("Dividend Yield", "raw"),   # percent
        "roce": kmn("ROCE", "raw"),
        "roe": kmn("ROE", "raw"),
        "face": kmn("Face Value"),
    }

    pl = _read_screener(sdir, "profit_loss")
    if pl is None:
        return f
    bs = _read_screener(sdir, "balance_sheet")
    cf = _read_screener(sdir, "cash_flow")
    rt = _read_screener(sdir, "ratios")
    qr = _read_screener(sdir, "quarterly_results")
    sh = _read_screener(sdir, "shareholding_quarterly")

    f.is_bank = any(str(i).startswith("Financing Profit") for i in pl.index)
    periods = [c for c in pl.columns if _MONTH_RE.match(str(c))]
    f.periods = periods

    def ann(df, *labels):
        r = _srow(df, *labels)
        if r is None:
            return pd.Series(np.nan, index=periods, dtype=float)
        return r.reindex(periods).astype(float)

    def ttm(df, *labels):
        r = _srow(df, *labels)
        if r is None or "TTM" not in r.index:
            return None
        return _f(r["TTM"])

    A = f.a
    A["sales"] = ann(pl, "Sales", "Revenue")
    A["op"] = ann(pl, "Operating Profit", "Financing Profit")
    A["opm"] = ann(pl, "OPM %", "Financing Margin %")
    A["other_inc"] = ann(pl, "Other Income")
    A["interest"] = ann(pl, "Interest")
    A["dep"] = ann(pl, "Depreciation")
    A["pbt"] = ann(pl, "Profit before tax")
    A["tax_pct"] = ann(pl, "Tax %")
    A["np"] = ann(pl, "Net Profit")
    A["eps"] = ann(pl, "EPS in Rs")
    A["payout"] = ann(pl, "Dividend Payout %")
    A["equity"] = ann(bs, "Equity Capital") + ann(bs, "Reserves")
    A["eq_cap"] = ann(bs, "Equity Capital")
    A["borrowings"] = ann(bs, "Borrowings", "Borrowing")
    A["deposits"] = ann(bs, "Deposits")
    A["total_assets"] = ann(bs, "Total Assets")
    A["fixed_assets"] = ann(bs, "Fixed Assets")
    A["cwip"] = ann(bs, "CWIP")
    A["cash_inv"] = ann(bs, "Investments")
    A["cfo"] = ann(cf, "Cash from Operating Activity")
    A["fcf"] = ann(cf, "Free Cash Flow")
    A["cfo_ebitda"] = ann(cf, "CFO/EBITDA")
    A["debtor_days"] = ann(rt, "Debtor Days")
    A["inventory_days"] = ann(rt, "Inventory Days")
    A["payable_days"] = ann(rt, "Days Payable")
    A["ccc"] = ann(rt, "Cash Conversion Cycle")
    A["wc_days"] = ann(rt, "Working Capital Days")
    A["roce"] = ann(rt, "ROCE %")
    roe_r = ann(rt, "ROE %")
    # Shares (crore) = net profit / EPS.
    eps = A["eps"].where(A["eps"].abs() > 1e-9)
    A["shares"] = (A["np"] / eps).where(lambda s: s > 0)
    # ROE on average equity; Screener's own ROE row (banks) wins when present.
    eq_avg = (A["equity"] + A["equity"].shift(1)) / 2
    eq_avg = eq_avg.fillna(A["equity"])
    roe = (A["np"] / eq_avg * 100).where(eq_avg > 0)
    A["roe"] = roe_r.where(roe_r.notna(), roe)
    ta_avg = ((A["total_assets"] + A["total_assets"].shift(1)) / 2).fillna(A["total_assets"])
    A["roa"] = (A["np"] / ta_avg * 100).where(ta_avg > 0)
    A["ebit"] = A["pbt"] + A["interest"].fillna(0)
    A["ebitda"] = A["op"]

    f.ttm = {
        "sales": ttm(pl, "Sales", "Revenue"),
        "op": ttm(pl, "Operating Profit", "Financing Profit"),
        "np": ttm(pl, "Net Profit"),
        "eps": ttm(pl, "EPS in Rs"),
        "interest": ttm(pl, "Interest"),
        "pbt": ttm(pl, "Profit before tax"),
        "other_inc": ttm(pl, "Other Income"),
    }
    if f.ttm.get("pbt") is not None:
        f.ttm["ebit"] = f.ttm["pbt"] + (f.ttm.get("interest") or 0)
    f.ttm["ebitda"] = f.ttm.get("op")

    if qr is not None:
        qcols = [c for c in qr.columns if _MONTH_RE.match(str(c))]
        for key, labels in (("sales", ("Sales", "Revenue")), ("op", ("Operating Profit", "Financing Profit")),
                            ("np", ("Net Profit",)), ("opm", ("OPM %", "Financing Margin %")),
                            ("gnpa", ("Gross NPA %",)), ("nnpa", ("Net NPA %",))):
            r = _srow(qr, *labels)
            if r is not None:
                f.q[key] = r.reindex(qcols).astype(float)
    if sh is not None:
        scols = [c for c in sh.columns if _MONTH_RE.match(str(c))]
        for key, labels in (("promoters", ("Promoters",)), ("fii", ("FIIs",)), ("dii", ("DIIs",)),
                            ("public", ("Public",)), ("holders", ("No. of Shareholders",))):
            r = _srow(sh, *labels)
            if r is not None:
                f.shp[key] = r.reindex(scols).astype(float)
    return f


# --- US (yfinance) -----------------------------------------------------------

def _read_yf(sdir: Path, name: str) -> pd.DataFrame | None:
    p = sdir / f"{name}.csv"
    if not p.exists():
        return None
    try:
        df = pd.read_csv(p, index_col=0)
    except Exception:
        return None
    if df.empty:
        return None
    df.index = df.index.astype(str).str.strip()
    df = df[~df.index.duplicated(keep="first")]
    cols = []
    for c in df.columns:
        try:
            cols.append(pd.Timestamp(str(c)))
        except Exception:
            cols.append(None)
    keep = [i for i, c in enumerate(cols) if c is not None]
    df = df.iloc[:, keep]
    df.columns = [cols[i] for i in keep]
    df = df.apply(pd.to_numeric, errors="coerce")
    df = df.loc[:, df.notna().any(axis=0)]
    return df.reindex(sorted(df.columns), axis=1)


def _yrow(df: pd.DataFrame | None, *labels: str) -> pd.Series | None:
    if df is None:
        return None
    for lab in labels:
        if lab in df.index:
            return df.loc[lab].astype(float)
    return None


def load_us(symbol: str, sdir: Path) -> Fin | None:
    info_p = sdir / "company_info.json"
    if not info_p.exists():
        return None
    try:
        info = json.loads(info_p.read_text(encoding="utf-8")) or {}
    except Exception:
        info = {}
    f = Fin(symbol, "us")
    f.name = info.get("longName") or info.get("shortName") or symbol
    f.industry = info.get("industry") or info.get("sector") or ""
    f.sector = info.get("sector") or ""
    f.downloaded_at = info.get("downloaded_at") or ""
    f.mtime = info_p.stat().st_mtime
    ind = f"{info.get('industry') or ''} {info.get('sector') or ''}"
    f.is_bank = bool(re.search(r"\bBanks?\b", ind))
    dy = _f(info.get("dividendYield"))
    f.km = {
        "price": _f(info.get("regularMarketPrice") or info.get("currentPrice")),
        "mcap": (_f(info.get("marketCap")) or 0) / 1e6 or None,
        "pe": _f(info.get("trailingPE")),
        "bv": _f(info.get("bookValue")),
        # yfinance now reports dividendYield already in percent (0.31 = 0.31%).
        "dy": dy if dy is None or dy > 0.2 or dy == 0 else dy * 100,
        "roce": None,
        "roe": (_f(info.get("returnOnEquity")) or 0) * 100 or None,
        "shares": (_f(info.get("sharesOutstanding")) or 0) / 1e6 or None,
    }

    inc = _read_yf(sdir, "income_statement")
    bs = _read_yf(sdir, "balance_sheet")
    cf = _read_yf(sdir, "cash_flow")
    qi = _read_yf(sdir, "quarterly_income_statement")
    if inc is None:
        return f
    dates = list(inc.columns)
    periods = [d.strftime("%b %Y") for d in dates]
    f.periods = periods
    M = 1e6

    def ann(df, *labels, scale=M):
        r = _yrow(df, *labels)
        if r is None:
            return pd.Series(np.nan, index=periods, dtype=float)
        r = r.reindex(dates).astype(float) / scale
        r.index = periods
        return r

    A = f.a
    A["sales"] = ann(inc, "Total Revenue", "Operating Revenue")
    A["op"] = ann(inc, "Operating Income")
    A["ebitda"] = ann(inc, "EBITDA", "Normalized EBITDA")
    A["np"] = ann(inc, "Net Income Common Stockholders", "Net Income")
    A["eps"] = ann(inc, "Diluted EPS", "Basic EPS", scale=1)
    A["interest"] = ann(inc, "Interest Expense", "Interest Expense Non Operating")
    A["pbt"] = ann(inc, "Pretax Income")
    tax = ann(inc, "Tax Provision")
    A["tax_pct"] = (tax / A["pbt"] * 100).where(A["pbt"] > 0)
    A["dep"] = ann(inc, "Reconciled Depreciation", "Depreciation And Amortization In Income Statement")
    A["other_inc"] = ann(inc, "Other Income Expense", "Other Non Operating Income Expenses")
    cogs = ann(inc, "Cost Of Revenue", "Reconciled Cost Of Revenue")
    A["opm"] = (A["op"] / A["sales"] * 100).where(A["sales"] > 0)
    A["shares"] = ann(inc, "Diluted Average Shares", "Basic Average Shares")
    A["equity"] = ann(bs, "Stockholders Equity", "Common Stock Equity")
    A["borrowings"] = ann(bs, "Total Debt")
    A["deposits"] = ann(bs, "Deposits", "Total Deposits")
    A["total_assets"] = ann(bs, "Total Assets")
    A["fixed_assets"] = ann(bs, "Net PPE")
    A["cwip"] = ann(bs, "Construction In Progress")
    A["cash_inv"] = ann(bs, "Cash Cash Equivalents And Short Term Investments", "Cash And Cash Equivalents")
    recv = ann(bs, "Accounts Receivable", "Receivables")
    inv = ann(bs, "Inventory")
    pay = ann(bs, "Accounts Payable", "Payables")
    A["cfo"] = ann(cf, "Operating Cash Flow", "Cash Flow From Continuing Operating Activities")
    A["fcf"] = ann(cf, "Free Cash Flow")
    divs = ann(cf, "Cash Dividends Paid", "Common Stock Dividend Paid")
    A["payout"] = (-divs / A["np"] * 100).where(A["np"] > 0)
    A["cfo_ebitda"] = (A["cfo"] / A["ebitda"] * 100).where(A["ebitda"] > 0)
    A["debtor_days"] = (recv / A["sales"] * 365).where(A["sales"] > 0)
    base = cogs.where(cogs > 0, A["sales"])
    A["inventory_days"] = (inv / base * 365).where(base > 0)
    A["payable_days"] = (pay / base * 365).where(base > 0)
    A["ccc"] = A["debtor_days"].fillna(0) + A["inventory_days"].fillna(0) - A["payable_days"].fillna(0)
    A["ccc"] = A["ccc"].where(A["debtor_days"].notna())
    A["ebit"] = A["pbt"] + A["interest"].fillna(0)
    cap = A["equity"] + A["borrowings"].fillna(0)
    A["roce"] = (A["ebit"] / cap * 100).where(cap > 0)
    eq_avg = ((A["equity"] + A["equity"].shift(1)) / 2).fillna(A["equity"])
    A["roe"] = (A["np"] / eq_avg * 100).where(eq_avg > 0)
    ta_avg = ((A["total_assets"] + A["total_assets"].shift(1)) / 2).fillna(A["total_assets"])
    A["roa"] = (A["np"] / ta_avg * 100).where(ta_avg > 0)
    A["eq_cap"] = pd.Series(np.nan, index=periods, dtype=float)

    # TTM = last four quarters when all four are present, else the last year.
    def ttm_sum(*labels, scale=M):
        r = _yrow(qi, *labels)
        if r is not None:
            d = r.dropna()
            if len(d) >= 4:
                return float(d.iloc[-4:].sum()) / scale
        return None

    f.ttm = {
        "sales": ttm_sum("Total Revenue") or _last(A["sales"]),
        "op": ttm_sum("Operating Income") or _last(A["op"]),
        "ebitda": ttm_sum("EBITDA", "Normalized EBITDA") or _last(A["ebitda"]),
        "np": ttm_sum("Net Income Common Stockholders", "Net Income") or _last(A["np"]),
        "eps": ttm_sum("Diluted EPS", scale=1) or _last(A["eps"]),
        "interest": ttm_sum("Interest Expense") or _last(A["interest"]),
        "pbt": ttm_sum("Pretax Income") or _last(A["pbt"]),
        "other_inc": None,
    }
    if f.ttm.get("pbt") is not None:
        f.ttm["ebit"] = f.ttm["pbt"] + (f.ttm.get("interest") or 0)

    if qi is not None:
        qd = list(qi.columns)
        ql = [d.strftime("%b %Y") for d in qd]
        for key, labels in (("sales", ("Total Revenue",)), ("op", ("Operating Income",)),
                            ("np", ("Net Income Common Stockholders", "Net Income"))):
            r = _yrow(qi, *labels)
            if r is not None:
                r = r.reindex(qd).astype(float) / M
                r.index = ql
                f.q[key] = r
        if "op" in f.q and "sales" in f.q:
            f.q["opm"] = (f.q["op"] / f.q["sales"] * 100).where(f.q["sales"] > 0)
    return f


def load_fin(symbol: str, kind: str, fund_dir: Path) -> Fin | None:
    sdir = Path(fund_dir) / symbol.upper()
    return load_india(symbol.upper(), sdir) if kind == "india" else load_us(symbol.upper(), sdir)


# ---------------------------------------------------------------------------
# Sections
# ---------------------------------------------------------------------------

def _yoy_quarters(q: pd.Series | None, n: int = 4) -> list[tuple[str, float | None]]:
    if q is None:
        return []
    out = []
    vals = list(q.items())
    for i in range(max(4, len(vals) - n), len(vals)):
        lab, v = vals[i]
        prev = vals[i - 4][1] if i >= 4 else None
        v, prev = _f(v), _f(prev)
        g = (v / prev - 1) * 100 if v is not None and prev is not None and prev > 0 else None
        out.append((lab, g))
    return out


def growth(f: Fin) -> dict:
    sales, npf = f.s("sales"), f.s("np")
    # Banks: Screener's "Financing Profit" is after provisions and often
    # negative, so pre-tax profit stands in for operating profit.
    op = f.s("pbt") if f.is_bank else f.s("op")
    if sales is None or npf is None:
        return _na("growth", "No profit & loss history.")
    c = {}
    for name, s in (("s", sales), ("o", op), ("p", npf)):
        for y in (3, 5, 10):
            c[f"{name}{y}"] = _cagr(s, y)

    def trend(c3, c5, c10):
        ref = c5 if c5 is not None else c10
        if c3 is None or ref is None:
            return None
        if c3 - ref > 3:
            return "Accelerating"
        if c3 - ref < -3:
            return "Slowing"
        return "Steady"

    st = trend(c["s3"], c["s5"], c["s10"])
    pt = trend(c["p3"], c["p5"], c["p10"])

    g = sales.pct_change(fill_method=None).iloc[-10:].dropna()
    pos_years = int((g > 0).sum())
    n_years = int(len(g))

    rev = "Revenue" if f.is_bank else "Sales"
    rows = [
        [f"{rev} CAGR 3y / 5y / 10y", f"{_p(c['s3'], 0)} / {_p(c['s5'], 0)} / {_p(c['s10'], 0)}"],
        [("Pre-tax profit" if f.is_bank else "Operating profit") + " CAGR 3y / 5y / 10y",
         f"{_p(c['o3'], 0)} / {_p(c['o5'], 0)} / {_p(c['o10'], 0)}"],
        ["Net profit CAGR 3y / 5y / 10y", f"{_p(c['p3'], 0)} / {_p(c['p5'], 0)} / {_p(c['p10'], 0)}"],
        [f"{rev} trend", st or "-"],
        ["Profit trend", pt or "-"],
        [f"Years {rev.lower()} grew", f"{pos_years} of {n_years}" if n_years else "-"],
    ]
    ts, tn = f.ttm.get("sales"), f.ttm.get("np")
    ls, ln = _last(sales), _last(npf)
    if ts and ls and ls > 0:
        rows.append([f"TTM {rev.lower()} vs last FY", _p((ts / ls - 1) * 100, 0, sign=True)])
    if tn is not None and ln and ln > 0:
        rows.append(["TTM profit vs last FY", _p((tn / ln - 1) * 100, 0, sign=True)])

    qs = _yoy_quarters(f.q.get("sales"))
    qp = _yoy_quarters(f.q.get("np"))
    recent = None
    if qs:
        rows.append([f"{rev} YoY, last 4 qtrs", ", ".join(_p(v, 0) for _, v in qs)])
        vals = [v for _, v in qs if v is not None]
        recent = float(np.mean(vals)) if vals else None
    if qp:
        rows.append(["Profit YoY, last 4 qtrs", ", ".join(_p(v, 0) for _, v in qp)])
    momentum = None
    ref3 = c["s3"]
    if recent is not None and ref3 is not None:
        diff = recent - ref3
        momentum = "ahead of" if diff > 3 else ("behind" if diff < -3 else "in line with")
        rows.append(["Recent quarters vs 3y CAGR", f"{_p(recent, 0)} vs {_p(ref3, 0)} ({momentum})"])

    # Seasonality: share of annual sales by quarter-end month over ~3 years.
    qsales = f.q.get("sales")
    if qsales is not None and len(qsales.dropna()) >= 8:
        d = qsales.dropna().iloc[-12:]
        by_m: dict[str, list] = {}
        for lab, v in d.items():
            by_m.setdefault(str(lab)[:3], []).append(v)
        if len(by_m) == 4:
            tot = sum(np.mean(v) for v in by_m.values())
            if tot > 0:
                shares = {m: np.mean(v) / tot * 100 for m, v in by_m.items()}
                top = max(shares, key=shares.get)
                low = min(shares, key=shares.get)
                if shares[top] - shares[low] >= 8:
                    rows.append(["Seasonality", f"{top} qtr strongest ({shares[top]:.0f}%), {low} weakest ({shares[low]:.0f}%)"])
                else:
                    rows.append(["Seasonality", "Little seasonality"])

    s_base = c["s5"] if c["s5"] is not None else c["s3"]
    p_base = c["p5"] if c["p5"] is not None else c["p3"]
    trend_pts = {"Accelerating": 100, "Steady": 60, "Slowing": 25, None: None}
    score = _blend([
        (_lin(s_base, 0, 20), 0.35),
        (_lin(p_base, 0, 25), 0.35),
        (_lin(pos_years / n_years if n_years else None, 0.5, 1.0), 0.15),
        (_blend([(trend_pts[st], 1), (trend_pts[pt], 1)]), 0.15),
    ])
    if s_base is None and p_base is None:
        why = "Less than 3 years of results."
    else:
        span = "5" if c["s5"] is not None else "3"
        why = f"{rev} {_p(s_base, 0)} and profit {_p(p_base, 0)} a year over {span} years"
        if st:
            why += f"; {rev.lower()} growth is {st.lower()}"
        if momentum and momentum != "in line with":
            why += f", recent quarters {momentum} trend"
        why += "."
    return _section("growth", score, why, rows,
                    [_spark(rev, sales, f.unit), _spark("Net profit", npf, f.unit)],
                    is_bank=f.is_bank,
                    metrics={"sales_cagr3": c["s3"], "sales_cagr5": c["s5"], "profit_cagr3": c["p3"],
                             "profit_cagr5": c["p5"], "sales_trend": st, "profit_trend": pt})


def profitability(f: Fin) -> dict:
    opm, roe, roce, roa = f.s("opm"), f.s("roe"), f.s("roce"), f.s("roa")
    if opm is None and roe is None and roce is None:
        return _na("profitability", "No margin or return history.")
    rows = []
    if f.is_bank:
        roe_now = f.km.get("roe") if f.km.get("roe") is not None else _last(roe)
        roe5, roe10 = _mean(roe, 5), _mean(roe, 10)
        roa5 = _mean(roa, 5)
        rev, npb = f.s("sales"), f.s("np")
        nm = (npb / rev * 100).where(rev > 0) if rev is not None and npb is not None else None
        d = roe.iloc[-10:].dropna() if roe is not None else pd.Series(dtype=float)
        good_years = int((d >= 12).sum())
        rows += [
            ["ROE now / 5y avg / 10y avg", f"{_p(roe_now)} / {_p(roe5)} / {_p(roe10)}"],
            ["ROA 5y avg", _p(roa5, 2)],
            ["Years ROE ≥ 12%", f"{good_years} of {len(d)}" if len(d) else "-"],
            ["Net margin now / 5y avg", f"{_p(_last(nm), 1)} / {_p(_mean(nm, 5), 1)}"],
        ]
        score = _blend([
            (_lin(roe5, 8, 18), 0.5),
            (_lin(roa5, 0.5, 2.0), 0.3),
            (_lin(good_years / len(d) if len(d) else None, 0.3, 1.0), 0.2),
        ])
        n5 = len(roe.iloc[-5:].dropna()) if roe is not None else 0
        why = (f"ROE has averaged {_p(roe5, 0)} over {n5} years with ROA of {_p(roa5, 1)}"
               + (f", and stayed at 12%+ in {good_years} of {len(d)} years." if len(d) else "."))
        return _section("profitability", score, why, rows,
                        [_spark("ROE %", roe, "%"), _spark("ROA %", roa, "%")], is_bank=True,
                        metrics={"roe5": roe5, "roce5": None})

    roce_now = f.km.get("roce") if f.km.get("roce") is not None else _last(roce)
    roe_now = f.km.get("roe") if f.km.get("roe") is not None else _last(roe)
    roce5, roce10 = _mean(roce, 5), _mean(roce, 10)
    roe5 = _mean(roe, 5)
    opm5, opm10 = _mean(opm, 5), _mean(opm, 10)
    d = roce.iloc[-10:].dropna() if roce is not None else pd.Series(dtype=float)
    good_years = int((d >= 15).sum())
    opm_std = _f(opm.iloc[-10:].dropna().std()) if opm is not None and len(opm.dropna()) >= 3 else None
    opm_now = _last(opm)
    rows += [
        ["ROCE now / 5y avg / 10y avg", f"{_p(roce_now)} / {_p(roce5)} / {_p(roce10)}"],
        ["Years ROCE ≥ 15%", f"{good_years} of {len(d)}" if len(d) else "-"],
        ["ROE now / 5y avg", f"{_p(roe_now)} / {_p(roe5)}"],
        ["OPM now / 5y avg / 10y avg", f"{_p(opm_now, 0)} / {_p(opm5, 0)} / {_p(opm10, 0)}"],
        ["OPM swing (std dev, 10y)", _x(opm_std, 1, " pts")],
    ]
    margin_trend = None
    if opm_now is not None and opm5 is not None:
        diff = opm_now - opm5
        margin_trend = "expanding" if diff > 1.5 else ("shrinking" if diff < -1.5 else "stable")
        rows.append(["Margin trend", margin_trend])
    score = _blend([
        (_lin(roce5, 8, 25), 0.45),
        (_lin(good_years / len(d) if len(d) else None, 0.3, 1.0), 0.25),
        (_lin(roe5, 8, 22), 0.15),
        (_lin(-(opm_std if opm_std is not None else 99), -10, -2) if opm_std is not None else None, 0.15),
    ])
    edge = ""
    if len(d) >= 5 and good_years >= 0.8 * len(d) and (roce5 or 0) >= 18:
        edge = " Consistently high returns point to pricing power."
    n5 = len(roce.iloc[-5:].dropna()) if roce is not None else 0
    why = (f"ROCE has averaged {_p(roce5, 0)} over {n5} years"
           + (f" and was 15%+ in {good_years} of {len(d)} years" if len(d) else "")
           + (f"; margins are {margin_trend}" if margin_trend else "") + "." + edge)
    return _section("profitability", score, why, rows,
                    [_spark("ROCE %", roce, "%"), _spark("OPM %", opm, "%"), _spark("ROE %", roe, "%")],
                    metrics={"roce5": roce5, "roe5": roe5})


def quality(f: Fin) -> dict:
    if f.is_bank:
        g, n = f.q.get("gnpa"), f.q.get("nnpa")
        if g is None or g.dropna().empty:
            return _na("quality", "Cash flow isn't meaningful for lenders, and the saved data has no NPA figures for this one.", is_bank=True)
        gd, nd = g.dropna(), (n.dropna() if n is not None else pd.Series(dtype=float))
        g_now, n_now = _f(gd.iloc[-1]), (_f(nd.iloc[-1]) if len(nd) else None)
        g_then = _f(gd.iloc[-5]) if len(gd) >= 5 else None
        n_then = _f(nd.iloc[-5]) if len(nd) >= 5 else None
        rows = [
            ["Gross NPA now / 4 qtrs ago", f"{_p(g_now, 2)} / {_p(g_then, 2)}"],
            ["Net NPA now / 4 qtrs ago", f"{_p(n_now, 2)} / {_p(n_then, 2)}"],
        ]
        score = _blend([(_lin(-g_now, -6, -1), 0.5), (_lin(-(n_now if n_now is not None else 99), -3, -0.3) if n_now is not None else None, 0.5)])
        if g_then is not None and g_now > g_then + 0.3:
            score = max(0.0, (score or 0) - 15)
            trend = "rising"
        elif g_then is not None and g_now < g_then - 0.3:
            trend = "falling"
        else:
            trend = "stable"
        why = f"Gross NPA {_p(g_now, 2)} and net NPA {_p(n_now, 2)}, {trend} over 4 quarters."
        return _section("quality", score, why, rows, [_spark("Gross NPA %", g, "%"), _spark("Net NPA %", n, "%")],
                        is_bank=True)

    cfo, npf, fcf = f.s("cfo"), f.s("np"), f.s("fcf")
    if cfo is None or npf is None:
        return _na("quality", "No cash flow history.")
    both = pd.concat([cfo, npf], axis=1, keys=["cfo", "np"]).dropna()

    def conv(n):
        d = both.iloc[-n:]
        if len(d) < min(3, n) or d["np"].sum() <= 0:
            return None, None, None
        return d["cfo"].sum() / d["np"].sum(), d["cfo"].sum(), d["np"].sum()

    c5, cfo5, np5 = conv(5)
    c10, cfo10, np10 = conv(10)
    fcf5 = _f(fcf.iloc[-5:].dropna().sum()) if fcf is not None and len(fcf.iloc[-5:].dropna()) else None
    ce = f.s("cfo_ebitda")
    last5 = both.iloc[-5:]
    bad_years = int(((last5["np"] > 0) & (last5["cfo"] <= 0)).sum())
    rows = [
        [f"CFO / net profit, {min(len(both), 5)}y", _x(c5, 2, "x")],
        ["CFO / net profit, 10y", _x(c10, 2, "x")],
        [f"Cumulative CFO vs profit, 5y ({f.unit})", f"{_x(cfo5, 0)} vs {_x(np5, 0)}"],
        [f"Free cash flow, 5y total ({f.unit})", _x(fcf5, 0)],
        ["CFO / EBITDA latest / 5y avg", f"{_p(_last(ce), 0)} / {_p(_mean(ce, 5), 0)}"],
        ["Years profit but no cash (5y)", str(bad_years)],
    ]
    reasons = []
    dd, idays = f.s("debtor_days"), f.s("inventory_days")
    for lab, s in (("Debtor days", dd), ("Inventory days", idays)):
        a, b = _ago(s, 5), _last(s)
        if a is not None and b is not None:
            rows.append([f"{lab} 5y ago → now", f"{a:.0f} → {b:.0f}"])
            if a > 0 and b / a >= 1.2 and b - a >= 10:
                reasons.append(f"{lab.lower()} up from {a:.0f} to {b:.0f}")
    score = _blend([
        (_lin(c5 if c5 is not None else c10, 0.5, 1.0), 0.6),
        (_lin((fcf5 / np5) if fcf5 is not None and np5 else None, 0.0, 0.8), 0.2),
        (max(0.0, 100 - 33 * bad_years), 0.2),
    ])
    base = c5 if c5 is not None else c10
    if base is None:
        why = "Not enough years of cash flow, or the company made losses."
    elif base >= 0.9:
        why = f"Profits convert to cash well: {base:.2f}x of net profit came in as operating cash over {min(len(both), 5)} years."
    elif base >= 0.7:
        why = f"Cash conversion is fair at {base:.2f}x of profit."
    else:
        why = f"Only {base:.2f}x of reported profit turned into operating cash."
    if reasons and (base is not None and base < 0.9):
        why += " Likely cause: " + "; ".join(reasons) + "."
    return _section("quality", score, why, rows,
                    [_spark("CFO", cfo, f.unit), _spark("Net profit", npf, f.unit), _spark("FCF", fcf, f.unit)])


def balance(f: Fin) -> dict:
    eq, debt, ta = f.s("equity"), f.a.get("borrowings"), f.s("total_assets")
    if eq is None:
        return _na("balance", "No balance sheet history.", is_bank=f.is_bank)
    if f.is_bank:
        dep = f.s("deposits")
        ea = (eq / ta * 100) if ta is not None else None
        ea_now = _last(ea)
        dep5 = _cagr(dep, 5) if dep is not None else None
        bd = _f(_last(debt) / _last(dep)) if dep is not None and _last(debt) is not None and _last(dep) else None
        rows = [
            ["Equity / total assets", _p(ea_now, 1)],
            ["Equity / assets 5y ago", _p(_ago(ea, 5), 1)],
            ["Deposit CAGR 5y", _p(dep5, 0)],
            ["Borrowings / deposits", _x(bd, 2, "x")],
            [f"Net worth ({f.unit})", _x(_last(eq), 0)],
        ]
        lo, hi = (6, 14) if f.kind == "india" else (5, 11)
        score = _blend([(_lin(ea_now, lo, hi), 0.6), (_lin(dep5, 5, 18), 0.4)])
        why = f"Equity is {_p(ea_now, 1)} of assets" + (f" and deposits grew {_p(dep5, 0)} a year over 5 years." if dep5 is not None else ".")
        return _section("balance", score, why, rows, [_spark("Equity / assets %", ea, "%"), _spark("Deposits", dep, f.unit)],
                        is_bank=True, metrics={"de": None})

    debt = debt.fillna(0) if debt is not None else pd.Series(0.0, index=eq.index)
    de = (debt / eq).where(eq > 0)
    de_now, de5 = _last(de), _ago(de, 5)
    ebit = f.s("ebit")
    intr = f.a.get("interest")
    icr = (ebit / intr).where(intr > 0) if ebit is not None and intr is not None else None
    t_ebit, t_int = f.ttm.get("ebit"), f.ttm.get("interest")
    icr_now = (t_ebit / t_int) if t_ebit is not None and t_int else _last(icr)
    icr_min5 = _f(icr.iloc[-5:].min()) if icr is not None and len(icr.iloc[-5:].dropna()) else None
    cash = f.s("cash_inv")
    debt_now = _last(debt) or 0.0
    cash_now = _last(cash) or 0.0
    cover = (cash_now / debt_now) if debt_now > 0 else None
    ebitda = f.ttm.get("ebitda") or _last(f.s("ebitda"))
    d_ebitda = (debt_now / ebitda) if ebitda and ebitda > 0 else None
    sales = f.s("sales")
    debt_c5 = _cagr(debt.where(debt > 0), 5)
    sales_c5 = _cagr(sales, 5)
    ta_now = _last(ta) or 0.0
    debt_free = debt_now <= 0.01 * ta_now if ta_now else debt_now == 0
    rows = [
        ["Debt / equity now / 5y ago", f"{_x(de_now, 2)} / {_x(de5, 2)}"],
        ["Interest coverage (EBIT / interest)", _x(icr_now, 1, "x") if not debt_free else "Debt free"],
        ["Lowest coverage, 5y", _x(icr_min5, 1, "x")],
        [f"Borrowings ({f.unit})", _x(debt_now, 0)],
        [f"{f.cash_label} ({f.unit})", _x(cash_now, 0)],
        [f"{f.cash_label} / borrowings", _x(cover, 2, "x") if cover is not None else ("-" if not debt_free else "No debt")],
        ["Debt / EBITDA", _x(d_ebitda, 1, "x")],
        ["Debt CAGR vs sales CAGR, 5y", f"{_p(debt_c5, 0)} vs {_p(sales_c5, 0)}"],
    ]
    if debt_free:
        score = 95.0
        why = "Practically debt free, so downturns and rate rises barely touch it."
    else:
        score = _blend([
            (_lin(-(de_now if de_now is not None else 9), -1.5, -0.1), 0.4),
            (_lin(icr_now, 1.5, 10), 0.35),
            (_lin(cover, 0, 1.5), 0.25),
        ])
        bits = [f"Debt/equity {_x(de_now, 2)}"]
        if icr_now is not None:
            bits.append(f"interest covered {icr_now:.1f}x")
        if cover is not None:
            bits.append(f"{f.cash_label.lower()} cover {cover:.0%} of borrowings")
        why = ", ".join(bits) + "."
        if debt_c5 is not None and sales_c5 is not None and debt_c5 > sales_c5 + 10:
            why += " Debt is growing much faster than sales."
    note = "Screener folds cash into Other Assets, so Investments stand in for cash." if f.kind == "india" else ""
    return _section("balance", score, why, rows,
                    [_spark("Debt / equity", de, "x"), _spark("Borrowings", debt.where(debt > 0) if debt is not None else None, f.unit)],
                    note=note, metrics={"de": de_now})


def working(f: Fin) -> dict:
    if f.is_bank:
        return _na("working", "Not meaningful for lenders.", is_bank=True)
    dd, idays, pdays, ccc, wcd = (f.s(k) for k in ("debtor_days", "inventory_days", "payable_days", "ccc", "wc_days"))
    sales, ta, fa = f.s("sales"), f.s("total_assets"), f.s("fixed_assets")
    at = (sales / ta).where(ta > 0) if sales is not None and ta is not None else None
    fat = (sales / fa).where(fa > 0) if sales is not None and fa is not None else None
    if all(s is None for s in (dd, idays, ccc, at)):
        return _na("working", "No working capital data.")
    rows = []
    for lab, s in (("Debtor days", dd), ("Inventory days", idays), ("Payable days", pdays),
                   ("Cash conversion cycle", ccc), ("Working capital days", wcd)):
        if s is not None:
            rows.append([f"{lab} now / 5y avg", f"{_x(_last(s), 0)} / {_x(_mean(s, 5), 0)}"])
    rows.append(["Asset turnover now / 5y avg", f"{_x(_last(at), 2, 'x')} / {_x(_mean(at, 5), 2, 'x')}"])
    rows.append(["Fixed asset turnover", _x(_last(fat), 2, "x")])
    ccc_now, ccc5 = _last(ccc), _mean(ccc, 5)
    at_now = _last(at)
    trend = None
    if ccc_now is not None and ccc5 is not None:
        diff = ccc_now - ccc5
        trend = "faster" if diff < -10 else ("slower" if diff > 10 else "close to")
    score = _blend([
        (_lin(-(ccc_now - ccc5), -30, 15) if ccc_now is not None and ccc5 is not None else None, 0.4),
        (_lin(-ccc_now, -150, 0) if ccc_now is not None else None, 0.3),
        (_lin(at_now, 0.4, 1.5), 0.3),
    ])
    why = ""
    if ccc_now is not None:
        why = f"Cash cycles through the business in {ccc_now:.0f} days"
        if trend and ccc5 is not None:
            why += (f", close to its 5y average of {ccc5:.0f}" if trend == "close to"
                    else f", {trend} than its 5y average of {ccc5:.0f}")
        why += "."
    if at_now is not None:
        why += f" Each rupee of assets brings in {at_now:.2f} of sales." if f.kind == "india" else f" Each dollar of assets brings in {at_now:.2f} of sales."
    return _section("working", score, why.strip(), rows,
                    [_spark("Cash conversion cycle", ccc, "days"), _spark("Debtor days", dd, "days"),
                     _spark("Inventory days", idays, "days")])


def _band(vals: list[float]) -> dict | None:
    v = [x for x in vals if x is not None and x > 0 and not math.isnan(x)]
    if len(v) < 3:
        return None
    return {"min": float(np.min(v)), "median": float(np.median(v)), "max": float(np.max(v)), "n": len(v)}


def _pctile(now, vals) -> float | None:
    v = [x for x in vals if x is not None and x > 0]
    if now is None or len(v) < 3:
        return None
    return float(sum(1 for x in v if x <= now) / len(v) * 100)


def valuation(f: Fin, close: pd.Series | None = None, peers: dict | None = None) -> dict:
    price = _f(close.iloc[-1]) if close is not None and len(close) else f.km.get("price")
    price_date = str(close.index[-1].date()) if close is not None and len(close) else ""
    if not price:
        return _na("valuation", "No price available.", is_bank=f.is_bank)
    A = f.a
    # Current share count: Screener's mcap / price (crore shares); yfinance shares (M).
    shares = None
    if f.kind == "india" and f.km.get("mcap") and f.km.get("price"):
        shares = f.km["mcap"] / f.km["price"]
    elif f.kind == "us":
        shares = f.km.get("shares") or _last(f.s("shares"))
    if not shares:
        shares = _last(f.s("shares"))
    eps_ttm = f.ttm.get("eps") if f.ttm.get("eps") is not None else _last(f.s("eps"))
    np_ttm = f.ttm.get("np") if f.ttm.get("np") is not None else _last(f.s("np"))
    if (eps_ttm is None) and np_ttm is not None and shares:
        eps_ttm = np_ttm / shares
    eq_now = _last(f.s("equity"))
    bvps = (eq_now / shares) if eq_now and shares else None
    mcap = price * shares if shares else None
    debt_now = _last(A.get("borrowings")) or 0.0
    cash_now = _last(A.get("cash_inv")) or 0.0
    ebitda = f.ttm.get("ebitda") if f.ttm.get("ebitda") is not None else _last(f.s("ebitda"))
    ev = (mcap + debt_now - cash_now) if mcap is not None and not f.is_bank else None

    pe = price / eps_ttm if eps_ttm and eps_ttm > 0 else None
    pb = price / bvps if bvps and bvps > 0 else None
    ev_e = ev / ebitda if ev is not None and ebitda and ebitda > 0 else None
    g_eps = _cagr(f.s("eps"), 5) or _cagr(f.s("np"), 5) or _cagr(f.s("eps"), 3) or _cagr(f.s("np"), 3)
    peg = pe / g_eps if pe and g_eps and g_eps > 0 else None
    dy = f.km.get("dy")
    if dy is not None and f.kind == "india" and f.km.get("price"):
        dy = dy * f.km["price"] / price
    ey = 100 / pe if pe else None

    # Historical bands from year-end prices.
    pe_h, pb_h, ev_h = [], [], []
    for lab in f.periods:
        p = _year_end_price(close, lab)
        if not p:
            pe_h.append(None); pb_h.append(None); ev_h.append(None)
            continue
        e = _f(A["eps"].get(lab)) if "eps" in A else None
        sh = _f(A["shares"].get(lab)) if "shares" in A else None
        eq = _f(A["equity"].get(lab)) if "equity" in A else None
        pe_h.append(p / e if e and e > 0 else None)
        pb_h.append(p / (eq / sh) if eq and sh and eq > 0 else None)
        if not f.is_bank and sh:
            d = _f(A["borrowings"].get(lab)) or 0.0
            cs = _f(A["cash_inv"].get(lab)) or 0.0
            eb = _f(A["ebitda"].get(lab)) if "ebitda" in A else None
            ev_h.append((p * sh + d - cs) / eb if eb and eb > 0 else None)
        else:
            ev_h.append(None)
    pe_hist = pd.Series(pe_h, index=f.periods, dtype=float) if f.periods else None
    bands = {
        "pe5": _band(pe_h[-5:]), "pe10": _band(pe_h[-10:]),
        "pb5": _band(pb_h[-5:]), "pb10": _band(pb_h[-10:]),
        "ev5": _band(ev_h[-5:]), "ev10": _band(ev_h[-10:]),
    }

    def band_txt(b):
        return "-" if not b else f"{b['min']:.1f} / {b['median']:.1f} / {b['max']:.1f}"

    pk, pnow, pb10 = ("P/B", pb, bands["pb10"] or bands["pb5"]) if f.is_bank else ("P/E", pe, bands["pe10"] or bands["pe5"])
    hist_vals = (pb_h if f.is_bank else pe_h)[-10:]
    pct = _pctile(pnow, hist_vals)
    rows = [
        ["Price" + (f" ({price_date})" if price_date else ""), f"{f.cur}{price:,.2f}"],
        [f"Market cap ({f.unit})", _x(mcap, 0)],
        ["P/E (TTM)", _x(pe, 1) if pe else "Loss-making"],
    ]
    if bands["pe10"]:
        rows.append([f"P/E band {bands['pe10']['n']}y (min / median / max)", band_txt(bands["pe10"])])
    rows.append(["P/B", _x(pb, 2)])
    if bands["pb10"]:
        rows.append([f"P/B band {bands['pb10']['n']}y", band_txt(bands["pb10"])])
    if not f.is_bank:
        rows.append(["EV/EBITDA", _x(ev_e, 1)])
        if bands["ev10"]:
            rows.append([f"EV/EBITDA band {bands['ev10']['n']}y", band_txt(bands["ev10"])])
    if close is None or len(close) < 250:
        rows.append(["ℹ", "Own-history bands need a few years of saved candles; download candles to add them."])
    rows += [
        ["PEG (P/E ÷ 5y EPS CAGR)", _x(peg, 2)],
        ["Earnings yield", _p(ey, 1)],
        ["Dividend yield", _p(dy, 2)],
    ]
    if pct is not None:
        rows.append([f"{pk} percentile in own 10y history", f"{pct:.0f}th"])

    peer_rel = None
    if peers and peers.get("n", 0) >= 3:
        pm = peers.get("pb" if f.is_bank else "pe")
        rows.append([f"Peer median P/E ({peers['n']} in {peers.get('industry') or 'industry'})", _x(peers.get("pe"), 1)])
        rows.append(["Peer median P/B", _x(peers.get("pb"), 2)])
        if not f.is_bank:
            rows.append(["Peer median EV/EBITDA", _x(peers.get("ev_ebitda"), 1)])
        rows.append(["Peer median ROCE 5y" if not f.is_bank else "Peer median ROE 5y",
                     _p(peers.get("roe5") if f.is_bank else peers.get("roce5"), 0)])
        if pm and pnow:
            peer_rel = pnow / pm

    hist_rel = pnow / pb10["median"] if pnow and pb10 else None
    if not f.is_bank and not pe:
        label, score = "Loss-making", 15.0
        why = "No earnings, so P/E-based valuation doesn't apply."
    elif pnow is None:
        label, score = "Unknown", None
        why = "Not enough data to value."
    else:
        cheap = (hist_rel is not None and hist_rel <= 0.85 and (peer_rel is None or peer_rel <= 1.0)) or \
                (hist_rel is None and peer_rel is not None and peer_rel <= 0.75)
        rich = (hist_rel is not None and hist_rel >= 1.3) or (pct is not None and pct >= 85) or \
               (hist_rel is None and peer_rel is not None and peer_rel >= 1.5)
        if rich and peg is not None and peg < 1.2 and not f.is_bank:
            rich = False   # high multiple but growth pays for it
        label = "Cheap" if cheap else ("Priced for perfection" if rich else "Fair")
        score = _blend([
            (100 - _lin(hist_rel, 0.7, 1.5) if hist_rel is not None else None, 0.5),
            (100 - _lin(peer_rel, 0.6, 1.6) if peer_rel is not None else None, 0.25),
            ((100 - _lin(peg, 0.8, 3.0)) if peg is not None and not f.is_bank else None, 0.25),
        ])
        if score is None:
            score = 50.0
        parts = [f"{pk} {pnow:.1f}"]
        if pb10:
            parts.append(f"vs own 10y median {pb10['median']:.1f}")
        if peer_rel is not None and peers:
            parts.append(f"peer median {(peers.get('pb') if f.is_bank else peers.get('pe')) or 0:.1f}")
        if peg is not None and not f.is_bank:
            parts.append(f"PEG {peg:.2f}")
        why = f"{label}: " + ", ".join(parts) + "."
    # Make the verdict follow the label.
    sec = _section("valuation", score, why, rows, [_spark("P/E at year end", pe_hist, "x")], is_bank=f.is_bank)
    if label == "Cheap":
        sec["verdict"] = STRONG
    elif label == "Fair":
        sec["verdict"] = OK
    elif label in ("Priced for perfection", "Loss-making"):
        sec["verdict"] = WEAK
    if score is not None:
        if label == "Cheap":
            score = max(score, 65.0)
        elif label == "Fair":
            score = min(max(score, 40.0), 64.0)
        elif label == "Priced for perfection":
            score = min(score, 39.0)
        sec["score"] = round(score)
    sec["label"] = label
    sec["metrics"] = {"price": price, "mcap": mcap, "pe": pe, "pb": pb, "ev_ebitda": ev_e, "peg": peg,
                      "dy": dy, "pct": pct}
    sec["bands"] = bands

    # DCF inputs (the page lets you edit them and recomputes instantly).
    fcf = f.s("fcf")
    fcf3 = _f(fcf.iloc[-3:].dropna().mean()) if fcf is not None and len(fcf.iloc[-3:].dropna()) else None
    if f.is_bank or fcf3 is None or fcf3 <= 0:
        base, base_label = (np_ttm, "TTM net profit") if np_ttm and np_ttm > 0 else (None, "")
    else:
        base, base_label = fcf3, "3y average free cash flow"
    g_def = _cagr(f.s("np"), 5) or _cagr(f.s("np"), 3) or _cagr(f.s("sales"), 5) or 8.0
    sec["dcf"] = {
        "base": base, "base_label": base_label, "unit": f.unit, "cur": f.cur,
        "growth": round(max(3.0, min(15.0 if f.is_bank else 20.0, g_def)), 1),
        "discount": 12.0 if f.kind == "india" else 9.0,
        "terminal": 5.0 if f.kind == "india" else 3.0,
        "years": 10,
        "net_cash": 0.0 if f.is_bank else (cash_now - debt_now),
        "shares": shares, "price": price,
    }
    return sec


def red_flags(f: Fin) -> dict:
    flags: list[str] = []
    passed: list[str] = []
    A = f.a
    sales, npf, cfo = f.s("sales"), f.s("np"), f.s("cfo")
    if sales is None and npf is None:
        return _na("redflags", "No financial history.", is_bank=f.is_bank)

    # 1. CWIP piling up without revenue.
    cwip, fa = f.s("cwip"), f.s("fixed_assets")
    if not f.is_bank and cwip is not None and fa is not None and len(cwip.dropna()) >= 3:
        c0, c1, c2 = _ago(cwip, 2), _ago(cwip, 1), _last(cwip)
        fa_now = _last(fa)
        s_g2 = ((_last(sales) / _ago(sales, 2)) - 1) * 100 if sales is not None and _ago(sales, 2) else None
        if None not in (c0, c1, c2) and fa_now and c2 / fa_now > 0.3 and c2 > c1 > c0 and (s_g2 is None or s_g2 < 10):
            flags.append(f"CWIP is {c2 / fa_now:.0%} of fixed assets and still rising while sales grew {_p(s_g2, 0)} in 2 years")
        else:
            passed.append("No CWIP pile-up")

    # 2. Equity dilution.
    sh = f.s("shares")
    if sh is not None and len(sh.dropna()) >= 4:
        a, b = _ago(sh, 3), _last(sh)
        if a and b:
            g = (b / a - 1) * 100
            if g >= 10:
                flags.append(f"Share count up {g:.0f}% in 3 years (dilution, or a merger)")
            else:
                passed.append("No meaningful dilution")

    # 3. Profit without cash.
    if not f.is_bank and cfo is not None and npf is not None:
        both = pd.concat([cfo, npf], axis=1, keys=["cfo", "np"]).dropna().iloc[-5:]
        bad = int(((both["np"] > 0) & (both["cfo"] <= 0)).sum())
        gap = both["np"].sum() - both["cfo"].sum()
        if bad >= 2:
            flags.append(f"Reported a profit but negative operating cash in {bad} of the last 5 years")
        elif len(both) >= 3 and both["np"].sum() > 0 and both["cfo"].sum() / both["np"].sum() < 0.6:
            flags.append(f"Only {both['cfo'].sum() / both['np'].sum():.0%} of 5y profit showed up as operating cash (gap {gap:,.0f} {f.unit})")
        else:
            passed.append("Profits backed by cash")

    # 4. Promoter selling.
    prom = f.shp.get("promoters")
    if prom is not None and len(prom.dropna()) >= 5:
        p = prom.dropna()
        chg = p.iloc[-1] - p.iloc[-5]
        if chg <= -3:
            flags.append(f"Promoters cut their stake by {abs(chg):.1f} pts in 4 quarters ({p.iloc[-5]:.1f}% → {p.iloc[-1]:.1f}%)")
        else:
            passed.append("Promoter holding steady")

    # 5. Receivables stretching.
    dd = f.s("debtor_days")
    if not f.is_bank and dd is not None and len(dd.dropna()) >= 4:
        a, b = _ago(dd, 3), _last(dd)
        if a and b and b / a >= 1.3 and b > 60:
            flags.append(f"Debtor days jumped from {a:.0f} to {b:.0f} in 3 years")
        else:
            passed.append("Receivables under control")

    # 6. Tax rate oddities.
    tax = f.s("tax_pct")
    pbt_last = _last(f.s("pbt"))
    if tax is not None and pbt_last and pbt_last > 0:
        t = _last(tax)
        if t is not None and (t < 10 or t > 45):
            flags.append(f"Unusual tax rate of {t:.0f}% last year")
        else:
            passed.append("Normal tax rate")

    # 7. Other income propping profit.
    oi = f.ttm.get("other_inc") if f.ttm.get("other_inc") is not None else _last(f.s("other_inc"))
    pbt_t = f.ttm.get("pbt") if f.ttm.get("pbt") is not None else pbt_last
    if not f.is_bank and oi is not None and pbt_t and pbt_t > 0:
        share = oi / pbt_t * 100
        if share >= 25:
            flags.append(f"Other income is {share:.0f}% of pre-tax profit")
        else:
            passed.append("Profit not reliant on other income")

    # 8. Debt racing ahead of sales.
    debt = f.s("borrowings")
    if not f.is_bank and debt is not None and sales is not None and len(debt.dropna()) >= 4:
        d0, d1, s0, s1 = _ago(debt, 3), _last(debt), _ago(sales, 3), _last(sales)
        if d0 and d1 and s0 and s1 and d0 > 0 and d1 / d0 >= 2 and s1 / s0 < 1.5:
            flags.append(f"Borrowings doubled in 3 years ({d0:,.0f} → {d1:,.0f}) while sales grew {(s1 / s0 - 1):.0%}")

    # 9. Losses.
    if npf is not None and _last(npf) is not None and _last(npf) < 0:
        flags.append("Loss in the last financial year")

    # 10. Banks: rising bad loans.
    if f.is_bank:
        n = f.q.get("nnpa")
        if n is not None and len(n.dropna()) >= 5:
            d = n.dropna()
            if d.iloc[-1] - d.iloc[-5] >= 0.5:
                flags.append(f"Net NPA rose from {d.iloc[-5]:.2f}% to {d.iloc[-1]:.2f}% in 4 quarters")
            else:
                passed.append("Net NPA not rising")

    rows = [["⚠", t] for t in flags] + [["✓", t] for t in passed]
    if f.kind == "india":
        rows.append(["ℹ", "Contingent liabilities and pledges aren't on Screener's public page, so they aren't checked."])
    score = max(0.0, 100.0 - 22.0 * len(flags))
    if not flags:
        why = f"No red flags in {len(passed)} checks."
    elif len(flags) == 1:
        why = flags[0] + "."
    else:
        why = f"{len(flags)} red flags: " + "; ".join(flags[:2]) + ("…" if len(flags) > 2 else ".")
    sec = _section("redflags", score, why, rows, is_bank=f.is_bank)
    sec["verdict"] = STRONG if not flags else (OK if len(flags) == 1 else WEAK)
    sec["flags"] = flags
    return sec


# ---------------------------------------------------------------------------
# Assembly
# ---------------------------------------------------------------------------

def _history_years(f: Fin) -> int:
    s = f.s("sales")
    return int(len(s.dropna())) if s is not None else 0


def _shrink(score, years: int):
    """Pull the score toward 50 when there are fewer than 5 years of results
    (new listings, demergers): too little history to trust a high or low score."""
    if score is None:
        return None, _grade(None)
    if years < 5:
        conf = max(0.25, (years - 1) / 4.0)
        score = round(50 + (score - 50) * conf)
    return score, _grade(score)


def _overall(sections: dict) -> tuple[float | None, str]:
    score = _blend([(s.get("score"), WEIGHTS[k]) for k, s in sections.items() if k in WEIGHTS])
    return (None if score is None else round(score)), _grade(score)


def _safe(fn, key, *a, is_bank=False):
    try:
        return fn(*a)
    except Exception as exc:  # one bad section never breaks the page
        return _na(key, f"Could not compute ({type(exc).__name__}: {exc}).", is_bank=is_bank)


def analyse(f: Fin, close: pd.Series | None = None, peers: dict | None = None) -> dict:
    b = f.is_bank
    sections = {
        "growth": _safe(growth, "growth", f, is_bank=b),
        "profitability": _safe(profitability, "profitability", f, is_bank=b),
        "quality": _safe(quality, "quality", f, is_bank=b),
        "balance": _safe(balance, "balance", f, is_bank=b),
        "working": _safe(working, "working", f, is_bank=b),
        "valuation": _safe(valuation, "valuation", f, close, peers, is_bank=b),
        "redflags": _safe(red_flags, "redflags", f, is_bank=b),
    }
    score, grade = _overall(sections)
    years = _history_years(f)
    score, grade = _shrink(score, years)
    return {
        "version": VERSION,
        "symbol": f.symbol,
        "name": f.name,
        "kind": f.kind,
        "industry": f.industry,
        "sector": f.sector,
        "is_bank": f.is_bank,
        "unit": f.unit,
        "latest_fy": f.periods[-1] if f.periods else "",
        "downloaded_at": f.downloaded_at,
        "built_at": datetime.now().isoformat(timespec="seconds"),
        "score": score,
        "grade": grade,
        "history_years": years,
        "peers": peers or None,
        "sections": sections,
    }


def summary_row(res: dict) -> dict:
    s = res["sections"]
    v = s["valuation"].get("metrics") or {}
    g = s["growth"].get("metrics") or {}
    p = s["profitability"].get("metrics") or {}
    b = s["balance"].get("metrics") or {}

    def r(x, d=2):
        x = _f(x)
        return "" if x is None else (int(round(x)) if d == 0 else round(x, d))

    return {
        "symbol": res["symbol"], "name": res["name"], "industry": res.get("industry") or "",
        "sector": res.get("sector") or "",
        "is_bank": int(bool(res.get("is_bank"))), "score": r(res.get("score"), 0), "grade": res.get("grade"),
        **{k: r(s[k].get("score"), 0) for k in WEIGHTS},
        "valuation_label": s["valuation"].get("label") or "",
        "flags": len(s["redflags"].get("flags") or []),
        "price": r(v.get("price")), "mcap": r(v.get("mcap"), 0), "pe": r(v.get("pe")), "pb": r(v.get("pb")),
        "ev_ebitda": r(v.get("ev_ebitda")), "peg": r(v.get("peg")),
        "roce5": r(p.get("roce5")), "roe5": r(p.get("roe5")),
        "sales_cagr3": r(g.get("sales_cagr3")), "sales_cagr5": r(g.get("sales_cagr5")),
        "profit_cagr3": r(g.get("profit_cagr3")), "profit_cagr5": r(g.get("profit_cagr5")),
        "de": r(b.get("de")), "built_at": res.get("built_at"),
    }


def peer_medians(rows: list[dict], symbol: str, industry: str, is_bank: bool, sector: str = "") -> dict | None:
    """Medians of stocks in the same industry (US: falls back to the sector
    when the industry has fewer than 3 other stocks)."""
    def pick(field, value):
        return [r for r in rows if value and r.get(field) == value and r.get("symbol") != symbol
                and int(r.get("is_bank") or 0) == int(bool(is_bank))]

    same, label = pick("industry", industry), industry
    if len(same) < 3 and sector:
        same, label = pick("sector", sector), sector
    if len(same) < 3:
        return None
    industry = label

    def med(k, positive=True):
        vals = [_f(r.get(k)) for r in same]
        vals = [x for x in vals if x is not None and (x > 0 or not positive)]
        return round(float(np.median(vals)), 2) if len(vals) >= 3 else None

    return {"industry": industry, "n": len(same), "pe": med("pe"), "pb": med("pb"),
            "ev_ebitda": med("ev_ebitda"), "roce5": med("roce5", False), "roe5": med("roe5", False),
            "sales_cagr3": med("sales_cagr3", False)}


# ---------------------------------------------------------------------------
# Paths, industries and candles
# ---------------------------------------------------------------------------

def fund_dir_for(kind: str) -> Path:
    from fundamental_normalizer import FUNDAMENTAL_IN_DIR, FUNDAMENTAL_US_DIR  # type: ignore[import-not-found]
    return FUNDAMENTAL_IN_DIR if kind == "india" else FUNDAMENTAL_US_DIR


def market_name_for(kind: str) -> str:
    from fundamental_normalizer import _resolve_market_names  # type: ignore[import-not-found]
    india, us = _resolve_market_names()
    return india if kind == "india" else us


def kind_for_market(market: str | None) -> str | None:
    if not market:
        return None
    try:
        from fundamental_normalizer import _resolve_market_names  # type: ignore[import-not-found]
        india, us = _resolve_market_names()
        if market == india:
            return "india"
        if market == us:
            return "us"
    except Exception:
        pass
    try:
        from scanner_base import _market_country  # type: ignore[import-not-found]
        c = (_market_country(market) or "").lower()
        if c.startswith("ind"):
            return "india"
        if c in ("us", "usa", "united states"):
            return "us"
    except Exception:
        pass
    m = market.lower()
    if any(w in m for w in ("india", "nse", "nifty")):
        return "india"
    return "us"


_INDUSTRY_CACHE: dict[str, str] | None = None


def india_industries() -> dict[str, str]:
    """Symbol -> Industry from every symbols CSV that has both columns."""
    global _INDUSTRY_CACHE
    if _INDUSTRY_CACHE is not None:
        return _INDUSTRY_CACHE
    out: dict[str, str] = {}
    try:
        from scanner_base import SYMBOLS_DIR  # type: ignore[import-not-found]
        files = sorted(Path(SYMBOLS_DIR).glob("*.csv"), key=lambda p: (p.name != "nifty500.csv", p.name))
        for p in files:
            try:
                with p.open(newline="", encoding="utf-8") as fh:
                    for row in csv.DictReader(fh):
                        sym = (row.get("Symbol") or "").strip().upper()
                        ind = (row.get("Industry") or "").strip()
                        if sym and ind and sym not in out:
                            out[sym] = ind
            except Exception:
                continue
    except Exception:
        pass
    _INDUSTRY_CACHE = out
    return out


def load_close(symbol: str, kind: str, market: str | None = None) -> pd.Series | None:
    try:
        from scanner_base import load_local_candles  # type: ignore[import-not-found]
        df = load_local_candles(symbol, market=market or market_name_for(kind))
    except Exception:
        return None
    if df is None or df.empty:
        return None
    c = df["Close"].astype(float).dropna()
    idx = pd.DatetimeIndex(c.index)
    if idx.tz is not None:
        idx = idx.tz_convert(None)
    c.index = idx
    return c


def read_summary(kind: str, fund_dir: Path | None = None) -> list[dict]:
    p = Path(fund_dir or fund_dir_for(kind)) / SUMMARY_FILE
    if not p.exists():
        return []
    try:
        with p.open(newline="", encoding="utf-8") as fh:
            return list(csv.DictReader(fh))
    except Exception:
        return []


def _write_json(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, default=lambda o: None), encoding="utf-8")
    tmp.replace(path)


def _write_summary(path: Path, rows: list[dict]) -> None:
    tmp = path.with_suffix(".csv.tmp")
    with tmp.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=SUMMARY_COLS, extrasaction="ignore")
        w.writeheader()
        for r in sorted(rows, key=lambda x: x["symbol"]):
            w.writerow(r)
    tmp.replace(path)


# ---------------------------------------------------------------------------
# Public entry points
# ---------------------------------------------------------------------------

def build_analysis(kind: str = "india", symbols: list[str] | None = None, progress_cb=None,
                   fund_dir: Path | None = None, market: str | None = None) -> dict:
    """Build analysis.json for every saved stock (or just `symbols`) and the
    market's analysis_summary.csv, from the CSVs already on disk. No network.

    With `symbols`, only those stocks are rebuilt; the summary keeps the other
    rows and peer medians use the whole summary.
    """
    with _BUILD_LOCK:   # a download hook and a Rebuild click never write at once
        return _build_analysis(kind, symbols, progress_cb, fund_dir, market)


_BUILD_LOCK = threading.Lock()


def _build_analysis(kind, symbols, progress_cb, fund_dir, market) -> dict:
    t0 = time.time()
    fund_dir = Path(fund_dir or fund_dir_for(kind))
    if not fund_dir.exists():
        return {"ok": False, "error": f"No fundamentals folder: {fund_dir}", "built": 0}
    market = market or market_name_for(kind)
    all_syms = sorted(d.name for d in fund_dir.iterdir() if d.is_dir() and (d / "company_info.json").exists())
    targets = [s.upper() for s in symbols] if symbols else all_syms
    targets = [s for s in targets if s in set(all_syms)]
    inds = india_industries() if kind == "india" else {}

    existing = {r["symbol"]: r for r in read_summary(kind, fund_dir)} if symbols else {}
    fins: dict[str, tuple[Fin, pd.Series | None]] = {}
    rows: dict[str, dict] = dict(existing)
    failed: list[str] = []
    total = len(targets)

    # Pass 1: every stock without peers (gives the peer table).
    for i, sym in enumerate(targets, 1):
        if progress_cb and (i == 1 or i % 10 == 0 or i == total):
            progress_cb({"step": f"Analysing {sym} ({i}/{total})", "percent": int(i / max(total, 1) * 80)})
        try:
            f = load_fin(sym, kind, fund_dir)
            if f is None:
                failed.append(sym)
                continue
            if kind == "india":
                f.industry = inds.get(sym, "")
            close = load_close(sym, kind, market)
            res = analyse(f, close)
            fins[sym] = (f, close)
            rows[sym] = summary_row(res)
        except Exception as exc:
            print(f"[fundamental-analysis] {sym}: {type(exc).__name__}: {exc}")
            failed.append(sym)

    # Pass 2: add peer medians, write the files.
    peer_rows = list(rows.values())
    written = 0
    for i, (sym, (f, close)) in enumerate(fins.items(), 1):
        if progress_cb and (i % 25 == 0 or i == len(fins)):
            progress_cb({"step": f"Adding peers and saving ({i}/{len(fins)})",
                         "percent": 80 + int(i / max(len(fins), 1) * 19)})
        try:
            peers = peer_medians(peer_rows, sym, f.industry, f.is_bank, f.sector)
            res = analyse(f, close, peers)
            _write_json(fund_dir / sym / ANALYSIS_FILE, res)
            rows[sym] = summary_row(res)
            written += 1
        except Exception as exc:
            print(f"[fundamental-analysis] save {sym}: {type(exc).__name__}: {exc}")
            failed.append(sym)
    _write_summary(fund_dir / SUMMARY_FILE, list(rows.values()))
    secs = round(time.time() - t0, 1)
    if progress_cb:
        progress_cb({"step": f"Analysis built for {written} stocks in {secs}s" + (f", {len(failed)} failed" if failed else ""),
                     "percent": 100})
    return {"ok": True, "kind": kind, "built": written, "failed": failed, "total": total,
            "seconds": secs, "summary": str(fund_dir / SUMMARY_FILE)}


def get_analysis(symbol: str, market: str | None = None, kind: str | None = None) -> dict | None:
    """Analysis for one stock for the page: reads analysis.json (building it
    when missing or older than the downloaded data), then refreshes the
    price-based valuation with the latest candle close and current peers."""
    symbol = symbol.upper().strip()
    kind = kind or kind_for_market(market) or "india"
    fund_dir = fund_dir_for(kind)
    sdir = fund_dir / symbol
    if not (sdir / "company_info.json").exists():
        return None
    f = load_fin(symbol, kind, fund_dir)
    if f is None:
        return None
    if kind == "india":
        f.industry = india_industries().get(symbol, "")
    rows = read_summary(kind, fund_dir)
    peers = peer_medians(rows, symbol, f.industry, f.is_bank, f.sector) if rows else None
    close = load_close(symbol, kind, market)

    path = sdir / ANALYSIS_FILE
    cached = None
    if path.exists():
        try:
            cached = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            cached = None
    stale = (cached is None or cached.get("version") != VERSION
             or path.stat().st_mtime < f.mtime)
    if stale:
        res = analyse(f, close, peers)
        try:
            _write_json(path, res)
        except Exception:
            pass
        res["source"] = "built now"
    else:
        res = cached
        res["sections"]["valuation"] = _safe(valuation, "valuation", f, close, peers, is_bank=f.is_bank)
        res["peers"] = peers
        res["score"], res["grade"] = _shrink(_overall(res["sections"])[0], res.get("history_years", _history_years(f)))
        res["source"] = "saved"
    # Rank within the market by overall score.
    scores = sorted((_f(r.get("score")) for r in rows if _f(r.get("score")) is not None), reverse=True)
    if scores and res.get("score") is not None:
        res["rank"] = 1 + sum(1 for s in scores if s > res["score"])
        res["rank_of"] = len(scores)
    return res


def main() -> None:
    import argparse

    ap = argparse.ArgumentParser(description="Build fundamentals analysis from saved data (no download).")
    ap.add_argument("--market", default="india", choices=["india", "us"])
    ap.add_argument("--symbols", default="", help="Comma-separated symbols (default: all saved)")
    args = ap.parse_args()
    syms = [s.strip().upper() for s in args.symbols.split(",") if s.strip()] or None

    def cb(p):
        print(f"[{p.get('percent', 0):3d}%] {p.get('step', '')}", flush=True)

    res = build_analysis(args.market, syms, progress_cb=cb)
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
