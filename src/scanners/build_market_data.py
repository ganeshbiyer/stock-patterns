"""
build_market_data.py
--------------------

Pre-computes and caches all market data (breadth, top movers, sector performance,
sector rotation) for all configured markets so the Markets dashboard loads
instantly from cached JSON files instead of recomputing on every page load.

Run this at day-end after downloading daily candles:

    python scanners/build_market_data.py              # all markets
    python scanners/build_market_data.py "Indian Stocks"  # one market
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from breadth import run_breadth            # type: ignore[import-not-found]  # noqa: E402
from top_movers import run_top_movers      # type: ignore[import-not-found]  # noqa: E402
from sector_performance import run_sector_performance  # type: ignore[import-not-found]  # noqa: E402
from sector_rotation import run_sector_rotation        # type: ignore[import-not-found]  # noqa: E402
from scanner_base import load_config, load_markets  # type: ignore[import-not-found]  # noqa: E402

MOVER_PERIODS = ["1d", "1w", "1m", "3m", "6m", "12m"]
SECTOR_PERIODS = ["1m", "3m", "6m", "12m"]


def build_market(market: str) -> dict:
    """Build/cache all market data for one market. Returns per-category results."""
    results: dict = {}

    # ---- Breadth (single computation, no period) ----
    try:
        r = run_breadth(market)
        results["breadth"] = "ok" if r.get("ok") else f"error: {r.get('error')}"
    except Exception as exc:  # pragma: no cover - per-market issue
        results["breadth"] = f"error: {exc}"

    # ---- Top movers (all periods) ----
    try:
        for period in MOVER_PERIODS:
            r = run_top_movers(market, period=period, top_n=20)
            key = f"movers_{period}"
            results[key] = "ok" if r.get("ok") else f"error: {r.get('error')}"
    except Exception as exc:  # pragma: no cover
        results["movers_all"] = f"error: {exc}"

    # ---- Sector performance (all periods) ----
    try:
        for period in SECTOR_PERIODS:
            r = run_sector_performance(market=market, period=period)
            key = f"sector_{period}"
            results[key] = "ok" if r.get("ok") else f"error: {r.get('error')}"
    except Exception as exc:  # pragma: no cover
        results["sector_all"] = f"error: {exc}"

    # ---- Sector rotation (all periods) ----
    try:
        for period in SECTOR_PERIODS:
            r = run_sector_rotation(market=market, period=period, top_stocks=5)
            key = f"rotation_{period}"
            results[key] = "ok" if r.get("ok") else f"error: {r.get('error')}"
    except Exception as exc:  # pragma: no cover
        results["rotation_all"] = f"error: {exc}"

    return results


def main() -> None:
    markets_arg = sys.argv[1] if len(sys.argv) > 1 else None
    # Resolve market names from Universe Config (data/markets.json) so the
    # build always covers whatever markets are configured, not a hardcoded
    # list. Falls back to config.json keys, then to seeded defaults.
    configured = [m.get("name") for m in load_markets() if m.get("name")]
    if not configured:
        configured = list(load_config().keys())
    if not configured:
        configured = ["Indian Stocks", "US Stocks", "Indian ETFs", "US ETFs"]

    if markets_arg:
        markets = [markets_arg]
    else:
        markets = configured

    print(f"[build] building market data for: {', '.join(markets)}")
    all_ok = True
    for market in markets:
        res = build_market(market)
        failures = {k: v for k, v in res.items() if not v.startswith("ok")}
        status = "OK" if not failures else f"FAILURES: {failures}"
        if failures:
            all_ok = False
        print(f"[build] {market}: {status}")

    if all_ok:
        print("[build] all market data cached successfully.")
    else:
        print("[build] completed with some failures — check output above.")
        sys.exit(1)


if __name__ == "__main__":
    main()
