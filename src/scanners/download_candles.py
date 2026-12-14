"""
download_candles.py
-------------------

Update local candles for the selected market(s).

Stocks no longer come from yfinance:
  * India (every India market, stocks and ETFs): NSE bhavcopy via
    utilities/bhav_pit.py --update (same as Actions -> Download NSE Bhavcopy).
  * US market whose universe is sp500.csv: utilities/us_pit.py --update
    (same as Actions -> Download US S&P 500 History).
Only other US markets (e.g. US ETFs) and benchmark indices still use yfinance;
India benchmarks only when their file does not exist yet (bhav keeps them current). Benchmark symbols are read from
data/benchmark.json and downloaded alongside market candles so RS calculations
always have a local benchmark to compare against.

Usage:
    python download_candles.py                    # all markets in config.json
    python download_candles.py "NSE Stocks"       # one market (name from Universe Config)
    python download_candles.py "NSE Stocks,S&P 500"
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

# Ensure project root is on path so `scanners` package imports work.
# src/ must be on sys.path so `from scanners.scanner_base import ...` resolves
# (the scanners package lives under src/scanners, not at the project root).
SRC = Path(__file__).resolve().parent.parent
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from scanners.scanner_base import (  # type: ignore[import-not-found]
    DATA_DIR,
    CANDLES_DIR,
    download_ticker_candles,
    load_config,
    load_universe,
    ensure_candles_for_universe,
    _market_country,
    _market_first_by_country,
    _market_universe,
    load_markets,
    local_candle_path,
)

import os
import subprocess

UTIL = SRC / "utilities"
US_PIT_UNIVERSE = "sp500.csv"


def _run_util(script: str, args: list[str]) -> dict:
    """Run a utilities/ script, echo its output, return its RESULT json."""
    cmd = [sys.executable, str(UTIL / script), *args]
    print(f"[candles] running {script} {' '.join(args)}", flush=True)
    r = subprocess.run(cmd, capture_output=True, text=True, cwd=str(SRC.parent), encoding="utf-8", errors="replace")
    print(r.stdout[-6000:], flush=True)
    if r.stderr:
        print(r.stderr[-3000:], file=sys.stderr, flush=True)
    for line in r.stdout.splitlines():
        if line.startswith("RESULT "):
            try:
                return json.loads(line[7:])
            except ValueError:
                pass
    return {"ok": False, "error": (r.stderr or r.stdout)[-1000:] or f"{script} failed"}


def _bhav_dir() -> Path:
    """Same order as the app: env, data/config/bhav.json, data/bhav_copy."""
    env = os.environ.get("STOCKPATTERNS_BHAV_DIR")
    if env:
        return Path(env).expanduser()
    cfg = DATA_DIR / "config" / "bhav.json"
    if cfg.exists():
        try:
            val = (json.loads(cfg.read_text(encoding="utf-8")) or {}).get("bhav_dir")
            if val:
                return Path(val).expanduser()
        except ValueError:
            pass
    return DATA_DIR / "bhav_copy"


def update_india_bhav() -> dict:
    bhav = _bhav_dir()
    args = ["--update", "--data-dir", str(DATA_DIR), "--bhav-dir", str(bhav)]
    if (bhav / "symbolchange.csv").exists():
        args += ["--symbol-changes", str(bhav / "symbolchange.csv")]
    return _run_util("bhav_pit.py", args)


def update_us_pit() -> dict:
    return _run_util("us_pit.py", ["--update", "--data-dir", str(DATA_DIR)])


def _load_benchmarks() -> list[dict]:
    """Benchmarks from Settings → Benchmark (ticker, name), each tagged with
    the market its candles belong to (scanner_base.benchmark_market: the old
    market tag, the Universe Mapping, or the ticker shape)."""
    try:
        from scanners.scanner_base import load_benchmarks, benchmark_market  # type: ignore[import-not-found]
        out = []
        for b in load_benchmarks():
            out.append({**b, "market": b.get("market") or benchmark_market(b.get("ticker"))})
        return out
    except Exception as exc:  # pragma: no cover - bad JSON
        print(f"[candles] failed to read benchmarks: {exc}")
        return []


def _group_markets_by_country(markets: list[str]) -> dict[str, list[str]]:
    """Group market names by their configured country.

    Returns a dict mapping country (e.g. "india", "us") to list of market
    names belonging to that country. Markets with unknown country are
    grouped under the key "unknown".
    """
    groups: dict[str, list[str]] = {}
    for m in markets:
        country = str(_market_country(m) or "unknown").strip().lower()
        groups.setdefault(country, []).append(m)
    return groups


def main():
    markets_arg = sys.argv[1] if len(sys.argv) > 1 else None
    markets = [m.strip() for m in markets_arg.split(",")] if markets_arg else None
    if not markets:
        try:
            markets = [m["name"] for m in load_markets() if m.get("name")] or None
        except Exception:
            markets = None

    config = load_config()
    universe = load_universe(markets=markets, config_data=config)

    # Add benchmark symbols (from benchmark.json) so they stay current even
    # though they're not part of any market universe. Each benchmark is
    # tagged with its market so candles route to candles/indian or candles/us.
    benchmarks = _load_benchmarks()
    for bm in benchmarks:
        ticker = bm.get("ticker")
        bm_market = bm.get("market")
        if not ticker:
            continue
        # Only add benchmarks relevant to the selected market filter.
        if markets and bm_market and bm_market not in markets:
            continue
        if ticker not in universe:
            universe.append((ticker, bm_market))

    # Separate plain symbols from (ticker, market) tuples.
    plain_symbols = [u for u in universe if isinstance(u, str)]
    benchmark_symbols = [u for u in universe if isinstance(u, tuple)]

    # When all selected markets share one country, pass that country's
    # configured market name so plain symbols get the correct yfinance
    # suffix (.NS/.BO for India). Mixed/unknown countries are downloaded
    # per-country group so each group gets correct suffix routing.
    all_missing: list[str] = []
    results: dict = {}
    if markets:
        country_groups = _group_markets_by_country(markets)
        for country, country_markets in country_groups.items():
            entry = _market_first_by_country(country) if country != "unknown" else None
            download_market = entry.get("name") if entry else None

            # Stock markets come from bhavcopy (India) / sp500-data (US S&P 500).
            yf_markets = list(country_markets)
            if country == "india":
                res = update_india_bhav()
                results["bhav"] = res
                if not res.get("ok"):
                    all_missing.append(f"bhavcopy: {res.get('error', 'failed')}")
                yf_markets = []
            elif country == "us":
                pit = [m for m in country_markets if (_market_universe(m) or "") == US_PIT_UNIVERSE]
                if pit:
                    res = update_us_pit()
                    results["us_pit"] = res
                    if not res.get("ok"):
                        all_missing.append(f"us_pit: {res.get('error', 'failed')}")
                    yf_markets = [m for m in country_markets if m not in pit]

            # Universe symbols for this country's markets.
            country_universe = load_universe(markets=country_markets, config_data=config)
            country_benchmarks = [u for u in country_universe if isinstance(u, tuple)]
            # benchmark.json entries for these markets (^GSPC, ^NSEI, ...) via yfinance
            for bm in benchmarks:
                t, bm_m = bm.get("ticker"), bm.get("market")
                if t and bm_m in country_markets and (t, bm_m) not in country_benchmarks:
                    country_benchmarks.append((t, bm_m))
            yf_universe = load_universe(markets=yf_markets, config_data=config) if yf_markets else []
            country_plain = [u for u in yf_universe if isinstance(u, str)]
            if country == "india":
                # bhav_pit updates index files itself; yfinance only seeds a missing one
                country_benchmarks = [(t, m) for t, m in country_benchmarks
                                      if not local_candle_path(t, m).exists()]

            print(
                f"[candles] {country}: yfinance for {len(country_plain)} symbols "
                f"({', '.join(yf_markets) or 'none'}) + {len(country_benchmarks)} benchmarks..."
            )

            if country_plain:
                country_missing = ensure_candles_for_universe(
                    country_plain, period="10y", interval="1d", delay=0.3,
                    max_retries=3, base_delay=0.5,
                    market=(yf_markets[0] if yf_markets else download_market),
                )
                all_missing.extend(country_missing)

            # Download benchmarks relevant to this country group.
            for ticker, bm_market in country_benchmarks:
                ok = download_ticker_candles(
                    ticker, period="10y", interval="1d", market=bm_market,
                    max_retries=3, base_delay=0.5,
                )
                if not ok and country != "india":
                    all_missing.append(ticker)
            if country == "india" and country_benchmarks:
                # Yahoo has no history for some NSE indices (LargeMidcap 250,
                # Smallcap 50, Midcap 100): build those from NSE's index files.
                try:
                    from utilities.bhav_pit import seed_benchmarks  # type: ignore[import-not-found]
                    from utilities.delivery import bhav_dir_for  # type: ignore[import-not-found]
                    seeded = seed_benchmarks(bhav_dir_for(DATA_DIR), DATA_DIR,
                                             only=[t for t, _ in country_benchmarks])
                except Exception as exc:
                    print(f"[candles] NSE benchmark seed failed: {exc}")
                    seeded = {}
                for ticker, bm_market in country_benchmarks:
                    p = local_candle_path(ticker, bm_market)
                    if ticker not in seeded and not p.exists():
                        all_missing.append(ticker)
    else:
        # No market filter: download everything with default routing.
        print(f"[candles] ensuring data for {len(plain_symbols)} symbols + {len(benchmark_symbols)} benchmarks...")

        missing = ensure_candles_for_universe(
            plain_symbols, period="10y", interval="1d", delay=0.3,
            max_retries=3, base_delay=0.5,
            market=None,
        )
        all_missing.extend(missing)

        benchmark_missing = []
        for ticker, bm_market in benchmark_symbols:
            ok = download_ticker_candles(
                ticker, period="10y", interval="1d", market=bm_market,
                max_retries=3, base_delay=0.5,
            )
            if not ok:
                benchmark_missing.append(ticker)
        all_missing.extend(benchmark_missing)

    if all_missing:
        print(f"[candles] {len(all_missing)} symbols still missing data: {', '.join(all_missing[:20])}")
    else:
        print("[candles] all symbols have local candle data.")

    # Persist download errors so they can be retried manually later.
    if all_missing:
        error_log_path = DATA_DIR / "market_data" / "download_errors.json"
        error_log_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            existing = []
            if error_log_path.exists():
                existing = json.loads(error_log_path.read_text(encoding="utf-8"))
                if not isinstance(existing, list):
                    existing = []
            existing.extend(
                {"ticker": t, "error": "no data returned after retries",
                 "timestamp": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat()}
                for t in all_missing
            )
            error_log_path.write_text(
                json.dumps(existing, indent=2), encoding="utf-8"
            )
        except Exception as exc:
            print(f"[candles] failed to write error log: {exc}")

    # Machine-readable summary for the app (bhav / us_pit results + yfinance misses).
    util_ok = all(r.get("ok") for r in results.values())
    yf_missing = [m for m in all_missing if not str(m).startswith(("bhavcopy:", "us_pit:"))]
    print("RESULT " + json.dumps({
        "ok": util_ok, **results,
        "yf_missing": len(yf_missing), "yf_missing_list": yf_missing[:20],
    }, default=str), flush=True)
    if not util_ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
