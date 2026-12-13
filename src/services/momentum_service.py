"""Momentum service — owns momentum scan definitions, snapshots, rebalance logic,
and the momentum lists config in scanner_lists.json.

Encapsulates all momentum data operations so serve.py becomes a thin
HTTP router. Uses atomic tmp + os.replace writes under STATE_LOCK to prevent
concurrent corruption across pages.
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


class MomentumService:
    def __init__(
        self,
        momentum_dir: Path,
        scanner_dir: Path,
        data_dir: Path,
        scanner_data_dir: Path,
        root: Path,
        state_lock: threading.Lock | None = None,
        scan_lock: threading.Lock | None = None,
        watchlist_service=None,
        portfolio_service=None,
    ):
        self.momentum_dir = momentum_dir
        self.scanner_dir = scanner_dir
        self.data_dir = data_dir
        self.scanner_data_dir = scanner_data_dir
        self.root = root
        self.state_lock = state_lock or threading.Lock()
        self.scan_lock = scan_lock or threading.Lock()
        self.watchlist_service = watchlist_service
        self.portfolio_service = portfolio_service

    # ------------------------------------------------------------------ #
    # Internal helpers
    # ------------------------------------------------------------------ #
    def _scans_path(self) -> Path:
        return self.momentum_dir / "momentum_scans.json"

    def _safe_write_json(self, path: Path, data) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        with self.state_lock:
            tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
            os.replace(tmp, path)

    def _load_scans(self) -> dict:
        path = self._scans_path()
        if not path.exists():
            return {"scans": {}}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or "scans" not in data:
                return {"scans": {}}
            return data
        except Exception:
            return {"scans": {}}

    # ------------------------------------------------------------------ #
    # Scan CRUD
    # ------------------------------------------------------------------ #
    def get_scans(self) -> dict:
        data = self._load_scans()
        scans = data.get("scans", {}) if isinstance(data, dict) else {}
        return {"ok": True, "scans": scans}

    def save_scan(self, scan: dict) -> dict:
        """Create or update a momentum scan definition."""
        if not scan or not isinstance(scan, dict):
            return {"ok": False, "error": "scan object is required", "status": 400}
        key = scan.get("key")
        if not key or not isinstance(key, str):
            return {"ok": False, "error": "scan key is required", "status": 400}
        # Validate fields
        source_type = scan.get("source_type", "symbol_list")
        symbol_list = scan.get("symbol_list")
        watchlist = scan.get("watchlist")
        if source_type == "symbol_list" and not symbol_list:
            return {
                "ok": False,
                "error": "symbol_list is required for symbol_list scans",
                "status": 400,
            }
        if source_type == "watchlist" and not watchlist:
            return {
                "ok": False,
                "error": "watchlist is required for watchlist scans",
                "status": 400,
            }
        scan["key"] = key
        scan.setdefault("name", key)
        scan.setdefault("frequency", "Monthly")
        scan.setdefault("top_n", 10)
        scan.setdefault("exit_rank", 15)
        scan.setdefault("benchmark", "")
        existing = self._load_scans()
        existing["scans"][key] = scan
        self._safe_write_json(self._scans_path(), existing)
        return {"ok": True, "scan": scan}

    def delete_scan(self, key: str) -> dict:
        """Delete a momentum scan definition."""
        if not key:
            return {"ok": False, "error": "key is required", "status": 400}
        path = self._scans_path()
        if not path.exists():
            return {"ok": True, "message": "No scans file"}
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            existing = {"scans": {}}
        scans = existing.get("scans", {}) if isinstance(existing, dict) else {}
        if key not in scans:
            return {"ok": True, "message": "Scan not found"}
        del scans[key]
        existing["scans"] = scans
        self._safe_write_json(path, existing)
        return {"ok": True, "key": key}

    # ------------------------------------------------------------------ #
    # Run momentum scan
    # ------------------------------------------------------------------ #
    def run_momentum_scan(
        self,
        scan_key: str | None,
        market: str | None,
        top_n,
        exit_rank,
        sector_perf: bool,
    ) -> dict:
        """Run momentum_scanner.py subprocess and return ranked results."""
        # Normalize optional ints
        try:
            top_n = int(top_n) if top_n else None
        except (TypeError, ValueError):
            top_n = None
        try:
            exit_rank = int(exit_rank) if exit_rank else None
        except (TypeError, ValueError):
            exit_rank = None
        if isinstance(sector_perf, str):
            sector_perf = sector_perf.lower() in ("1", "true", "yes", "on")
        sector_perf = bool(sector_perf)

        # Resolve scan config. If a scan_key is given, use the saved scan
        # definition from momentum_scans.json (data-driven). Otherwise fall
        # back to the legacy scanner_lists.json momentum assignment by market.
        symbol_list = None
        benchmark = None
        resolved_market = market
        if scan_key:
            try:
                scans_data = self._load_scans()
                scans = scans_data.get("scans", {}) if isinstance(scans_data, dict) else {}
                scan_def = scans.get(scan_key)
                if not scan_def:
                    return {
                        "ok": False,
                        "error": f"Scan '{scan_key}' not found",
                        "status": 400,
                    }
                resolved_market = scan_def.get("market") or market
                symbol_list = scan_def.get("symbol_list")
                benchmark = scan_def.get("benchmark")
                sector_perf = bool(scan_def.get("sector_perf", sector_perf))
                if top_n is None:
                    top_n = scan_def.get("top_n")
                if exit_rank is None:
                    exit_rank = scan_def.get("exit_rank")
                # Watchlist source: snapshot live watchlist symbols into a
                # temp symbol list CSV and scan that list.
                if scan_def.get("source_type") == "watchlist":
                    wl_name = scan_def.get("watchlist")
                    if wl_name and self.watchlist_service is not None:
                        wl_data = self.watchlist_service.load_watchlists()
                        wl_symbols = (
                            wl_data.get("lists", {}).get(wl_name) or []
                        )
                        wl_symbols = [
                            str(s).replace(".NS", "").replace(".BO", "")
                            for s in wl_symbols
                        ]
                        wl_file = f"watchlist_{wl_name}.csv"
                        wl_path = self.data_dir / "symbols" / wl_file
                        wl_path.parent.mkdir(parents=True, exist_ok=True)
                        with open(wl_path, "w", newline="", encoding="utf-8") as f:
                            w = csv.writer(f)
                            w.writerow(["Symbol"])
                            for s in wl_symbols:
                                w.writerow([s])
                        symbol_list = wl_file.replace(".csv", "")
            except Exception:
                pass
        else:
            # Legacy fallback: read momentum symbol list assignment from scanner_lists.json
            try:
                scanner_lists_path = self.scanner_data_dir / "scanner_lists.json"
                if scanner_lists_path.exists():
                    lists_data = json.loads(scanner_lists_path.read_text(encoding="utf-8"))
                    momentum = lists_data.get("momentum", {}) if isinstance(lists_data, dict) else {}
                    # Derive the scanner_lists key from the market name
                    # (e.g. "Indian Stocks" -> "indian_stocks") instead of a
                    # hardcoded name->key map, so any Universe Config market
                    # name resolves without touching code.
                    key = str(market).strip().lower().replace(" ", "_").replace("-", "_")
                    if key:
                        symbol_list = momentum.get(key) or None
                        benchmark = lists_data.get("momentum_benchmark", {}).get(key)
            except Exception:
                pass

        if not resolved_market or not isinstance(resolved_market, str):
            return {"ok": False, "error": "market is required", "status": 400}

        cmd = [sys.executable, str(self.scanner_dir / "momentum_scanner.py"), resolved_market]
        if top_n:
            cmd += ["--top-n", str(top_n)]
        if exit_rank:
            cmd += ["--exit-rank", str(exit_rank)]
        if symbol_list:
            cmd += ["--list", symbol_list]
        if benchmark:
            cmd += ["--benchmark", benchmark]
        if scan_key:
            cmd += ["--output-key", scan_key]
        if sector_perf:
            cmd.append("--sector")

        # Guard: reject if another scan is already running.
        if not self.scan_lock.acquire(blocking=False):
            return {
                "ok": False,
                "error": "A scan is already running. Please wait for it to finish.",
                "status": 409,
            }
        try:
            try:
                result = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    cwd=str(self.root),
                    timeout=900,
                    encoding="utf-8", errors="replace",
                )
            finally:
                self.scan_lock.release()
            output = result.stdout + (
                "\n--- STDERR ---\n" + result.stderr if result.stderr else ""
            )
            # Try to read the snapshot JSON for a clean ranked list
            snapshot_stem = scan_key or resolved_market.replace(" ", "_").lower()
            snapshot_path = self.momentum_dir / f"{snapshot_stem}.json"
            ranked = []
            selected = []
            rebalance = []
            ranked_on = None
            try:
                if snapshot_path.exists():
                    snap = json.loads(snapshot_path.read_text(encoding="utf-8"))
                    ranked = snap.get("ranked", [])
                    selected = snap.get("selected", [])
                    rebalance = snap.get("rebalance", [])
                    ranked_on = snap.get("scan_date")
            except Exception:
                pass
            resp = {
                "ok": result.returncode == 0,
                "returncode": result.returncode,
                "scan_key": scan_key,
                "market": resolved_market,
                "ranked_on": ranked_on,
                "ranked": ranked,
                "selected": selected,
                "rebalance": rebalance,
                "output": output[-8000:],
            }

            # Auto-create portfolio on first scan if none exists for this market.
            # Uses top-N selected stocks so subsequent scans can show add/exit signals.
            if result.returncode == 0 and selected:
                try:
                    self._seed_portfolio(resolved_market, selected)
                except Exception:
                    # Don't fail the scan if portfolio seeding fails
                    pass

            return resp
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "error": "Momentum scan timed out (>15 min)",
                "status": 504,
            }
        except Exception as exc:  # pragma: no cover
            return {"ok": False, "error": str(exc), "status": 500}

    def _seed_portfolio(self, market: str, selected: list) -> None:
        """Seed portfolio for a market if it has no holdings."""
        from scanner_base import (  # type: ignore[import-not-found]
            _is_indian_market,
        )

        SCANNER_LISTS_PATH = self.scanner_data_dir / "scanner_lists.json"
        momentum_capital: dict = {}
        try:
            if SCANNER_LISTS_PATH.exists():
                lists_data = json.loads(SCANNER_LISTS_PATH.read_text(encoding="utf-8"))
                if isinstance(lists_data, dict):
                    momentum_capital = lists_data.get("momentum_capital", {}) or {}
        except Exception:
            pass

        # Derive the scanner_lists key from the resolved market
        # name instead of a hardcoded name->key map.
        key = str(market).strip().lower().replace(" ", "_").replace("-", "_")
        capital_str = momentum_capital.get(key, "")
        capital_amount = None
        try:
            capital_amount = float(capital_str) if capital_str not in (None, "") else None
        except (TypeError, ValueError):
            capital_amount = None

        # US-vs-India routing driven by the configured country,
        # not by comparing to a hardcoded market name.
        is_us = not _is_indian_market(market)
        trade_date = date.today().isoformat()
        new_holdings = []
        for r in selected:
            ticker = r.get("ticker")
            buy_price = float(r.get("price") or 0)
            rank = r.get("rank")
            if capital_amount and buy_price > 0:
                if is_us:
                    quantity = round(capital_amount / buy_price, 4)
                else:
                    quantity = max(1, int(capital_amount / buy_price))
            else:
                quantity = 0
            new_holdings.append({
                "ticker": ticker,
                "buy_date": trade_date,
                "buy_price": buy_price,
                "quantity": quantity,
                "current_rank": rank,
            })

        self.portfolio_service.seed_portfolio_if_empty(market, new_holdings)

    # ------------------------------------------------------------------ #
    # Rebalance
    # ------------------------------------------------------------------ #
    def compute_rebalance(
        self,
        scan_key: str | None,
        market: str | None,
        portfolio_name: str | None,
        top_n,
        exit_rank,
    ) -> dict:
        """Compute rebalance actions from saved snapshot + current portfolio.

        Does NOT run a new scan — uses the last saved snapshot.
        """
        try:
            # Normalize optional ints
            try:
                top_n = int(top_n) if top_n else None
            except (TypeError, ValueError):
                top_n = None
            try:
                exit_rank = int(exit_rank) if exit_rank else None
            except (TypeError, ValueError):
                exit_rank = None

            # Resolve the scan definition (if scan_key given) to get the market
            # and scan-scoped snapshot file.
            resolved_market = market
            if scan_key:
                try:
                    scans_data = self._load_scans()
                    scans = scans_data.get("scans", {}) if isinstance(scans_data, dict) else {}
                    scan_def = scans.get(scan_key)
                    if scan_def:
                        resolved_market = scan_def.get("market") or market
                        if top_n is None:
                            top_n = scan_def.get("top_n")
                        if exit_rank is None:
                            exit_rank = scan_def.get("exit_rank")
                except Exception:
                    pass

            if not resolved_market or not isinstance(resolved_market, str):
                return {"ok": False, "error": "market is required", "status": 400}

            top_n = top_n or 10
            exit_rank = exit_rank or 15

            # Load saved snapshot (scan-scoped when scan_key given)
            snapshot_stem = scan_key or resolved_market.replace(" ", "_").lower()
            snapshot_path = self.momentum_dir / f"{snapshot_stem}.json"
            if not snapshot_path.exists():
                return {
                    "ok": True,
                    "market": resolved_market,
                    "ranked": [],
                    "selected": [],
                    "rebalance": [],
                    "message": "No saved scan found. Run a scan first.",
                }

            snap = json.loads(snapshot_path.read_text(encoding="utf-8"))
            ranked = snap.get("ranked", [])

            # Load current portfolio. When portfolio_name is given (a Momentum scan
            # name used as the portfolio key), read from that key instead of market.
            portfolios = self.portfolio_service.load_portfolio()
            if not isinstance(portfolios, dict):
                portfolios = {}
            portfolio_read_key = portfolio_name if portfolio_name else resolved_market
            holdings = portfolios.get(portfolio_read_key, {}).get("holdings", [])
            if not isinstance(holdings, list):
                holdings = []

            # Build rank map from ranked list. Strip any .NS / .BO suffix so
            # clean portfolio tickers (portfolio.json) match ranked tickers
            # regardless of whether a saved snapshot carried suffixes.
            def _clean(tk: str) -> str:
                return str(tk).replace(".NS", "").replace(".BO", "")

            rank_map = {
                _clean(r["ticker"]): r.get("rank")
                for r in ranked
                if r.get("rank") is not None
            }
            price_map = {_clean(r["ticker"]): r.get("price", 0) for r in ranked}

            current_portfolio = set(_clean(h.get("ticker")) for h in holdings if h.get("ticker"))

            # Determine sells: holdings with rank > exit_rank (or not in ranked list)
            sell = set()
            for ticker in current_portfolio:
                rank = rank_map.get(ticker)
                if rank is None or rank > exit_rank:
                    sell.add(ticker)

            # Determine buys: fill to top_n from next-best ranked stocks
            portfolio_after_sell = current_portfolio - sell
            slots_available = top_n - len(portfolio_after_sell)

            buy = []
            if slots_available > 0:
                for r in ranked:
                    ticker = r["ticker"]
                    if ticker not in portfolio_after_sell:
                        buy.append(ticker)
                    if len(buy) >= slots_available:
                        break

            # Build rebalance records
            rebalance_records = []
            all_tickers = sorted(current_portfolio | set(buy))
            for ticker in all_tickers:
                if ticker in sell:
                    action = "SELL"
                elif ticker in set(buy):
                    action = "BUY"
                else:
                    action = "HOLD"
                rebalance_records.append({
                    "ticker": ticker,
                    "rank": rank_map.get(ticker),
                    "action": action,
                    "price": round(price_map.get(ticker, 0), 2),
                })

            sells_out = [r for r in rebalance_records if r["action"] == "SELL"]
            buys_out = [r for r in rebalance_records if r["action"] == "BUY"]

            return {
                "ok": True,
                "scan_key": scan_key,
                "market": resolved_market,
                "top_n": top_n,
                "exit_rank": exit_rank,
                "ranked": ranked,
                "selected": [r for r in ranked if r.get("rank", 999) <= top_n][:top_n],
                "rebalance": rebalance_records,
                "sells": sells_out,
                "buys": buys_out,
            }
        except Exception as exc:  # pragma: no cover
            return {"ok": False, "error": str(exc), "status": 500}

    # ------------------------------------------------------------------ #
    # Snapshot
    # ------------------------------------------------------------------ #
    def get_snapshot(self, scan_key: str | None, market: str | None) -> dict:
        if scan_key:
            snapshot_stem = scan_key
        elif market:
            snapshot_stem = market.replace(" ", "_").lower()
        else:
            return {"ok": False, "error": "scan_key or market is required", "status": 400}

        snapshot_path = self.momentum_dir / f"{snapshot_stem}.json"
        if not snapshot_path.exists():
            return {
                "ok": True,
                "ranked": [],
                "selected": [],
                "rebalance": [],
                "scan_date": None,
                "total_ranked": 0,
            }
        try:
            snap = json.loads(snapshot_path.read_text(encoding="utf-8"))
        except Exception:
            snap = {}
        return {
            "ok": True,
            "scan_key": snap.get("scan_key", scan_key or market),
            "ranked": snap.get("ranked", []),
            "selected": snap.get("selected", []),
            "rebalance": snap.get("rebalance", []),
            "scan_date": snap.get("scan_date"),
            "total_ranked": snap.get("total_ranked", 0),
        }

    # ------------------------------------------------------------------ #
    # Momentum lists config (scanner_lists.json)
    # ------------------------------------------------------------------ #
    def save_momentum_lists(
        self,
        momentum,
        capital,
        top_n,
        exit_rank,
        sector_perf,
        momentum_names,
        momentum_benchmark,
    ) -> dict:
        try:
            if not isinstance(momentum, dict):
                return {"ok": False, "error": "momentum must be an object", "status": 400}
            if capital is not None and not isinstance(capital, dict):
                return {"ok": False, "error": "capital must be an object", "status": 400}
            if top_n is not None and not isinstance(top_n, dict):
                return {"ok": False, "error": "top_n must be an object", "status": 400}
            if exit_rank is not None and not isinstance(exit_rank, dict):
                return {"ok": False, "error": "exit_rank must be an object", "status": 400}
            if sector_perf is not None and not isinstance(sector_perf, dict):
                return {"ok": False, "error": "sector_perf must be an object", "status": 400}
            if momentum_names is not None and not isinstance(momentum_names, dict):
                return {"ok": False, "error": "momentum_names must be an object", "status": 400}
            if momentum_benchmark is not None and not isinstance(momentum_benchmark, dict):
                return {"ok": False, "error": "momentum_benchmark must be an object", "status": 400}

            scanner_lists_path = self.scanner_data_dir / "scanner_lists.json"
            existing = {}
            if scanner_lists_path.exists():
                try:
                    existing = json.loads(scanner_lists_path.read_text(encoding="utf-8"))
                    if not isinstance(existing, dict):
                        existing = {}
                except Exception:
                    existing = {}
            # Preserve any existing pattern-scanner assignments (indian/us keys)
            existing["momentum"] = momentum
            if capital is not None:
                existing["momentum_capital"] = capital
            if top_n is not None:
                existing["momentum_top_n"] = top_n
            if exit_rank is not None:
                existing["momentum_exit_rank"] = exit_rank
            if sector_perf is not None:
                existing["momentum_sector_perf"] = sector_perf
            if momentum_names is not None:
                existing["momentum_names"] = momentum_names
            if momentum_benchmark is not None:
                existing["momentum_benchmark"] = momentum_benchmark
            self._safe_write_json(scanner_lists_path, existing)
            return {
                "ok": True,
                "momentum": momentum,
                "capital": capital,
                "top_n": top_n,
                "exit_rank": exit_rank,
                "sector_perf": sector_perf,
                "momentum_names": momentum_names,
                "momentum_benchmark": momentum_benchmark,
            }
        except Exception as exc:  # pragma: no cover
            return {"ok": False, "error": str(exc), "status": 500}
