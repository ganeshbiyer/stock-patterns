"""First-time setup: create the data folder, seed configs, download every
data set the app needs and run the first build + scans, as one background job.

Steps (each one is skipped when its output already exists, so running Setup
again after a failure carries on from the step that failed):

    folders      data folders + starter configs (config/, symbols/us_etfs.csv)
    bhav_config  config/bhav.json (India)
    symbols_in   NSE index + sector symbol lists (India)
    symbols_us   S&P 100/500 lists + US industry map (US)
    bhav         NSE bhavcopy backfill from <year>-01-01, India candles,
                 point-in-time universe, universe/.bhav_built (India)
    candles      download_candles.py: bhav --update, US S&P 500 history,
                 ETFs and benchmark indices
    fundamentals optional: Screener (India) / yfinance (US)
    build        build_market_data.py per market
    scans        run_daily_screens.py per stock market

Progress lives in memory (GET /setup-status) and in config/setup_state.json.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
from datetime import datetime
from pathlib import Path

STARTER_FILES = {
    # starter file (src/data/starter/...)   -> destination under DATA_DIR
    "config.json": "config/config.json",
    "markets.json": "config/markets.json",
    "benchmark.json": "config/benchmark.json",
    "countries.json": "config/countries.json",
    "symbols/us_etfs.csv": "symbols/us_etfs.csv",
}

DATA_SUBDIRS = (
    "config", "symbols", "sectors", "candles/india", "candles/us", "universe",
    "market_data", "scanner/screen_state", "scanner/groups", "scanner/rejected",
    "watchlists", "portfolio", "momentum", "backtests", "library",
)

STEP_LABELS = {
    "folders": "Create folders and configs",
    "bhav_config": "Bhavcopy folder",
    "symbols_in": "NSE index and sector lists",
    "symbols_us": "US index lists and industries",
    "bhav": "NSE bhavcopy history and India candles",
    "candles": "Index, ETF and US candles",
    "fundamentals": "Fundamentals",
    "build": "Build market data",
    "scans": "Run scanners",
}


def seed_data_dir(data_dir: Path, root: Path) -> list[str]:
    """Create the data folders and copy starter configs that are missing.

    Never overwrites. Older installs kept configs in the data root; when such
    a copy exists it is used as the seed instead of the starter file, so
    existing settings carry over to config/. Returns the files created.
    """
    data_dir = Path(data_dir)
    created: list[str] = []
    for d in DATA_SUBDIRS:
        (data_dir / d).mkdir(parents=True, exist_ok=True)
    starter = root / "src" / "data" / "starter"
    for rel_src, rel_dst in STARTER_FILES.items():
        dst = data_dir / rel_dst
        if dst.exists():
            continue
        legacy = data_dir / Path(rel_dst).name if rel_dst.startswith("config/") else None
        src = legacy if legacy is not None and legacy.exists() else starter / rel_src
        if src.exists():
            try:
                if src.resolve() == dst.resolve():
                    continue
            except OSError:
                pass
            shutil.copy2(src, dst)
            created.append(rel_dst)
    # scanner_lists.json: legacy root copy -> scanner/
    sl_dst = data_dir / "scanner" / "scanner_lists.json"
    sl_old = data_dir / "scanner_lists.json"
    if not sl_dst.exists() and sl_old.exists():
        shutil.copy2(sl_old, sl_dst)
        created.append("scanner/scanner_lists.json")
    sectors_seed = root / "src" / "data" / "sectors.csv"
    sectors_dst = data_dir / "sectors" / "sectors.csv"
    if sectors_seed.exists() and not sectors_dst.exists():
        shutil.copy2(sectors_seed, sectors_dst)
        created.append("sectors/sectors.csv")
    return created


class SetupService:
    def __init__(self, data_dir: Path, root: Path, scanner_dir: Path,
                 group_lock: threading.Lock, scan_lock: threading.Lock | None = None):
        self.data_dir = Path(data_dir)
        self.root = Path(root)
        self.scanner_dir = Path(scanner_dir)
        self.group_lock = group_lock
        self.scan_lock = scan_lock
        self.job: dict | None = None
        self._proc: subprocess.Popen | None = None

    # ------------------------------------------------------------------ #
    # paths / state
    # ------------------------------------------------------------------ #
    @property
    def state_path(self) -> Path:
        return self.data_dir / "config" / "setup_state.json"

    def _read_state(self) -> dict:
        try:
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _write_state(self, state: dict) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
        os.replace(tmp, self.state_path)

    def bhav_dir(self) -> Path:
        env = os.environ.get("STOCKPATTERNS_BHAV_DIR")
        if env:
            return Path(env).expanduser()
        cfg = self.data_dir / "config" / "bhav.json"
        if cfg.exists():
            try:
                val = json.loads(cfg.read_text(encoding="utf-8")).get("bhav_dir")
                if val:
                    return Path(val).expanduser()
            except ValueError:
                pass
        return self.data_dir / "bhav_copy"

    def _any(self, folder: Path, pattern: str) -> bool:
        return folder.is_dir() and any(folder.glob(pattern))

    def _checks(self) -> dict:
        d = self.data_dir
        cand_in = d / "candles" / "india"
        return {
            "folders": all((d / p).exists() for p in ("config/config.json", "config/markets.json",
                                                      "config/benchmark.json")),
            "bhav_config": (d / "config" / "bhav.json").exists(),
            "symbols_in": (d / "symbols" / "nifty500.csv").exists() and (d / "sectors" / "combined.csv").exists(),
            "symbols_us": (d / "symbols" / "sp500.csv").exists() and (d / "sectors" / "us_industries.csv").exists(),
            "bhav": (d / "universe" / ".bhav_built").exists(),
            "candles": any((cand_in / f"{t}.parquet").exists() for t in ("^CRSLDX", "^NSEI"))
                       or (d / "universe" / "us_pit.parquet").exists(),
            "build": self._any(d / "market_data", "**/*.json"),
            "scans": self._any(d / "scanner" / "screen_state", "*.csv"),
        }

    def status(self) -> dict:
        checks = self._checks()
        state = self._read_state()
        complete = bool(state.get("completed_at")) or (
            checks["folders"] and checks["bhav"] and checks["scans"])
        prefs = self.root / ".data_dir"
        saved = None
        try:
            saved = prefs.read_text(encoding="utf-8").strip() if prefs.exists() else None
        except OSError:
            pass
        job = self.job
        return {
            "ok": True,
            "complete": complete,
            "data_dir": str(self.data_dir),
            "data_dir_from_env": bool(os.environ.get("STOCKPATTERNS_DATA_DIR_USER")),
            "saved_data_dir": saved,
            "saved_data_dir_missing": bool(saved) and not Path(saved).exists(),
            "default_data_dir": str(self.root / "data"),
            "bhav_dir": str(self.bhav_dir()),
            "checks": checks,
            "options": state.get("options") or {},
            "completed_steps": state.get("completed_steps") or [],
            "completed_at": state.get("completed_at"),
            "job": job,
            "running": bool(job and not job.get("finished")),
        }

    # ------------------------------------------------------------------ #
    # start
    # ------------------------------------------------------------------ #
    def start(self, payload: dict) -> dict:
        if self.job and not self.job.get("finished"):
            return {"ok": False, "error": "Setup is already running.", "status": 409}
        india = bool(payload.get("india", True))
        us = bool(payload.get("us", True))
        if not (india or us):
            return {"ok": False, "error": "Pick India, US or both.", "status": 400}
        try:
            year = int(payload.get("from_year") or 2010)
        except (TypeError, ValueError):
            return {"ok": False, "error": "from_year must be a year", "status": 400}
        if year < 2005 or year > datetime.now().year:
            return {"ok": False, "error": "from_year out of range", "status": 400}
        bhav_dir = str(payload.get("bhav_dir") or "").strip()
        opts = {
            "india": india, "us": us, "from_year": year,
            "bhav_dir": bhav_dir or str(self.data_dir / "bhav_copy"),
            "fundamentals": bool(payload.get("fundamentals", False)),
        }
        if not self.group_lock.acquire(blocking=False):
            return {"ok": False, "error": "Another download job is running. Try again when it finishes.",
                    "status": 409}
        state = self._read_state()
        if state.get("options", {}).get("from_year") != year or state.get("options", {}).get("india") != india \
                or state.get("options", {}).get("us") != us:
            # Different choices: keep finished downloads (steps skip existing
            # files anyway) but re-run every step's check.
            state["completed_steps"] = []
        state["options"] = opts
        state.pop("completed_at", None)
        self._write_state(state)

        steps = ["folders"]
        if india:
            steps += ["bhav_config", "symbols_in"]
        if us:
            steps += ["symbols_us"]
        if india:
            steps += ["bhav"]
        steps += ["candles"]
        if opts["fundamentals"]:
            steps += ["fundamentals"]
        steps += ["build", "scans"]
        done = set(state.get("completed_steps") or [])
        self.job = {
            "status": "running",
            "started": datetime.now().isoformat(timespec="seconds"),
            "finished": False,
            "error": None,
            "current": None,
            "detail": "",
            "percent": 0,
            "options": opts,
            "steps": [{"key": k, "label": STEP_LABELS[k],
                       "state": "done" if k in done else "pending", "detail": ""} for k in steps],
        }
        threading.Thread(target=self._run, daemon=True).start()
        return {"ok": True, "job": self.job}

    # ------------------------------------------------------------------ #
    # runner
    # ------------------------------------------------------------------ #
    def _set(self, step: dict, **kw):
        step.update(kw)
        if "detail" in kw:
            self.job["detail"] = kw["detail"]

    def _mark_done(self, key: str):
        state = self._read_state()
        lst = state.setdefault("completed_steps", [])
        if key not in lst:
            lst.append(key)
        self._write_state(state)

    def _markets(self) -> list[dict]:
        sys.path.insert(0, str(self.scanner_dir))
        import scanner_base  # type: ignore[import-not-found]
        scanner_base.load_markets.cache_clear()
        opts = self.job["options"]
        out = []
        for m in scanner_base.load_markets():
            c = str(m.get("country", "")).strip().lower()
            if (c == "india" and opts["india"]) or (c == "us" and opts["us"]):
                if m.get("name"):
                    out.append(m)
        return out

    def _run(self):
        job = self.job
        try:
            total = len(job["steps"])
            for i, step in enumerate(job["steps"]):
                job["current"] = step["key"]
                job["percent"] = int(i / total * 100)
                if step["state"] == "done":
                    continue
                self._set(step, state="running", detail="")
                try:
                    detail = getattr(self, "_step_" + step["key"])(step)
                except Exception as exc:  # noqa: BLE001
                    detail = None
                    err = f"{type(exc).__name__}: {exc}"
                    self._set(step, state="failed", detail=err[-600:])
                    job.update(status="failed", error=f"{step['label']}: {err}"[-800:],
                               finished=True, percent=100)
                    return
                self._set(step, state="done", detail=detail or "")
                self._mark_done(step["key"])
            state = self._read_state()
            state["completed_at"] = datetime.now().isoformat(timespec="seconds")
            self._write_state(state)
            job.update(status="completed", finished=True, percent=100, current=None,
                       detail="Setup complete")
        finally:
            self._proc = None
            self.group_lock.release()

    def _py(self, args: list[str], step: dict | None = None, on_line=None, timeout=None) -> str:
        """Run a Python script with live output; raise on a non-zero exit."""
        env = dict(os.environ, STOCKPATTERNS_DATA_DIR=str(self.data_dir), PYTHONUNBUFFERED="1")
        proc = subprocess.Popen([sys.executable, "-u", *args], cwd=str(self.root), env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                bufsize=1, encoding="utf-8", errors="replace")
        self._proc = proc
        tail: list[str] = []
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.rstrip()
            tail.append(line)
            if len(tail) > 200:
                tail.pop(0)
            if on_line:
                try:
                    on_line(line)
                except Exception:
                    pass
        rc = proc.wait(timeout=timeout)
        out = "\n".join(tail)
        if rc != 0:
            raise RuntimeError(f"exit {rc}: " + "\n".join(tail[-8:]))
        return out

    # --- steps --------------------------------------------------------- #
    def _step_folders(self, step):
        created = seed_data_dir(self.data_dir, self.root)
        return f"{len(created)} files created" if created else "already in place"

    def _step_bhav_config(self, step):
        p = Path(self.job["options"]["bhav_dir"]).expanduser()
        p.mkdir(parents=True, exist_ok=True)
        cfg = self.data_dir / "config" / "bhav.json"
        old = {}
        if cfg.exists():
            try:
                old = json.loads(cfg.read_text(encoding="utf-8")) or {}
            except ValueError:
                old = {}
        old["bhav_dir"] = str(p)
        cfg.write_text(json.dumps(old, indent=2), encoding="utf-8")
        n = len(list(p.glob("bhavcopy_*.csv")))
        return f"{p} ({n} files already there)"

    def _step_symbols_in(self, step):
        sys.path.insert(0, str(self.scanner_dir))
        sys.path.insert(0, str(self.root / "src" / "utilities"))
        from scanner_base import download_nse_index_symbols  # type: ignore[import-not-found]
        import sectors as _sectors  # type: ignore[import-not-found]
        self._set(step, detail="index lists")
        res = download_nse_index_symbols()
        ok = sum(1 for r in res.values() if r.get("ok"))
        if not (self.data_dir / "symbols" / "nifty500.csv").exists():
            raise RuntimeError(f"NSE index lists failed ({ok}/{len(res)} downloaded, no nifty500.csv)")
        self._set(step, detail="sector list from NSE, then sector lists")
        if not _sectors.sector_symbols():
            raise RuntimeError("NSE sector lists failed")
        run = dict(getattr(_sectors, "LAST_RUN", {}) or {})
        msg = f"{ok}/{len(res)} index lists, {run.get('downloaded', '?')} sectors"
        if run.get("failed"):
            msg += f" ({len(run['failed'])} failed: {', '.join(run['failed'])})"
        if not (run.get("refresh") or {}).get("ok"):
            msg += ", NSE sector page unreachable so the shipped list was used"
        return msg

    def _step_symbols_us(self, step):
        sys.path.insert(0, str(self.scanner_dir))
        sys.path.insert(0, str(self.root / "src" / "utilities"))
        from scanner_base import download_us_index_symbols  # type: ignore[import-not-found]
        from us_industries import build_us_industries  # type: ignore[import-not-found]
        res = download_us_index_symbols()
        ok = sum(1 for r in res.values() if r.get("ok"))
        if not (self.data_dir / "symbols" / "sp500.csv").exists():
            raise RuntimeError(f"US index lists failed ({ok}/{len(res)} downloaded, no sp500.csv)")
        build_us_industries()
        return f"{ok}/{len(res)} index lists, industries done"

    def _step_bhav(self, step):
        import pandas as pd

        if (self.data_dir / "universe" / ".bhav_built").exists():
            return "already built"
        opts = self.job["options"]
        bhav_dir = self.bhav_dir()
        start = f"{opts['from_year']}-01-01"
        days = len(pd.bdate_range(start, pd.Timestamp.now(tz="Asia/Kolkata").date()))
        seen = {"n": 0}
        date_re = re.compile(r"\[bhav\] (\d{4}-\d{2}-\d{2})|bhavcopy_(\d{8})\.csv")

        def on_line(line: str):
            m = date_re.search(line)
            if m:
                seen["n"] += 1
                d = m.group(1) or f"{m.group(2)[:4]}-{m.group(2)[4:6]}-{m.group(2)[6:]}"
                self._set(step, detail=f"bhavcopy {d} ({seen['n']:,} of about {days:,} days)")
            elif "sessions," in line or "corporate actions" in line or "wrote" in line:
                self._set(step, detail=line.replace("[bhav] ", ""))

        args = [str(self.root / "src" / "utilities" / "bhav_pit.py"),
                "--data-dir", str(self.data_dir), "--bhav-dir", str(bhav_dir),
                "--download-from", start, "--write-candles"]
        changes = bhav_dir / "symbolchange.csv"
        if changes.exists():
            args += ["--symbol-changes", str(changes)]
        self._py(args, step, on_line)
        if not (self.data_dir / "universe" / ".bhav_built").exists():
            raise RuntimeError("bhavcopy build finished without writing universe/.bhav_built")
        n = len(list(bhav_dir.glob("bhavcopy_*.csv")))
        return f"{n:,} bhavcopy files, candles and universe built"

    def _step_candles(self, step):
        names = [m["name"] for m in self._markets()]
        if not names:
            raise RuntimeError("no markets configured for the chosen countries")

        def on_line(line: str):
            if line.startswith("[") and len(line) < 160:
                self._set(step, detail=line)

        out = self._py([str(self.scanner_dir / "download_candles.py"), ",".join(names)], step, on_line)
        summary = {}
        for line in out.splitlines():
            if line.startswith("RESULT "):
                try:
                    summary = json.loads(line[7:])
                except ValueError:
                    pass
        missing = summary.get("yf_missing")
        n = len(missing) if isinstance(missing, (list, tuple, dict)) else int(missing or 0)
        return "candles up to date" + (f", {n} yfinance symbols missing" if n else "")

    def _step_fundamentals(self, step):
        sys.path.insert(0, str(self.scanner_dir))
        opts = self.job["options"]
        parts = []

        def progress(patch: dict):
            done, tot = patch.get("symbols_done"), patch.get("symbols_total")
            if tot:
                self._set(step, detail=f"{patch.get('market', '')} {done or 0}/{tot} symbols".strip())

        if opts["india"]:
            from download_indian_fundamentals import download_indian_fundamentals  # type: ignore[import-not-found]
            r = download_indian_fundamentals(symbols=None, delay=3.0, progress_cb=progress, max_age_days=7)
            parts.append(f"India {r.get('scraped', 0)} scraped, {r.get('failed', 0)} failed")
        if opts["us"]:
            from download_us_fundamentals import download_us_fundamentals  # type: ignore[import-not-found]
            r = download_us_fundamentals(symbols=None, delay=0.5, progress_cb=progress, max_age_days=7)
            parts.append(f"US {r.get('scraped', 0)} scraped, {r.get('failed', 0)} failed")
        # Fundamentals analysis from the saved CSVs (scores, peers, red flags).
        from fundamental_analysis import build_analysis  # type: ignore[import-not-found]
        for kind, on in (("india", opts["india"]), ("us", opts["us"])):
            if not on:
                continue
            self._set(step, detail=f"Analysing {kind.upper() if kind == 'us' else 'India'} fundamentals")
            try:
                a = build_analysis(kind)
                if a.get("ok"):
                    parts.append(f"{'US' if kind == 'us' else 'India'} analysis {a.get('built', 0)} stocks")
            except Exception as exc:  # analysis never fails the Setup step
                parts.append(f"{kind} analysis failed: {exc}")
        return "; ".join(parts)

    def _step_build(self, step):
        # A partial build (e.g. 12-month movers with under a year of history,
        # or the NSE sentiment feed being down) is a warning, not a stop.
        names = [m["name"] for m in self._markets()]
        warn = []
        for i, name in enumerate(names, 1):
            self._set(step, detail=f"{name} ({i}/{len(names)})")
            try:
                self._py([str(self.scanner_dir / "build_market_data.py"), name], step)
            except RuntimeError as exc:
                if "some failures" not in str(exc):
                    raise
                warn.append(name)
        return f"{len(names)} markets" + (f" (partial: {', '.join(warn)}; see Markets page)" if warn else "")

    def _step_scans(self, step):
        names = [m["name"] for m in self._markets() if "etf" not in m["name"].lower()]
        for i, name in enumerate(names, 1):
            self._set(step, detail=f"{name} ({i}/{len(names)})")
            if self.scan_lock:
                self.scan_lock.acquire()
            try:
                self._py([str(self.scanner_dir / "run_daily_screens.py"), name], step)
            finally:
                if self.scan_lock:
                    self.scan_lock.release()
        return f"{len(names)} markets scanned"
