"""
Build US S&P 500 industry -> symbol map from data/symbols/sp500.csv.

Outputs data/sectors/us_industries.csv (Industry, Symbols) in the same
format as data/sectors/combined.csv (Sector, Symbols), so sector_performance,
sector_movement, RRG, and rotation-map can consume it for US Stocks.

Run:
    python src/utilities/us_industries.py
"""

from __future__ import annotations

import csv
import os
from collections import defaultdict
from pathlib import Path

# Data directory — user-writable (<app>/data) by default so that
# this data can be written even when the package is installed in read-only
# site-packages. Override with STOCKPATTERNS_DATA_DIR env var.
# The data-folder choice is stored per installation in <app>/.data_dir (the
# Setup page writes it); with none, data lives in <app>/data. The old per-user
# ~/.stockpatterns_data_dir is honoured only when it points inside this app
# folder, so a fresh copy of the app never picks up another install's data.
_APP_ROOT = next((p for p in Path(__file__).resolve().parents if (p / "serve.py").exists()),
                 Path(__file__).resolve().parent)
_PREFS_FILE = _APP_ROOT / ".data_dir"
_LEGACY_PREFS_FILE = Path.home() / ".stockpatterns_data_dir"
_DEFAULT_DATA_DIR = _APP_ROOT / "data"


def _read_saved_data_dir() -> Path | None:
    """The data folder saved for this installation, if it exists."""
    for prefs, inside_app_only in ((_PREFS_FILE, False), (_LEGACY_PREFS_FILE, True)):
        try:
            if not prefs.exists():
                continue
            saved = Path(prefs.read_text(encoding="utf-8").strip()).expanduser()
            if not saved.is_absolute() or not saved.exists():
                continue
            if inside_app_only:
                try:
                    saved.resolve().relative_to(_APP_ROOT)
                except ValueError:
                    continue
            return saved
        except Exception:
            pass
    return None


_DATA_DIR_ENV = os.environ.get("STOCKPATTERNS_DATA_DIR")
if _DATA_DIR_ENV:
    DATA_DIR: Path = Path(_DATA_DIR_ENV).resolve()
else:
    _saved = _read_saved_data_dir()
    DATA_DIR = _saved.resolve() if _saved else _DEFAULT_DATA_DIR


SP500_CSV = DATA_DIR / "symbols" / "sp500.csv"
OUT_CSV = DATA_DIR / "sectors" / "us_industries.csv"


def build_us_industries() -> bool:
    """Group S&P 500 symbols by Industry and write us_industries.csv."""
    if not SP500_CSV.exists():
        print(f"[us-industries] {SP500_CSV} not found.")
        return False

    industry_symbols: dict[str, list[str]] = defaultdict(list)
    with SP500_CSV.open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            industry = (row.get("Industry") or "").strip()
            symbol = (row.get("Symbol") or "").strip()
            if not industry or not symbol:
                continue
            industry_symbols[industry].append(symbol)

    if not industry_symbols:
        print("[us-industries] No industries found in sp500.csv.")
        return False

    OUT_CSV.parent.mkdir(parents=True, exist_ok=True)
    with OUT_CSV.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["Industry", "Symbols"])
        for industry in sorted(industry_symbols):
            symbols = "+".join(industry_symbols[industry])
            writer.writerow([industry, symbols])

    print(f"[us-industries] Wrote {len(industry_symbols)} industries -> {OUT_CSV}")
    return True


if __name__ == "__main__":
    ok = build_us_industries()
    if not ok:
        raise SystemExit(1)
