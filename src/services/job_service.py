"""Group job service — owns GROUP_JOBS download → build → scan pipeline.

Encapsulates all group job data operations so serve.py becomes a thin
HTTP router. Uses atomic tmp + os.replace writes under STATE_LOCK and
GROUP_LOCK/SCAN_LOCK for subprocess guards.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import uuid
from datetime import datetime
from pathlib import Path


class JobService:
    def __init__(
        self,
        group_jobs_dir: Path,
        scanner_dir: Path,
        root: Path,
        state_lock: threading.Lock | None = None,
        group_lock: threading.Lock | None = None,
        scan_lock: threading.Lock | None = None,
    ):
        self.group_jobs_dir = group_jobs_dir
        self.scanner_dir = scanner_dir
        self.root = root
        self.state_lock = state_lock or threading.Lock()
        self.group_lock = group_lock or threading.Lock()
        self.scan_lock = scan_lock or threading.Lock()
        # In-memory job cache (mirrors persisted job files on disk)
        self.jobs: dict = {}

    # ------------------------------------------------------------------ #
    # Internal helpers
    # ------------------------------------------------------------------ #
    def _safe_write_json(self, path: Path, data) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        with self.state_lock:
            tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
            os.replace(tmp, path)

    def _persist_job(self, job_id: str, job: dict):
        try:
            self._safe_write_json(self.group_jobs_dir / f"{job_id}.json", job)
        except Exception:
            pass

    # ------------------------------------------------------------------ #
    # Group job: run (async)
    # ------------------------------------------------------------------ #
    def run_group(self, country: str) -> dict:
        """Start a grouped EOD operation (download → build → scan).

        Performs synchronous setup (validation, job creation, lock acquisition)
        and returns immediately. The actual download → build → scan work is
        executed in _run_group_steps, which the caller (route handler) should
        schedule via FastAPI BackgroundTasks.

        ``country`` is a configured country from Universe Config (e.g. "India", "US").
        """
        # Validate country against configured markets so only configured
        # countries can be run as a group (nothing hardcoded to "indian"/"us").
        import sys

        sys.path.insert(0, str(self.scanner_dir))
        from scanner_base import load_markets  # type: ignore[import-not-found]

        configured_countries = {
            str(m.get("country", "")).strip().lower()
            for m in load_markets()
            if m.get("country")
        }
        if country.strip().lower() not in configured_countries:
            return {
                "ok": False,
                "error": f"unknown group country: {country}",
                "status": 400,
            }

        job_id = str(uuid.uuid4())[:8]
        job = {
            "job_id": job_id,
            "country": country,
            "status": "running",
            "step": "Initializing…",
            "step_name": None,
            "percent": 0,
            "error": None,
            "output": None,
            "started": datetime.now().isoformat(),
            "finished": False,
            "steps_completed": 0,
        }
        self.jobs[job_id] = job

        # Only one group job at a time — reject if another is already running.
        if not self.group_lock.acquire(blocking=False):
            self.jobs[job_id]["status"] = "failed"
            self.jobs[job_id]["error"] = "A group job is already running. Please wait for it to finish."
            self.jobs[job_id]["finished"] = True
            self.jobs[job_id]["percent"] = 100
            self._persist_job(job_id, self.jobs[job_id])
            return {
                "ok": False,
                "error": "A group job is already running. Please wait for it to finish.",
                "status": 409,
            }

        return {
            "ok": True,
            "job_id": job_id,
            "country": country,
            "status": 200,
            "accepted": True,
        }

    # ------------------------------------------------------------------ #
    # Group job: status
    # ------------------------------------------------------------------ #
    def get_group_status(self, job_id: str) -> dict:
        job = self.jobs.get(job_id)
        if not job:
            # Try loading from disk
            disk_path = self.group_jobs_dir / f"{job_id}.json"
            if disk_path.exists():
                try:
                    job = json.loads(disk_path.read_text(encoding="utf-8"))
                    self.jobs[job_id] = job
                except Exception:
                    return {"ok": False, "error": "job not found", "status": 404}
            else:
                return {"ok": False, "error": "job not found", "status": 404}
        return {"ok": True, **job}

    # ------------------------------------------------------------------ #
    # Background thread: run group steps
    # ------------------------------------------------------------------ #
    def _run_group_steps(self, job_id: str, country: str):
        """Execute download → build → scan sequentially for a market group.

        Steps are built from Settings -> Universe Config (data/markets.json):
        markets are grouped by ``country`` and each step uses the configured
        market ``name``. Nothing about the market names, folders or labels is
        hardcoded here.

        Holds GROUP_LOCK for the entire sequential run so steps never overlap
        with each other or with concurrent group/direct download requests.
        """
        try:
            job = self.jobs[job_id]

            from scanner_base import load_markets, _market_country  # type: ignore[import-not-found]

            markets = load_markets()
            target_country = country.strip().lower()
            group_markets = [
                m for m in markets
                if str(m.get("country", "")).strip().lower() == target_country and m.get("name")
            ]
            market_names = [m["name"] for m in group_markets]
            if not market_names:
                job["status"] = "failed"
                job["error"] = f"No markets configured for country '{target_country}' in Universe Config"
                job["finished"] = True
                job["percent"] = 100
                self.jobs[job_id] = job
                self._persist_job(job_id, job)
                return

            def step_key(label: str) -> str:
                return "step_" + re.sub(r"[^a-z0-9]+", "_", label.strip().lower()).strip("_")

            steps: list[tuple[str, str, list | None]] = []
            # Index / sector symbol download (India only; driven by config presence).
            if target_country == "india":
                steps.append(("index_download", "Downloading index symbols", None))
                steps.append(("sector_download", "Downloading sector symbols", None))
            # Candle download for every market of this country.
            steps.append((
                "download",
                f"Downloading candles — {', '.join(market_names)}",
                [str(self.scanner_dir / "download_candles.py"), ",".join(market_names)],
            ))
            # Build market data for each market.
            for mname in market_names:
                steps.append((
                    step_key("build " + mname),
                    f"Building market data — {mname}",
                    [str(self.scanner_dir / "build_market_data.py"), mname],
                ))
            # Scan each non-ETF market.
            for mname in market_names:
                if "etf" not in mname.lower():
                    steps.append((
                        step_key("scan " + mname),
                        f"Running scan — {mname}",
                        [str(self.scanner_dir / "run_daily_screens.py"), mname],
                    ))

            job["market_names"] = market_names
            job["country"] = country
            job["steps_config"] = [
                {"key": k, "name": label} for (k, label, _cmd) in steps
            ]

            total = len(steps)
            for i, (step_name, step_label, cmd) in enumerate(steps):
                job["step"] = step_label
                job["step_name"] = step_name
                job["percent"] = int((i / total) * 100)
                self.jobs[job_id] = job
                self._persist_job(job_id, job)

                try:
                    if step_name == "index_download":
                        # Inline function call: download index symbols (NSE or US)
                        sys.path.insert(0, str(self.scanner_dir))
                        if target_country == "india":
                            from scanner_base import download_nse_index_symbols  # type: ignore[import-not-found]
                            results = download_nse_index_symbols()
                        else:
                            from scanner_base import download_us_index_symbols  # type: ignore[import-not-found]
                            results = download_us_index_symbols()
                        ok_count = sum(1 for r in results.values() if r.get("ok"))
                        total_idx = len(results)
                        output = f"Index symbols downloaded: {ok_count}/{total_idx}\n"
                        if ok_count != total_idx:
                            # Treat as failure if any index failed
                            job["status"] = "failed"
                            job["error"] = f"{step_label} — {total_idx - ok_count} of {total_idx} indexes failed"
                            job["output"] = output
                            job["finished"] = True
                            job["percent"] = 100
                            self.jobs[job_id] = job
                            self._persist_job(job_id, job)
                            return

                    elif step_name == "sector_download":
                        # Inline function call: download NSE sector symbol lists
                        # and build data/sectors/combined.csv (step #2 in Run Indian Group)
                        sys.path.insert(0, str(self.root / "src" / "utilities"))
                        from sectors import sector_symbols  # type: ignore[import-not-found]
                        ok = sector_symbols()
                        output = f"Sector symbols downloaded: {'ok' if ok else 'failed'}\n"
                        if not ok:
                            job["status"] = "failed"
                            job["error"] = f"{step_label} failed"
                            job["output"] = output
                            job["finished"] = True
                            job["percent"] = 100
                            self.jobs[job_id] = job
                            self._persist_job(job_id, job)
                            return

                    else:
                        # Guard: serialize scan subprocesses across threads so a group
                        # scan and a manual /run-scan don't write screen-state CSVs at once.
                        if step_name and step_name.startswith("scan"):
                            self.scan_lock.acquire()  # blocking wait — group job runs in background
                        try:
                            result = subprocess.run(
                                [sys.executable, *(cmd or [])],
                                capture_output=True,
                                text=True,
                                cwd=str(self.root),
                                timeout=3600,  # 60 min max per step (bhavcopy / S&P 500 builds)
                                encoding="utf-8", errors="replace",
                            )
                        finally:
                            if step_name == "scan":
                                self.scan_lock.release()
                        output = result.stdout + ("\n--- STDERR ---\n" + result.stderr if result.stderr else "")

                        # Candle download must be complete before build/scan can be meaningful.
                        if step_name == "download":
                            if "still missing data" in output:
                                m = re.search(r'(\d+) symbols still missing data', output)
                                missing_count = m.group(1) if m else "unknown"
                                # Log missing symbols but do not fail the group run —
                                # build/scan will skip symbols without candle data.
                                job.setdefault("warnings", []).append(
                                    f"{step_label}: {missing_count} symbols still missing candle data"
                                )
                                print(f"[group] {job['step']}: {missing_count} symbols missing candle data (continuing)")
                            if "all symbols have local candle data" not in output and "still missing data" not in output:
                                job["status"] = "failed"
                                job["error"] = f"{step_label} — could not verify candle completeness"
                                job["output"] = output[-8000:]
                                job["finished"] = True
                                job["percent"] = 100
                                self.jobs[job_id] = job
                                self._persist_job(job_id, job)
                                return

                        if result.returncode != 0:
                            job["status"] = "failed"
                            job["error"] = f"{step_label} failed (exit {result.returncode})"
                            job["output"] = output[-8000:]
                            job["finished"] = True
                            job["percent"] = 100
                            self.jobs[job_id] = job
                            self._persist_job(job_id, job)
                            return
                except subprocess.TimeoutExpired:
                    job["status"] = "failed"
                    job["error"] = f"{step_label} timed out (>15 min)"
                    job["finished"] = True
                    job["percent"] = 100
                    self.jobs[job_id] = job
                    self._persist_job(job_id, job)
                    return
                except Exception as exc:
                    job["status"] = "failed"
                    job["error"] = f"{step_label} error: {exc}"
                    job["finished"] = True
                    job["percent"] = 100
                    self.jobs[job_id] = job
                    self._persist_job(job_id, job)
                    return

                job["steps_completed"] = i + 1
                job["percent"] = int(((i + 1) / total) * 100)
                self.jobs[job_id] = job
                self._persist_job(job_id, job)

            job["status"] = "completed"
            job["percent"] = 100
            job["finished"] = True
            self.jobs[job_id] = job
            self._persist_job(job_id, job)
        finally:
            self.group_lock.release()
