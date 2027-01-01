"""
run_daily_screens.py
--------------------

Stateful daily runner for the Stock Patterns screens.

Instead of timestamped folders, this maintains persistent state files under
data/scanner/screen_state/<market>/:

    forming.csv          - stocks whose pattern is setting up (no breakout yet)
    fresh_breakouts.csv  - stocks that broke out recently
    played_out.csv       - stocks that were breakouts but have moved out

Each market (from data/config.json) gets its own subdirectory, so Indian and
US scan results never mix.

Each daily run per market:
  1. Ensures local candle data exists for every symbol in that market,
     downloading missing candles from yfinance.
  2. Runs all screens (VCP, Blue sky, Multi-year base, IPO base, Donchian,
     Cycle-high breakout).
  3. Promotes forming stocks that broke out → fresh_breakouts.
  4. Demotes fresh_breakout stocks that no longer qualify → played_out.
  5. Adds brand-new qualifiers to forming or fresh_breakouts.
  6. Drops forming stocks that no longer qualify.

A stock is keyed by (ticker, scan), so the same symbol can appear under
different scans simultaneously.

Usage:
    python run_daily_screens.py                 # all markets in Universe Config
    python run_daily_screens.py "NSE Stocks"    # only the Indian market
    python run_daily_screens.py "S&P 500"       # only the US market
"""

from __future__ import annotations

import importlib
import json
import sys
from datetime import date
from pathlib import Path

import pandas as pd

from scanner_base import (  # type: ignore[import-not-found]
    CANDLES_DIR,
    CONFIG_PATH,
    DATA_DIR,
    FALLBACK_UNIVERSE,
    REJECTED_DIR,
    SCANNER_STATUSES,
    _benchmark_for_market,
    _is_indian_market,
    _market_entry,
    atomic_write_csv,
    ensure_candles_for_universe,
    load_config,
    load_all_candles,
    load_markets,
    load_universe,
    quarantine_rows,
    validate_dataframe,
)

# ---- The screens ----
mod_vcp = importlib.import_module("vcp")
mod_blue = importlib.import_module("blue_sky")
mod_myb = importlib.import_module("multi_year_base")
mod_ipo = importlib.import_module("ipo_base")
mod_donchian = importlib.import_module("donchian")
mod_cycle = importlib.import_module("cycle_high")
mod_car = importlib.import_module("car_darvas")
mod_ftl = importlib.import_module("follow_leaders")
mod_comp = importlib.import_module("composite_pullback")

SCREENS = [
    ("VCP", mod_vcp.scan_vcp, {"period": "6mo"}),
    ("Blue sky", mod_blue.scan_blue_sky, {"period": "2y"}),
    ("Multi-year base", mod_myb.scan_multi_year_base, {"period": "5y"}),
    ("IPO base", mod_ipo.scan_ipo_base, {"period": "5y"}),
    ("Donchian breakout", mod_donchian.scan_donchian, {"period": "6mo"}),
    ("Cycle-high breakout", mod_cycle.scan_cycle_high, {"period": "max"}),
    ("CAR + Darvas", mod_car.scan_car_darvas, {"period": "2y"}),
    ("Follow The Leaders", mod_ftl.scan_follow_leaders, {"period": "2y"}),
    ("Composite pullback", mod_comp.scan_composite, {"period": "2y"}),
]

# Scans whose signal is a one-day event (no forming stage): a row that stops
# signalling goes straight to played_out instead of back to forming.
EVENT_SCANS = {"Composite pullback"}

STATE_DIR: Path = DATA_DIR / "scanner" / "screen_state"
CRITERIA_PATH: Path = DATA_DIR / "scanner" / "scanner_criteria.json"

TODAY = date.today().isoformat()

# Benchmark index per market is resolved at runtime from data/benchmark.json
# (keyed by market name) via scanner_base._benchmark_for_market, falling back
# to a country-based default (^NSEI for India, ^GSPC for US). Nothing here is
# hardcoded to a specific market name.

# Columns that are purely state-tracking (not scan diagnostics).
STATE_COLS = [
    "ticker", "scan", "status",
    "date_entered", "date_last_seen",
    "date_breakout", "date_played_out",
]

# Scan-specific diagnostic columns we keep alongside state.
DIAG_COLS = [
    "close", "rs_vs_nifty_pct",
    "atr_ratio", "price_vs_ma50_pct",
    "pct_below_ath", "resistance", "vol_multiple_x", "ath_high",
    "base_low", "base_high", "spread_pct", "position_in_band",
    "broke_out", "breakout",
    "atr5_pct", "atr50_pct", "tightening", "vol_dryup",
    "donchian_high", "donchian_low", "rvol", "ema200",
    "criteria_passed", "signal",
    # Cycle-high breakout (monthly)
    "stage", "peak_date", "trough_date", "drawdown_pct",
    "months_in_base", "months_since_breakout",
    # CAR + Darvas (weekly check on daily CAR)
    "car", "car_run", "car_trigger",
    # Follow The Leaders (tight box after a big run)
    "box_days", "box_depth_pct", "runup_pct", "rs_rank",
    # Composite pullback (composite.py indicators, daily pullback long)
    "signal_date", "atr", "stop_2atr", "low20", "rs_63_pct", "comp_score",
    "rsi", "adx", "regime",
]

# Schema for scanner state files (forming.csv, fresh_breakouts.csv, played_out.csv).
STATE_SCHEMA = {
    "ticker": str,
    "scan": str,
    "status": str,
    "date_entered": (str, type(None)),
    "date_last_seen": (str, type(None)),
    "date_breakout": (str, type(None)),
    "date_played_out": (str, type(None)),
    "close": (float, int, type(None)),
    "rs_vs_nifty_pct": (float, int, type(None)),
    "atr_ratio": (float, int, type(None)),
    "price_vs_ma50_pct": (float, int, type(None)),
    "pct_below_ath": (float, int, type(None)),
    "resistance": (float, int, type(None)),
    "vol_multiple_x": (float, int, type(None)),
    "ath_high": (float, int, type(None)),
    "base_low": (float, int, type(None)),
    "base_high": (float, int, type(None)),
    "spread_pct": (float, int, type(None)),
    "position_in_band": (float, int, type(None)),
    "broke_out": (bool, type(None)),
    "breakout": (bool, type(None)),
    "atr5_pct": (float, int, type(None)),
    "atr50_pct": (float, int, type(None)),
    "tightening": (bool, type(None)),
    "vol_dryup": (bool, type(None)),
    "donchian_high": (float, int, type(None)),
    "donchian_low": (float, int, type(None)),
    "rvol": (float, int, type(None)),
    "ema200": (float, int, type(None)),
    "criteria_passed": (int, type(None)),
    "signal": (bool, type(None)),
    "stage": (str, type(None)),
    "peak_date": (str, type(None)),
    "trough_date": (str, type(None)),
    "drawdown_pct": (float, int, type(None)),
    "months_in_base": (float, int, type(None)),
    "months_since_breakout": (float, int, type(None)),
    "car": (float, int, type(None)),
    "car_run": (float, int, type(None)),
    "car_trigger": (float, int, type(None)),
    "box_days": (float, int, type(None)),
    "box_depth_pct": (float, int, type(None)),
    "runup_pct": (float, int, type(None)),
    "rs_rank": (float, int, type(None)),
    "signal_date": (str, type(None)),
    "atr": (float, int, type(None)),
    "stop_2atr": (float, int, type(None)),
    "low20": (float, int, type(None)),
    "rs_63_pct": (float, int, type(None)),
    "comp_score": (float, int, type(None)),
    "rsi": (float, int, type(None)),
    "adx": (float, int, type(None)),
    "regime": (str, type(None)),
}
STATE_REQUIRED = ["ticker", "scan", "status"]


def _market_state_dir(market: str) -> Path:
    """Return the state directory for a specific market."""
    return STATE_DIR / market


def _is_breakout_row(row: pd.Series) -> bool:
    for col in ("broke_out", "breakout"):
        if col in row.index and pd.notna(row[col]):
            return bool(row[col])
    return False


def _load_state(path: Path) -> pd.DataFrame:
    if not path.exists():
        return pd.DataFrame(columns=STATE_COLS + DIAG_COLS)
    df = pd.read_csv(path)
    for c in STATE_COLS + DIAG_COLS:
        if c not in df.columns:
            df[c] = None
    return df[STATE_COLS + DIAG_COLS]


def _save_state(path: Path, df: pd.DataFrame) -> None:
    """Validate rows and write a state CSV atomically, quarantining bad rows."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if df.empty:
        df = pd.DataFrame(columns=STATE_COLS + DIAG_COLS)
    # Ensure column order.
    df = df[STATE_COLS + DIAG_COLS]
    valid_df, rejected_rows = validate_dataframe(df, STATE_SCHEMA, STATE_REQUIRED)
    # Validate status values.
    invalid_status: list[dict] = []
    if not valid_df.empty:
        bad = valid_df[~valid_df["status"].isin(SCANNER_STATUSES)]
        if not bad.empty:
            invalid_status = bad.to_dict("records")
            valid_df = valid_df[valid_df["status"].isin(SCANNER_STATUSES)]
    # Quarantine all rejected rows.
    all_rejected = rejected_rows + invalid_status
    for r in all_rejected:
        r = dict(r)
        if "__reject_reason__" not in r:
            r["__reject_reason__"] = "invalid status value"
    if all_rejected:
        quarantine_rows(all_rejected, path, "schema validation failure")
    if valid_df.empty:
        valid_df = pd.DataFrame(columns=STATE_COLS + DIAG_COLS)
    else:
        valid_df = valid_df[STATE_COLS + DIAG_COLS]
    atomic_write_csv(valid_df, path, index=False)


def _load_criteria() -> dict:
    """Load saved scan criteria overrides from data/scanner_criteria.json.

    Format:
        {
          "Indian Stocks": {
            "VCP": {"atr_ratio_max": 1.2, "min_criteria": 3},
            "Blue sky": {"ath_pct_max": 8.0}
          },
          "US Stocks": { ... }
        }

    Returns an empty dict if the file is missing or unreadable.
    """
    if not CRITERIA_PATH.exists():
        return {}
    try:
        return json.loads(CRITERIA_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _merge_criteria(base_kwargs: dict, overrides: dict) -> dict:
    """Merge criteria overrides into a scan's kwargs, validating keys.

    Override values arrive from the UI as strings (HTML number inputs), so
    numeric strings are coerced to int or float. Keys already present in
    ``base_kwargs`` are coerced to the original kwarg type; new keys are
    coerced by inspecting the string value.
    """
    merged = dict(base_kwargs)
    for key, value in overrides.items():
        if key in merged:
            try:
                merged[key] = type(merged[key])(value)  # coerce to original type
            except (TypeError, ValueError):
                merged[key] = value  # keep as-is if coercion fails
        elif isinstance(value, str):
            try:
                if "." in value:
                    merged[key] = float(value)
                else:
                    merged[key] = int(value)
            except (TypeError, ValueError):
                merged[key] = value  # keep as-is if not numeric
        else:
            merged[key] = value  # allow new keys (already numeric)
    return merged


def _current_scan_results(scanner_universes: dict[str, list[str]], market_name: str, benchmark_symbol: str | None = None, candles: dict[str, pd.DataFrame] | None = None) -> dict[str, pd.DataFrame]:
    """Run all screens against the market universe.

    All scanners for a market share the same universe and the same benchmark
    ticker, both resolved from Universe Config (data/markets.json).

    Args:
        scanner_universes: {scan_name: list of tickers}
        market_name: market name used to look up saved criteria overrides
            and passed to scan functions (for yfinance suffix boundary).
        benchmark_symbol: benchmark ticker for the market (from Universe Config,
            falling back to data/benchmark.json).
        candles: preloaded {ticker: DataFrame} candle cache (loaded once, reused across scans).

    Returns {scan_name: DataFrame of signal=True rows}.
    """
    criteria = _load_criteria().get(market_name, {})
    out: dict[str, pd.DataFrame] = {}
    # Candles are loaded with full history (the monthly Cycle-high scan needs
    # the old peak); every other scan gets the last 10 years, as before.
    candles_10y = None
    if candles is not None:
        cutoff = pd.Timestamp.now() - pd.Timedelta(days=3650)
        candles_10y = {}
        for t, d in candles.items():
            idx = pd.DatetimeIndex(d.index)
            if idx.tz is not None:
                idx = idx.tz_convert(None)
            candles_10y[t] = d.loc[idx >= cutoff]
    for name, scan_fn, kwargs in SCREENS:
        universe = scanner_universes.get(name, [])
        scan_overrides = criteria.get(name, {})
        merged_kwargs = _merge_criteria(kwargs, scan_overrides)
        scan_candles = candles if kwargs.get("period") == "max" else candles_10y
        df = scan_fn(universe, benchmark_symbol=benchmark_symbol, candles=scan_candles, **merged_kwargs)
        if df is None or df.empty or "signal" not in df.columns:
            out[name] = pd.DataFrame(columns=DIAG_COLS)
            continue
        sig = df[df["signal"]].copy()
        sig["scan"] = name
        out[name] = sig
    return out


def run_for_market(market_name: str, download_candles: bool = False) -> None:
    """Run the daily screen state update for a single market.

    Every scanner runs against the same market universe (the ``universe`` CSV
    from the market's entry in data/markets.json) and the same benchmark
    ticker (the ``benchmark`` field from the market entry, falling back to
    data/benchmark.json). State is written to data/scanner/screen_state/<market_name>/.
    """
    config = load_config()
    market_universe = load_universe(markets=[market_name], config_data=config)

    # ---- Resolve universe and benchmark from Universe Config (data/markets.json) ----
    market_entry = _market_entry(market_name)
    # Settings → Universe Mapping (market universe → benchmark), then the
    # market's own benchmark field, then country default.
    market_benchmark = _benchmark_for_market(market_name)

    # All scanners for a market share the same universe and benchmark.
    scanner_universes: dict[str, list[str]] = {}
    for name, _, _ in SCREENS:
        scanner_universes[name] = market_universe
        print(f"[scan] {name}: using market universe ({len(market_universe)} symbols)")

    # ---- Load candles once, reused across all scans ----
    all_symbols_set: set[str] = set()
    for univ in scanner_universes.values():
        all_symbols_set.update(univ)
    # Ensure the market benchmark is downloaded too — it's needed for RS
    # calculations but isn't part of any scanner universe.
    if market_benchmark:
        all_symbols_set.add(market_benchmark)
    all_symbols = sorted(all_symbols_set)
    candles = load_all_candles(all_symbols, period="max", market=market_name)
    print(f"[candles] loaded {len(candles)}/{len(all_symbols)} local candle files (reused across {len(SCREENS)} scans)")
    print(f"[scan] {market_name}: universe={market_universe[:3]}... benchmark={market_benchmark}")

    if download_candles and all_symbols:
        # India markets come from NSE bhavcopy and the S&P 500 market from
        # sp500-data (Actions -> Download Candle Data); never mix yfinance in.
        from scanner_base import _is_indian_market, _market_universe  # type: ignore[import-not-found]
        if _is_indian_market(market_name) or (_market_universe(market_name) or "") == "sp500.csv":
            print(f"[candles] {market_name}: stock candles come from bhavcopy / sp500-data, skipping yfinance")
        else:
            print(f"[candles] ensuring data for {len(all_symbols)} symbols ({market_name})...")
            ensure_candles_for_universe(all_symbols, period="10y", interval="1d", delay=0.3, market=market_name)

    state_dir = _market_state_dir(market_name)
    state_dir.mkdir(parents=True, exist_ok=True)

    forming = _load_state(state_dir / "forming.csv")
    breakouts = _load_state(state_dir / "fresh_breakouts.csv")
    played_out = _load_state(state_dir / "played_out.csv")

    current = _current_scan_results(scanner_universes, market_name, benchmark_symbol=market_benchmark, candles=candles)

    # Collect all (ticker, scan) pairs that qualify today, grouped by scan.
    today_keys: set[tuple[str, str]] = set()
    today_by_scan: dict[str, pd.DataFrame] = {}
    for name, sig in current.items():
        today_by_scan[name] = sig
        for _, r in sig.iterrows():
            today_keys.add((r["ticker"], name))

    # ---- Build new forming ----
    new_forming_rows: list[dict] = []
    new_breakout_rows: list[dict] = []

    for name, sig in current.items():
        if sig.empty:
            continue
        for _, r in sig.iterrows():
            ticker = r["ticker"]
            is_break = _is_breakout_row(r)

            # Existing state for this (ticker, scan).
            in_forming = (
                not forming.empty
                and ((forming["ticker"] == ticker) & (forming["scan"] == name)).any()
            )
            in_breakout = (
                not breakouts.empty
                and ((breakouts["ticker"] == ticker) & (breakouts["scan"] == name)).any()
            )

            row = {c: (r[c] if c in r.index else None) for c in DIAG_COLS}
            row.update(
                ticker=ticker,
                scan=name,
                status="fresh_breakout" if is_break else "forming",
                date_entered=TODAY,
                date_last_seen=TODAY,
                date_breakout=TODAY if is_break else None,
                date_played_out=None,
            )

            if is_break:
                if in_breakout:
                    # Already a breakout: refresh, keep date_breakout.
                    row["date_breakout"] = breakouts.loc[
                        (breakouts["ticker"] == ticker) & (breakouts["scan"] == name),
                        "date_breakout",
                    ].iloc[0]
                    row["date_entered"] = breakouts.loc[
                        (breakouts["ticker"] == ticker) & (breakouts["scan"] == name),
                        "date_entered",
                    ].iloc[0]
                elif in_forming:
                    # Promoted from forming → breakout.
                    row["date_entered"] = forming.loc[
                        (forming["ticker"] == ticker) & (forming["scan"] == name),
                        "date_entered",
                    ].iloc[0]
                new_breakout_rows.append(row)
            else:
                # Forming.
                if in_forming:
                    # Keep original date_entered.
                    row["date_entered"] = forming.loc[
                        (forming["ticker"] == ticker) & (forming["scan"] == name),
                        "date_entered",
                    ].iloc[0]
                new_forming_rows.append(row)

    # ---- Demote breakouts that are no longer qualifying ----
    played_out_rows: list[dict] = []
    demoted_to_forming_rows: list[dict] = []
    if not breakouts.empty:
        for _, r in breakouts.iterrows():
            key = (r["ticker"], r["scan"])
            if key not in today_keys:
                row = {c: (r[c] if c in r.index else None) for c in DIAG_COLS}
                date_breakout = r.get("date_breakout")
                # How many days has this been a fresh_breakout?
                days_as_breakout = 0
                if date_breakout:
                    try:
                        days_as_breakout = (
                            pd.Timestamp(TODAY) - pd.Timestamp(date_breakout)
                        ).days
                    except Exception:
                        days_as_breakout = 0
                if days_as_breakout <= 1 and r["scan"] not in EVENT_SCANS:
                    # Breakout didn't sustain (1-day wonder): move back to forming.
                    row.update(
                        ticker=r["ticker"],
                        scan=r["scan"],
                        status="forming",
                        date_entered=r.get("date_entered"),
                        date_last_seen=TODAY,
                        date_breakout=date_breakout,
                        date_played_out=None,
                    )
                    demoted_to_forming_rows.append(row)
                else:
                    # Sustained breakout is now exhausted: played_out.
                    row.update(
                        ticker=r["ticker"],
                        scan=r["scan"],
                        status="played_out",
                        date_entered=r.get("date_entered"),
                        date_last_seen=TODAY,
                        date_breakout=r.get("date_breakout"),
                        date_played_out=TODAY,
                    )
                    played_out_rows.append(row)

    # Merge demoted-to-forming rows into new_forming_rows so they flow through
    # the normal forming CSV write path.
    new_forming_rows.extend(demoted_to_forming_rows)

    # ---- Keep existing played_out, append new, dedup by (ticker, scan) ----
    existing_played: dict[tuple[str, str], dict] = {}
    if not played_out.empty:
        for _, r in played_out.iterrows():
            key = (r["ticker"], r["scan"])
            existing_played[key] = {
                c: (r[c] if c in r.index else None)
                for c in STATE_COLS + DIAG_COLS
            }
    # Add newly played-out rows, overwriting any existing entry for the same key.
    for row in played_out_rows:
        key = (row["ticker"], row["scan"])
        existing_played[key] = row
    played_out_rows = list(existing_played.values())

    # ---- Assemble final frames ----
    def _frame(rows: list[dict], existing: pd.DataFrame) -> pd.DataFrame:
        # An empty list means "nothing in this state today". Falling back to
        # the existing file here kept yesterday's fresh breakouts alive after
        # every one of them had been demoted to played_out/forming.
        df = pd.DataFrame(rows) if rows else pd.DataFrame(columns=STATE_COLS + DIAG_COLS)
        for c in STATE_COLS + DIAG_COLS:
            if c not in df.columns:
                df[c] = None
        return df[STATE_COLS + DIAG_COLS]

    new_forming = _frame(new_forming_rows, forming)
    new_breakouts = _frame(new_breakout_rows, breakouts)
    new_played_out = _frame(played_out_rows, played_out)

    _save_state(state_dir / "forming.csv", new_forming)
    _save_state(state_dir / "fresh_breakouts.csv", new_breakouts)
    _save_state(state_dir / "played_out.csv", new_played_out)

    # ---- Console report ----
    print("=" * 70)
    print(f"Stock Patterns — Daily Four-Screen State Update [{market_name}]")
    print("=" * 70)
    print(f"Date : {TODAY}")
    print(f"Market: {market_name}")
    print(f"State: {state_dir}")
    print()

    for name, _, _ in SCREENS:
        f = new_forming[new_forming["scan"] == name] if not new_forming.empty else new_forming
        b = new_breakouts[new_breakouts["scan"] == name] if not new_breakouts.empty else new_breakouts
        p = new_played_out[new_played_out["scan"] == name] if not new_played_out.empty else new_played_out

        print(f"[{name}]")
        print(f"  Forming:        {len(f)}")
        print(f"  Fresh breakouts: {len(b)}")
        print(f"  Played out:     {len(p)}")
        if not b.empty:
            print("  Fresh breakout tickers:", ", ".join(b["ticker"].tolist()))
        print()

    print(f"Files written:")
    print(f"  {state_dir / 'forming.csv'}")
    print(f"  {state_dir / 'fresh_breakouts.csv'}")
    print(f"  {state_dir / 'played_out.csv'}")


def run(markets: list[str] | None = None, download_candles: bool = True) -> None:
    """Run the daily four-screen state update.

    Args:
        markets: List of market names (from Universe Config / data/markets.json)
                 to scan. None = all configured markets, each into its own
                 state subdirectory under data/scanner/screen_state/<market>/.
        download_candles: If True, download missing candles before scanning.
    """
    config = load_config()

    # Resolve the full set of market names from Universe Config
    # (data/markets.json), falling back to config.json keys when the config
    # file is absent. This keeps market selection data-driven instead of
    # locked to config.json's hardcoded keys.
    configured = [m.get("name") for m in load_markets() if m.get("name")]
    if not configured:
        configured = list(config.keys())

    target_markets = markets or configured
    for m in target_markets:
        # A market name may not be a config.json key (e.g. it comes only from
        # Universe Config). load_universe() already resolves such names via
        # markets.json, so we don't skip them here.
        run_for_market(m, download_candles=download_candles)

    # Rebuild the Recommendations page for each country just scanned.
    try:
        import recommendations as _rec  # type: ignore[import-not-found]
        for c in _rec.countries_for(target_markets):
            res = _rec.build(c)
            print(f"[recommendations] {c}: {len(res.get('swing', []))} swing, "
                  f"{len(res.get('positional', []))} positional" if res.get("ok") else
                  f"[recommendations] {c}: {res.get('error')}")
    except Exception as exc:  # pragma: no cover
        print(f"[recommendations] skipped: {exc}")


if __name__ == "__main__":
    # Accept optional market filter from command line.
    markets_arg = sys.argv[1] if len(sys.argv) > 1 else None
    markets = [m.strip() for m in markets_arg.split(",")] if markets_arg else None
    # By default run with whatever candles are already available; pass --download
    # to force a candle download before scanning.
    download_candles = "--download" in sys.argv
    run(markets=markets, download_candles=download_candles)
