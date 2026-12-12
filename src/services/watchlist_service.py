"""Watchlist service — owns watchlists.json and alerts.json.

Encapsulates all watchlist + alert data operations so serve.py becomes a thin
HTTP router. Uses atomic tmp + os.replace writes under STATE_LOCK to prevent
concurrent corruption across pages.
"""

from __future__ import annotations

import csv
import json
import os
import sys
import threading
from datetime import date
from pathlib import Path

import pandas as pd


class WatchlistService:
    def __init__(
        self,
        watchlists_dir: Path,
        symbols_dir: Path,
        state_dir: Path,
        scanner_dir: Path,
        lock: threading.Lock | None = None,
    ):
        self.watchlists_dir = watchlists_dir
        self.symbols_dir = symbols_dir
        self.state_dir = state_dir
        self.scanner_dir = scanner_dir
        self.lock = lock or threading.Lock()

    # ------------------------------------------------------------------ #
    # Internal helpers
    # ------------------------------------------------------------------ #
    def _watchlists_path(self) -> Path:
        return self.watchlists_dir / "watchlists.json"

    def _alerts_path(self) -> Path:
        return self.watchlists_dir / "alerts.json"

    def _safe_write_json(self, path: Path, data: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        with self.lock:
            tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
            os.replace(tmp, path)

    def _write_json_locked(self, path: Path, data: dict) -> None:
        """Atomic write (tmp + os.replace). Caller must hold self.lock."""
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(tmp, path)

    def _load_valid_symbols(self) -> set[str]:
        """Load valid symbols from Nifty 500 and SP500 universe CSVs."""
        valid: set[str] = set()
        for csv_name in ("nifty500.csv", "sp500.csv"):
            path = self.symbols_dir / csv_name
            if not path.exists():
                continue
            try:
                with path.open(newline="", encoding="utf-8") as f:
                    reader = csv.DictReader(f)
                    for row in reader:
                        s = (row.get("Symbol") or "").strip().upper()
                        if s:
                            valid.add(s)
            except Exception:
                continue
        return valid

    # ------------------------------------------------------------------ #
    # Watchlist CRUD
    # ------------------------------------------------------------------ #
    def load_watchlists(self) -> dict:
        path = self._watchlists_path()
        if not path.exists():
            return {"lists": {"My Watchlist": []}, "active_list": "My Watchlist"}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if "lists" not in data or not isinstance(data["lists"], dict):
                data = {
                    "lists": {"My Watchlist": list(data.get("symbols", []))},
                    "active_list": "My Watchlist",
                }
            if "active_list" not in data or data["active_list"] not in data["lists"]:
                data["active_list"] = next(iter(data["lists"]))
            return data
        except Exception:
            return {"lists": {"My Watchlist": []}, "active_list": "My Watchlist"}

    def save_watchlists(self, data: dict) -> None:
        self._safe_write_json(self._watchlists_path(), data)

    def get_lists(self) -> dict:
        data = self.load_watchlists()
        return {
            "lists": data.get("lists", {}),
            "active_list": data.get("active_list", "My Watchlist"),
        }

    def get_watchlist(self) -> dict:
        data = self.load_watchlists()
        lists = data.get("lists", {})
        active = data.get("active_list", "My Watchlist")
        if active not in lists:
            active = next(iter(lists)) if lists else "My Watchlist"
        symbols = lists.get(active, []) if active in lists else []
        return {"ok": True, "name": active, "symbols": symbols}

    def switch_list(self, name: str) -> dict:
        data = self.load_watchlists()
        if name not in data.get("lists", {}):
            return {"ok": False, "error": f"Watchlist '{name}' not found", "status": 404}
        data["active_list"] = name
        self.save_watchlists(data)
        return {"ok": True, "name": name, "symbols": data["lists"][name]}

    def add_symbol(self, symbol: str, watchlist_name: str | None = None) -> dict:
        symbol = symbol.strip().upper()
        if not symbol:
            return {"ok": False, "error": "symbol is required", "status": 400}

        valid_symbols = self._load_valid_symbols()
        if symbol not in valid_symbols:
            return {
                "ok": False,
                "error": f"'{symbol}' is not a valid Nifty 500 or SP500 symbol",
                "status": 400,
            }

        data = self.load_watchlists()
        name = watchlist_name or data.get("active_list", "My Watchlist")
        if name not in data.get("lists", {}):
            return {"ok": False, "error": f"Watchlist '{name}' not found", "status": 400}

        symbols = data["lists"].get(name, [])
        if symbol in symbols:
            return {
                "ok": True,
                "name": name,
                "symbols": symbols,
                "duplicate": True,
            }
        symbols.append(symbol)
        data["lists"][name] = symbols
        self.save_watchlists(data)
        return {"ok": True, "name": name, "symbols": symbols}

    def add_bulk(
        self, symbols: list[str], watchlist_name: str | None = None
    ) -> dict:
        if not isinstance(symbols, list) or len(symbols) == 0:
            return {
                "ok": False,
                "error": "symbols is required",
                "status": 400,
            }

        valid_symbols = self._load_valid_symbols()

        data = self.load_watchlists()
        name = (
            watchlist_name or data.get("active_list", "My Watchlist")
        )
        if name not in data.get("lists", {}):
            return {"ok": False, "error": f"Watchlist '{name}' not found", "status": 400}

        existing = set(data["lists"].get(name, []))
        added: list[str] = []
        duplicates: list[str] = []
        invalid: list[str] = []

        for raw in symbols:
            sym = (raw or "").strip().upper()
            if not sym:
                continue
            if sym not in valid_symbols:
                invalid.append(sym)
                continue
            if sym in existing:
                duplicates.append(sym)
                continue
            existing.add(sym)
            added.append(sym)

        data["lists"][name] = list(existing)
        self.save_watchlists(data)

        return {
            "ok": True,
            "name": name,
            "added": added,
            "added_count": len(added),
            "duplicates": duplicates,
            "duplicate_count": len(duplicates),
            "invalid": invalid,
            "invalid_count": len(invalid),
            "symbols": list(existing),
        }

    def remove_symbol(self, symbol: str) -> dict:
        symbol = symbol.strip().upper()
        if not symbol:
            return {"ok": False, "error": "symbol is required", "status": 400}

        data = self.load_watchlists()
        name = data.get("active_list", "My Watchlist")
        symbols = data["lists"].get(name, [])
        symbols = [s for s in symbols if s != symbol]
        data["lists"][name] = symbols
        self.save_watchlists(data)
        return {"ok": True, "name": name, "symbols": symbols}

    def create_list(self, name: str) -> dict:
        name = name.strip()
        if not name:
            return {"ok": False, "error": "name is required", "status": 400}

        data = self.load_watchlists()
        if name in data.get("lists", {}):
            return {
                "ok": False,
                "error": f"Watchlist '{name}' already exists",
                "status": 409,
            }
        data["lists"][name] = []
        data["active_list"] = name
        self.save_watchlists(data)
        return {"ok": True, "name": name, "symbols": []}

    def delete_list(self, name: str) -> dict:
        name = name.strip()
        if not name:
            return {"ok": False, "error": "name is required", "status": 400}

        data = self.load_watchlists()
        if name not in data.get("lists", {}):
            return {"ok": False, "error": f"Watchlist '{name}' not found", "status": 404}
        symbols = data["lists"].get(name, [])
        if len(symbols) > 0:
            return {
                "ok": False,
                "error": f"Cannot delete '{name}' — it contains {len(symbols)} stock(s). Remove them first.",
                "status": 400,
            }
        if len(data["lists"]) <= 1:
            return {
                "ok": False,
                "error": "Cannot delete the last watchlist",
                "status": 400,
            }
        del data["lists"][name]
        if data.get("active_list") == name:
            remaining = list(data["lists"].keys())
            data["active_list"] = remaining[0]
        self.save_watchlists(data)
        return {
            "ok": True,
            "name": name,
            "active_list": data["active_list"],
            "symbols": data["lists"].get(data["active_list"], []),
        }

    def rename_list(self, old_name: str, new_name: str) -> dict:
        old_name = old_name.strip()
        new_name = new_name.strip()
        if not old_name or not new_name:
            return {
                "ok": False,
                "error": "old_name and new_name are required",
                "status": 400,
            }

        data = self.load_watchlists()
        if old_name not in data.get("lists", {}):
            return {
                "ok": False,
                "error": f"Watchlist '{old_name}' not found",
                "status": 404,
            }
        if new_name in data.get("lists", {}) and new_name != old_name:
            return {
                "ok": False,
                "error": f"Watchlist '{new_name}' already exists",
                "status": 409,
            }
        data["lists"][new_name] = data["lists"].pop(old_name)
        if data.get("active_list") == old_name:
            data["active_list"] = new_name
        self.save_watchlists(data)
        return {
            "ok": True,
            "old_name": old_name,
            "new_name": new_name,
            "active_list": data["active_list"],
            "symbols": data["lists"].get(new_name, []),
        }

    # ------------------------------------------------------------------ #
    # Alerts
    # ------------------------------------------------------------------ #
    def get_alerts(self) -> dict:
        path = self._alerts_path()
        if not path.exists():
            return {"ok": True, "alerts": [], "total": 0}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            alerts = data.get("alerts", [])
            active = [a for a in alerts if not a.get("dismissed")]
            active.sort(key=lambda a: a.get("triggered_at", ""), reverse=True)
            return {"ok": True, "alerts": active, "total": len(active)}
        except Exception:
            return {"ok": True, "alerts": [], "total": 0}

    def dismiss_alert(
        self, alert_id: str | None = None, symbol: str | None = None
    ) -> dict:
        if not alert_id and not symbol:
            return {
                "ok": False,
                "error": "id or symbol is required",
                "status": 400,
            }

        path = self._alerts_path()
        if not path.exists():
            return {"ok": False, "error": "No alerts found", "status": 404}

        target_symbol = (symbol or "").strip().upper() if symbol else None
        dismissed_ids: list = []
        found = False
        today = date.today().isoformat()

        with self.lock:
            data = json.loads(path.read_text(encoding="utf-8"))
            alerts = data.get("alerts", [])

            for a in alerts:
                match = a.get("id") == alert_id if alert_id else False
                if target_symbol and not match:
                    match = (a.get("symbol") or "").strip().upper() == target_symbol
                if match:
                    a["dismissed"] = True
                    a["dismissed_at"] = today
                    found = True
                    dismissed_ids.append(a.get("id"))

            if not found:
                return {"ok": False, "error": "Alert not found", "status": 404}

            self._write_json_locked(path, data)

        return {"ok": True, "id": alert_id, "dismissed_ids": dismissed_ids}

    def generate_alerts(self, market: str | None = None) -> dict:
        """Generate alerts for watchlist stocks in fresh_breakout status.

        Reads watchlists.json for all watchlist symbols, checks each market's
        fresh_breakouts.csv for matches, and writes merged alerts to alerts.json
        (preserving dismissed state of existing alerts).
        """
        try:
            from src.scanners.run_daily_screens import STATE_DIR  # noqa: F401
        except Exception:
            pass

        watchlists_data = self.load_watchlists()
        watchlist_symbols: set[str] = set()
        for _name, symbols in watchlists_data.get("lists", {}).items():
            for s in symbols:
                watchlist_symbols.add(s.upper())

        if not watchlist_symbols:
            return {"ok": True, "new_alerts": [], "total": 0}

        # Defer import to avoid circular deps
        sys.path.insert(0, str(self.scanner_dir))
        from scanner_base import _default_markets

        markets = [market] if market else _default_markets()
        today = date.today().isoformat()

        # Load existing alerts to preserve dismissed state (under lock to
        # prevent a concurrent dismiss_alert() from being overwritten).
        alerts_path = self._alerts_path()
        existing_alerts: list = []
        new_alerts: list[dict] = []

        with self.lock:
            if alerts_path.exists():
                try:
                    existing_data = json.loads(alerts_path.read_text(encoding="utf-8"))
                    existing_alerts = existing_data.get("alerts", [])
                except Exception:
                    existing_alerts = []
            existing_ids = {a.get("id") for a in existing_alerts if a.get("id")}

            for mkt in markets:
                state_dir = self.state_dir / mkt
                breakouts_path = state_dir / "fresh_breakouts.csv"
                if not breakouts_path.exists():
                    continue
                try:
                    df = pd.read_csv(breakouts_path)
                except Exception:
                    continue
                if df.empty:
                    continue
                mask = df["status"].eq("fresh_breakout")
                for _, row in df[mask].iterrows():
                    ticker = str(row.get("ticker", "")).upper()
                    ticker_base = ticker.replace(".NS", "").replace(".BO", "")
                    if ticker_base not in watchlist_symbols:
                        continue
                    scan = str(row.get("scan", ""))
                    close = row.get("close")
                    alert_id = f"{ticker_base}_{scan}_{mkt}"
                    if alert_id in existing_ids:
                        continue
                    new_alerts.append(
                        {
                            "id": alert_id,
                            "symbol": ticker_base,
                            "scan": scan,
                            "market": mkt,
                            "status": "fresh_breakout",
                            "close": float(close) if pd.notna(close) else None,
                            "triggered_at": today,
                            "dismissed": False,
                        }
                    )

            merged = list(existing_alerts) + new_alerts
            merged.sort(key=lambda a: a.get("triggered_at", ""), reverse=True)
            data = {"alerts": merged}
            self._write_json_locked(alerts_path, data)

        return {"ok": True, "new_alerts": new_alerts, "total": len(merged)}
