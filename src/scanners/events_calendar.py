"""NSE corporate event calendar (board meetings for results, dividends, fund
raising, ...) for the Markets → Events tab.

Source: https://www.nseindia.com/api/event-calendar via nsepython's nsefetch
(handles NSE's cookie warm-up). Cached in data/market_data/events/events.json;
refreshed by Build Market Data and by the Events tab's Fetch button.
"""
from __future__ import annotations

import sys
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from scanner_base import DATA_DIR, atomic_write_json  # type: ignore[import-not-found]  # noqa: E402

EVENTS_DIR = DATA_DIR / "market_data" / "events"
EVENTS_JSON = EVENTS_DIR / "events.json"
URL = "https://www.nseindia.com/api/event-calendar"


def _iso(d) -> str | None:
    s = str(d or "").strip()
    for fmt in ("%d-%b-%Y", "%d-%m-%Y", "%Y-%m-%d", "%d %b %Y"):
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def category(purpose: str) -> str:
    """Bucket a purpose string: results / dividend / fund_raising / other."""
    p = (purpose or "").lower()
    if "result" in p:
        return "results"
    if "dividend" in p:
        return "dividend"
    if any(k in p for k in ("fund raising", "fund-raising", "raising", "qip", "preferential",
                            "rights", "debenture", "ncd", "bonus", "split", "buyback", "buy back")):
        return "fund_raising"
    return "other"


def normalise(rows) -> list[dict]:
    out = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        sym = str(r.get("symbol") or "").strip().upper()
        d = _iso(r.get("date") or r.get("bm_date"))
        if not sym or not d:
            continue
        purpose = str(r.get("purpose") or r.get("bm_purpose") or "").strip()
        out.append({
            "symbol": sym,
            "company": str(r.get("company") or r.get("sm_name") or "").strip(),
            "purpose": purpose,
            "category": category(purpose),
            "details": " ".join(str(r.get("bm_desc") or r.get("desc") or "").split()),
            "date": d,
        })
    # One row per (symbol, date, purpose); sorted by date.
    seen, uniq = set(), []
    for e in sorted(out, key=lambda x: (x["date"], x["symbol"])):
        k = (e["symbol"], e["date"], e["purpose"])
        if k not in seen:
            seen.add(k)
            uniq.append(e)
    return uniq


def run_events() -> dict:
    """Fetch the calendar from NSE and save it. Keeps the old cache on failure."""
    try:
        from nsepython import nsefetch  # type: ignore[import-untyped]
        raw = nsefetch(URL)
        if isinstance(raw, dict):
            raw = raw.get("data") or raw.get("rows") or []
        events = normalise(raw)
        if not events:
            return {"ok": False, "error": "NSE returned no events"}
        result = {"ok": True, "fetched_at": datetime.now().isoformat(timespec="seconds"),
                  "events": events}
        EVENTS_DIR.mkdir(parents=True, exist_ok=True)
        atomic_write_json(result, EVENTS_JSON)
        return {"ok": True, "count": len(events), "fetched_at": result["fetched_at"]}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def load_events(include_past: bool = False) -> dict:
    """Cached calendar for GET /events (upcoming only unless include_past)."""
    import json
    if not EVENTS_JSON.exists():
        return {"ok": False, "error": "No event calendar yet. Click Fetch from NSE or run Build Market Data."}
    try:
        data = json.loads(EVENTS_JSON.read_text(encoding="utf-8"))
    except Exception as exc:
        return {"ok": False, "error": f"events.json unreadable: {exc}"}
    events = data.get("events") or []
    if not include_past:
        today = date.today().isoformat()
        events = [e for e in events if e.get("date", "") >= today]
    return {"ok": True, "fetched_at": data.get("fetched_at"), "events": events}


if __name__ == "__main__":
    print(run_events())
