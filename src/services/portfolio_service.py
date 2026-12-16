"""Portfolio service — owns portfolio.json and closed_trades.json.

Encapsulates all portfolio data operations so serve.py becomes a thin
HTTP router. Uses atomic tmp + os.replace writes under STATE_LOCK to prevent
concurrent corruption across pages.
"""

from __future__ import annotations

import json
import os
import threading
from datetime import date
from pathlib import Path


class PortfolioService:
    def __init__(self, portfolio_dir: Path, lock: threading.Lock | None = None):
        self.portfolio_dir = portfolio_dir
        self.lock = lock or threading.Lock()

    # ------------------------------------------------------------------ #
    # Internal helpers
    # ------------------------------------------------------------------ #
    def _portfolio_path(self) -> Path:
        return self.portfolio_dir / "portfolio.json"

    def _closed_trades_path(self) -> Path:
        return self.portfolio_dir / "closed_trades.json"

    def _safe_write_json(self, path: Path, data) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        with self.lock:
            tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
            os.replace(tmp, path)

    def load_portfolio(self) -> dict:
        path = self._portfolio_path()
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def save_portfolio(self, data: dict) -> None:
        self._safe_write_json(self._portfolio_path(), data)

    # ------------------------------------------------------------------ #
    # Portfolio read
    # ------------------------------------------------------------------ #
    def get_portfolio(self, market: str | None = None) -> dict:
        portfolios = self.load_portfolio()
        holdings = (
            portfolios.get(market, {}).get("holdings", []) if market else []
        )
        if not isinstance(holdings, list):
            holdings = []
        return {"ok": True, "market": market, "holdings": holdings}

    def get_all_holdings(self, portfolio_name: str | None = None) -> dict:
        """Get all holdings across all markets, optionally filtered by portfolio name."""
        portfolios = self.load_portfolio()
        all_holdings = []
        for market_name, market_data in portfolios.items():
            if isinstance(market_data, dict):
                for h in market_data.get("holdings", []):
                    h = dict(h)
                    h["_market"] = market_name
                    if "portfolio" not in h or not h["portfolio"]:
                        h["portfolio"] = market_name
                    all_holdings.append(h)
        if portfolio_name:
            all_holdings = [
                h for h in all_holdings if h.get("portfolio") == portfolio_name
            ]
        portfolio_names = self.get_portfolio_names(include_empty=False)
        return {
            "ok": True,
            "holdings": all_holdings,
            "portfolio_names": portfolio_names,
            "all_portfolio_names": self.get_portfolio_names(include_empty=True),
        }

    def get_portfolio_names(self, include_empty: bool = False) -> list[str]:
        portfolios = self.load_portfolio()
        names = [
            name for name, data in portfolios.items() if isinstance(data, dict)
        ]
        if not include_empty:
            names = [
                name for name in names
                if len(portfolios.get(name, {}).get("holdings", [])) > 0
            ]
        return names

    def delete_portfolio(self, name: str) -> dict:
        """Delete a portfolio and all its holdings. Returns ok/not-found/error."""
        name = (name or "").strip()
        if not name:
            return {"ok": False, "error": "name is required", "status": 400}
        portfolios = self.load_portfolio()
        if name not in portfolios:
            return {"ok": False, "error": f"Portfolio '{name}' not found", "status": 404}
        del portfolios[name]
        self.save_portfolio(portfolios)
        return {"ok": True, "portfolio": name}

    # ------------------------------------------------------------------ #
    # Portfolio write
    # ------------------------------------------------------------------ #
    def create_portfolio(self, name: str) -> dict:
        name = (name or "").strip()
        if not name:
            return {"ok": False, "error": "name is required", "status": 400}
        portfolios = self.load_portfolio()
        if name in portfolios:
            return {
                "ok": False,
                "error": f"Portfolio '{name}' already exists",
                "status": 400,
            }
        portfolios[name] = {"holdings": []}
        self.save_portfolio(portfolios)
        return {"ok": True, "portfolio": {"name": name, "holdings": []}}

    def seed_portfolio_if_empty(self, market: str, holdings: list) -> bool:
        """Seed portfolio for a market if it has no holdings. Returns True if seeded."""
        portfolios = self.load_portfolio()
        existing = portfolios.get(market, {}).get("holdings", [])
        if not isinstance(existing, list):
            existing = []
        if existing:
            return False
        portfolios[market] = {"holdings": holdings}
        self.save_portfolio(portfolios)
        return True

    def save_holding(
        self,
        market: str,
        old_ticker: str,
        ticker: str,
        buy_price,
        buy_date: str,
        quantity,
        portfolio: str | None = None,
    ) -> dict:
        """Upsert a single manually-edited holding into portfolio.json."""
        if not market:
            return {"ok": False, "error": "market is required", "status": 400}
        if not ticker:
            return {"ok": False, "error": "ticker is required", "status": 400}
        try:
            buy_price = float(buy_price) if buy_price not in (None, "") else 0.0
        except (TypeError, ValueError):
            return {"ok": False, "error": "invalid buy price", "status": 400}
        try:
            quantity = float(quantity) if quantity not in (None, "") else 0.0
        except (TypeError, ValueError):
            return {"ok": False, "error": "invalid quantity", "status": 400}

        ticker = ticker.strip().upper()
        old_ticker = (old_ticker or "").strip().upper()
        buy_date = buy_date or date.today().isoformat()

        portfolios = self.load_portfolio()
        market_data = portfolios.get(market, {"holdings": []})
        if not isinstance(market_data, dict):
            market_data = {"holdings": []}
        holdings = market_data.get("holdings", [])
        if not isinstance(holdings, list):
            holdings = []

        holding_map = {h.get("ticker"): h for h in holdings}

        # Symbol rename: remove old entry, add under new ticker
        if old_ticker and old_ticker != ticker and old_ticker in holding_map:
            h = holding_map.pop(old_ticker)
        elif ticker in holding_map:
            h = holding_map[ticker]
        else:
            h = None

        if h:
            h["buy_price"] = buy_price
            h["buy_date"] = buy_date
            h["quantity"] = quantity
            h["manually_edited"] = True
            if old_ticker and old_ticker != ticker:
                h["ticker"] = ticker
            holdings = [holding_map[t] for t in holding_map if t != old_ticker]
            holdings.append(h)
        else:
            portfolio_name = portfolio or market
            holdings.append({
                "ticker": ticker,
                "buy_date": buy_date,
                "buy_price": buy_price,
                "quantity": quantity,
                "current_rank": None,
                "manually_edited": True,
                "portfolio": portfolio_name,
            })

        portfolios[market] = {"holdings": holdings}
        self.save_portfolio(portfolios)

        return {"ok": True, "market": market, "holdings": holdings}

    def delete_holding(
        self,
        market: str,
        ticker: str,
        buy_date=None,
        buy_price=None,
        quantity=None,
    ) -> dict:
        """Delete a single holding lot from portfolio.json.

        Identifies the lot by market + ticker + buy_date (+ buy_price / quantity
        as extra disambiguation, since the same ticker can be held in multiple lots).
        """
        if not market:
            return {"ok": False, "error": "market is required", "status": 400}
        if not ticker:
            return {"ok": False, "error": "ticker is required", "status": 400}

        ticker = ticker.strip().upper()

        portfolios = self.load_portfolio()
        market_data = portfolios.get(market, {"holdings": []})
        if not isinstance(market_data, dict):
            market_data = {"holdings": []}
        holdings = market_data.get("holdings", [])
        if not isinstance(holdings, list):
            holdings = []

        payload_ticker = ticker
        payload_buy_date = buy_date
        try:
            payload_buy_price = (
                float(buy_price) if buy_price not in (None, "") else None
            )
        except (TypeError, ValueError):
            payload_buy_price = None
        try:
            payload_quantity = (
                float(quantity) if quantity not in (None, "") else None
            )
        except (TypeError, ValueError):
            payload_quantity = None

        new_holdings = []
        removed = False
        for h in holdings:
            h_ticker = (h.get("ticker") or "").strip().upper()
            h_buy_date = h.get("buy_date")
            try:
                h_buy_price = (
                    float(h.get("buy_price"))
                    if h.get("buy_price") not in (None, "")
                    else None
                )
            except (TypeError, ValueError):
                h_buy_price = None
            try:
                h_quantity = (
                    float(h.get("quantity"))
                    if h.get("quantity") not in (None, "")
                    else None
                )
            except (TypeError, ValueError):
                h_quantity = None

            if (
                h_ticker == payload_ticker
                and (h_buy_date or None) == (payload_buy_date or None)
                and h_buy_price == payload_buy_price
                and h_quantity == payload_quantity
            ):
                removed = True
                continue
            new_holdings.append(h)

        if not removed:
            return {"ok": False, "error": "holding not found", "status": 404}

        portfolios[market] = {"holdings": new_holdings}
        self.save_portfolio(portfolios)

        return {"ok": True, "market": market, "holdings": new_holdings}

    # ------------------------------------------------------------------ #
    # Rebalance (handle_portfolio)
    # ------------------------------------------------------------------ #
    def handle_portfolio(
        self,
        market: str,
        portfolio_name: str | None,
        buys: list,
        sells: list,
        trade_date: str | None,
        capital,
        allow_duplicate: bool = False,
    ) -> dict:
        """Apply buys/sells to a portfolio and record closed trades."""
        if not market:
            return {"ok": False, "error": "market is required", "status": 400}

        trade_date = trade_date or date.today().isoformat()
        # Determine the top-level dict key under which holdings are stored.
        # When portfolio_name is given (e.g. a Momentum scan name), use it as
        # the key so /portfolio-holdings lists it as its own portfolio.
        write_key = portfolio_name if portfolio_name else market

        portfolios = self.load_portfolio()
        # Read existing holdings from the same key we write to (portfolio_name
        # when given, e.g. a Momentum scan name; otherwise the market), so a
        # rebalance does not wipe out a portfolio stored under its scan name.
        market_data = portfolios.get(write_key, {"holdings": []})
        if not isinstance(market_data, dict):
            market_data = {"holdings": []}
        holdings = market_data.get("holdings", [])
        if not isinstance(holdings, list):
            holdings = []

        # Deferred import to avoid circular deps and path issues at import time.
        from scanner_base import _is_indian_market  # type: ignore[import-not-found]

        is_us = not _is_indian_market(market)
        capital_amount = float(capital) if capital not in (None, "") else None

        # Build lookup of existing holdings by ticker
        holding_map = {h.get("ticker"): h for h in holdings}

        # Remove sells from holdings and record closed trades
        closed_trades = []
        # Track manually-edited holdings that get sold, so we can restore
        # their original buy price/qty if they are re-bought in this rebalance.
        manually_edited_sold = {}
        sold_tickers = set()
        for s in sells:
            ticker = s.get("ticker")
            sell_price = float(s.get("price") or 0)
            exit_rank = s.get("rank")
            if ticker in holding_map:
                h = holding_map[ticker]
                buy_price = float(h.get("buy_price") or 0)
                buy_qty = float(h.get("quantity") or 0)
                buy_date_str = h.get("buy_date") or trade_date
                pnl = round((sell_price - buy_price), 2)
                pnl_pct = round((pnl / buy_price) * 100, 2) if buy_price > 0 else 0
                # Holding period in days
                try:
                    buy_date_obj = date.fromisoformat(buy_date_str[:10])
                    exit_date_obj = date.fromisoformat(trade_date[:10])
                    holding_period_days = (exit_date_obj - buy_date_obj).days
                except Exception:
                    holding_period_days = 0
                buy_value = round(buy_price * buy_qty, 2)
                exit_value = round(sell_price * buy_qty, 2)
                closed_trades.append({
                    "ticker": ticker,
                    "buy_date": buy_date_str[:10],
                    "buy_price": buy_price,
                    "buy_qty": buy_qty,
                    "exit_date": trade_date[:10],
                    "exit_price": sell_price,
                    "pnl": pnl,
                    "pnl_pct": pnl_pct,
                    "holding_period_days": holding_period_days,
                    "buy_value": buy_value,
                    "exit_value": exit_value,
                    "exit_rank": exit_rank,
                    "market": market,
                    "reason": "rank_below_threshold",
                })
                if h.get("manually_edited"):
                    manually_edited_sold[ticker] = {
                        "buy_date": h.get("buy_date", trade_date),
                        "buy_price": h.get("buy_price", buy_price),
                        "quantity": h.get("quantity", 1),
                    }
                del holding_map[ticker]
                sold_tickers.add(ticker)

        # Add buys to holdings. When allow_duplicate is set (Add Holding
        # flow) the same ticker may be added again as a new lot with its
        # own buy date / price / quantity instead of being skipped.
        allow_duplicate = bool(allow_duplicate)
        new_buy_entries = []
        added_this_batch = set()
        for b in buys:
            ticker = b.get("ticker")
            if not ticker:
                continue
            if ticker in added_this_batch:
                continue
            buy_price = float(b.get("price") or 0)
            rank = b.get("rank")
            # Quantity: prefer user-supplied, else derive from capital, else 1
            qty_from_payload = b.get("quantity")
            try:
                qty_from_payload = (
                    float(qty_from_payload)
                    if qty_from_payload not in (None, "")
                    else None
                )
            except (TypeError, ValueError):
                qty_from_payload = None
            if qty_from_payload is not None and qty_from_payload > 0:
                quantity = qty_from_payload
            elif capital_amount and buy_price > 0:
                if is_us:
                    # US stocks: fractional quantity allowed
                    quantity = round(capital_amount / buy_price, 4)
                else:
                    # Indian stocks / ETFs: whole qty, min 1
                    quantity = max(1, int(capital_amount / buy_price))
            else:
                quantity = 1
            is_duplicate = ticker in holding_map
            if not allow_duplicate and is_duplicate:
                continue
            # If this was a manually-edited holding that was sold and
            # is now being re-bought, restore the user's original
            # buy price and quantity instead of recalculating.
            if ticker in manually_edited_sold:
                me = manually_edited_sold[ticker]
                entry = {
                    "ticker": ticker,
                    "buy_date": me["buy_date"],
                    "buy_price": me["buy_price"],
                    "quantity": me["quantity"],
                    "current_rank": rank,
                    "manually_edited": True,
                }
            else:
                # Get portfolio from buy payload (optional)
                buy_portfolio = b.get("portfolio") or market
                entry = {
                    "ticker": ticker,
                    "buy_date": trade_date,
                    "buy_price": buy_price,
                    "quantity": quantity,
                    "current_rank": rank,
                    "portfolio": buy_portfolio,
                }
                # Whitelist extra Momentum-scan fields so they persist
                # in portfolio.json (additive; existing rendering ignores them).
                for _extra_field in ("name", "score", "return_1m", "return_3m", "return_6m"):
                    if b.get(_extra_field) is not None:
                        entry[_extra_field] = b.get(_extra_field)
            new_buy_entries.append(entry)
            added_this_batch.add(ticker)

        # Rebuild holdings list: existing lots (minus any sold) plus new buys.
        # Building from the list (not holding_map) preserves multiple lots of
        # the same ticker when allow_duplicate is set.
        new_holdings = [h for h in holdings if h.get("ticker") not in sold_tickers]
        new_holdings.extend(new_buy_entries)
        portfolios[write_key] = {"holdings": new_holdings}
        self.save_portfolio(portfolios)

        # Append closed trades to closed_trades.json
        trades = []
        if self._closed_trades_path().exists():
            try:
                trades = json.loads(self._closed_trades_path().read_text(encoding="utf-8"))
            except Exception:
                trades = []
        if not isinstance(trades, list):
            trades = []
        trades.extend(closed_trades)
        trades.sort(key=lambda t: t.get("date", ""), reverse=True)
        self._safe_write_json(self._closed_trades_path(), trades)

        return {
            "ok": True,
            "market": market,
            "holdings": new_holdings,
            "closed_trades": closed_trades,
        }

    # ------------------------------------------------------------------ #
    # Closed trades
    # ------------------------------------------------------------------ #
    def save_closed_trades(self, sells: list, trade_date: str | None, market: str) -> dict:
        if not isinstance(sells, list):
            return {"ok": False, "error": "sells must be a list", "status": 400}
        trade_date = trade_date or date.today().isoformat()
        trades = []
        if self._closed_trades_path().exists():
            try:
                trades = json.loads(self._closed_trades_path().read_text(encoding="utf-8"))
            except Exception:
                trades = []
        if not isinstance(trades, list):
            trades = []
        for s in sells:
            trades.append({
                "ticker": s.get("ticker"),
                "rank": s.get("rank"),
                "date": trade_date,
                "reason": "rank_below_threshold",
                "market": s.get("market"),
            })
        self._safe_write_json(self._closed_trades_path(), trades)
        return {"ok": True, "trades": trades}

    def get_closed_trades(self, market: str | None = None) -> dict:
        path = self._closed_trades_path()
        trades = []
        if path.exists():
            try:
                trades = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                trades = []
        if not isinstance(trades, list):
            trades = []
        if market:
            trades = [t for t in trades if t.get("market") == market]
        # Sort newest first
        trades.sort(key=lambda t: t.get("date", ""), reverse=True)
        return {"ok": True, "trades": trades}

    # ------------------------------------------------------------------ #
    # Current prices
    # ------------------------------------------------------------------ #
    def current_prices(self, market: str) -> dict:
        if not market:
            return {"ok": False, "error": "market is required", "status": 400}
        portfolios = self.load_portfolio()
        holdings = portfolios.get(market, {}).get("holdings", [])
        if not isinstance(holdings, list):
            holdings = []

        # Read from disk (not the lru-cached loader, which never sees new
        # bars in a running server) and fall back to the india/us folders,
        # because a custom portfolio name ("Swing") maps to no country and
        # used to resolve to candles/us -> no file -> price shown = buy price.
        prices: dict[str, float | None] = {}
        for h in holdings:
            ticker = h.get("ticker")
            if not ticker:
                continue
            df = self._read_candles_fresh(ticker, market)
            close = df["Close"].dropna() if df is not None and not df.empty else None
            if close is not None and not close.empty:
                prices[ticker] = round(float(close.iloc[-1]), 2)
            else:
                prices[ticker] = None
        return {"ok": True, "market": market, "prices": prices}

    # ------------------------------------------------------------------ #
    # N-day-low exit check (per selected portfolio)
    # ------------------------------------------------------------------ #
    # Same rule as the backtester's "trend break": exit when the day's close
    # is below the lowest low of the previous N sessions (today excluded).
    # Settings live in exit_checks.json so portfolio.json writes, which
    # rebuild each portfolio dict, can never drop them.
    def _exit_checks_path(self) -> Path:
        return self.portfolio_dir / "exit_checks.json"

    def get_exit_checks(self) -> dict:
        path = self._exit_checks_path()
        if not path.exists():
            return {"ok": True, "checks": {}}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            data = {}
        return {"ok": True, "checks": data if isinstance(data, dict) else {}}

    def set_exit_check(self, portfolio: str, enabled, lookback=20) -> dict:
        portfolio = (portfolio or "").strip()
        if not portfolio:
            return {"ok": False, "error": "portfolio is required", "status": 400}
        try:
            lookback = int(lookback)
        except (TypeError, ValueError):
            return {"ok": False, "error": "invalid lookback", "status": 400}
        if not 2 <= lookback <= 250:
            return {"ok": False, "error": "lookback must be 2-250", "status": 400}
        checks = self.get_exit_checks()["checks"]
        if enabled:
            checks[portfolio] = {"lookback": lookback}
        else:
            checks.pop(portfolio, None)
        self._safe_write_json(self._exit_checks_path(), checks)
        return {"ok": True, "checks": checks}

    @staticmethod
    def _read_candles_fresh(ticker: str, market: str | None):
        """Read candles from disk, bypassing load_local_candles' lru_cache
        (a long-running server would otherwise never see today's bar).
        Custom portfolio names don't map to a country, so fall back to the
        india / us folders."""
        import pandas as pd
        from scanner_base import local_candle_path, _strip_suffix, config  # type: ignore[import-not-found]

        paths = [local_candle_path(ticker, market)]
        for sub in ("india", "us"):
            p = config.candles_dir / sub / f"{_strip_suffix(ticker)}.parquet"
            if p not in paths:
                paths.append(p)
        for p in paths:
            for cand in (p, p.with_suffix(".csv")):
                if not cand.exists():
                    continue
                try:
                    if cand.suffix == ".parquet":
                        df = pd.read_parquet(cand)
                    else:
                        df = pd.read_csv(cand, parse_dates=["Date"]).set_index("Date")
                    df = df.sort_index()
                    df = df[~df.index.duplicated(keep="last")]
                    df = df[df["Close"].notna()]
                    if "Low" not in df.columns:
                        df["Low"] = df["Close"]
                    return df
                except Exception:
                    continue
        return None

    def exit_signals(self, portfolio: str | None = None) -> dict:
        """Evaluate the N-day-low exit for every holding in portfolios that
        have the check switched on (or just ``portfolio`` if given)."""
        checks = self.get_exit_checks()["checks"]
        portfolios = self.load_portfolio()
        names = [portfolio] if portfolio else list(checks)
        out = []
        for name in names:
            cfg = checks.get(name)
            if not cfg:
                continue
            n = int(cfg.get("lookback", 20))
            holdings = portfolios.get(name, {}).get("holdings", [])
            if not isinstance(holdings, list):
                continue
            for h in holdings:
                ticker = h.get("ticker")
                if not ticker:
                    continue
                row = {"portfolio": name, "ticker": ticker, "lookback": n,
                       "status": "no_data"}
                df = self._read_candles_fresh(ticker, name)
                if df is not None and len(df) > n:
                    lows = df["Low"].astype(float)
                    level = float(lows.iloc[-n - 1:-1].min())
                    close = float(df["Close"].iloc[-1])
                    row.update({
                        "date": df.index[-1].strftime("%Y-%m-%d"),
                        "close": round(close, 2),
                        "level": round(level, 2),
                        "gap_pct": round((close / level - 1) * 100, 2) if level > 0 else None,
                        "status": "exit" if close < level else "hold",
                    })
                out.append(row)
        return {"ok": True, "checks": checks, "signals": out,
                "exits": sum(1 for r in out if r["status"] == "exit")}

    # ------------------------------------------------------------------ #
    # CSV import
    # ------------------------------------------------------------------ #
    _CSV_COLS = {
        "ticker": ("symbol", "ticker", "stock", "scrip", "instrument", "trading symbol", "tradingsymbol"),
        "buy_price": ("buy price", "buy_price", "price", "avg price", "avg. price", "average price", "avg cost", "entry price", "cost"),
        "quantity": ("quantity", "qty", "shares", "units", "qty."),
        "buy_date": ("buy date", "buy_date", "date", "entry date", "trade date"),
    }
    _DATE_FMTS = ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d-%b-%Y", "%d %b %Y", "%Y/%m/%d", "%d.%m.%Y")

    @staticmethod
    def _num(v):
        v = (v or "").strip().replace(",", "").replace("₹", "").replace("$", "")
        return float(v) if v else None

    def import_holdings_csv(self, portfolio: str, csv_text: str, mode: str = "add") -> dict:
        """Import holdings from CSV text into one portfolio.

        Columns (header names are case-insensitive, common broker aliases
        accepted): Symbol, Buy Price, Quantity, Buy Date (YYYY-MM-DD; also
        DD-MM-YYYY, DD/MM/YYYY, DD-Mon-YYYY). Buy Date blank = today.
        mode "add" appends rows as new lots, skipping exact duplicates;
        mode "replace" swaps the portfolio's holdings for the file's rows.
        Bad rows are reported and skipped; good rows still import.
        """
        import csv as _csv
        import io
        from datetime import datetime

        portfolio = (portfolio or "").strip()
        if not portfolio:
            return {"ok": False, "error": "portfolio is required", "status": 400}
        if mode not in ("add", "replace"):
            return {"ok": False, "error": "mode must be add or replace", "status": 400}
        text = (csv_text or "").lstrip("\ufeff")
        if not text.strip():
            return {"ok": False, "error": "CSV is empty", "status": 400}
        try:
            dialect = _csv.Sniffer().sniff(text.splitlines()[0], delimiters=",;\t")
        except Exception:
            dialect = _csv.excel
        reader = _csv.reader(io.StringIO(text), dialect)
        rows = [r for r in reader if any(c.strip() for c in r)]
        if not rows:
            return {"ok": False, "error": "CSV is empty", "status": 400}
        header = [h.strip().lower() for h in rows[0]]
        col = {}
        for key, aliases in self._CSV_COLS.items():
            for i, h in enumerate(header):
                if h in aliases:
                    col[key] = i
                    break
        missing = [k for k in ("ticker", "buy_price", "quantity") if k not in col]
        if missing:
            nice = {"ticker": "Symbol", "buy_price": "Buy Price", "quantity": "Quantity"}
            return {"ok": False, "status": 400,
                    "error": "Missing column(s): " + ", ".join(nice[m] for m in missing)
                             + ". Expected header: Symbol,Buy Price,Quantity,Buy Date"}

        today = date.today().isoformat()
        parsed, errors = [], []
        for n, r in enumerate(rows[1:], start=2):
            get = lambda k: r[col[k]].strip() if k in col and col[k] < len(r) else ""
            ticker = get("ticker").upper()
            if not ticker:
                errors.append(f"row {n}: symbol missing")
                continue
            for suf in (".NS", ".BO", "-EQ"):
                if ticker.endswith(suf):
                    ticker = ticker[: -len(suf)]
            try:
                price = self._num(get("buy_price"))
                qty = self._num(get("quantity"))
            except ValueError:
                errors.append(f"row {n} ({ticker}): price/quantity not a number")
                continue
            if not price or price <= 0 or not qty or qty <= 0:
                errors.append(f"row {n} ({ticker}): price and quantity must be > 0")
                continue
            raw_d = get("buy_date")
            bdate = None
            if raw_d:
                for fmt in self._DATE_FMTS:
                    try:
                        bdate = datetime.strptime(raw_d, fmt).date().isoformat()
                        break
                    except ValueError:
                        continue
                if bdate is None:
                    errors.append(f"row {n} ({ticker}): bad date '{raw_d}' (use YYYY-MM-DD)")
                    continue
                if bdate > today:
                    errors.append(f"row {n} ({ticker}): date {bdate} is in the future")
                    continue
            parsed.append({
                "ticker": ticker,
                "buy_date": bdate or today,
                "buy_price": round(price, 4),
                "quantity": qty,
                "current_rank": None,
                "manually_edited": True,
                "portfolio": portfolio,
            })

        portfolios = self.load_portfolio()
        existing = portfolios.get(portfolio, {}).get("holdings", [])
        if not isinstance(existing, list):
            existing = []
        skipped = 0
        if mode == "replace":
            new = parsed
        else:
            seen = {(h.get("ticker"), h.get("buy_date"), float(h.get("buy_price") or 0),
                     float(h.get("quantity") or 0)) for h in existing}
            new = list(existing)
            for h in parsed:
                k = (h["ticker"], h["buy_date"], float(h["buy_price"]), float(h["quantity"]))
                if k in seen:
                    skipped += 1
                    continue
                seen.add(k)
                new.append(h)
        if mode == "replace" and not parsed:
            return {"ok": False, "status": 400, "errors": errors,
                    "error": "No valid rows; portfolio left unchanged"}
        entry = portfolios.get(portfolio) if isinstance(portfolios.get(portfolio), dict) else {}
        entry = dict(entry)
        entry["holdings"] = new
        portfolios[portfolio] = entry
        self.save_portfolio(portfolios)
        return {"ok": True, "portfolio": portfolio, "mode": mode,
                "imported": len(parsed) - skipped, "duplicates_skipped": skipped,
                "errors": errors, "total_holdings": len(new)}
