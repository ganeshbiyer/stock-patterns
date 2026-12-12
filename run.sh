#!/usr/bin/env bash
# run.sh — Stock Patterns Scanner launcher
#
# Usage:
#   ./run.sh          # Start the web dashboard (default) -> http://localhost:8081/
#   ./run.sh app      # Same as above
#   ./run.sh scan     # Run the daily four-screen scanner (updates 3 state files)
#   ./run.sh install  # (Re)install Python dependencies into .venv and exit
#
# On every start it checks .venv: creates it if missing or broken, and runs
# pip install -r requirements.txt when requirements.txt changed since the last
# install (tracked in .venv/.requirements.sha256).
#
# Env: PYTHON=/path/to/python3.x to pick the interpreter used to create .venv.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCANNER_DIR="$ROOT_DIR/src/scanners"
VENV_DIR="$ROOT_DIR/.venv"
VENV_PY="$VENV_DIR/bin/python"
REQ_FILE="$ROOT_DIR/requirements.txt"
STAMP="$VENV_DIR/.requirements.sha256"
MIN_PY_MINOR=10   # Python 3.10+

MODE="${1:-app}"

find_pythons() {
  # Every Python 3.10+ on PATH, newest first (PYTHON env var first if set).
  local c seen=""
  for c in "${PYTHON:-}" python3.14 python3.13 python3.12 python3.11 python3.10 python3; do
    [ -n "$c" ] || continue
    c="$(command -v "$c" 2>/dev/null)" || continue
    case " $seen " in *" $c "*) continue ;; esac
    seen="$seen $c"
    if "$c" -c "import sys; sys.exit(0 if sys.version_info >= (3, $MIN_PY_MINOR) else 1)" 2>/dev/null; then
      echo "$c"
    fi
  done
}

venv_ok() {
  # Exists and the interpreter actually runs (a moved/copied venv often doesn't).
  [ -x "$VENV_PY" ] && "$VENV_PY" -c "import sys" >/dev/null 2>&1
}

req_hash() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$REQ_FILE" | cut -d' ' -f1
  else
    shasum -a 256 "$REQ_FILE" | cut -d' ' -f1
  fi
}

install_deps() {
  echo "[run.sh] Installing dependencies from requirements.txt (first time can take a few minutes)..."
  "$VENV_PY" -m pip install --upgrade pip
  "$VENV_PY" -m pip install -r "$REQ_FILE"
  req_hash > "$STAMP"
  echo "[run.sh] Dependencies installed."
}

ensure_venv() {
  if ! venv_ok; then
    if [ -d "$VENV_DIR" ]; then
      echo "[run.sh] .venv is broken (moved or Python removed); recreating it."
      rm -rf "$VENV_DIR"
    fi
    local py made=""
    for py in $(find_pythons); do
      echo "[run.sh] Creating .venv with $py ($("$py" -V 2>&1))"
      if "$py" -m venv "$VENV_DIR" >/dev/null 2>&1 && venv_ok; then
        made=1
        break
      fi
      echo "[run.sh] $py has no working venv module; trying the next Python."
      rm -rf "$VENV_DIR"
    done
    if [ -z "$made" ]; then
      echo "[run.sh] Could not create .venv. Need Python 3.$MIN_PY_MINOR+ with venv:"
      echo "         Debian/Ubuntu: sudo apt install python3-venv   (or set PYTHON=/path/to/python3)"
      exit 1
    fi
    install_deps
    return
  fi
  if [ ! -f "$STAMP" ] || [ "$(cat "$STAMP")" != "$(req_hash)" ]; then
    echo "[run.sh] requirements.txt changed since the last install."
    install_deps
  fi
}

case "$MODE" in
  app)
    ensure_venv
    echo "Starting Stock Patterns dashboard -> http://localhost:8081/"
    exec "$VENV_PY" "$ROOT_DIR/serve.py" 8081
    ;;
  scan)
    ensure_venv
    echo "Running Stock Patterns daily scan (Nifty 500 universe)..."
    exec "$VENV_PY" "$SCANNER_DIR/run_daily_screens.py"
    ;;
  install)
    ensure_venv
    if [ -f "$STAMP" ] && [ "$(cat "$STAMP")" = "$(req_hash)" ] && [ "${2:-}" != "--force" ]; then
      echo "[run.sh] .venv is up to date (use './run.sh install --force' to reinstall)."
      exit 0
    fi
    install_deps
    ;;
  *)
    echo "Usage: $0 {app|scan|install}"
    echo "  app      Start the web dashboard (default)"
    echo "  scan     Run the daily scan to refresh Forming / Breakout / Played Out state"
    echo "  install  Create .venv / install dependencies (add --force to reinstall)"
    exit 1
    ;;
esac
