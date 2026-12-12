"""
sentiment.py
------------

FII / DII Sentiment Index scanner for the Indian equity market (NSE).

Fetches latest FII / DII provisional trading data from NSE via nsepython
(`nse_fiidii`) and computes a sentiment score (0-100) plus a sentiment label
(Extreme Bullish / Bullish / Neutral / Bearish / Extreme Bearish).

Output:
    data/market_data/sentiment/sentiment.json   (latest snapshot)
    data/market_data/sentiment/sentiment.csv    (latest snapshot)

Usage:
    python scanners/sentiment.py
"""

from __future__ import annotations

import csv
import json
import sys
from datetime import date, datetime
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from scanner_base import (  # type: ignore[import-not-found]  # noqa: E402
    DATA_DIR,
    REJECTED_DIR,
    atomic_write_csv,
    atomic_write_json,
    quarantine_rows,
    validate_dataframe,
)

try:
    from nsepython import nse_fiidii  # type: ignore
except ImportError:  # pragma: no cover - nsepython optional at import time
    nse_fiidii = None  # type: ignore


STATE_DIR = DATA_DIR / "market_data" / "sentiment"
STATE_DIR.mkdir(parents=True, exist_ok=True)

# Rolling history of FII/DII readings (one row per scan run).
HISTORY_PATH = STATE_DIR / "sentiment_history.csv"
HISTORY_FIELDS = [
    "run_at", "data_date",
    "fii_net", "dii_net", "combined_net",
    "fii_buy", "fii_sell", "dii_buy", "dii_sell",
    "sentiment_score", "sentiment_label",
]


def _append_history(result: dict) -> None:
    """Append the latest reading to the rolling history CSV.

    Skips the append when the most recent history row already carries the same
    `data_date`, so repeated refresh runs on an unchanged NSE date don't create
    duplicate date entries in the history.
    """
    row = {
        "run_at": datetime.now().isoformat(timespec="seconds"),
        "data_date": result.get("date", ""),
        "fii_net": result.get("fii_net", 0.0),
        "dii_net": result.get("dii_net", 0.0),
        "combined_net": result.get("combined_net", 0.0),
        "fii_buy": result.get("fii_buy", 0.0),
        "fii_sell": result.get("fii_sell", 0.0),
        "dii_buy": result.get("dii_buy", 0.0),
        "dii_sell": result.get("dii_sell", 0.0),
        "sentiment_score": result.get("sentiment_score", 0.0),
        "sentiment_label": result.get("sentiment_label", ""),
    }

    # Skip if the last history row already has this data_date.
    if HISTORY_PATH.exists():
        try:
            with HISTORY_PATH.open(newline="", encoding="utf-8") as fh:
                last = None
                for r in csv.DictReader(fh):
                    last = r
                if last and last.get("data_date") == row["data_date"]:
                    return
        except Exception:
            pass  # fall through to append if we can't read the file

    write_header = not HISTORY_PATH.exists()
    with HISTORY_PATH.open("a", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=HISTORY_FIELDS)
        if write_header:
            writer.writeheader()
        writer.writerow(row)

# Thresholds for sentiment label (score out of 100).
EXTREME_BULLISH = 75
BULLISH = 60
BEARISH = 40
EXTREME_BEARISH = 25


def _sentiment_score(fii_net: float, dii_net: float) -> float:
    """
    Map combined FII + DII net flow to a 0-100 sentiment score.

    The raw net values (in crores) are normalised using a soft-clamp so that
    typical daily flows map sensibly to the 0-100 range without needing
    historical extremes.
    """
    total_net = fii_net + dii_net
    # Soft-clamp: score = 50 + 50 * tanh(total_net / scale).
    # scale=1000 crore means a ±1000 crore net flow moves the score by ~38 points.
    scale = 1000.0
    import math
    score = 50.0 + 50.0 * math.tanh(total_net / scale)
    return round(max(0.0, min(100.0, score)), 1)


def _sentiment_label(score: float) -> str:
    if score >= EXTREME_BULLISH:
        return "Extreme Bullish"
    if score >= BULLISH:
        return "Bullish"
    if score > BEARISH:
        return "Neutral"
    if score >= EXTREME_BEARISH:
        return "Bearish"
    return "Extreme Bearish"


def run_sentiment() -> dict:
    """
    Fetch latest FII/DII data and compute the sentiment index.

    Returns a dict with fii_net, dii_net, combined_net, sentiment_score,
    sentiment_label, and the data date.
    """
    if nse_fiidii is None:
        return {
            "ok": False,
            "error": "nsepython not installed. Run: pip install nsepython",
        }

    try:
        df = nse_fiidii(mode="pandas")
    except Exception as exc:  # pragma: no cover - network / NSE issue
        return {
            "ok": False,
            "error": f"Failed to fetch FII/DII data from NSE: {exc}",
        }

    if df is None or df.empty:
        return {
            "ok": False,
            "error": "No FII/DII data returned from NSE.",
        }

    # Build category -> row map.
    rows: dict[str, dict] = {}
    for _, r in df.iterrows():
        cat = str(r.get("category", "")).strip()
        rows[cat] = {
            "buyValue": float(r.get("buyValue", 0) or 0),
            "sellValue": float(r.get("sellValue", 0) or 0),
            "netValue": float(r.get("netValue", 0) or 0),
            "date": str(r.get("date", "")),
        }

    fii = rows.get("FII/FPI", rows.get("FII", {}))
    dii = rows.get("DII", {})

    fii_net = fii.get("netValue", 0.0)
    dii_net = dii.get("netValue", 0.0)
    combined_net = fii_net + dii_net
    data_date = fii.get("date") or dii.get("date") or date.today().isoformat()

    score = _sentiment_score(fii_net, dii_net)
    label = _sentiment_label(score)

    result = {
        "ok": True,
        "date": data_date,
        "fii_net": round(fii_net, 2),
        "dii_net": round(dii_net, 2),
        "combined_net": round(combined_net, 2),
        "fii_buy": round(fii.get("buyValue", 0.0), 2),
        "fii_sell": round(fii.get("sellValue", 0.0), 2),
        "dii_buy": round(dii.get("buyValue", 0.0), 2),
        "dii_sell": round(dii.get("sellValue", 0.0), 2),
        "sentiment_score": score,
        "sentiment_label": label,
    }

    # Schema for sentiment result row.
    SENTIMENT_SCHEMA = {
        "date": str,
        "fii_buy": (float, int),
        "fii_sell": (float, int),
        "fii_net": (float, int),
        "dii_buy": (float, int),
        "dii_sell": (float, int),
        "dii_net": (float, int),
        "combined_net": (float, int),
        "sentiment_score": (float, int),
        "sentiment_label": str,
    }
    SENTIMENT_REQUIRED = ["date", "sentiment_score", "sentiment_label"]

    # Validate + quarantine bad result row.
    valid_sentiment, rejected_sentiment = validate_dataframe(
        pd.DataFrame([result]),
        SENTIMENT_SCHEMA,
        SENTIMENT_REQUIRED,
    )
    if rejected_sentiment:
        for r in rejected_sentiment:
            r = dict(r)
            quarantine_rows([r], Path("sentiment.csv"), "sentiment schema validation failure")

    # ---- Save artifacts ----
    results_path = STATE_DIR / "sentiment.csv"
    snapshot_path = STATE_DIR / "sentiment.json"

    if valid_sentiment.empty:
        valid_sentiment = pd.DataFrame(columns=list(SENTIMENT_SCHEMA.keys()))
    atomic_write_csv(valid_sentiment, results_path, index=False)
    atomic_write_json(result, snapshot_path)

    # Append to rolling history.
    try:
        _append_history(result)
    except Exception:  # pragma: no cover - history should never break the scan
        pass

    return result


def main() -> None:
    result = run_sentiment()
    if result["ok"]:
        print(
            f"Sentiment Index for {result['date']}: "
            f"score={result['sentiment_score']} ({result['sentiment_label']})  "
            f"FII net={result['fii_net']:+}  DII net={result['dii_net']:+}  "
            f"Combined net={result['combined_net']:+}"
        )
    else:
        print(f"Error: {result['error']}")
        sys.exit(1)


if __name__ == "__main__":
    main()
