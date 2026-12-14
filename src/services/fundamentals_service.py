"""Fundamentals service — owns fundamentals download + normalized data reads.

Encapsulates all fundamentals data operations so serve.py becomes a thin
HTTP router. Uses atomic tmp + os.replace writes under STATE_LOCK and
GROUP_LOCK for download subprocess guards.
"""

from __future__ import annotations

import json
import os
import threading
import uuid
from datetime import datetime
from pathlib import Path



def _parquet_last_date(path):
    """Latest Date in a candle Parquet file, from row-group statistics."""
    try:
        import pyarrow.parquet as pq
        from datetime import date as _date, datetime as _dt
        md = pq.ParquetFile(path).metadata
        names = [md.schema.column(i).name for i in range(md.num_columns)]
        col = next((i for i, n in enumerate(names) if n.lower() in ("date", "__index_level_0__")), None)
        if col is None:
            return None
        best = None
        for g in range(md.num_row_groups):
            st = md.row_group(g).column(col).statistics
            if st is None or not st.has_min_max:
                continue
            v = st.max
            if isinstance(v, _dt):
                v = v.date()
            elif not isinstance(v, _date):
                v = _date.fromisoformat(str(v)[:10])
            if best is None or v > best:
                best = v
        return best
    except Exception:
        return None

class FundamentalsService:
    def __init__(
        self,
        market_data_dir: Path,
        scanner_dir: Path,
        root: Path,
        state_lock: threading.Lock | None = None,
        group_lock: threading.Lock | None = None,
        trading_days_between=None,
    ):
        self.market_data_dir = market_data_dir
        self.scanner_dir = scanner_dir
        self.root = root
        self.state_lock = state_lock or threading.Lock()
        self.group_lock = group_lock or threading.Lock()
        self.trading_days_between = trading_days_between
        # In-memory job cache for fundamentals downloads (polled via /group-status)
        self.jobs: dict = {}

    # ------------------------------------------------------------------ #
    # Fundamentals: list symbols
    # ------------------------------------------------------------------ #
    def get_fundamentals_symbols(self, market: str | None = None) -> dict:
        """List symbols with fundamental data, with market and source info.

        With ``market``, only that market's country (India data for an India
        market) and only stocks in its universe CSV, each labelled with the
        requested market. Fundamentals are stored per country, so a second
        India market (Nifty 100, Nifty Total) shares the same data.
        """
        try:
            import sys

            sys.path.insert(0, str(self.scanner_dir))
            from fundamental_normalizer import list_available_symbols  # type: ignore[import-not-found]

            symbols = list_available_symbols()
            universe_count = None
            if market:
                import fundamental_analysis as fa  # type: ignore[import-not-found]
                from scanner_base import (  # type: ignore[import-not-found]
                    _market_universe, _load_symbols_from_csv, config as _cfg,
                )
                kind = fa.kind_for_market(market) or "india"
                src = "screener.in" if kind == "india" else "yfinance"
                symbols = [s for s in symbols if s.get("source") == src]
                uni_file = _market_universe(market)
                universe_count = None
                if uni_file:
                    uni = {t.upper() for t in _load_symbols_from_csv(_cfg.symbols_dir / uni_file, suffix="")
                           if isinstance(t, str)}
                    if uni:
                        universe_count = len(uni)
                        symbols = [s for s in symbols if str(s.get("symbol", "")).upper() in uni]
                symbols = [{**s, "market": market} for s in symbols]
            return {
                "ok": True,
                "symbols": symbols,
                "count": len(symbols),
                "universe_count": (universe_count if market else None),
                "status": 200,
            }
        except Exception as exc:  # pragma: no cover - filesystem
            return {"ok": False, "error": str(exc), "status": 500}

    # ------------------------------------------------------------------ #
    # Fundamentals: normalized data for a symbol
    # ------------------------------------------------------------------ #
    def get_fundamentals_normalized(self, symbol: str, market: str | None = None) -> dict:
        """Return normalized (common-schema) fundamental data for a symbol."""
        try:
            import sys

            sys.path.insert(0, str(self.scanner_dir))
            from fundamental_normalizer import normalize  # type: ignore[import-not-found]

            data = normalize(symbol, market=market)
            if data is None:
                return {
                    "ok": False,
                    "error": f"No fundamental data found for '{symbol}'",
                    "status": 404,
                }

            return {
                "ok": True,
                "symbol": symbol.upper(),
                "market": data.get("market"),
                "source": data.get("source"),
                "data": data,
                "status": 200,
            }
        except Exception as exc:  # pragma: no cover - filesystem
            return {"ok": False, "error": str(exc), "status": 500}

    # ------------------------------------------------------------------ #
    # Data freshness
    # ------------------------------------------------------------------ #
    def get_data_freshness(self, market: str | None = None) -> dict:
        """Return per-market data freshness info from candle files and scan state.

        Markets are resolved from Settings -> Universe Config (data/markets.json).
        Candle dirs are data/candles/<country.lower()>. Scan state lives under
        data/scanner/screen_state/<market name>. Returns age in days for both,
        plus staleness flags.
        """
        try:
            import sys
            from datetime import date, datetime
            from urllib.parse import urlparse, parse_qs

            sys.path.insert(0, str(self.scanner_dir))
            from scanner_base import (
                load_markets,
                _market_country,
                _is_indian_market,
                _default_markets,
            )  # type: ignore[import-not-found]

            markets_cfg = load_markets()
            if market:
                markets = [m for m in markets_cfg if m.get("name") == market]
            else:
                markets = markets_cfg
            if not markets:
                # Config absent (first-run safety): fall back to seeded defaults.
                if market:
                    country = "India" if market.lower().startswith(("indian", "nse")) else "US"
                    markets = [{"name": market, "country": country}]
                else:
                    defaults = _default_markets()
                    markets = [
                        {"name": m, "country": "India" if i == 0 else "US"}
                        for i, m in enumerate(defaults)
                    ]

            result: dict = {"ok": True, "markets": {}}
            today = date.today()

            tdb = self.trading_days_between
            if tdb is None:
                # Fallback: simple calendar-day difference.
                def tdb(start_dt, end_dt, is_indian=False):
                    return max(0, (end_dt - start_dt).days)

            for m in markets:
                mname = m.get("name")
                mkey = (_market_country(mname) or "india").lower()
                candle_dir = self.root / "data" / "candles" / mkey
                state_dir = self.root / "data" / "scanner" / "screen_state" / mname
                if not state_dir.exists():
                    state_dir_name = (
                        "Indian Stocks" if _is_indian_market(mname) else "US Stocks"
                    )
                    state_dir = self.root / "data" / "scanner" / "screen_state" / state_dir_name

                info = {
                    "market": m,
                    "candle_date": None,
                    "candle_trading_days_old": None,
                    "scan_date": None,
                    "scan_trading_days_old": None,
                    "stale": False,
                }

                # Candle freshness: the last Date in each candle file. Candles are
                # Parquet now (CSV kept as fallback); Parquet is read from its
                # footer statistics, so no file is loaded whole.
                latest_candle_date = None
                if candle_dir.exists():
                    # Every daily update rewrites the files it appends to, so the
                    # 25 most recently written Parquet files hold the latest date
                    # (reading all ~3,000 footers takes too long per page load).
                    pq_files = [f for f in candle_dir.iterdir() if f.suffix.lower() == ".parquet"]
                    try:
                        pq_files.sort(key=lambda f: f.stat().st_mtime, reverse=True)
                    except OSError:
                        pass
                    for f in pq_files[:25]:
                        candle_dt = _parquet_last_date(f)
                        if candle_dt and (latest_candle_date is None or candle_dt > latest_candle_date):
                            latest_candle_date = candle_dt
                    for f in candle_dir.iterdir():
                        if f.suffix.lower() != ".csv":
                            continue
                        try:
                            with open(f, "rb") as fh:
                                fh.seek(0, 2)
                                size = fh.tell()
                                if size == 0:
                                    continue
                                block_size = min(size, 1024)
                                fh.seek(size - block_size)
                                block = fh.read(block_size).decode("utf-8", errors="replace")
                                lines = block.splitlines()
                                last_line = lines[-1].strip() if lines else ""
                                if not last_line:
                                    continue
                                last_date_str = last_line.split(",")[0]
                                candle_dt = date.fromisoformat(last_date_str[:10])
                                if latest_candle_date is None or candle_dt > latest_candle_date:
                                    latest_candle_date = candle_dt
                        except Exception:
                            continue
                    if latest_candle_date is not None:
                        info["candle_date"] = str(latest_candle_date)
                        info["candle_trading_days_old"] = tdb(
                            latest_candle_date, today, is_indian=_is_indian_market(mname)
                        )

                # Scan state freshness: most recent mtime among state CSVs.
                latest_state_mtime = None
                if state_dir.exists():
                    for f in state_dir.iterdir():
                        if f.suffix.lower() == ".csv":
                            mt = f.stat().st_mtime
                            if latest_state_mtime is None or mt > latest_state_mtime:
                                latest_state_mtime = mt
                    if latest_state_mtime is not None:
                        state_dt = datetime.fromtimestamp(latest_state_mtime).date()
                        info["scan_date"] = str(state_dt)
                        info["scan_trading_days_old"] = tdb(
                            state_dt, today, is_indian=_is_indian_market(mname)
                        )

                # Stale if candles > 2 trading days old (Indian) or > 1 day old (US).
                candle_age = info["candle_trading_days_old"]
                scan_age = info["scan_trading_days_old"]
                is_indian = _is_indian_market(mname)
                candle_stale_threshold = 2 if is_indian else 1
                scan_stale_threshold = 2 if is_indian else 1
                if candle_age is not None and candle_age > candle_stale_threshold:
                    info["stale"] = True
                if scan_age is not None and scan_age > scan_stale_threshold:
                    info["stale"] = True

                result["markets"][mname] = info

            result["status"] = 200
            return result
        except Exception as exc:  # pragma: no cover
            return {"ok": False, "error": str(exc), "status": 500}

    def _market_symbols(self, market: str) -> list[str]:
        """Clean symbols of one configured market's universe CSV."""
        import sys
        sys.path.insert(0, str(self.scanner_dir))
        from scanner_base import _market_universe, _load_symbols_from_csv, config as _cfg  # type: ignore[import-not-found]
        uni = _market_universe(market)
        if not uni:
            return []
        return [t.upper() for t in _load_symbols_from_csv(_cfg.symbols_dir / uni, suffix="") if isinstance(t, str)]

    # ------------------------------------------------------------------ #
    # Fundamentals: download (Indian / screener.in)
    # ------------------------------------------------------------------ #
    def download_indian_fundamentals(self, payload: dict) -> dict:
        """Start an asynchronous screener.in fundamentals download for Indian stocks.

        Performs synchronous setup (job creation) and returns immediately. The
        actual download work is executed in _download_indian_fundamentals_steps,
        which the caller (route handler) should schedule via FastAPI
        BackgroundTasks.
        """
        try:
            job_id = str(uuid.uuid4())[:8]
            job = {
                "job_id": job_id,
                "operation": "indian_fundamentals_download",
                "status": "running",
                "step": "Initialising…",
                "percent": 0,
                "error": None,
                "started": datetime.now().isoformat(),
                "finished": False,
                "symbols_total": 0,
                "symbols_done": 0,
                "symbols_ok": 0,
                "symbols_fail": 0,
                "symbols_skipped": 0,
            }
            self.jobs[job_id] = job

            delay = float(payload.get("delay", 3.0)) if payload else 3.0
            symbols = payload.get("symbols")  # optional list of symbols
            if not symbols and payload and payload.get("market"):
                # One Markets tab: every stock in that market's universe CSV.
                symbols = self._market_symbols(payload.get("market")) or None
            max_age = payload.get("max_age_days", 7) if payload else 7
            job["max_age_days"] = max_age

            return {
                "ok": True,
                "job_id": job_id,
                "operation": "indian_fundamentals_download",
                "status": 200,
                "accepted": True,
                "delay": delay,
                "symbols": symbols,
            }
        except Exception as exc:  # pragma: no cover
            return {"ok": False, "error": str(exc), "status": 500}

    # ------------------------------------------------------------------ #
    # Fundamentals: download steps (Indian)
    # ------------------------------------------------------------------ #
    def _download_indian_fundamentals_steps(self, job_id: str, symbols: list | None, delay: float,
                                       max_age_days=None):
        """Background thread: scrape screener.in fundamentals symbol by symbol."""
        job = self.jobs[job_id]

        def progress(patch: dict):
            job.update(patch)
            self.jobs[job_id] = job

        try:
            import sys

            sys.path.insert(0, str(self.scanner_dir))
            from download_indian_fundamentals import download_indian_fundamentals  # type: ignore[import-not-found]

            result = download_indian_fundamentals(
                symbols=symbols,
                delay=delay,
                progress_cb=progress,
                max_age_days=(job.get("max_age_days", 7) if max_age_days is None else max_age_days),
            )
            # Build the analysis from the saved CSVs (no network).
            analysis = self._run_analysis("india", progress, symbols=symbols or None) if result.get("ok") else None

            job["status"] = "done" if result.get("ok") else "failed"
            job["error"] = result.get("error")
            job["step"] = (
                f"Complete: {result.get('scraped', 0)} scraped, "
                f"{result.get('skipped', 0)} skipped, {result.get('failed', 0)} failed"
            )
            if analysis is not None:
                if analysis.get("ok"):
                    job["step"] += f"; analysis built for {analysis.get('built', 0)} stocks"
                else:
                    job["step"] += f"; analysis failed: {analysis.get('error')}"
                job["analysis"] = analysis
            job["finished"] = True
            job["percent"] = 100
            job["symbols_total"] = result.get("total", 0)
            job["symbols_ok"] = result.get("scraped", 0)
            job["symbols_fail"] = result.get("failed", 0)
            job["symbols_skipped"] = result.get("skipped", 0)
            job["result"] = result
        except Exception as exc:
            import traceback
            traceback.print_exc()
            job["status"] = "failed"
            job["error"] = f"{type(exc).__name__}: {exc}"
            job["finished"] = True
            job["percent"] = 100
        finally:
            self.jobs[job_id] = job

    # ------------------------------------------------------------------ #
    # Fundamentals: download (US / yfinance)
    # ------------------------------------------------------------------ #
    def download_us_fundamentals(self, payload: dict) -> dict:
        """Start an asynchronous yfinance fundamentals download for US stocks.

        Performs synchronous setup (job creation) and returns immediately. The
        actual download work is executed in _download_us_fundamentals_steps,
        which the caller (route handler) should schedule via FastAPI
        BackgroundTasks.
        """
        try:
            job_id = str(uuid.uuid4())[:8]
            job = {
                "job_id": job_id,
                "operation": "us_fundamentals_download",
                "status": "running",
                "step": "Initialising…",
                "percent": 0,
                "error": None,
                "started": datetime.now().isoformat(),
                "finished": False,
                "symbols_total": 0,
                "symbols_done": 0,
                "symbols_ok": 0,
                "symbols_fail": 0,
                "symbols_skipped": 0,
            }
            self.jobs[job_id] = job

            delay = float(payload.get("delay", 0.5)) if payload else 0.5
            symbols = payload.get("symbols")  # optional list of symbols
            if not symbols and payload and payload.get("market"):
                # One Markets tab: every stock in that market's universe CSV.
                symbols = self._market_symbols(payload.get("market")) or None
            max_age = payload.get("max_age_days", 7) if payload else 7
            job["max_age_days"] = max_age

            return {
                "ok": True,
                "job_id": job_id,
                "operation": "us_fundamentals_download",
                "status": 200,
                "accepted": True,
                "delay": delay,
                "symbols": symbols,
            }
        except Exception as exc:  # pragma: no cover
            return {"ok": False, "error": str(exc), "status": 500}

    # ------------------------------------------------------------------ #
    # Fundamentals: download steps (US)
    # ------------------------------------------------------------------ #
    def _download_us_fundamentals_steps(self, job_id: str, symbols: list | None, delay: float,
                                       max_age_days=None):
        """Background thread: fetch yfinance fundamentals symbol by symbol."""
        job = self.jobs[job_id]

        def progress(patch: dict):
            job.update(patch)
            self.jobs[job_id] = job

        try:
            import sys

            sys.path.insert(0, str(self.scanner_dir))
            from download_us_fundamentals import download_us_fundamentals  # type: ignore[import-not-found]

            result = download_us_fundamentals(
                symbols=symbols,
                delay=delay,
                progress_cb=progress,
                max_age_days=(job.get("max_age_days", 7) if max_age_days is None else max_age_days),
            )
            # Build the analysis from the saved CSVs (no network).
            analysis = self._run_analysis("us", progress, symbols=symbols or None) if result.get("ok") else None

            job["status"] = "done" if result.get("ok") else "failed"
            job["error"] = result.get("error")
            job["step"] = (
                f"Complete: {result.get('scraped', 0)} scraped, "
                f"{result.get('skipped', 0)} skipped, {result.get('failed', 0)} failed"
            )
            if analysis is not None:
                if analysis.get("ok"):
                    job["step"] += f"; analysis built for {analysis.get('built', 0)} stocks"
                else:
                    job["step"] += f"; analysis failed: {analysis.get('error')}"
                job["analysis"] = analysis
            job["finished"] = True
            job["percent"] = 100
            job["symbols_total"] = result.get("total", 0)
            job["symbols_ok"] = result.get("scraped", 0)
            job["symbols_fail"] = result.get("failed", 0)
            job["symbols_skipped"] = result.get("skipped", 0)
            job["result"] = result
        except Exception as exc:
            import traceback
            traceback.print_exc()
            job["status"] = "failed"
            job["error"] = f"{type(exc).__name__}: {exc}"
            job["finished"] = True
            job["percent"] = 100
        finally:
            self.jobs[job_id] = job

    # ------------------------------------------------------------------ #
    # Fundamentals analysis (built from saved CSVs; no download)
    # ------------------------------------------------------------------ #
    def _fa(self):
        import sys

        if str(self.scanner_dir) not in sys.path:
            sys.path.insert(0, str(self.scanner_dir))
        import fundamental_analysis  # type: ignore[import-not-found]
        return fundamental_analysis

    def _run_analysis(self, kind: str, progress=None, symbols=None, prefix: str = "Analysis: ") -> dict:
        """Build analysis.json files + analysis_summary.csv for one market."""
        try:
            fa = self._fa()

            def cb(patch):
                if progress:
                    progress({"step": prefix + patch.get("step", ""), "percent": patch.get("percent", 0)})

            return fa.build_analysis(kind, symbols=symbols, progress_cb=cb)
        except Exception as exc:
            import traceback
            traceback.print_exc()
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    def get_fundamentals_analysis(self, symbol: str, market: str | None = None) -> dict:
        try:
            fa = self._fa()
            res = fa.get_analysis(symbol, market=market)
            if res is None:
                return {"ok": False, "error": f"No fundamentals saved for '{symbol}'", "status": 404}
            return {"ok": True, "analysis": res, "status": 200}
        except Exception as exc:
            import traceback
            traceback.print_exc()
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "status": 500}

    def get_fundamentals_summary(self, market: str | None = None) -> dict:
        """Per-stock scores for the symbol list (from analysis_summary.csv)."""
        try:
            fa = self._fa()
            kind = fa.kind_for_market(market) or "india"
            rows = fa.read_summary(kind)
            p = fa.fund_dir_for(kind) / fa.SUMMARY_FILE
            built = datetime.fromtimestamp(p.stat().st_mtime).isoformat(timespec="seconds") if p.exists() else None
            return {"ok": True, "kind": kind, "rows": rows, "count": len(rows), "built_at": built, "status": 200}
        except Exception as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "status": 500}

    def build_fundamentals_analysis(self, payload: dict | None) -> dict:
        """Start a background rebuild of the analysis for a market (no download)."""
        payload = payload or {}
        fa = self._fa()
        kind = payload.get("kind") or fa.kind_for_market(payload.get("market")) or "india"
        job_id = str(uuid.uuid4())[:8]
        job = {
            "job_id": job_id, "operation": "fundamentals_analysis", "status": "running",
            "step": "Starting analysis…", "percent": 0, "error": None,
            "started": datetime.now().isoformat(), "finished": False, "kind": kind,
        }
        self.jobs[job_id] = job
        symbols = payload.get("symbols")

        def run():
            def progress(patch):
                job.update(patch)

            res = self._run_analysis(kind, progress, symbols=symbols, prefix="")
            job["status"] = "done" if res.get("ok") else "failed"
            job["error"] = res.get("error")
            if res.get("ok"):
                job["step"] = (f"Analysis built for {res.get('built', 0)} stocks in {res.get('seconds')}s"
                               + (f", {len(res.get('failed') or [])} failed" if res.get("failed") else ""))
            else:
                job["step"] = f"Analysis failed: {res.get('error')}"
            job["result"] = res
            job["percent"] = 100
            job["finished"] = True

        import threading

        threading.Thread(target=run, daemon=True).start()
        return {"ok": True, "job_id": job_id, "operation": "fundamentals_analysis", "kind": kind, "status": 200}

    # ------------------------------------------------------------------ #
    # Group status compatibility (frontend polls /group-status for fundamentals jobs)
    # ------------------------------------------------------------------ #
    def get_group_status(self, job_id: str) -> dict:
        """Look up a fundamentals download job by job_id, for /group-status compatibility."""
        job = self.jobs.get(job_id)
        if not job:
            return {"ok": False, "error": "job not found", "status": 404}
        return {"ok": True, **job}

    # ------------------------------------------------------------------ #
    # Stock metrics
    # ------------------------------------------------------------------ #
    def get_stock_metrics(self, path: str) -> dict:
        """Return detailed technical metrics for a single stock ticker.

        Query params: ?ticker=X&market=Y  (market optional; inferred from ticker suffix if omitted)
        Reuses calculate_metrics() from momentum_scanner (local candles only — no external API).
        """
        try:
            from urllib.parse import urlparse, parse_qs
            parsed = urlparse(path)
            params = parse_qs(parsed.query)
            ticker = params.get("ticker", [None])[0]
            market = params.get("market", [None])[0]

            if not ticker:
                return {
                    "ok": False,
                    "error": "ticker is required",
                    "status": 400,
                }

            # Symbols are clean (no .NS / .BO); strip defensively in case a
            # caller still sends a suffixed ticker. Market is used for candle
            # subfolder routing; .NS / .BO is added only at the yfinance
            # boundary inside download_ticker_candles().
            raw_ticker = str(ticker)
            ticker = raw_ticker.replace(".NS", "").replace(".BO", "")

            # Infer market from ticker suffix when not provided (check the raw
            # ticker before the suffix is stripped, since a clean ticker has no
            # suffix to detect).
            if not market:
                import sys

                sys.path.insert(0, str(self.scanner_dir))
                from scanner_base import _market_first_by_country  # type: ignore[import-not-found]

                upper = raw_ticker.upper()
                if upper.endswith(".NS") or upper.endswith(".BO"):
                    _im = _market_first_by_country("India")
                    market = _im.get("name", "Indian Stocks") if _im else "Indian Stocks"
                else:
                    _um = _market_first_by_country("US")
                    market = _um.get("name", "US Stocks") if _um else "US Stocks"

            import sys

            sys.path.insert(0, str(self.scanner_dir))
            from scanner_base import load_local_candles  # type: ignore[import-not-found]
            from momentum_scanner import calculate_metrics, _market_benchmark  # type: ignore[import-not-found]

            import pandas as pd

            benchmark_ticker, nifty_ticker = _market_benchmark(market)

            # Load benchmark + nifty candles once.
            bench_df = load_local_candles(benchmark_ticker, market=market)
            nifty_df = load_local_candles(nifty_ticker, market=market)
            if bench_df is None or nifty_df is None:
                # load_local_candles is lru_cached: a file restored after an
                # earlier miss would stay "missing" until restart. Retry once.
                load_local_candles.cache_clear()
                bench_df = load_local_candles(benchmark_ticker, market=market)
                nifty_df = load_local_candles(nifty_ticker, market=market)
            # Either index is enough for relative strength.
            if bench_df is None and nifty_df is not None:
                bench_df = nifty_df
            if nifty_df is None and bench_df is not None:
                nifty_df = bench_df
            if bench_df is None or nifty_df is None:
                return {
                    "ok": False,
                    "error": (f"Benchmark candles missing ({benchmark_ticker} / {nifty_ticker}). "
                              + ("Run: bhav_pit.py --restore-indices, or Download Candles for the market."
                                 if any(w in (market or "").lower() for w in ("india", "nse", "nifty"))
                                 else f"Run Download Candle Data for {market} (fetches {benchmark_ticker}).")),
                    "ticker": ticker,
                    "market": market,
                    "status": 200,
                }

            benchmark_close = bench_df["Close"].astype(float)

            # Load target ticker candles.
            df = load_local_candles(ticker, market=market)
            if df is None or df.empty:
                return {
                    "ok": False,
                    "error": f"No candle data for {ticker}",
                    "ticker": ticker,
                    "market": market,
                    "status": 200,
                }

            metrics = calculate_metrics(ticker, df, benchmark_close)
            if metrics is None:
                return {
                    "ok": False,
                    "error": f"Insufficient history for {ticker}",
                    "ticker": ticker,
                    "market": market,
                    "status": 200,
                }

            # Add close and day change from the raw candle data.
            close_series = df["Close"].astype(float)
            latest_close = float(close_series.iloc[-1])
            prev_close = float(close_series.iloc[-2]) if len(close_series) >= 2 else latest_close
            day_change = latest_close - prev_close
            day_change_pct = (day_change / prev_close * 100.0) if prev_close else 0.0

            # 52-week high/low from local candles (~252 trading days).
            lookback = min(252, len(close_series))
            recent_closes = close_series.tail(lookback)
            high_52w = float(recent_closes.max())
            low_52w = float(recent_closes.min())

            metrics["ticker"] = ticker
            metrics["market"] = market
            metrics["close"] = round(latest_close, 2)
            metrics["day_change"] = round(day_change, 2)
            metrics["day_change_pct"] = round(day_change_pct, 2)
            metrics["high_52w"] = round(high_52w, 2)
            metrics["low_52w"] = round(low_52w, 2)
            metrics["date"] = str(close_series.index[-1].date())

            # Six-section report card (Performance, Valuation, Growth,
            # Profitability, Entry point, Red flags). Fundamentals come from
            # the Screener tables saved by the India fundamentals download.
            try:
                from scanner_base import _market_country  # type: ignore[import-not-found]
                from stock_report import build_report  # type: ignore[import-not-found]
                fund_dir = None
                country = (_market_country(market) or "").lower()
                if country.startswith("ind") or (not country and any(w in (market or "").lower() for w in ("india", "nse", "nifty"))):
                    from fundamental_normalizer import FUNDAMENTAL_IN_DIR  # type: ignore[import-not-found]
                    fund_dir = FUNDAMENTAL_IN_DIR
                report = build_report(ticker, df, benchmark_close, fund_dir)
            except Exception as exc:  # never break the panel over the report
                report = {"error": f"{type(exc).__name__}: {exc}"}

            # NSE delivery read-out (India only; last 60 bhav sessions).
            delivery = None
            try:
                from scanner_base import _market_country, DATA_DIR  # type: ignore[import-not-found]
                country = (_market_country(market) or "").lower()
                if country.startswith("ind") or (not country and any(w in (market or "").lower() for w in ("india", "nse", "nifty"))):
                    util_dir = str(self.root / "src" / "utilities")
                    if util_dir not in sys.path:
                        sys.path.insert(0, util_dir)
                    import delivery as _deliv  # type: ignore[import-not-found]
                    delivery = _deliv.summary(ticker, Path(DATA_DIR), df)
            except Exception as exc:  # never break the panel over delivery
                delivery = {"error": f"{type(exc).__name__}: {exc}"}

            # Round numeric fields for clean JSON output.
            for k, v in list(metrics.items()):
                if isinstance(v, float):
                    if pd.isna(v):
                        metrics[k] = None
                    else:
                        metrics[k] = round(v, 2)

            return {"ok": True, "status": 200, **metrics, "report": report, "delivery": delivery}
        except Exception as exc:  # pragma: no cover
            return {"ok": False, "error": str(exc), "ticker": ticker, "status": 500}
