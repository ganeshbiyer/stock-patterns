"""FastAPI application for Stock Patterns.

Mounts the /api/v1 versioned route routers (thin adapters over the extracted
services), serves static assets and HTML pages, and exposes /data/ for the
user-chosen DATA_DIR (fundamentals/candles tables).

Designed to run alongside serve.py during the transition — both can serve the
same frontend, with FastAPI handling /api/v1/* and serve.py handling the legacy
endpoints.
"""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from src.api.v1 import api_router
from src.api.v1.deps import DATA_DIR, ROOT

# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------
app = FastAPI(title="Stock Patterns API", version="1.0.0")

# CORS — allow the dashboard frontend to call /api/v1 from any origin
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ---------------------------------------------------------------------------
# Versioned API routes
# ---------------------------------------------------------------------------
app.include_router(api_router)

# ---------------------------------------------------------------------------
# Static files (CSS, JS)
# ---------------------------------------------------------------------------
STATIC_DIR = ROOT / "src" / "static"
if STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

# ---------------------------------------------------------------------------
# Data directory (fundamentals/candles tables served to the frontend)
# ---------------------------------------------------------------------------
if DATA_DIR.is_dir():
    app.mount("/data", StaticFiles(directory=str(DATA_DIR)), name="data")

# ---------------------------------------------------------------------------
# HTML pages
# ---------------------------------------------------------------------------
HTML_DIR = ROOT / "src" / "html"

PAGE_MAP = {
    "market": "market.html",
    "watchlist": "watchlist.html",
    "scanner": "scanner.html",
    "momentum": "momentum.html",
    "portfolio": "portfolio.html",
    "settings": "settings.html",
    "sectors": "sectors.html",
    "backtest": "backtest.html",
}


@app.get("/")
@app.get("/dashboard")
@app.get("/dashboard.html")
async def serve_dashboard():
    return FileResponse(HTML_DIR / "dashboard.html")


@app.get("/page/{page_name}")
async def serve_page(page_name: str):
    file_name = PAGE_MAP.get(page_name)
    if not file_name:
        return JSONResponse(
            status_code=404, content={"ok": False, "error": "Page not found"}
        )
    file_path = HTML_DIR / file_name
    if not file_path.is_file():
        return JSONResponse(
            status_code=404, content={"ok": False, "error": "Page not found"}
        )
    return FileResponse(file_path)


@app.get("/health")
async def health():
    return {"ok": True, "service": "stock-patterns-api", "version": "1.0.0"}
