"""
news.py
-------

Headlines for a sector or a stock (Google News, India edition), tagged as
results, policy or news. Cached for 15 minutes per query.

No API key required — hits public Google News RSS.

Usage:
    python scanners/news.py                      # market headlines
    python scanners/news.py "Bank"               # sector headlines
    python scanners/news.py "Reliance"           # stock headlines
"""

from __future__ import annotations

import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

from pathlib import Path

# ---------------------------------------------------------------------------
# Simple HTTP helper (self-contained — no external deps)
# ---------------------------------------------------------------------------

_UA = {"User-Agent": "Mozilla/5.0"}


def get(url, timeout=20):
    """Fetch a URL and return raw bytes."""
    req = urllib.request.Request(url, headers=_UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


# ---------------------------------------------------------------------------
# Tagging
# ---------------------------------------------------------------------------

RESULTS = re.compile(r"\b(q[1-4]|quarter|results?|profit|earnings|revenue|ebitda|net income|fy2\d)\b", re.I)
POLICY = re.compile(r"\b(rbi|sebi|government|govt|ministry|policy|budget|tariff|gst|duty|cabinet|regulat|ban|subsid|import|export curb|centre|minister)\b", re.I)


def tag(title: str) -> str:
    """Classify a headline as RESULTS, POLICY or NEWS."""
    return "RESULTS" if RESULTS.search(title) else "POLICY" if POLICY.search(title) else "NEWS"


# ---------------------------------------------------------------------------
# Sector query presets (same as Market-Lab sx/news.py)
# ---------------------------------------------------------------------------

QUERY = {
    "Railways": "railway stocks OR IRCTC OR RVNL OR IRFC",
    "Energy": "power stocks OR oil gas stocks india OR coal india OR ntpc",
    "Infra": "infrastructure stocks india OR L&T order",
    "Cons Durables": "consumer durables stocks india OR dixon OR voltas OR havells",
    "Metal": "metal stocks india OR tata steel OR hindalco OR jsw steel",
    "Tourism": "hotel stocks india OR indigo OR tourism stocks",
    "Defence": "defence stocks india OR HAL OR BEL OR mazagon dock",
    "Auto": "auto stocks india OR maruti OR tata motors sales",
    "Chemicals": "chemical stocks india",
    "PSU Bank": "psu bank stocks OR SBI OR bank of baroda",
    "Cap Markets": "BSE share OR CDSL OR MCX OR capital market stocks",
    "Realty": "realty stocks india OR DLF OR godrej properties",
    "FMCG": "fmcg stocks india OR HUL OR ITC OR nestle india",
    "Fin Services": "nbfc stocks india OR bajaj finance",
    "Healthcare": "hospital stocks india OR apollo hospitals OR max healthcare",
    "IT": "IT stocks india OR infosys OR tcs OR wipro",
    "Bank": "bank stocks india OR HDFC bank OR ICICI bank",
    "Pharma": "pharma stocks india OR sun pharma OR usfda",
    "Media": "media stocks india OR zee OR sun tv OR PVR",
    "Cement": "cement stocks india OR ultratech OR ambuja",
    "Nifty 50": "nifty 50 OR sensex OR indian stock market",
}

# US S&P 500 industries -> Google News queries (India-edition RSS still returns US equity news)
US_INDUSTRY_QUERY = {
    "Communication Services": "communication services stocks US OR netflix OR disney OR verizon",
    "Consumer Discretionary": "consumer discretionary stocks US OR amazon OR tesla OR nike OR home depot",
    "Consumer Staples": "consumer staples stocks US OR procter gamble OR coca cola OR walmart",
    "Energy": "energy stocks US OR exxon mobil OR chevron OR oil gas",
    "Financials": "financial stocks US OR berkshire hathaway OR jpmorgan OR visa OR mastercard",
    "Health Care": "healthcare stocks US OR unitedhealth OR johnson johnson OR eli lilly",
    "Industrials": "industrial stocks US OR caterpillar OR boeing OR honeywell OR union pacific",
    "Information Technology": "technology stocks US OR apple OR microsoft OR nvidia OR alphabet OR meta",
    "Materials": "materials stocks US OR steel OR mining OR chemical materials",
    "Real Estate": "real estate stocks US OR realty income OR prologis OR simon property",
    "Utilities": "utility stocks US OR nextera energy OR southern company OR duke energy",
}

_CACHE: dict = {}


def search(q: str, days: int = 30, limit: int = 20) -> list[dict]:
    """Fetch headlines for query `q` from Google News RSS (India edition)."""
    key = (q, days)
    now = time.time()
    if key in _CACHE and now - _CACHE[key][0] < 900:
        return _CACHE[key][1]

    url = (
        "https://news.google.com/rss/search?q="
        + urllib.parse.quote(f"{q} when:{days}d")
        + "&hl=en-IN&gl=IN&ceid=IN:en"
    )
    try:
        data = get(url)
    except Exception:
        return _CACHE.get(key, (0, []))[1]

    try:
        root = ET.fromstring(data)
    except Exception:
        return _CACHE.get(key, (0, []))[1]

    out: list[dict] = []
    seen: set = set()
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    for it in root.iter("item"):
        src = it.findtext("source", "") or ""
        title = it.findtext("title", "") or ""
        if src and title.endswith(" - " + src):
            title = title[: -len(src) - 3]
        k = title.lower()[:60]
        if k in seen:
            continue
        seen.add(k)
        try:
            pub_date = it.findtext("pubDate")
            if pub_date is None:
                continue
            t = parsedate_to_datetime(pub_date)
        except Exception:
            continue
        if t < cutoff:
            continue
        out.append({
            "time": t.isoformat(),
            "title": title,
            "source": src,
            "link": it.findtext("link", "") or "",
            "tag": tag(title),
        })
    out.sort(key=lambda x: x["time"], reverse=True)
    _CACHE[key] = (now, out[:limit])
    return out[:limit]


def sector(name: str, wait: bool = True) -> list[dict]:
    """Headlines for a named sector (preset query) or free-text query."""
    q = QUERY.get(name, name + " stocks india")
    if not wait:
        return _CACHE.get((q, 30), (0, []))[1]
    return search(q)


def us_industry(name: str) -> list[dict]:
    """Headlines for a US S&P 500 industry."""
    q = US_INDUSTRY_QUERY.get(name, name + " stocks US")
    return search(q)


def stock(sym: str, company: str | None = None, days: int = 60, limit: int = 12) -> list[dict]:
    """Headlines for a specific stock."""
    short = re.sub(r"\b(limited|ltd\.?|corporation|corp\.?|india|industries)\b", "", company or sym, flags=re.I).strip(" .,")
    return search(f'"{short}" OR {sym}', days=days, limit=limit)


def market(days: int = 30, limit: int = 30) -> list[dict]:
    """General market headlines (Nifty/Sensex/Indian stock market)."""
    return search('sensex OR nifty OR "stock market" india', days=days, limit=limit)


def main() -> None:
    name = sys.argv[1] if len(sys.argv) > 1 else "Nifty 50"
    headlines = sector(name)
    print(f"News for {name}: {len(headlines)} headlines")
    for h in headlines[:10]:
        print(f"  [{h['tag']:8}] {h['time'][:16]} | {h['source']} | {h['title'][:100]}")


if __name__ == "__main__":
    main()
