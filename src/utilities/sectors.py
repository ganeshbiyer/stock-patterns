"""
Download NSE sector symbol lists from niftyindices.com and build combined.csv.

Mirrors the Trade_with_Fyers approach (utilities/sectors.py):
  1. Read data/sectors/sectors.csv  (Name, Description, Url, File_Name)
  2. For each row, GET the Url and save to data/sectors/<File_Name>
  3. Re-read each saved file, join its Symbol column with '+', write
     data/sectors/combined.csv  (Sector, Symbols)

This gives the project a sector -> symbol map that sector-performance,
rotation-map, and breadth-heatmap features can consume alongside the
candle CSVs already in data/candles/.

Run:
    python src/utilities/sectors.py
"""

from __future__ import annotations

import pandas as pd
import requests
import os
import re
import shutil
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

# Project root (src/utilities/sectors.py -> src -> project root)
ROOT: Path = Path(__file__).resolve().parent.parent.parent

SECTOR_PATH = DATA_DIR / "sectors"

SECTORS_FILE = SECTOR_PATH / "sectors.csv"      # seed: Name, Description, Url, File_Name
COMBINED_FILE = SECTOR_PATH / "combined.csv"    # output: Sector, Symbols


def _ensure_seed_sectors_file() -> None:
    """Copy the packaged seed sectors.csv into DATA_DIR/sectors/ if missing.

    The seed file lives at ROOT/src/data/sectors.csv and is copied to the
    user's DATA_DIR on first launch by serve.py. This is a safety net in case
    the copy didn't happen (e.g. DATA_DIR was changed after first launch).
    """
    if SECTORS_FILE.exists():
        return
    seed = ROOT / "src" / "data" / "sectors.csv"
    if seed.exists():
        SECTOR_PATH.mkdir(parents=True, exist_ok=True)
        shutil.copy2(seed, SECTORS_FILE)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    )
}


def download_sector_symbols(url: str, file_name: str | Path) -> bool:
    """Download one sector's symbol CSV from niftyindices.com.

    Returns True on success, False on any network/HTTP error.
    """
    try:
        response = requests.get(url, headers=HEADERS, timeout=30)
        response.raise_for_status()
        file_name = Path(file_name)
        file_name.parent.mkdir(parents=True, exist_ok=True)
        with file_name.open("wb") as fh:
            fh.write(response.content)
        return True
    except requests.exceptions.RequestException:
        return False


def prepare_combined_file() -> None:
    """Build combined.csv from the per-sector CSVs just downloaded."""
    df = pd.read_csv(SECTORS_FILE)
    rows = []
    for row in df.itertuples():
        file_name = SECTOR_PATH / str(row.File_Name)
        if not file_name.exists():
            continue
        sector_df = pd.read_csv(file_name)
        if "Symbol" not in sector_df.columns:
            continue
        symbols = [
            s.strip()
            for s in sector_df["Symbol"].dropna().astype(str).str.strip()
            if s.strip()
        ]
        rows.append({"Sector": row.Name, "Symbols": "+".join(symbols)})
    pd.DataFrame(rows).to_csv(COMBINED_FILE, index=False)


# ---------------------------------------------------------------------------
# Build/refresh sectors.csv from NSE's sectoral index page
# ---------------------------------------------------------------------------
# NSE lists every sectoral index on this page with a link to its niftyindices
# page; each niftyindices page links the constituent CSV. File names there are
# irregular, so they are scraped rather than guessed.
NSE_SECTORAL_PAGE = "https://www.nseindia.com/static/products-services/indices-sectoral"
NSE_SECTORAL_PAGE_ALT = "https://www.nseindia.in/static/products-services/indices-sectoral"
# Thematic page: used only to refresh the URLs of thematic rows already in
# sectors.csv (Defence, CPSE, Capital Markets...). New thematic indices are NOT
# added, since most are strategy/ESG/Shariah/group baskets, not sectors.
NSE_THEMATIC_PAGE = "https://www.nseindia.com/static/products-services/indices-thematic"
NSE_THEMATIC_PAGE_ALT = "https://www.nseindia.in/static/products-services/indices-thematic"
# Variants that overlap a broader sector and would double-count it.
_SECTOR_EXCLUDE_RE = re.compile(r"midsmall|ex-bank|25-50|nifty500-|reits", re.I)
_SECTOR_LINK_RE = re.compile(
    r'href="(https?://(?:www\.)?niftyindices\.com/indices/equity/sectoral-indices/([a-z0-9-]+))"', re.I)
_THEMATIC_LINK_RE = re.compile(
    r'href="(https?://(?:www\.)?niftyindices\.com/indices/equity/thematic-indices/([a-z0-9-]+))"', re.I)
_CSV_LINK_RE = re.compile(r'(?:https?://(?:www\.)?niftyindices\.com)?/+IndexConstituent/([A-Za-z0-9_]+\.csv)', re.I)


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text).lower())


def _name_from_slug(slug: str) -> str:
    core = re.sub(r"^nifty-?", "", slug)
    core = re.sub(r"-index$", "", core)
    core = re.sub(r"-+", "_", core).strip("_")
    return core.upper()


def _name_key(name: str) -> str:
    """Compare sector names loosely (FINANCIAL_SERVICE == FINANCIAL_SERVICES)."""
    k = _norm(name)
    return k[:-1] if k.endswith("s") else k


def build_sectors_csv(timeout: int = 30) -> dict:
    """Refresh SECTORS_FILE from NSE's sectoral index page.

    Rows already in sectors.csv keep their Name and File_Name (so labels and
    saved results stay stable); only their Url is updated. New sectoral indices
    are appended. Thematic rows already in the file (Defence, CPSE, Capital
    Markets...) get their URL refreshed from NSE's thematic page; new thematic
    indices are not added. Rows found on neither page are kept as they are.
    On any failure the existing file is left untouched.
    """
    _ensure_seed_sectors_file()

    def _page(urls):
        for url in urls:
            try:
                r = requests.get(url, headers=HEADERS, timeout=timeout)
                if r.ok and "-indices/" in r.text:
                    return r.text
            except requests.exceptions.RequestException:
                continue
        return ""

    def _csv_for(link):
        try:
            r = requests.get(link, headers=HEADERS, timeout=timeout)
            m = _CSV_LINK_RE.search(r.text) if r.ok else None
        except requests.exceptions.RequestException:
            m = None
        return "https://www.niftyindices.com/IndexConstituent/" + m.group(1) if m else None

    html = _page((NSE_SECTORAL_PAGE, NSE_SECTORAL_PAGE_ALT))
    if not html:
        return {"ok": False, "error": "NSE sectoral index page not reachable"}

    pages: dict[str, str] = {}
    for link, slug in _SECTOR_LINK_RE.findall(html):
        slug = slug.lower()
        if _SECTOR_EXCLUDE_RE.search(slug) or slug in pages:
            continue
        pages[slug] = link
    if not pages:
        return {"ok": False, "error": "no sectoral indices found on NSE page"}

    found: dict[str, str] = {}   # slug -> constituent csv url
    missing: list[str] = []
    for slug, link in pages.items():
        csv_url = _csv_for(link)
        if csv_url:
            found[slug] = csv_url
        else:
            missing.append(slug)

    try:
        df = pd.read_csv(SECTORS_FILE) if SECTORS_FILE.exists() else pd.DataFrame(
            columns=["Name", "Description", "Url", "File_Name"])
    except Exception:
        df = pd.DataFrame(columns=["Name", "Description", "Url", "File_Name"])
    by_file = {_norm(Path(str(u)).name): i for i, u in df["Url"].items()}
    by_name = {_name_key(n): i for i, n in df["Name"].items()}

    updated, added = 0, []
    for slug, csv_url in found.items():
        name = _name_from_slug(slug)
        idx = by_file.get(_norm(Path(csv_url).name))
        if idx is None:
            idx = by_name.get(_name_key(name))
        if idx is not None:
            if str(df.at[idx, "Url"]) != csv_url:
                df.at[idx, "Url"] = csv_url
                updated += 1
            continue
        desc = "Nifty " + " ".join(w.capitalize() if w not in ("it", "fmcg", "nbfc") else w.upper()
                                   for w in name.lower().split("_"))
        df.loc[len(df)] = [name, desc, csv_url, f"nifty_{name.lower()}.csv"]
        added.append(name)

    # Thematic rows already in the file: refresh their URL only.
    thematic_checked = 0
    matched_rows = set()
    for slug, csv_url in found.items():
        i = by_file.get(_norm(Path(csv_url).name))
        if i is None:
            i = by_name.get(_name_key(_name_from_slug(slug)))
        if i is not None:
            matched_rows.add(i)
    by_full = {_norm(n): i for i, n in df["Name"].items() if i not in matched_rows}
    if by_full:
        thtml = _page((NSE_THEMATIC_PAGE, NSE_THEMATIC_PAGE_ALT))
        seen = set()
        for link, slug in _THEMATIC_LINK_RE.findall(thtml):
            slug = slug.lower()
            idx = by_full.get(_norm(slug))
            if idx is None or slug in seen:
                continue
            seen.add(slug)
            csv_url = _csv_for(link)
            if not csv_url:
                missing.append(slug)
                continue
            thematic_checked += 1
            if str(df.at[idx, "Url"]) != csv_url:
                df.at[idx, "Url"] = csv_url
                updated += 1

    SECTOR_PATH.mkdir(parents=True, exist_ok=True)
    tmp = SECTORS_FILE.with_suffix(".csv.tmp")
    df.to_csv(tmp, index=False)
    os.replace(tmp, SECTORS_FILE)
    return {"ok": True, "indices": len(found), "thematic": thematic_checked,
            "updated": updated, "added": added,
            "missing": missing, "rows": len(df)}


# Details of the last sector_symbols() run, for the Settings status line.
LAST_RUN: dict = {}


def process_sectors() -> dict:
    """Download every sector listed in sectors.csv; failures are skipped."""
    df = pd.read_csv(SECTORS_FILE)
    ok, failed = 0, []
    for row in df.itertuples():
        if download_sector_symbols(url=str(row.Url), file_name=SECTOR_PATH / str(row.File_Name)):
            ok += 1
        else:
            failed.append(str(row.Name))
    return {"ok": ok, "failed": failed}


def sector_symbols() -> bool:
    """Refresh sectors.csv from NSE, download sector lists, build combined.csv.

    Succeeds when at least one sector list is available; individual failures
    are reported but do not stop the build.
    """
    _ensure_seed_sectors_file()
    LAST_RUN.clear()
    try:
        built = build_sectors_csv()
        LAST_RUN["refresh"] = built
        if built.get("ok"):
            msg = (f"sectors.csv: {built['indices']} sectoral + {built.get('thematic', 0)} thematic "
                   f"indices checked, {built['updated']} URL(s) updated")
            if built["added"]:
                msg += f", added {', '.join(built['added'])}"
            if built["missing"]:
                msg += f", no CSV link for {', '.join(built['missing'])}"
            print(msg)
        else:
            print(f"sectors.csv not refreshed ({built.get('error')}); using existing file")
    except Exception as exc:  # never block the download on the refresh
        LAST_RUN["refresh"] = {"ok": False, "error": str(exc)}
        print(f"sectors.csv not refreshed ({exc}); using existing file")
    res = process_sectors()
    LAST_RUN["downloaded"] = res["ok"]
    LAST_RUN["failed"] = res["failed"]
    if res["failed"]:
        print(f"Sector downloads failed: {', '.join(res['failed'])}")
    if res["ok"] == 0:
        return False
    prepare_combined_file()
    return True


if __name__ == "__main__":
    ok = sector_symbols()
    if ok:
        print(f"✅ Sector symbols downloaded -> {COMBINED_FILE}")
    else:
        print("❌ Error downloading sector symbols")
        raise SystemExit(1)
