"""Minimal screener.in scraper (stdlib + requests + pandas only).

Bundled replacement for the external Scrape/screener_scraper.py. Provides
scrape_company(symbol, standalone=False, save_csv=False) returning the dict
shape download_indian_fundamentals._save_symbol_data expects:

    company_info: {name, nse_symbol, bse_code, downloaded_at, url,
                   key_metrics: {label: {"raw": "...", "number": "..."}}}
    profit_loss, balance_sheet, cash_flow, ratios, quarterly_results: DataFrame
    shareholding: {"quarterly": DataFrame, "yearly": DataFrame}
    _html: page source

Tables are kept as screener shows them: first column is the row label
(e.g. "Sales +"), then one column per period ("Mar 2024", ...), values as text.
"""
from __future__ import annotations

import re
import time
from datetime import datetime
from html import unescape
from html.parser import HTMLParser

import pandas as pd
import requests

BASE = "https://www.screener.in/company/{sym}/{view}"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}
_SESSION = requests.Session()
_SESSION.headers.update(HEADERS)


class _TableParser(HTMLParser):
    """Collect the first <table> inside a fragment as rows of cell text."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows: list[list[str]] = []
        self._row: list[str] | None = None
        self._cell: list[str] | None = None
        self._depth = 0
        self._done = False

    def handle_starttag(self, tag, attrs):
        if self._done:
            return
        if tag == "table":
            self._depth += 1
        elif self._depth == 1 and tag == "tr":
            self._row = []
        elif self._depth == 1 and tag in ("td", "th") and self._row is not None:
            self._cell = []

    def handle_endtag(self, tag):
        if self._done:
            return
        if tag == "table":
            self._depth -= 1
            if self._depth == 0:
                self._done = True
        elif self._depth == 1 and tag in ("td", "th") and self._cell is not None:
            self._row.append(re.sub(r"\s+", " ", "".join(self._cell)).strip())
            self._cell = None
        elif self._depth == 1 and tag == "tr" and self._row is not None:
            if any(c for c in self._row):
                self.rows.append(self._row)
            self._row = None

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)


def _section(html: str, sec_id: str) -> str:
    i = html.find(f'id="{sec_id}"')
    if i < 0:
        return ""
    # stop at the next <section ...> so we never read a neighbour's table
    j = html.find("<section", i + 10)
    return html[i: j if j > 0 else len(html)]


def _table(fragment: str) -> pd.DataFrame:
    if not fragment or "<table" not in fragment:
        return pd.DataFrame()
    p = _TableParser()
    p.feed(fragment[fragment.find("<table"):])
    rows = p.rows
    if len(rows) < 2:
        return pd.DataFrame()
    header = rows[0]
    if header and header[0] == "":
        header[0] = "Item"
    width = len(header)
    body = [(r + [""] * width)[:width] for r in rows[1:]]
    return pd.DataFrame(body, columns=header)


def _key_metrics(html: str) -> dict:
    frag = _section(html, "top-ratios")
    if not frag:
        i = html.find('id="top-ratios"')
        frag = html[i:i + 20000] if i >= 0 else ""
    out: dict = {}
    for li in re.findall(r"<li[^>]*>(.*?)</li>", frag, re.S):
        m = re.search(r'class="name"[^>]*>(.*?)</span>', li, re.S)
        if not m:
            continue
        label = re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", "", m.group(1)))).strip()
        v = re.search(r'class="[^"]*value[^"]*"[^>]*>(.*)', li, re.S)
        raw = re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", v.group(1) if v else ""))).strip()
        nums = re.findall(r'class="number"[^>]*>(.*?)</span>', li, re.S)
        number = unescape(nums[0]).strip() if nums else ""
        if label:
            out[label] = {"raw": raw, "number": number}
    return out


def _fetch(symbol: str, view: str, retries: int = 3) -> requests.Response:
    url = BASE.format(sym=symbol, view=view)
    last = None
    for attempt in range(retries):
        r = _SESSION.get(url, timeout=30)
        last = r
        if r.status_code == 429:  # rate-limited: back off and retry
            time.sleep(10 * (attempt + 1))
            continue
        return r
    return last


def scrape_company(symbol: str, standalone: bool = False, save_csv: bool = False) -> dict | None:
    """Scrape one company page. Returns None when screener has no such page.

    Consolidated view first (unless standalone=True); falls back to the
    standalone page when the consolidated one has no profit & loss table.
    """
    symbol = symbol.upper().strip()
    views = [""] if standalone else ["consolidated/", ""]
    html = None
    used = None
    for view in views:
        r = _fetch(symbol, view)
        if r.status_code == 404:
            continue
        r.raise_for_status()
        if 'id="profit-loss"' in r.text and "<table" in _section(r.text, "profit-loss"):
            html, used = r.text, r.url
            break
        if html is None:
            html, used = r.text, r.url
    if html is None:
        return None

    name_m = re.findall(r"<h1[^>]*>(.*?)</h1>", html, re.S)
    name = ""
    if name_m:
        name = re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", name_m[0]))).strip()
    nse = re.search(r"nseindia\.com/get-quotes/equity\?symbol=([^\"&]+)", html)
    bse = re.search(r"bseindia\.com/stock-share-price/[^\"]*?/(\d{6})/", html)

    info = {
        "name": name or symbol,
        "nse_symbol": unescape(nse.group(1)) if nse else symbol,
        "bse_code": bse.group(1) if bse else "",
        "url": used,
        "downloaded_at": datetime.now().isoformat(timespec="seconds"),
        "key_metrics": _key_metrics(html),
    }

    shp = _section(html, "shareholding")
    data = {
        "company_info": info,
        "quarterly_results": _table(_section(html, "quarters")),
        "profit_loss": _table(_section(html, "profit-loss")),
        "balance_sheet": _table(_section(html, "balance-sheet")),
        "cash_flow": _table(_section(html, "cash-flow")),
        "ratios": _table(_section(html, "ratios")),
        "shareholding": {
            "quarterly": _table(shp[shp.find('id="quarterly-shp"'):] if 'id="quarterly-shp"' in shp else ""),
            "yearly": _table(shp[shp.find('id="yearly-shp"'):] if 'id="yearly-shp"' in shp else ""),
        },
        "_html": html,
    }
    if not info["key_metrics"]:
        return None
    return data


if __name__ == "__main__":
    import sys

    d = scrape_company(sys.argv[1] if len(sys.argv) > 1 else "TCS")
    if not d:
        print("not found")
    else:
        print(d["company_info"]["name"], d["company_info"]["key_metrics"].get("Market Cap"))
        for k in ("quarterly_results", "profit_loss", "balance_sheet", "cash_flow", "ratios"):
            print(k, d[k].shape)
        print("shp", d["shareholding"]["quarterly"].shape, d["shareholding"]["yearly"].shape)
