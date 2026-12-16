"""Backtest service — owns backtest jobs + library operations.

Encapsulates all backtest data operations so serve.py becomes a thin
HTTP router. Uses atomic tmp + os.replace writes under STATE_LOCK and
BACKTEST_LOCK for backtest subprocess guards.
"""

from __future__ import annotations

import json
import math
import os
import threading
import traceback
import uuid
from datetime import datetime
from pathlib import Path


class BacktestService:
    def __init__(
        self,
        backtest_jobs_dir: Path,
        library_dir: Path,
        scanner_dir: Path | None = None,
        root: Path | None = None,
        scanner_data_dir: Path | None = None,
        state_lock: threading.Lock | None = None,
        backtest_lock: threading.Lock | None = None,
    ):
        self.backtest_jobs_dir = backtest_jobs_dir
        self.library_dir = library_dir
        self.scanner_dir = scanner_dir
        self.root = root
        self.scanner_data_dir = scanner_data_dir
        self.state_lock = state_lock or threading.Lock()
        self.backtest_lock = backtest_lock or threading.Lock()
        # In-memory job cache (mirrors persisted job files on disk)
        self.jobs: dict = {}

    # ------------------------------------------------------------------ #
    # Library: list
    # ------------------------------------------------------------------ #
    def get_library_list(self) -> dict:
        """List saved backtest scans from LIBRARY_DIR/*.json (lightweight)."""
        try:
            self.library_dir.mkdir(parents=True, exist_ok=True)
            scans = []
            for path in self.library_dir.iterdir():
                if not path.is_file() or path.suffix != ".json":
                    continue
                try:
                    entry = json.loads(path.read_text(encoding="utf-8"))
                except Exception:
                    continue
                scans.append({
                    "id": entry.get("id", path.stem),
                    "name": entry.get("name", path.stem),
                    "market": entry.get("market"),
                    "scan": entry.get("scan"),
                    "start_date": entry.get("start_date"),
                    "end_date": entry.get("end_date"),
                    "created_at": entry.get("created_at"),
                })
            scans.sort(key=lambda s: s.get("created_at") or "", reverse=True)
            return {"ok": True, "scans": scans, "count": len(scans)}
        except Exception as exc:  # pragma: no cover - filesystem
            return {"ok": False, "error": str(exc), "status": 500}

    # ------------------------------------------------------------------ #
    # Library: get single scan
    # ------------------------------------------------------------------ #
    def get_library_scan(self, lib_id: str) -> dict:
        """Return a single saved library scan (full data) by id."""
        try:
            self.library_dir.mkdir(parents=True, exist_ok=True)
            target_path = self.library_dir / f"{lib_id}.json"
            if not target_path.exists():
                return {"ok": False, "error": "Saved scan not found", "status": 404}
            entry = json.loads(target_path.read_text(encoding="utf-8"))
            return {"ok": True, "scan": entry}
        except Exception as exc:  # pragma: no cover - filesystem
            return {"ok": False, "error": str(exc), "status": 500}

    # ------------------------------------------------------------------ #
    # Library: save
    # ------------------------------------------------------------------ #
    def save_library_scan(self, payload: dict) -> dict:
        """Save the current backtest scan + result to the library."""
        try:
            name = (payload.get("name") or "").strip()
            if not name:
                return {"ok": False, "error": "Save name is required", "status": 400}
            market = payload.get("market")
            scan = payload.get("scan")
            start_date = payload.get("start_date")
            end_date = payload.get("end_date")
            if not market or not scan or not start_date or not end_date:
                return {
                    "ok": False,
                    "error": "market, scan, start_date, end_date are required",
                    "status": 400,
                }
            params = payload.get("params", {})
            result = payload.get("result")
            if result is None:
                return {"ok": False, "error": "result is required", "status": 400}

            self.library_dir.mkdir(parents=True, exist_ok=True)
            entry = {
                "id": str(uuid.uuid4())[:8],
                "name": name,
                "market": market,
                "scan": scan,
                "start_date": start_date,
                "end_date": end_date,
                "created_at": datetime.now().isoformat(),
                "params": params,
                "result": result,
            }
            target_path = self.library_dir / f"{entry['id']}.json"
            tmp_path = target_path.with_suffix(target_path.suffix + ".tmp")
            with self.state_lock:
                tmp_path.write_text(
                    json.dumps(entry, indent=2, allow_nan=False), encoding="utf-8"
                )
                os.replace(tmp_path, target_path)
            return {"ok": True, "id": entry["id"], "name": entry["name"]}
        except Exception as exc:  # pragma: no cover - filesystem
            return {"ok": False, "error": str(exc), "status": 500}

    # ------------------------------------------------------------------ #
    # Library: delete
    # ------------------------------------------------------------------ #
    def delete_library_scan(self, lib_id: str) -> dict:
        """Delete a saved library scan by id."""
        try:
            self.library_dir.mkdir(parents=True, exist_ok=True)
            target_path = self.library_dir / f"{lib_id}.json"
            if not target_path.exists():
                return {"ok": True, "message": "Scan not found"}
            with self.state_lock:
                target_path.unlink()
            return {"ok": True, "id": lib_id}
        except Exception as exc:  # pragma: no cover - filesystem
            return {"ok": False, "error": str(exc), "status": 500}

    # ------------------------------------------------------------------ #
    # Scan criteria: load saved criteria for a market+scan
    # ------------------------------------------------------------------ #
    def _load_scan_criteria(self, market: str, scan: str) -> dict:
        """Load saved scan criteria from scanner_criteria.json for market+scan.

        Falls back to {} if the file is missing or no criteria exist for the
        given market/scan.
        """
        if not self.scanner_data_dir:
            return {}
        criteria_path = self.scanner_data_dir / "scanner_criteria.json"
        if not criteria_path.exists():
            return {}
        try:
            all_criteria = json.loads(criteria_path.read_text(encoding="utf-8"))
        except Exception:
            return {}
        if not isinstance(all_criteria, dict):
            return {}
        market_criteria = all_criteria.get(market, {})
        if not isinstance(market_criteria, dict):
            return {}
        scan_criteria = market_criteria.get(scan, {})
        return scan_criteria if isinstance(scan_criteria, dict) else {}

    # ------------------------------------------------------------------ #
    # Backtest: run (async)
    # ------------------------------------------------------------------ #
    def run_backtest(self, payload: dict) -> dict:
        """Start an async backtest job.

        Performs synchronous setup (validation, job creation, lock acquisition)
        and returns immediately. The actual backtest work is executed in
        _run_backtest_steps, which the caller (route handler) should schedule
        via FastAPI BackgroundTasks.

        Returns a job_id immediately; client polls get_backtest_status(job_id)
        and fetches get_backtest_result(job_id).
        """
        try:
            market = payload.get("market")
            scan = payload.get("scan")
            start_date = payload.get("start_date")
            end_date = payload.get("end_date")
            if not market or not scan or not start_date or not end_date:
                return {
                    "ok": False,
                    "error": "market, scan, start_date, end_date are required",
                    "status": 400,
                }

            # Validate scan name against the registry.
            if self.scanner_dir is not None:
                import sys

                sys.path.insert(0, str(self.scanner_dir))
                from backtest import SCAN_REGISTRY  # type: ignore[import-not-found]

                if scan not in SCAN_REGISTRY:
                    return {
                        "ok": False,
                        "error": f"Unknown scan '{scan}'. Available: {list(SCAN_REGISTRY)}",
                        "status": 400,
                    }

            # Validate market against configured markets.
            from scanner_base import load_markets  # type: ignore[import-not-found]

            markets = load_markets()
            market_names = {m["name"] for m in markets if m.get("name")}
            if market not in market_names:
                return {
                    "ok": False,
                    "error": f"Unknown market '{market}'",
                    "status": 400,
                }

            job_id = str(uuid.uuid4())[:8]
            # Resolve scan criteria: payload-supplied scan_criteria takes
            # precedence; otherwise fall back to saved criteria from file.
            scan_criteria = payload.get("scan_criteria")
            if scan_criteria is None:
                scan_criteria = self._load_scan_criteria(market, scan)
            if not isinstance(scan_criteria, dict):
                scan_criteria = {}

            # Extract all test parameters from payload so they persist with the job
            take_profit_pct = payload.get("take_profit_pct")
            trailing_stop_pct = payload.get("trailing_stop_pct")
            entry_at_close = bool(payload.get("entry_at_close", False))  # default: next-bar open
            # ---- input parameters (top) ----
            # Normalize values based on active mode so unused params are null.
            stop_loss_mode = payload.get("stop_loss_mode", "pct")
            stop_loss_value = payload.get("stop_loss_value")
            if stop_loss_mode == "none":
                stop_loss_pct = None
                stop_loss_value = None
                disable_stop_loss = True
            else:
                # stop_loss_pct is the stop distance % (from Stoploss % field),
                # carried in stop_loss_value by the frontend.
                stop_loss_pct = stop_loss_value
                disable_stop_loss = payload.get("disable_stop_loss", False)

            trailing_stop_mode = payload.get("trailing_stop_mode", "none")
            stop_basis = payload.get("stop_basis") or "pct"
            stop_atr_mult = payload.get("stop_atr_mult")
            trailing_atr_mult = payload.get("trailing_atr_mult")
            atr_period = int(payload.get("atr_period") or 14)
            rank_by = payload.get("rank_by") or "rs"
            if rank_by not in ("rs", "rvol", "none"):
                rank_by = "rs"
            compound = bool(payload.get("compound", False))
            if stop_basis == "atr" and stop_loss_mode != "none":
                stop_loss_pct = None      # stop distance comes from ATR
                stop_loss_value = None
            if trailing_stop_mode != "pct":
                trailing_stop_pct = None
            if trailing_stop_mode != "atr":
                trailing_atr_mult = None
            if stop_basis != "atr" or stop_loss_mode == "none":
                stop_atr_mult = None
            stop_box_atr = payload.get("stop_box_atr")
            if stop_basis == "box" and stop_loss_mode != "none":
                stop_loss_pct = None      # stop = the signal's box low
                stop_loss_value = None
                try:
                    stop_box_atr = max(0.0, float(stop_box_atr or 0.0))
                except (TypeError, ValueError):
                    stop_box_atr = 0.0
            else:
                stop_box_atr = None

            job = {
                "job_id": job_id,
                "market": market,
                "scan": scan,
                "start_date": start_date,
                "end_date": end_date,
                "initial_capital": float(payload.get("initial_capital", 500_000.0)),
                "stop_loss_pct": stop_loss_pct,
                "take_profit_pct": take_profit_pct,
                "max_concurrent": int(payload.get("max_concurrent", 10)),
                "sizing_mode": payload.get("sizing_mode", "equal_weight"),
                "risk_per_trade_pct": payload.get("risk_per_trade_pct"),
                "trailing_stop_pct": trailing_stop_pct,
                "capital_per_trade": payload.get("capital_per_trade"),
                "disable_stop_loss": disable_stop_loss,
                "entry_at_close": entry_at_close,
                "trend_break_lookback": int(payload.get("trend_break_lookback", 20)),
                "stop_loss_mode": stop_loss_mode,
                "stop_loss_value": stop_loss_value,
                "trailing_stop_mode": trailing_stop_mode,
                "stop_basis": stop_basis,
                "stop_atr_mult": stop_atr_mult,
                "stop_box_atr": stop_box_atr,
                "trailing_atr_mult": trailing_atr_mult,
                "atr_period": atr_period,
                "rank_by": rank_by,
                "compound": compound,
                "slippage_pct": float(payload.get("slippage_pct", 0.22)),
                "charges_pct": float(payload.get("charges_pct", 0.10)),
                "slippage_bps": float(payload.get("slippage_bps", 0.0)),
                "reentry_cooldown_days": int(payload.get("reentry_cooldown_days", 3)),
                "max_hold_days": int(payload.get("max_hold_days") or 0),
                "buy_limit": int(payload.get("buy_limit") or 0),
                "skip_profit_days": bool(payload.get("skip_profit_days", False)),
                "entry_at_trigger": bool(payload.get("entry_at_trigger", False)),
                "universe_file": payload.get("universe_file") or None,
                "risk_amount": payload.get("risk_amount"),
                "scan_params": scan_criteria,
                "check_splits": bool(payload.get("check_splits", False)),
                # ---- job state (bottom) ----
                "status": "running",
                "step": "Initializing…",
                "percent": 0,
                "error": None,
                "result": None,
                "metrics": None,
                "started": datetime.now().isoformat(),
                "finished": False,
            }
            self.jobs[job_id] = job

            # Only one backtest at a time — reject if another is already running.
            if not self.backtest_lock.acquire(blocking=False):
                self.jobs[job_id]["status"] = "failed"
                self.jobs[job_id]["error"] = "A backtest is already running. Please wait for it to finish."
                self.jobs[job_id]["finished"] = True
                self.jobs[job_id]["percent"] = 100
                self._persist_backtest_job(job_id, self.jobs[job_id])
                return {
                    "ok": False,
                    "error": "A backtest is already running. Please wait for it to finish.",
                    "status": 409,
                }

            # Start the backtest in a background thread; the thread releases
            # backtest_lock in its finally block when it finishes.
            # If thread start fails (rare), release the lock so a retry works.
            try:
                threading.Thread(
                    target=self._run_backtest_steps,
                    args=(job_id, payload),
                    daemon=True,
                ).start()
            except Exception:
                self.backtest_lock.release()
                raise

            return {
                "ok": True,
                "job_id": job_id,
                "market": market,
                "scan": scan,
                "status": 200,
                "accepted": True,
            }
        except Exception as exc:  # pragma: no cover
            return {"ok": False, "error": str(exc), "status": 500}
    # ------------------------------------------------------------------ #
    # Backtest: persist job to disk
    # ------------------------------------------------------------------ #
    def _json_safe(self, obj):
        """Recursively sanitize a JSON-serializable object: NaN/Inf floats -> None.

        Backtest results routinely contain NaN/Inf (zero-std Sharpe, zero-gross-loss
        profit factor, trade return_pct when entry_px * shares == 0). json.dumps with
        allow_nan=False raises ValueError before send_response(), silently dropping
        the persisted result. Mirror the CLI's _json_safe from backtest.py.
        """
        if isinstance(obj, float):
            return obj if math.isfinite(obj) else None
        if isinstance(obj, dict):
            return {k: self._json_safe(v) for k, v in obj.items()}
        if isinstance(obj, (list, tuple)):
            return [self._json_safe(v) for v in obj]
        return obj

    def _persist_backtest_job(self, job_id: str, job: dict):
        try:
            scanner = job.get("scan", "unknown")
            # Sanitize scanner name for directory use
            scanner_dir = "".join(
                c if c.isalnum() or c in " -_" else "_" for c in scanner
            ).strip().replace(" ", "_")
            target_dir = self.backtest_jobs_dir / scanner_dir
            target_dir.mkdir(parents=True, exist_ok=True)
            target_path = target_dir / f"{job_id}.json"
            tmp_path = target_dir / f"{job_id}.json.tmp"
            with self.state_lock:
                tmp_path.write_text(
                    json.dumps(self._json_safe(job), indent=2, allow_nan=False),
                    encoding="utf-8",
                )
                os.replace(tmp_path, target_path)
        except Exception as exc:
            # Do not silently swallow persistence errors — a NaN/Inf value in the
            # result dict used to be dropped here, leaving the job stuck at 85%.
            import traceback

            print(f"[backtest] failed to persist job {job_id}: {exc}")
            traceback.print_exc()

    # ------------------------------------------------------------------ #
    # Backtest: find job on disk
    # ------------------------------------------------------------------ #
    def _find_backtest_job_on_disk(self, job_id: str) -> dict | None:
        """Look up a persisted backtest job across all scanner subdirectories."""
        try:
            if not self.backtest_jobs_dir.exists():
                return None
            for scanner_dir in self.backtest_jobs_dir.iterdir():
                if scanner_dir.is_dir():
                    candidate = scanner_dir / f"{job_id}.json"
                    if candidate.exists():
                        return json.loads(candidate.read_text(encoding="utf-8"))
        except Exception:
            pass
        return None

    # ------------------------------------------------------------------ #
    # Backtest: status
    # ------------------------------------------------------------------ #
    def get_backtest_status(self, job_id: str) -> dict:
        job = self.jobs.get(job_id)
        if not job:
            job = self._find_backtest_job_on_disk(job_id)
            if job:
                self.jobs[job_id] = job
            else:
                return {"ok": False, "error": "job not found", "status": 404}
        return {"ok": True, **job}

    def get_backtest_status_light(self, job_id: str) -> dict:
        """Lightweight backtest status — summary fields only, no full result.

        Returns job_id, status, step, percent, error, finished, started, metrics.
        Excludes the heavy `result` dict (trades, equity, open_positions, etc.)
        so polling clients get a small payload.
        """
        job = self.jobs.get(job_id)
        if not job:
            job = self._find_backtest_job_on_disk(job_id)
            if job:
                self.jobs[job_id] = job
            else:
                return {"ok": False, "error": "job not found", "status": 404}
        return {
            "ok": True,
            "job_id": job.get("job_id"),
            "market": job.get("market"),
            "scan": job.get("scan"),
            "status": job.get("status"),
            "step": job.get("step"),
            "percent": job.get("percent"),
            "error": job.get("error"),
            "finished": job.get("finished"),
            "started": job.get("started"),
            "metrics": job.get("metrics"),
        }

    # ------------------------------------------------------------------ #
    # Backtest: result
    # ------------------------------------------------------------------ #
    def get_backtest_result(self, job_id: str) -> dict:
        job = self.jobs.get(job_id)
        if not job:
            job = self._find_backtest_job_on_disk(job_id)
            if job:
                self.jobs[job_id] = job
            else:
                return {"ok": False, "error": "job not found", "status": 404}
        if not job.get("finished"):
            return {
                "ok": False,
                "status": job.get("status", "running"),
                "error": "backtest not yet complete",
            }
        if job.get("status") == "failed":
            return {
                "ok": False,
                "status": "failed",
                "error": job.get("error", "backtest failed"),
            }
        return {"ok": True, "result": job.get("result")}

    # ------------------------------------------------------------------ #
    # Backtest: list all jobs
    # ------------------------------------------------------------------ #
    def get_backtest_jobs(self) -> dict:
        """List all persisted backtest jobs across scanner subdirectories,
        with their parameters (no full result — lightweight listing)."""
        jobs = []
        try:
            if not self.backtest_jobs_dir.exists():
                return {"ok": True, "jobs": [], "count": 0}
            for scanner_dir in self.backtest_jobs_dir.iterdir():
                if not scanner_dir.is_dir():
                    continue
                for candidate in scanner_dir.iterdir():
                    if not candidate.is_file() or candidate.suffix != ".json":
                        continue
                    try:
                        job = json.loads(candidate.read_text(encoding="utf-8"))
                    except Exception:
                        continue
                    jobs.append({
                        "job_id": job.get("job_id"),
                        "market": job.get("market"),
                        "scan": job.get("scan"),
                        "status": job.get("status"),
                        "step": job.get("step"),
                        "percent": job.get("percent"),
                        "started": job.get("started"),
                        "finished": job.get("finished"),
                        "error": job.get("error"),
                        "initial_capital": job.get("initial_capital"),
                        "stop_loss_pct": job.get("stop_loss_pct"),
                        "take_profit_pct": job.get("take_profit_pct"),
                        "max_concurrent": job.get("max_concurrent"),
                        "sizing_mode": job.get("sizing_mode"),
                        "capital_per_trade": job.get("capital_per_trade"),
                        "disable_stop_loss": job.get("disable_stop_loss"),
                        "stop_loss_mode": job.get("stop_loss_mode"),
                        "stop_loss_value": job.get("stop_loss_value"),
                        "risk_amount": job.get("risk_amount"),
                        "stop_basis": job.get("stop_basis"),
                        "stop_atr_mult": job.get("stop_atr_mult"),
                        "entry_at_close": job.get("entry_at_close"),
                        "trailing_stop_mode": job.get("trailing_stop_mode"),
                        "trailing_stop_pct": job.get("trailing_stop_pct"),
                        "trailing_atr_mult": job.get("trailing_atr_mult"),
                        "slippage_pct": job.get("slippage_pct"),
                        "charges_pct": job.get("charges_pct"),
                        "rank_by": job.get("rank_by"),
                        "compound": job.get("compound"),
                        "trend_break_lookback": job.get("trend_break_lookback"),
                        "reentry_cooldown_days": job.get("reentry_cooldown_days"),
                        "max_hold_days": job.get("max_hold_days"),
                        "buy_limit": job.get("buy_limit"),
                        "skip_profit_days": job.get("skip_profit_days"),
                        "entry_at_trigger": job.get("entry_at_trigger"),
                        "universe_file": job.get("universe_file"),
                        "check_splits": job.get("check_splits"),
                        "start_date": job.get("start_date"),
                        "end_date": job.get("end_date"),
                        "metrics": job.get("metrics"),  # small summary dict, not full result
                    })
        except Exception:
            pass
        # Sort by started date descending (newest first)
        jobs.sort(key=lambda j: j.get("started") or "", reverse=True)
        return {"ok": True, "jobs": jobs, "count": len(jobs)}

    # ------------------------------------------------------------------ #
    # Backtest: background thread steps
    # ------------------------------------------------------------------ #
    def _run_backtest_steps(self, job_id: str, payload: dict):
        try:
            job = self.jobs[job_id]
            job["step"] = "Loading candle data…"
            job["percent"] = 10
            self.jobs[job_id] = job
            self._persist_backtest_job(job_id, job)

            if self.scanner_dir is not None:
                import sys

                sys.path.insert(0, str(self.scanner_dir))
                from backtest import backtest_universe  # type: ignore[import-not-found]
            else:
                from backtest import backtest_universe  # type: ignore[import-not-found]

            job["step"] = "Running backtest…"
            job["percent"] = 50
            self.jobs[job_id] = job
            self._persist_backtest_job(job_id, job)

            # Resolve scan criteria: payload-supplied scan_criteria takes
            # precedence; otherwise fall back to saved criteria from file.
            scan_criteria = payload.get("scan_criteria")
            if scan_criteria is None:
                scan_criteria = self._load_scan_criteria(
                    job.get("market", ""), job.get("scan", "")
                )
            if not isinstance(scan_criteria, dict):
                scan_criteria = {}

            take_profit_pct = payload.get("take_profit_pct")
            trailing_stop_pct = payload.get("trailing_stop_pct")
            entry_at_close = bool(payload.get("entry_at_close", False))  # default: next-bar open
            # Normalize values based on active mode so unused params are null.
            stop_loss_mode = payload.get("stop_loss_mode", "pct")
            stop_loss_value = payload.get("stop_loss_value")
            if stop_loss_mode == "none":
                stop_loss_pct = None
                stop_loss_value = None
                disable_stop_loss = True
            else:
                # stop_loss_pct is the stop distance % (from Stoploss % field),
                # carried in stop_loss_value by the frontend.
                stop_loss_pct = stop_loss_value
                disable_stop_loss = payload.get("disable_stop_loss", False)

            trailing_stop_mode = payload.get("trailing_stop_mode", "none")
            stop_basis = payload.get("stop_basis") or "pct"
            stop_atr_mult = payload.get("stop_atr_mult")
            trailing_atr_mult = payload.get("trailing_atr_mult")
            atr_period = int(payload.get("atr_period") or 14)
            rank_by = payload.get("rank_by") or "rs"
            if rank_by not in ("rs", "rvol", "none"):
                rank_by = "rs"
            compound = bool(payload.get("compound", False))
            if stop_basis == "atr" and stop_loss_mode != "none":
                stop_loss_pct = None      # stop distance comes from ATR
                stop_loss_value = None
            if trailing_stop_mode != "pct":
                trailing_stop_pct = None
            if trailing_stop_mode != "atr":
                trailing_atr_mult = None
            if stop_basis != "atr" or stop_loss_mode == "none":
                stop_atr_mult = None
            stop_box_atr = payload.get("stop_box_atr")
            if stop_basis == "box" and stop_loss_mode != "none":
                stop_loss_pct = None      # stop = the signal's box low
                stop_loss_value = None
                try:
                    stop_box_atr = max(0.0, float(stop_box_atr or 0.0))
                except (TypeError, ValueError):
                    stop_box_atr = 0.0
            else:
                stop_box_atr = None

            slippage_pct = float(payload.get("slippage_pct", 0.22))
            charges_pct = float(payload.get("charges_pct", 0.10))
            slippage_bps = float(payload.get("slippage_bps", 0.0))

            # Progress callback: map the backtest phase (0.0→1.0 of the daily
            # loop) to job percent 50%→85% so the client sees incremental
            # progress instead of sitting at 50% for the whole run.
            _PHASE_START_PCT = 50
            _PHASE_SPAN_PCT = 35  # 50% → 85% during the run; 85%→90% is saving

            def _progress_cb(day_index: int, total_days: int, pct_phase: float) -> None:
                job = self.jobs.get(job_id)
                if not job:
                    return
                job["step"] = f"Running backtest… ({day_index + 1}/{total_days} days)"
                job["percent"] = int(_PHASE_START_PCT + pct_phase * _PHASE_SPAN_PCT)
                self.jobs[job_id] = job
                self._persist_backtest_job(job_id, job)

            result = backtest_universe(
                market=payload.get("market"),
                scan=payload.get("scan"),
                start_date=payload.get("start_date"),
                end_date=payload.get("end_date"),
                initial_capital=float(payload.get("initial_capital", 500_000.0)),
                stop_loss_pct=stop_loss_pct,
                take_profit_pct=take_profit_pct,
                max_concurrent=int(payload.get("max_concurrent", 10)),
                sizing_mode=payload.get("sizing_mode", "equal_weight"),
                risk_per_trade_pct=payload.get("risk_per_trade_pct"),
                trailing_stop_pct=trailing_stop_pct,
                capital_per_trade=payload.get("capital_per_trade"),
                trend_break_lookback=int(payload.get("trend_break_lookback", 20)),
                entry_at_close=entry_at_close,
                disable_stop_loss=disable_stop_loss,
                stop_loss_mode=stop_loss_mode,
                stop_loss_value=stop_loss_value,
                trailing_stop_mode=trailing_stop_mode,
                stop_basis=stop_basis,
                stop_atr_mult=stop_atr_mult,
                stop_box_atr=stop_box_atr,
                trailing_atr_mult=trailing_atr_mult,
                atr_period=atr_period,
                rank_by=rank_by,
                compound=compound,
                slippage_pct=slippage_pct,
                charges_pct=charges_pct,
                slippage_bps=slippage_bps,
                reentry_cooldown_days=int(payload.get("reentry_cooldown_days", 3)),
                max_hold_days=int(payload.get("max_hold_days") or 0),
                buy_limit=int(payload.get("buy_limit") or 0),
                skip_profit_days=bool(payload.get("skip_profit_days", False)),
                entry_at_trigger=bool(payload.get("entry_at_trigger", False)),
                universe_file=payload.get("universe_file") or None,
                risk_amount=payload.get("risk_amount"),
                scan_params=scan_criteria,
                progress_cb=_progress_cb,
                check_splits=bool(payload.get("check_splits", False)),
            )

            # Rebuild result with all input parameters at the TOP (before
            # outputs like metrics, trades, equity) so they are immediately
            # visible from get_backtest_result(job_id) without scrolling.
            # Unused params are saved as null based on active mode.
            result = {
                # ---- input parameters (top) ----
                "market": payload.get("market"),
                "scan": payload.get("scan"),
                "start_date": payload.get("start_date"),
                "end_date": payload.get("end_date"),
                "initial_capital": float(payload.get("initial_capital", 500_000.0)),
                "stop_loss_pct": stop_loss_pct,
                "take_profit_pct": take_profit_pct,
                "max_concurrent": int(payload.get("max_concurrent", 10)),
                "sizing_mode": payload.get("sizing_mode", "equal_weight"),
                "risk_per_trade_pct": payload.get("risk_per_trade_pct"),
                "trailing_stop_pct": trailing_stop_pct,
                "capital_per_trade": payload.get("capital_per_trade"),
                "disable_stop_loss": disable_stop_loss,
                "entry_at_close": entry_at_close,
                "trend_break_lookback": int(payload.get("trend_break_lookback", 20)),
                "stop_loss_mode": stop_loss_mode,
                "stop_loss_value": stop_loss_value,
                "trailing_stop_mode": trailing_stop_mode,
                "stop_basis": stop_basis,
                "stop_atr_mult": stop_atr_mult,
                "stop_box_atr": stop_box_atr,
                "trailing_atr_mult": trailing_atr_mult,
                "atr_period": atr_period,
                "rank_by": rank_by,
                "compound": compound,
                "reentry_cooldown_days": int(payload.get("reentry_cooldown_days", 3)),
                "max_hold_days": int(payload.get("max_hold_days") or 0),
                "buy_limit": int(payload.get("buy_limit") or 0),
                "skip_profit_days": bool(payload.get("skip_profit_days", False)),
                "entry_at_trigger": bool(payload.get("entry_at_trigger", False)),
                "universe_file": payload.get("universe_file") or None,
                "check_splits": bool(payload.get("check_splits", False)),
                "slippage_pct": slippage_pct,
                "charges_pct": charges_pct,
                "slippage_bps": slippage_bps,
                "risk_amount": payload.get("risk_amount"),
                "scan_criteria": payload.get("scan_criteria", {}),
                # ---- outputs (bottom) ----
                **{
                    k: v
                    for k, v in result.items()
                    if k
                    not in {
                        "market",
                        "scan",
                        "start_date",
                        "end_date",
                        "initial_capital",
                        "stop_loss_pct",
                        "take_profit_pct",
                        "max_concurrent",
                        "sizing_mode",
                        "risk_per_trade_pct",
                        "trailing_stop_pct",
                        "capital_per_trade",
                        "disable_stop_loss",
                        "entry_at_close",
                        "trend_break_lookback",
                        "stop_loss_mode",
                        "stop_loss_value",
                        "trailing_stop_mode",
                        "stop_basis",
                        "stop_box_atr",
                        "atr_period",
                        "rank_by",
                        "compound",
                        "reentry_cooldown_days",
                        "max_hold_days",
                        "buy_limit",
                        "skip_profit_days",
                        "universe_file",
                        "entry_at_trigger",
                        "check_splits",
                        "slippage_pct",
                        "charges_pct",
                        "slippage_bps",
                    }
                },
            }

            job["step"] = "Saving results…"
            job["percent"] = 90
            job["result"] = result
            job["metrics"] = result.get("metrics")
            job["status"] = "completed"
            job["finished"] = True
            job["percent"] = 100
            self.jobs[job_id] = job
            self._persist_backtest_job(job_id, job)
        except Exception as exc:
            # Capture the full traceback so a backtest_universe() failure is
            # diagnosable (not just a one-line error message).
            tb = traceback.format_exc()
            job = self.jobs.get(job_id, {})
            job["status"] = "failed"
            job["error"] = str(exc)
            job["error_detail"] = tb[-2000:]  # tail of traceback, bounded
            job["finished"] = True
            job["percent"] = 100
            self.jobs[job_id] = job
            self._persist_backtest_job(job_id, job)
        finally:
            # BACKTEST_LOCK contract: acquired non-blocking in run_backtest()
            # and released here (finally) on every exit path — success, failure,
            # or exception — so a stuck/hung backtest_universe() can never hold
            # the lock forever and block subsequent backtests with a 409.
            self.backtest_lock.release()
