"""Market data service — owns breadth, top movers, sector performance/rotation,
download status, candle download, and market data build operations.

Encapsulates all market data operations so serve.py becomes a thin
HTTP router. Uses atomic tmp + os.replace writes under STATE_LOCK and
GROUP_LOCK for download/scan subprocess guards.
"""

from __future__ import annotations

import csv
import json
import os
import subprocess
import sys
import threading
from datetime import date
from pathlib import Path


class MarketDataService:
    def __init__(
        self,
        market_data_dir: Path,
        scanner_dir: Path,
        data_dir: Path,
        root: Path,
        state_lock: threading.Lock | None = None,
        group_lock: threading.Lock | None = None,
    ):
        self.market_data_dir = market_data_dir
        self.scanner_dir = scanner_dir
        self.data_dir = data_dir
        self.root = root
        self.state_lock = state_lock or threading.Lock()
        self.group_lock = group_lock or threading.Lock()

    # ------------------------------------------------------------------ #
    # Internal helpers
    # ------------------------------------------------------------------ #
    def _safe_market(self, market: str) -> str:
        return market.replace(" ", "_").lower()

    def _cache_path(self, domain: str, market: str, period: str | None = None) -> Path:
        base = self.market_data_dir / domain
        base.mkdir(parents=True, exist_ok=True)
        name = f"{self._safe_market(market)}"
        if period:
            name = f"{name}_{period}"
        return base / f"{name}.json"

    def _safe_write_json(self, path: Path, data) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        with self.state_lock:
            tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
            os.replace(tmp, path)

    def _read_cache_if_fresh(self, path: Path):
        """Return cached data if file exists and its date is today, else None.

        Sector caches are also stale when the sector lists (combined.csv or
        us_industries.csv) changed after the cache was written, so a newly
        added sector shows up without waiting for the next day.
        """
        if not path.exists() or getattr(self, "_force_rebuild", False):
            return None
        if path.parent.name in ("sector_performance", "sector_rotation"):
            try:
                cache_mtime = path.stat().st_mtime
                for src in ("combined.csv", "us_industries.csv"):
                    f = self.data_dir / "sectors" / src
                    if f.exists() and f.stat().st_mtime > cache_mtime:
                        return None
            except OSError:
                pass
        if path.parent.name in ("breadth", "top_movers"):
            # Built before today's candle update: stale, rebuild from disk.
            try:
                if self._candles_mtime(path) > path.stat().st_mtime:
                    return None
            except OSError:
                pass
        try:
            cached = json.loads(path.read_text(encoding="utf-8"))
            if cached.get("date") == date.today().isoformat():
                return cached
        except Exception:
            pass
        return None

    def _candle_folder_newest(self, path: Path) -> float:
        """Newest candle-file mtime in the market's candle folder (cached 30 s)."""
        import os
        import time

        cache = getattr(self, "_candle_mtime_cache", None)
        if cache is None:
            cache = self._candle_mtime_cache = {}
        hit = cache.get(str(path))
        if hit and time.time() - hit[1] < 30:
            return hit[0]
        newest = 0.0
        if path.is_dir():
            with os.scandir(path) as it:
                for e in it:
                    if e.name.endswith((".parquet", ".csv")):
                        try:
                            newest = max(newest, e.stat().st_mtime)
                        except OSError:
                            pass
        cache[str(path)] = (newest, time.time())
        return newest

    def _candles_mtime(self, cache_path: Path) -> float:
        """Newest candle mtime for the market a breadth/top-movers cache is for."""
        market = None
        try:
            market = json.loads(cache_path.read_text(encoding="utf-8")).get("market")
        except Exception:
            pass
        sys.path.insert(0, str(self.scanner_dir))
        import scanner_base  # type: ignore[import-not-found]

        root = Path(scanner_base.config.candles_dir)
        sub = scanner_base._candle_subfolder("X", market) if market else None
        folders = [root / sub] if sub else [root / "india", root / "us"]
        return max((self._candle_folder_newest(f) for f in folders), default=0.0)

    def _clear_candle_cache(self) -> None:
        """load_local_candles is lru-cached for the server's life: drop it so a
        rebuild reads today's candles, not the copies loaded before the update.
        Cleared only when a candle file changed since the last clear."""
        import time

        try:
            sys.path.insert(0, str(self.scanner_dir))
            import scanner_base  # type: ignore[import-not-found]
            root = Path(scanner_base.config.candles_dir)
            newest = max(self._candle_folder_newest(root / "india"),
                         self._candle_folder_newest(root / "us"))
            if newest > getattr(self, "_candles_cleared_at", 0.0):
                scanner_base.load_local_candles.cache_clear()
                self._candles_cleared_at = time.time()
        except Exception:
            pass

    def _call_scanner(self, module_name: str, func_name: str, *args, **kwargs):
        """Import a scanner module from SCANNER_DIR and call a function."""
        sys.path.insert(0, str(self.scanner_dir))
        mod = __import__(module_name)  # noqa: WPS421
        func = getattr(mod, func_name)
        return func(*args, **kwargs)

    # ------------------------------------------------------------------ #
    # Candles for the chart (Parquet first, CSV fallback)
    # ------------------------------------------------------------------ #
    def get_candles(self, ticker: str, market: str | None = None) -> dict:
        """Return daily OHLCV for one ticker as JSON-ready rows.

        Reads ``data/candles/<country>/<TICKER>.parquet`` (CSV only as a
        fallback for files not yet converted). Reads the file fresh on every
        call, unlike ``load_local_candles`` which is lru-cached for scans and
        would serve stale candles after a download in a long-running server.
        """
        import re
        import pandas as pd

        if not ticker:
            return {"ok": False, "error": "ticker is required", "status": 400}
        stem = str(ticker).strip()
        for suf in (".NS", ".BO"):
            if stem.upper().endswith(suf):
                stem = stem[: -len(suf)]
        # Filename stem only: block path traversal.
        if not re.fullmatch(r"[A-Za-z0-9&\-_.^=]+", stem) or ".." in stem:
            return {"ok": False, "error": "invalid ticker", "status": 400}

        sys.path.insert(0, str(self.scanner_dir))
        import scanner_base  # type: ignore[import-not-found]

        root = Path(scanner_base.config.candles_dir)
        try:
            primary = scanner_base._candle_subfolder(ticker, market or None)
        except Exception:
            primary = "india" if str(ticker).upper().endswith((".NS", ".BO")) else "us"
        folders = [primary] + [f for f in ("india", "us") if f != primary]

        df = None
        source = None
        for sf in folders:
            pq = root / sf / f"{stem}.parquet"
            cs = pq.with_suffix(".csv")
            try:
                if pq.exists():
                    df = pd.read_parquet(pq)
                    source = "parquet"
                elif cs.exists():
                    df = pd.read_csv(cs, parse_dates=["Date"]).set_index("Date")
                    source = "csv"
            except Exception as exc:
                return {"ok": False, "error": f"failed to read candles: {exc}", "status": 500}
            if df is not None:
                break
        if df is None or df.empty:
            return {"ok": False, "error": f"no candle data for {stem}", "status": 404}

        if "Date" in df.columns:
            df = df.set_index("Date")
        df.index = pd.to_datetime(df.index)
        df = df.sort_index()
        df = df[~df.index.duplicated(keep="last")]
        for col in ("Open", "High", "Low"):
            if col not in df.columns:
                df[col] = df["Close"]
        if "Volume" not in df.columns:
            df["Volume"] = 0.0
        df = df[["Open", "High", "Low", "Close", "Volume"]].astype(float)
        df = df.dropna(subset=["Close"])
        dates = df.index.strftime("%Y-%m-%d").tolist()
        vals = df.round(4).fillna(0).values.tolist()
        return {
            "ok": True,
            "ticker": stem,
            "source": source,
            # Compact columnar rows: [date, open, high, low, close, volume]
            "candles": [[d] + v for d, v in zip(dates, vals)],
        }

    # ------------------------------------------------------------------ #
    # Breadth
    # ------------------------------------------------------------------ #
    def _refresh_breakout_scans(self, market: str, detail: list) -> list:
        """Overlay current fresh-breakout scan membership on cached rows."""
        try:
            sys.path.insert(0, str(self.scanner_dir))
            import breadth  # type: ignore[import-not-found]
            by_ticker = breadth.fresh_breakout_scans(market)
            for row in detail:
                row["breakout_scans"] = breadth._scans_for(by_ticker, row.get("ticker", ""))
        except Exception:
            pass
        return detail

    def get_breadth(self, market: str) -> dict:
        if not market:
            return {"ok": False, "error": "market is required", "status": 400}

        cache_path = self._cache_path("breadth", market)
        cached = self._read_cache_if_fresh(cache_path)
        if cached is not None:
            # The breadth numbers are cached for the day, but the Scans column
            # must follow the scanner state, which changes when scans re-run.
            detail = self._refresh_breakout_scans(market, cached.get("detail", []))
            return {
                "ok": True,
                "market": cached.get("market", market),
                "date": cached.get("date"),
                "stats": cached.get("stats", {}),
                "detail": detail,
                "total_ranked": cached.get("total_ranked", 0),
                "cached": True,
            }

        self._clear_candle_cache()
        result = self._call_scanner("breadth", "run_breadth", market)
        if not result.get("ok"):
            return {"ok": False, "error": result.get("error", "breadth failed"), "market": market}
        return {
            "ok": True,
            "market": result["market"],
            "date": result["date"],
            "stats": result["stats"],
            "detail": result["detail"],
            "total_ranked": result["total_ranked"],
            "cached": False,
        }

    # ------------------------------------------------------------------ #
    # Top movers
    # ------------------------------------------------------------------ #
    def get_top_movers(self, market: str, period: str = "1d", top_n=20) -> dict:
        if not market:
            return {"ok": False, "error": "market is required", "status": 400}
        try:
            top_n = int(top_n)
        except (TypeError, ValueError):
            top_n = 20

        cache_path = self._cache_path("top_movers", market, period)
        cached = self._read_cache_if_fresh(cache_path)
        if cached is not None:
            return {
                "ok": True,
                "market": cached.get("market", market),
                "period": cached.get("period", period),
                "date": cached.get("date"),
                "total_ranked": cached.get("total_ranked", 0),
                "top_n": cached.get("top_n", top_n),
                "gainers": cached.get("gainers", []),
                "losers": cached.get("losers", []),
                "ranking": cached.get("ranking", []),
                "cached": True,
            }

        self._clear_candle_cache()
        result = self._call_scanner("top_movers", "run_top_movers", market, period=period, top_n=top_n)
        if not result.get("ok"):
            return {"ok": False, "error": result.get("error", "top movers failed"), "market": market}
        return {
            "ok": True,
            "market": result["market"],
            "period": result["period"],
            "date": result["date"],
            "total_ranked": result["total_ranked"],
            "top_n": result["top_n"],
            "gainers": result["gainers"],
            "losers": result["losers"],
            "ranking": result.get("ranking", []),
            "cached": False,
        }

    # ------------------------------------------------------------------ #
    # Sector performance
    # ------------------------------------------------------------------ #
    def get_sector_performance(self, market: str, period: str = "1m") -> dict:
        if not market:
            return {"ok": False, "error": "market is required", "status": 400}

        cache_path = self._cache_path("sector_performance", market, period)
        cached = self._read_cache_if_fresh(cache_path)
        if cached is not None:
            return {
                "ok": True,
                "market": cached.get("market", market),
                "period": cached.get("period", period),
                "date": cached.get("date"),
                "sectors": cached.get("sectors", []),
                "cached": True,
            }

        result = self._call_scanner("sector_performance", "run_sector_performance", market=market, period=period)
        if not result.get("ok"):
            return {"ok": False, "error": result.get("error", "sector performance failed"), "market": market}
        return {
            "ok": True,
            "market": result["market"],
            "period": result["period"],
            "date": result["date"],
            "sectors": result["sectors"],
            "cached": False,
        }

    # ------------------------------------------------------------------ #
    # Sector peers
    # ------------------------------------------------------------------ #
    def get_sector_peers(self, market: str, sector: str, period: str = "1m") -> dict:
        if not market:
            return {"ok": False, "error": "market is required", "status": 400}
        if not sector:
            return {"ok": False, "error": "sector is required", "status": 400}

        result = self._call_scanner("sector_performance", "get_sector_peer_stocks", market=market, sector=sector, period=period)
        if not result.get("ok"):
            return {"ok": False, "error": result.get("error", "sector peers failed"), "market": market}
        return {
            "ok": True,
            "market": result["market"],
            "sector": result["sector"],
            "period": result["period"],
            "total": result["total"],
            "peers": result["peers"],
        }

    # ------------------------------------------------------------------ #
    # Sector rotation
    # ------------------------------------------------------------------ #
    def get_sector_rotation(self, market: str, period: str = "1m", top_n=5) -> dict:
        if not market:
            return {"ok": False, "error": "market is required", "status": 400}
        try:
            top_n = int(top_n)
        except (TypeError, ValueError):
            top_n = 5

        cache_path = self._cache_path("sector_rotation", market, period)
        cached = self._read_cache_if_fresh(cache_path)
        if cached is not None:
            return {
                "ok": True,
                "market": cached.get("market", market),
                "period": cached.get("period", period),
                "date": cached.get("date"),
                "rotation": cached.get("rotation", []),
                "cached": True,
            }

        result = self._call_scanner("sector_rotation", "run_sector_rotation", market=market, period=period, top_stocks=top_n)
        if not result.get("ok"):
            return {"ok": False, "error": result.get("error", "sector rotation failed"), "market": market}
        return {
            "ok": True,
            "market": result["market"],
            "period": result["period"],
            "date": result["date"],
            "rotation": result["rotation"],
            "cached": False,
        }

    # ------------------------------------------------------------------ #
    # Sector movement
    # ------------------------------------------------------------------ #
    def get_sector_movement(self, market: str, period: str = "1m") -> dict:
        if not market:
            return {"ok": False, "error": "market is required", "status": 400}

        result = self._call_scanner("sector_performance", "run_sector_movement", market=market, period=period)
        if not result.get("ok"):
            return {"ok": False, "error": result.get("error", "sector movement failed"), "market": market}
        return {
            "ok": True,
            "market": result["market"],
            "period": result["period"],
            "latest_date": result.get("latest_date"),
            "previous_date": result.get("previous_date"),
            "movement": result.get("movement", []),
            "cached": False,
        }

    # ------------------------------------------------------------------ #
    # Sector history
    # ------------------------------------------------------------------ #
    def get_sector_history(self, market: str, sector: str, period: str = "1m") -> dict:
        if not market:
            return {"ok": False, "error": "market is required", "status": 400}
        if not sector:
            return {"ok": False, "error": "sector is required", "status": 400}

        result = self._call_scanner("sector_performance", "get_sector_history", market=market, sector=sector, period=period)
        if not result.get("ok"):
            return {"ok": False, "error": result.get("error", "sector history failed"), "market": market}
        return {
            "ok": True,
            "market": result["market"],
            "sector": result["sector"],
            "period": result["period"],
            "dates": result.get("dates", []),
            "history": result.get("history", []),
            "cached": False,
        }

    # ------------------------------------------------------------------ #
    # Sector RRG
    # ------------------------------------------------------------------ #
    def get_sector_rrg(self, market: str, period: str = "1m", timeframe: str = "weekly", tail=5) -> dict:
        """RRG from sector price series (see src/scanners/sector_rrg.py).

        ``period`` is accepted for old callers and ignored.
        """
        if not market:
            return {"ok": False, "error": "market is required", "status": 400}
        try:
            result = self._call_scanner("sector_rrg", "run_sector_rrg", market, timeframe=timeframe, tail=tail)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": f"sector RRG failed: {e}", "market": market}
        if not result.get("ok"):
            return {"ok": False, "error": result.get("error", "sector RRG failed"), "market": market}
        result["cached"] = False
        return result

    # ------------------------------------------------------------------ #
    # Stock-to-sector mapping
    # ------------------------------------------------------------------ #
    def get_stock_sector(self, market: str, ticker: str) -> dict:
        if not market:
            return {"ok": False, "error": "market is required", "status": 400}
        if not ticker:
            return {"ok": False, "error": "ticker is required", "status": 400}

        sys.path.insert(0, str(self.scanner_dir))
        from sector_performance import get_stock_to_sector_map  # type: ignore[import-not-found]

        stock_to_sector = get_stock_to_sector_map(market=market)

        lookup = ticker
        if lookup.endswith(".NS"):
            lookup = lookup[:-3]
        elif lookup.endswith(".BO"):
            lookup = lookup[:-3]
        sector = stock_to_sector.get(lookup) or stock_to_sector.get(ticker)

        return {
            "ok": True,
            "market": market,
            "ticker": ticker,
            "sector": sector,
        }

    # ------------------------------------------------------------------ #
    # Download status
    # ------------------------------------------------------------------ #
    def get_download_status(self, market: str | None = None) -> dict:
        status_path = self.market_data_dir / "download_status.json"
        if not status_path.exists():
            return {
                "ok": True,
                "status": "never",
                "message": "No download has been run yet.",
            }

        try:
            data = json.loads(status_path.read_text(encoding="utf-8"))
        except Exception:
            data = {}

        if market and data.get("market") != market:
            return {
                "ok": True,
                "status": "never",
                "message": f"No download status for '{market}'.",
            }

        return {"ok": True, **data}

    # ------------------------------------------------------------------ #
    # Download candles
    # ------------------------------------------------------------------ #
    def download_candles(self, markets: list[str] | None = None) -> dict:
        # Prevent direct candle download from overlapping with a running group job.
        if not self.group_lock.acquire(blocking=False):
            return {
                "ok": False,
                "error": "A group job is already running. Please wait for it to finish.",
                "status": 409,
            }
        try:
            cmd = [sys.executable, str(self.scanner_dir / "download_candles.py")]
            if markets:
                cmd.append(",".join(markets))
            try:
                result = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    cwd=str(self.root),
                    timeout=3600,  # bhavcopy / S&P 500 first builds can take a while
                    encoding="utf-8", errors="replace",
                )
                output = result.stdout + ("\n--- STDERR ---\n" + result.stderr if result.stderr else "")
                summary: dict = {}
                for line in result.stdout.splitlines():
                    if line.startswith("RESULT "):
                        try:
                            summary = json.loads(line[7:])
                        except ValueError:
                            pass
                summary.pop("ok", None)
                out = {
                    **summary,
                    "ok": result.returncode == 0,
                    "returncode": result.returncode,
                    "output": output[-8000:],
                }
                bhav = summary.get("bhav") or {}
                if not out["ok"] and bhav.get("code") == "no_archive":
                    # Let the UI ask for the bhavcopy folder and retry.
                    out["code"] = "no_archive"
                    out["error"] = bhav.get("error")
                elif not out["ok"]:
                    errs = [f"{k}: {v.get('error')}" for k, v in summary.items()
                            if isinstance(v, dict) and v.get("ok") is False]
                    out["error"] = "; ".join(errs) or "candle download failed (see output)"
                return out
            except subprocess.TimeoutExpired:
                return {"ok": False, "error": "Download timed out (>60 min)", "status": 504}
            except Exception as exc:  # pragma: no cover
                return {"ok": False, "error": str(exc), "status": 500}
        finally:
            self.group_lock.release()

    # ------------------------------------------------------------------ #
    # Daily NSE bhavcopy -> candles (incl. delisted) + point-in-time universe
    # ------------------------------------------------------------------ #
    def bhav_dir(self) -> Path:
        """Bhavcopy archive folder: STOCKPATTERNS_BHAV_DIR, else bhav_dir in
        data/config/bhav.json, else data/bhav_copy. Lets the app share an
        existing archive (e.g. another project's bhav_copy) without copying."""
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

    def set_bhav_dir(self, path: str) -> dict:
        """Save the bhavcopy archive folder to data/config/bhav.json after
        checking it exists and holds bhavcopy_YYYYMMDD.csv files."""
        if not path or not str(path).strip():
            return {"ok": False, "error": "folder is required", "status": 400}
        p = Path(str(path).strip()).expanduser()
        if not p.is_dir():
            return {"ok": False, "error": f"Folder not found: {p}", "status": 400}
        n = len(list(p.glob("bhavcopy_*.csv")))
        if n == 0:
            return {"ok": False, "error": f"No bhavcopy_YYYYMMDD.csv files in {p}", "status": 400}
        cfg = self.data_dir / "config" / "bhav.json"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(json.dumps({"bhav_dir": str(p)}, indent=2), encoding="utf-8")
        return {"ok": True, "bhav_dir": str(p), "files": n}

    def download_bhav(self) -> dict:
        """Run ``bhav_pit.py --update``: fetch new bhavcopy files since the last
        one in data/bhav_copy, append them to data/candles/india, and extend
        data/universe/nse_pit.parquet. Never backfills from scratch."""
        if not self.group_lock.acquire(blocking=False):
            return {"ok": False, "error": "A download job is already running. Please wait for it to finish.",
                    "status": 409}
        try:
            bhav_dir = self.bhav_dir()
            cmd = [sys.executable, str(self.root / "src" / "utilities" / "bhav_pit.py"),
                   "--update", "--data-dir", str(self.data_dir), "--bhav-dir", str(bhav_dir)]
            changes = bhav_dir / "symbolchange.csv"
            if changes.exists():
                cmd += ["--symbol-changes", str(changes)]
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, cwd=str(self.root), timeout=3600, encoding="utf-8", errors="replace")
            except subprocess.TimeoutExpired:
                return {"ok": False, "error": "Bhavcopy update timed out (>60 min)", "status": 504}
            result = {}
            for line in r.stdout.splitlines():
                if line.startswith("RESULT "):
                    try:
                        result = json.loads(line[7:])
                    except ValueError:
                        pass
            if not result:
                result = {"ok": False, "error": (r.stderr or r.stdout)[-2000:] or "bhav update failed"}
            result["output"] = (r.stdout + ("\n--- STDERR ---\n" + r.stderr if r.stderr else ""))[-8000:]
            return result
        except Exception as exc:  # pragma: no cover
            return {"ok": False, "error": str(exc), "status": 500}
        finally:
            self.group_lock.release()

    def download_us_pit(self, force: bool = False) -> dict:
        """Run ``us_pit.py --update``: fetch the sp500-data release when it
        changed (weekdays), rebuild data/candles/us for every past and present
        S&P 500 member and data/universe/us_pit.parquet."""
        if not self.group_lock.acquire(blocking=False):
            return {"ok": False, "error": "A download job is already running. Please wait for it to finish.",
                    "status": 409}
        try:
            cmd = [sys.executable, str(self.root / "src" / "utilities" / "us_pit.py"),
                   "--update", "--data-dir", str(self.data_dir)]
            if force:
                cmd.append("--force")
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, cwd=str(self.root), timeout=3600, encoding="utf-8", errors="replace")
            except subprocess.TimeoutExpired:
                return {"ok": False, "error": "US S&P 500 update timed out (>60 min)", "status": 504}
            result = {}
            for line in r.stdout.splitlines():
                if line.startswith("RESULT "):
                    try:
                        result = json.loads(line[7:])
                    except ValueError:
                        pass
            if not result:
                result = {"ok": False, "error": (r.stderr or r.stdout)[-2000:] or "US update failed"}
            result["output"] = (r.stdout + ("\n--- STDERR ---\n" + r.stderr if r.stderr else ""))[-8000:]
            if result.get("ok") and result.get("changed"):
                try:  # candles changed on disk: drop cached copies
                    sys.path.insert(0, str(self.scanner_dir))
                    import scanner_base  # type: ignore[import-not-found]
                    scanner_base.load_local_candles.cache_clear()
                except Exception:
                    pass
            return result
        except Exception as exc:  # pragma: no cover
            return {"ok": False, "error": str(exc), "status": 500}
        finally:
            self.group_lock.release()

    # ------------------------------------------------------------------ #
    # Download sector symbols
    # ------------------------------------------------------------------ #
    def download_sector_symbols(self) -> dict:
        """Download NSE sector symbol lists and build combined.csv."""
        try:
            sys.path.insert(0, str(self.root / "src" / "utilities"))
            import sectors as _sectors  # type: ignore[import-not-found]

            ok = _sectors.sector_symbols()
            details = dict(getattr(_sectors, "LAST_RUN", {}) or {})
            combined = self.data_dir / "sectors" / "combined.csv"
            sector_count = 0
            if combined.exists():
                with combined.open(newline="", encoding="utf-8") as f:
                    sector_count = sum(1 for _ in csv.DictReader(f))
            return {
                "ok": ok,
                "sector_count": sector_count,
                "combined_file": str(combined),
                "details": details,
            }
        except Exception as exc:  # pragma: no cover - filesystem
            return {"ok": False, "error": str(exc), "status": 500}

    # ------------------------------------------------------------------ #
    # Download US sector symbols
    # ------------------------------------------------------------------ #
    def download_us_sector_symbols(self) -> dict:
        """Build US industry symbol map (us_industries.csv) from sp500.csv."""
        try:
            sys.path.insert(0, str(self.root / "src" / "utilities"))
            from us_industries import build_us_industries  # type: ignore[import-not-found]

            ok = build_us_industries()
            industries_path = self.data_dir / "sectors" / "us_industries.csv"
            industry_count = 0
            if industries_path.exists():
                with industries_path.open(newline="", encoding="utf-8") as f:
                    industry_count = sum(1 for _ in csv.DictReader(f))
            return {
                "ok": ok,
                "industry_count": industry_count,
                "industries_file": str(industries_path),
            }
        except Exception as exc:  # pragma: no cover - filesystem
            return {"ok": False, "error": str(exc), "status": 500}

    # ------------------------------------------------------------------ #
    # Build market data
    # ------------------------------------------------------------------ #
    def build_market_data(self, markets: list[str] | None = None) -> dict:
        """Pre-compute and cache all market data (breadth, movers, sector, rotation)
        for the given markets so the Markets dashboard loads from cached JSON."""
        try:
            if not markets:
                sys.path.insert(0, str(self.scanner_dir))
                from scanner_base import load_markets  # type: ignore[import-not-found]

                markets = [m.get("name") for m in load_markets() if m.get("name")]

            # Ensure US industry map exists so sector performance/rotation can
            # build for US markets (uses us_industries.csv instead of combined.csv).
            sys.path.insert(0, str(self.scanner_dir))
            from scanner_base import _is_indian_market  # type: ignore[import-not-found]

            if any(m and not _is_indian_market(m) for m in markets):
                try:
                    sys.path.insert(0, str(self.root / "src" / "utilities"))
                    from us_industries import build_us_industries  # type: ignore[import-not-found]

                    build_us_industries()
                except Exception as exc:  # pragma: no cover - filesystem
                    print(f"[build-market-data] us_industries.csv generation failed: {exc}")

            # Build Market Data always recomputes: today's caches may predate
            # the candle download, and the in-memory candle cache may too.
            self._force_rebuild = True
            try:
                sys.path.insert(0, str(self.scanner_dir))
                import scanner_base  # type: ignore[import-not-found]
                scanner_base.load_local_candles.cache_clear()
            except Exception:
                pass

            results: dict = {}
            for market in markets:
                market_results = {}

                # Breadth (single computation, no period)
                try:
                    r = self.get_breadth(market)
                    market_results["breadth"] = "ok" if r.get("ok") else f"error: {r.get('error')}"
                except Exception as exc:
                    market_results["breadth"] = f"error: {exc}"

                # Top movers (all periods)
                try:
                    for period in ["1d", "1w", "1m", "3m", "6m", "12m"]:
                        r = self.get_top_movers(market, period=period, top_n=20)
                        market_results[f"movers_{period}"] = (
                            "ok" if r.get("ok") else f"error: {r.get('error')}"
                        )
                except Exception as exc:
                    market_results["movers_all"] = f"error: {exc}"

                # Sector performance (all periods)
                try:
                    for period in ["1m", "3m", "6m", "12m"]:
                        r = self.get_sector_performance(market, period=period)
                        market_results[f"sector_{period}"] = (
                            "ok" if r.get("ok") else f"error: {r.get('error')}"
                        )
                except Exception as exc:
                    market_results["sector_all"] = f"error: {exc}"

                # Sector rotation (all periods)
                try:
                    for period in ["1m", "3m", "6m", "12m"]:
                        r = self.get_sector_rotation(market, period=period, top_n=5)
                        market_results[f"rotation_{period}"] = (
                            "ok" if r.get("ok") else f"error: {r.get('error')}"
                        )
                except Exception as exc:
                    market_results["rotation_all"] = f"error: {exc}"

                results[market] = market_results
            self._force_rebuild = False

            # ---------- FII/DII Sentiment (NSE, runs once regardless of market) ----------
            try:
                sys.path.insert(0, str(self.scanner_dir))
                from sentiment import run_sentiment  # type: ignore[import-not-found]

                r = run_sentiment()
                results["sentiment"] = "ok" if r.get("ok") else f"error: {r.get('error')}"
            except Exception as exc:
                results["sentiment"] = f"error: {exc}"

            # ---------- NSE Insiders (bulk/block/large deals + SEBI PIT disclosures) ----------
            insiders_summary: dict | None = None
            try:
                sys.path.insert(0, str(self.scanner_dir))
                from insiders_scanner import run_insiders, save_insiders  # type: ignore[import-not-found]

                insiders_result = run_insiders()
                save_insiders(insiders_result)
                d = insiders_result.get("deals", {})
                insiders_summary = {
                    "bulk_count": len(d.get("bulk", [])),
                    "block_count": len(d.get("block", [])),
                    "large_count": len(d.get("large", [])),
                    "pit_count": len(insiders_result.get("pit", [])),
                }
            except Exception as exc:
                insiders_summary = {"error": str(exc)}

            # ---------- Markets → Indices cards (India and US) ----------
            try:
                sys.path.insert(0, str(self.scanner_dir))
                import indices as _idx  # type: ignore[import-not-found]
                for _c in ("India", "US"):
                    _idx.refresh(_c)
                results["indices"] = "ok"
            except Exception as exc:
                results["indices"] = f"error: {exc}"

            # ---------- NSE event calendar (results, dividends, fund raising) ----------
            try:
                sys.path.insert(0, str(self.scanner_dir))
                from events_calendar import run_events  # type: ignore[import-not-found]
                r = run_events()
                results["events"] = "ok" if r.get("ok") else f"error: {r.get('error')}"
            except Exception as exc:
                results["events"] = f"error: {exc}"

            market_ok = all(
                v == "ok"
                for mres in results.values()
                if isinstance(mres, dict)
                for v in mres.values()
            )
            sentiment_ok = results.get("sentiment") == "ok"
            all_ok = market_ok and sentiment_ok
            return {"ok": all_ok, "markets": results, "insiders": insiders_summary}
        except Exception as exc:  # pragma: no cover
            return {"ok": False, "error": str(exc), "status": 500}
        finally:
            self._force_rebuild = False

    # ------------------------------------------------------------------ #
    # Download NSE indexes
    # ------------------------------------------------------------------ #
    def download_nse_indexes(self) -> dict:
        try:
            sys.path.insert(0, str(self.scanner_dir))
            from scanner_base import download_nse_index_symbols  # type: ignore[import-not-found]

            results = download_nse_index_symbols()
            ok_count = sum(1 for r in results.values() if r.get("ok"))
            total = len(results)
            return {
                "ok": ok_count == total,
                "downloaded": ok_count,
                "total": total,
                "results": results,
            }
        except Exception as exc:  # pragma: no cover
            return {"ok": False, "error": str(exc), "status": 500}
