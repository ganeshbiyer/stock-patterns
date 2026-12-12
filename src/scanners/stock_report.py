"""
stock_report.py
---------------

Six-section report card for one stock, shown in the scanner's "i" panel:

    Performance · Valuation · Growth · Profitability · Entry point · Red flags

Price sections use local daily candles (bhavcopy / Parquet) and the market
benchmark. Fundamental sections read the Screener.in tables saved by the
fundamentals download (data/fundemental/<india>/<SYMBOL>/*.csv); a stock with
no saved fundamentals gets "No data" for those sections.

Each section returns {"verdict": "Good"|"OK"|"Weak"|"No data",
"why": short reason, "rows": [[label, value], ...]} so the UI can render
every section the same way. Thresholds are plain constants at the top of
each function so they are easy to tune.
"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path

import numpy as np
import pandas as pd

GOOD, OK, WEAK, NA = "Good", "OK", "Weak", "No data"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _num(v) -> float | None:
    """Parse Screener cells: '94,648', '+16%', '26%', '-124', '' -> float."""
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return None
    s = str(v).strip().replace(",", "").replace("%", "").replace("+", "")
    if s in ("", "-", "nan", "None"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _load_table(sdir: Path, name: str) -> pd.DataFrame | None:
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
    # Row labels carry a trailing " +" (expandable rows on screener).
    df[first] = df[first].astype(str).str.replace(r"\s*\+\s*$", "", regex=True).str.strip()
    return df.set_index(first)


def _row(df: pd.DataFrame | None, *labels: str) -> pd.Series | None:
    """Numeric row by the first label that exists (prefix match allowed)."""
    if df is None:
        return None
    for lab in labels:
        hits = [i for i in df.index if i == lab or i.startswith(lab)]
        if hits:
            return df.loc[hits[0]].map(_num).astype(float)
    return None


def _annual(s: pd.Series | None) -> pd.Series | None:
    """Keep 'Mar 2019'-style yearly columns (drop TTM / half-year columns)."""
    if s is None:
        return None
    keep = [c for c in s.index if re.match(r"^[A-Z][a-z]{2} \d{4}$", str(c))]
    out = s[keep].dropna()
    return out if len(out) else None


def _cagr(s: pd.Series | None, years: int) -> float | None:
    if s is None or len(s) < years + 1:
        return None
    a, b = s.iloc[-(years + 1)], s.iloc[-1]
    if a is None or b is None or a <= 0 or b <= 0:
        return None
    return ((b / a) ** (1 / years) - 1) * 100


def _pct(v, d=1) -> str:
    return "-" if v is None or (isinstance(v, float) and math.isnan(v)) else f"{v:+.{d}f}%"


def _pct0(v, d=1) -> str:
    return "-" if v is None or (isinstance(v, float) and math.isnan(v)) else f"{v:.{d}f}%"


def _x(v, d=1) -> str:
    return "-" if v is None or (isinstance(v, float) and math.isnan(v)) else f"{v:.{d}f}"


def _ret(close: pd.Series, bars: int) -> float | None:
    if len(close) <= bars:
        return None
    a = close.iloc[-bars - 1]
    return (close.iloc[-1] / a - 1) * 100 if a else None


def _section(verdict: str, why: str, rows: list) -> dict:
    return {"verdict": verdict, "why": why, "rows": rows}


def _year_end_price(close: pd.Series, col: str) -> float | None:
    """Close on/just before the end of the month named in a 'Mar 2019' column."""
    try:
        end = pd.Timestamp(col) + pd.offsets.MonthEnd(0)
    except Exception:
        return None
    s = close[close.index <= end]
    if s.empty or (end - s.index[-1]).days > 10:
        return None
    return float(s.iloc[-1])


# ---------------------------------------------------------------------------
# Sections
# ---------------------------------------------------------------------------

def performance(close: pd.Series, bench: pd.Series | None) -> dict:
    rows, rel = [], {}
    b = None
    if bench is not None and not bench.empty:
        b = bench.reindex(close.index).ffill()
    for label, bars in (("1M", 21), ("3M", 63), ("6M", 126), ("1Y", 252), ("3Y", 756), ("5Y", 1260)):
        r = _ret(close, bars)
        br = _ret(b.dropna(), bars) if b is not None else None
        if r is None:
            continue
        rel[label] = (r - br) if br is not None else None
        txt = _pct(r)
        if br is not None:
            txt += f"  (index {_pct(br)})"
        rows.append([label, txt])
    yr = close.tail(252)
    hi = float(yr.max())
    dd = (close.iloc[-1] / hi - 1) * 100
    peak = yr.cummax()
    max_dd = float(((yr / peak) - 1).min() * 100)
    rows.append(["From 52W high", _pct(dd)])
    rows.append(["Max drawdown 1Y", _pct(max_dd)])

    r1, r6 = rel.get("1Y"), rel.get("6M")
    if r1 is None:
        r1 = r6
    if r1 is None:
        return _section(NA, "Less than 6 months of history.", rows)
    if r1 >= 10 and (r6 is None or r6 >= 0):
        return _section(GOOD, f"Beating the index by {r1:.0f} pts over a year.", rows)
    if r1 <= -10:
        return _section(WEAK, f"Lagging the index by {abs(r1):.0f} pts over a year.", rows)
    return _section(OK, "Roughly in line with the index.", rows)


def valuation(km: dict, pl, bs, close: pd.Series, is_bank: bool) -> dict:
    pe_now = _num((km.get("Stock P/E") or {}).get("number"))
    bv_now = _num((km.get("Book Value") or {}).get("number"))
    price = float(close.iloc[-1])
    dy = _num((km.get("Dividend Yield") or {}).get("raw"))
    mcap = _num((km.get("Market Cap") or {}).get("number"))

    eps = _annual(_row(pl, "EPS in Rs"))
    np_ = _annual(_row(pl, "Net Profit"))
    eq = _row(bs, "Equity Capital")
    rs = _row(bs, "Reserves")

    pe_hist, pb_hist = [], []
    if eps is not None:
        for col, e in eps.items():
            p = _year_end_price(close, col)
            if p and e and e > 0:
                pe_hist.append(p / e)
            # Book value per share = (equity + reserves) / shares; shares from NP / EPS.
            if p and np_ is not None and col in np_.index and eq is not None and rs is not None \
                    and col in eq.index and e and e != 0:
                shares = np_[col] / e  # crore shares
                bvps = (eq[col] + rs[col]) / shares if shares else None
                if bvps and bvps > 0:
                    pb_hist.append(p / bvps)
    pe_med = float(np.median(pe_hist[-10:])) if len(pe_hist) >= 3 else None
    pb_med = float(np.median(pb_hist[-10:])) if len(pb_hist) >= 3 else None
    pb_now = price / bv_now if bv_now else None

    rows = [
        ["P/E now", _x(pe_now)],
        [f"P/E median ({min(len(pe_hist), 10)}y)", _x(pe_med)],
        ["P/B now", _x(pb_now, 2)],
        [f"P/B median ({min(len(pb_hist), 10)}y)", _x(pb_med, 2)],
        ["Earnings yield", _pct0(100 / pe_now) if pe_now else "-"],
        ["Dividend yield", _pct0(dy, 2) if dy is not None else "-"],
    ]
    if mcap:
        rows.append(["Market cap", f"₹{mcap:,.0f} cr"])

    # Banks are judged on P/B, everyone else on P/E.
    now, med, label = (pb_now, pb_med, "P/B") if is_bank else (pe_now, pe_med, "P/E")
    if now is None and pe_now is None and pb_now is None:
        return _section(NA, "No fundamentals downloaded.", rows)
    if not is_bank and (pe_now is None or pe_now <= 0):
        return _section(WEAK, "Loss-making, so no meaningful P/E.", rows)
    if now is None or med is None:
        return _section(OK, f"Not enough history to compare {label}.", rows)
    ratio = now / med
    if ratio <= 0.9:
        return _section(GOOD, f"{label} {now:.1f} is {(1 - ratio) * 100:.0f}% below its own median.", rows)
    if ratio >= 1.3:
        return _section(WEAK, f"{label} {now:.1f} is {(ratio - 1) * 100:.0f}% above its own median.", rows)
    return _section(OK, f"{label} {now:.1f} is near its median of {med:.1f}.", rows)


def growth(pl, qr, is_bank: bool) -> dict:
    sales = _row(pl, "Sales", "Revenue")
    profit = _row(pl, "Net Profit")
    s_ann, p_ann = _annual(sales), _annual(profit)
    if s_ann is None or p_ann is None:
        return _section(NA, "No fundamentals downloaded.", [])
    s3, s5, s10 = _cagr(s_ann, 3), _cagr(s_ann, 5), _cagr(s_ann, 10)
    p3, p5, p10 = _cagr(p_ann, 3), _cagr(p_ann, 5), _cagr(p_ann, 10)
    rows = [
        ["Sales CAGR 3y / 5y / 10y", f"{_pct0(s3, 0)} / {_pct0(s5, 0)} / {_pct0(s10, 0)}"],
        ["Profit CAGR 3y / 5y / 10y", f"{_pct0(p3, 0)} / {_pct0(p5, 0)} / {_pct0(p10, 0)}"],
    ]
    # TTM vs last full year.
    if sales is not None and "TTM" in sales.index and pd.notna(sales["TTM"]) and len(s_ann):
        rows.append(["Sales TTM vs last FY", _pct((sales["TTM"] / s_ann.iloc[-1] - 1) * 100)])
    # Latest quarter YoY.
    qs, qp = _row(qr, "Sales", "Revenue"), _row(qr, "Net Profit")
    if qs is not None and len(qs.dropna()) >= 5:
        q = qs.dropna()
        rows.append([f"Sales YoY ({q.index[-1]})", _pct((q.iloc[-1] / q.iloc[-5] - 1) * 100) if q.iloc[-5] else "-"])
    if qp is not None and len(qp.dropna()) >= 5:
        q = qp.dropna()
        if q.iloc[-5] and q.iloc[-5] > 0:
            rows.append([f"Profit YoY ({q.index[-1]})", _pct((q.iloc[-1] / q.iloc[-5] - 1) * 100)])

    if s3 is None and p3 is None:
        return _section(OK, "Less than 3 years of results.", rows)
    if (s3 or 0) >= 12 and (p3 or 0) >= 15:
        return _section(GOOD, f"Sales up {s3:.0f}% and profit up {p3:.0f}% a year over 3 years.", rows)
    if (s3 is not None and s3 < 5) or p3 is None or p3 < 0:
        return _section(WEAK, "Sales or profit not growing over 3 years.", rows)
    return _section(OK, "Steady but not fast growth.", rows)


def profitability(km: dict, pl, bs, ratios, is_bank: bool) -> dict:
    roce_now = _num((km.get("ROCE") or {}).get("raw"))
    roe_now = _num((km.get("ROE") or {}).get("raw"))
    roce_hist = _annual(_row(ratios, "ROCE"))
    roe_hist = _annual(_row(ratios, "ROE"))
    opm = _annual(_row(pl, "OPM", "Financing Margin"))
    rows = []
    if roce_now is not None:
        rows.append(["ROCE", _pct0(roce_now)])
    if roe_now is not None:
        rows.append(["ROE", _pct0(roe_now)])
    hist = roe_hist if is_bank else roce_hist
    avg5 = float(hist.tail(5).mean()) if hist is not None and len(hist) else None
    if avg5 is not None:
        rows.append([("ROE" if is_bank else "ROCE") + " 5y avg", _pct0(avg5)])
    if opm is not None and len(opm) >= 2:
        lab = "Financing margin" if is_bank else "OPM"
        rows.append([f"{lab} now / 5y ago", f"{_pct0(opm.iloc[-1], 0)} / {_pct0(opm.iloc[-6] if len(opm) >= 6 else opm.iloc[0], 0)}"])
    if not rows:
        return _section(NA, "No fundamentals downloaded.", rows)

    now = roe_now if is_bank else (roce_now if roce_now is not None else roe_now)
    good, weak = (14, 8) if is_bank else (18, 10)
    name = "ROE" if is_bank else "ROCE"
    if now is None:
        return _section(OK, f"No {name} figure.", rows)
    if now >= good:
        return _section(GOOD, f"{name} {now:.0f}% is strong.", rows)
    if now < weak:
        return _section(WEAK, f"{name} {now:.0f}% is low.", rows)
    return _section(OK, f"{name} {now:.0f}% is average.", rows)


def entry_point(df: pd.DataFrame) -> dict:
    c, h, l = df["Close"].astype(float), df["High"].astype(float), df["Low"].astype(float)
    if len(c) < 60:
        return _section(NA, "Less than 60 days of history.", [])
    price = float(c.iloc[-1])
    ma50 = float(c.rolling(50).mean().iloc[-1])
    ma200 = float(c.rolling(200).mean().iloc[-1]) if len(c) >= 200 else None
    tr = pd.concat([h - l, (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1).max(axis=1)
    atr = float(tr.rolling(14).mean().iloc[-1])
    hi20 = float(h.iloc[-21:-1].max())
    lo20 = float(l.iloc[-21:-1].min())
    hi52 = float(h.tail(252).max())
    stop = max(price - 2 * atr, lo20)
    risk = (price / stop - 1) * 100 if stop > 0 else None
    ext50 = (price / ma50 - 1) * 100
    rows = [
        ["vs 50 DMA", _pct(ext50)],
        ["vs 200 DMA", _pct((price / ma200 - 1) * 100) if ma200 else "-"],
        ["20-day high (pivot)", _x(hi20, 2)],
        ["52W high", _x(hi52, 2)],
        ["ATR(14)", f"{atr:.2f} ({atr / price * 100:.1f}%)"],
        ["Stop (2×ATR or 20-day low)", f"{stop:.2f} ({_pct(-risk) if risk else '-'})"],
    ]
    if ma200 is not None and price < ma200:
        return _section(WEAK, "Below the 200 DMA, so it's not in an uptrend.", rows)
    if ext50 > 25:
        return _section(WEAK, f"Extended {ext50:.0f}% above the 50 DMA. Wait for a base.", rows)
    near_pivot = hi20 * 0.97 <= price <= hi20 * 1.05
    if price > ma50 and (ma200 is None or ma50 > ma200) and near_pivot and ext50 <= 15:
        return _section(GOOD, "In an uptrend and close to its 20-day pivot, with a tight stop.", rows)
    return _section(OK, "Uptrend intact, but not at a clean pivot.", rows)


def red_flags(pl, bs, cf, ratios, shp, close: pd.Series, is_bank: bool) -> dict:
    flags: list[str] = []
    rows: list = []
    # 1. Promoter selling.
    prom = _row(shp, "Promoters")
    if prom is not None and len(prom.dropna()) >= 5:
        p = prom.dropna()
        chg = p.iloc[-1] - p.iloc[-5]
        rows.append(["Promoter holding (4 qtrs)", f"{p.iloc[-5]:.1f}% → {p.iloc[-1]:.1f}%"])
        if chg <= -3:
            flags.append(f"Promoters cut stake by {abs(chg):.1f} pts in 4 quarters")
    # 2. Cash flow vs profit (non-banks).
    cfo = _annual(_row(cf, "Cash from Operating"))
    npf = _annual(_row(pl, "Net Profit"))
    if not is_bank and cfo is not None and npf is not None:
        idx = [i for i in cfo.index if i in npf.index][-5:]
        if len(idx) >= 3 and npf[idx].sum() > 0:
            conv = cfo[idx].sum() / npf[idx].sum()
            rows.append(["5y CFO / net profit", f"{conv:.2f}"])
            if conv < 0.7:
                flags.append(f"Profits not turning into cash (CFO {conv:.0%} of profit, 5y)")
    # 3. Debt racing ahead of sales.
    debt = _annual(_row(bs, "Borrowings"))
    sales = _annual(_row(pl, "Sales", "Revenue"))
    if not is_bank and debt is not None and sales is not None and len(debt) >= 4 and len(sales) >= 4:
        d0, d1 = debt.iloc[-4], debt.iloc[-1]
        s0, s1 = sales.iloc[-4], sales.iloc[-1]
        rows.append(["Borrowings 3y", f"{d0:,.0f} → {d1:,.0f} cr"])
        if d0 > 0 and s0 > 0 and d1 / d0 >= 2 and s1 / s0 < 1.5:
            flags.append("Debt doubled in 3 years while sales grew under 50%")
    # 4. Receivables stretching.
    dd = _annual(_row(ratios, "Debtor Days"))
    if not is_bank and dd is not None and len(dd) >= 4 and dd.iloc[-4] > 0:
        rows.append(["Debtor days 3y", f"{dd.iloc[-4]:.0f} → {dd.iloc[-1]:.0f}"])
        if dd.iloc[-1] / dd.iloc[-4] >= 1.3 and dd.iloc[-1] > 60:
            flags.append("Debtor days up 30%+ in 3 years")
    # 5. Dilution (share count from NP / EPS).
    eps = _annual(_row(pl, "EPS in Rs"))
    if npf is not None and eps is not None:
        idx = [i for i in npf.index if i in eps.index and eps[i] not in (0, None)]
        if len(idx) >= 4:
            sh = (npf[idx] / eps[idx]).replace([np.inf, -np.inf], np.nan).dropna()
            if len(sh) >= 4 and sh.iloc[-4] > 0:
                g = (sh.iloc[-1] / sh.iloc[-4] - 1) * 100
                rows.append(["Share count 3y", _pct(g, 0)])
                if g >= 10:
                    flags.append(f"Share count up {g:.0f}% in 3 years (dilution)")
    # 6. Other income propping profit.
    oi = _row(pl, "Other Income")
    pbt = _row(pl, "Profit before tax")
    if not is_bank and oi is not None and pbt is not None:
        col = "TTM" if "TTM" in oi.index and pd.notna(oi.get("TTM")) else oi.dropna().index[-1]
        if pd.notna(pbt.get(col)) and pbt[col] > 0 and pd.notna(oi.get(col)):
            share = oi[col] / pbt[col] * 100
            rows.append(["Other income / PBT", _pct0(share, 0)])
            if share >= 25:
                flags.append(f"Other income is {share:.0f}% of pre-tax profit")
    # 7. Losses.
    if npf is not None and len(npf) and npf.iloc[-1] < 0:
        flags.append("Loss in the last financial year")
    # 8. Price damage.
    if len(close) >= 252:
        ma200 = close.rolling(200).mean().iloc[-1]
        off = (close.iloc[-1] / close.tail(252).max() - 1) * 100
        if close.iloc[-1] < ma200 and off <= -30:
            flags.append(f"Down {abs(off):.0f}% from its 52W high and below the 200 DMA")

    for f in flags:
        rows.insert(0, ["⚠", f])
    if not rows:
        return _section(NA, "No fundamentals downloaded.", rows)
    if not flags:
        return _section(GOOD, "No red flags found.", rows)
    if len(flags) == 1:
        return _section(OK, flags[0] + ".", rows)
    return _section(WEAK, f"{len(flags)} red flags.", rows)


# ---------------------------------------------------------------------------
# Entry
# ---------------------------------------------------------------------------

def build_report(symbol: str, df: pd.DataFrame, bench_close: pd.Series | None,
                 fund_dir: Path | None) -> dict:
    """Return {"sections": {name: section}, "has_fundamentals": bool}."""
    df = df.dropna(subset=["Close"])
    idx = pd.DatetimeIndex(df.index)
    if idx.tz is not None:
        idx = idx.tz_convert(None)
    df = df.copy()
    df.index = idx
    close = df["Close"].astype(float)
    if bench_close is not None:
        b = bench_close.copy()
        bi = pd.DatetimeIndex(b.index)
        b.index = bi.tz_convert(None) if bi.tz is not None else bi
        bench_close = b.astype(float)

    sdir = Path(fund_dir) / symbol.upper() if fund_dir else None
    km: dict = {}
    pl = bs = cf = ratios = qr = shp = None
    if sdir and (sdir / "company_info.json").exists():
        try:
            km = (json.loads((sdir / "company_info.json").read_text(encoding="utf-8")) or {}).get("key_metrics") or {}
        except Exception:
            km = {}
        pl = _load_table(sdir, "profit_loss")
        bs = _load_table(sdir, "balance_sheet")
        cf = _load_table(sdir, "cash_flow")
        ratios = _load_table(sdir, "ratios")
        qr = _load_table(sdir, "quarterly_results")
        shp = _load_table(sdir, "shareholding_quarterly")
    has_f = bool(km) or pl is not None
    # Banks / NBFCs: screener shows Revenue + Financing Profit instead of Sales + OPM.
    is_bank = pl is not None and any(str(i).startswith("Financing Profit") for i in pl.index)

    def safe(fn, *a):
        try:
            return fn(*a)
        except Exception as exc:  # keep the panel up if one section breaks
            return _section(NA, f"Could not compute ({type(exc).__name__}).", [])

    sections = {
        "Performance": safe(performance, close, bench_close),
        "Valuation": safe(valuation, km, pl, bs, close, is_bank) if has_f else _section(NA, "Download fundamentals to see this.", []),
        "Growth": safe(growth, pl, qr, is_bank) if has_f else _section(NA, "Download fundamentals to see this.", []),
        "Profitability": safe(profitability, km, pl, bs, ratios, is_bank) if has_f else _section(NA, "Download fundamentals to see this.", []),
        "Entry point": safe(entry_point, df),
        "Red flags": safe(red_flags, pl, bs, cf, ratios, shp, close, is_bank),
    }
    return {"sections": sections, "has_fundamentals": has_f, "is_bank": is_bank}
