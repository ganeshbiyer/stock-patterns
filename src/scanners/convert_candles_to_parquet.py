"""
convert_candles_to_parquet
==========================

One-time migration script: convert existing candle CSVs under
``data/candles/<country>/<ticker>.csv`` to Parquet format.

This avoids re-downloading all candle data from yfinance. Each CSV is read
with ``pd.read_csv`` and written back as a sibling ``<ticker>.parquet``
file using ``df.to_parquet`` (pyarrow backend). The original CSV is left
in place unless ``--delete-csv`` is passed, so readers can fall back to
CSV during the transition period (readers try .parquet first, then .csv).

Usage:
    python src/scanners/convert_candles_to_parquet.py [--delete-csv] [--dry-run]
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pandas as pd

# Ensure scanner_base (Config / data_dir resolution) is importable.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from scanner_base import Config, CANDLES_DIR  # type: ignore[import-not-found]


def convert_candle_csv(csv_path: Path, delete_csv: bool = False) -> tuple[bool, str]:
    """Convert a single candle CSV to Parquet.

    Returns (ok, message).
    """
    parquet_path = csv_path.with_suffix(".parquet")
    try:
        df = pd.read_csv(csv_path, parse_dates=["Date"])
        df = df.set_index("Date").sort_index()
        df = df[~df.index.duplicated(keep="last")]
        # Ensure the canonical OHLCV columns exist and are ordered.
        for col in ("Open", "High", "Low", "Close", "Volume"):
            if col not in df.columns:
                if col == "Volume":
                    df[col] = 0.0
                else:
                    df[col] = df["Close"]
        df = df[["Open", "High", "Low", "Close", "Volume"]]
        parquet_path.parent.mkdir(parents=True, exist_ok=True)
        df.to_parquet(parquet_path)
        if delete_csv:
            csv_path.unlink()
        return True, f"{csv_path.name} -> {parquet_path.name} ({len(df)} rows)"
    except Exception as exc:  # pragma: no cover - per-file read issue
        return False, f"{csv_path.name}: FAILED ({exc})"


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Convert candle CSVs to Parquet (no re-download needed)."
    )
    parser.add_argument(
        "--delete-csv",
        action="store_true",
        help="Delete the source .csv after successful conversion.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="List CSV files that would be converted without writing anything.",
    )
    args = parser.parse_args()

    # Resolve the same data dir that scanner_base / serve.py use.
    config = Config()
    candles_root = config.candles_dir

    if not candles_root.exists():
        print(f"Candles directory not found: {candles_root}")
        return 1

    csv_files = sorted(candles_root.glob("**/*.csv"))
    if not csv_files:
        print(f"No candle CSVs found under {candles_root}")
        return 0

    print(f"Found {len(csv_files)} candle CSV file(s) under {candles_root}")
    if args.dry_run:
        for p in csv_files:
            print(f"  [dry-run] would convert: {p}")
        return 0

    ok_count = 0
    fail_count = 0
    for csv_path in csv_files:
        ok, msg = convert_candle_csv(csv_path, delete_csv=args.delete_csv)
        if ok:
            ok_count += 1
            print(f"  [ok]   {msg}")
        else:
            fail_count += 1
            print(f"  [fail] {msg}")

    print(
        f"\nConversion complete: {ok_count} succeeded, {fail_count} failed "
        f"out of {len(csv_files)} file(s)."
    )
    return 1 if fail_count else 0


if __name__ == "__main__":
    raise SystemExit(main())
