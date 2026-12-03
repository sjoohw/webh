#!/usr/bin/env bash
set -euo pipefail

# RHEL 8 launcher for the central FastAPI server.
# Explicitly targets python3.11 (avoiding RHEL 8's default python 3.6.8).

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

PYTHON_BIN="${PYTHON_BIN:-}"
if [[ -z "$PYTHON_BIN" ]]; then
  if [[ -x "$ROOT_DIR/.venv/bin/python" ]]; then
    PYTHON_BIN="$ROOT_DIR/.venv/bin/python"
  elif command -v python3.11 >/dev/null 2>&1; then
    PYTHON_BIN="$(command -v python3.11)"
  else
    echo "[ERROR] python3.11을 찾을 수 없습니다. (.venv/bin/python 또는 python3.11 필요; RHEL 8 기본 python 3.6.8은 지원되지 않습니다)" >&2
    exit 1
  fi
fi

# Guard against accidentally running with Python < 3.9
"$PYTHON_BIN" -c 'import sys; assert sys.version_info >= (3, 9), f"Python 3.9+ required, got {sys.version}"'

if [[ -f "$ROOT_DIR/.env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source "$ROOT_DIR/.env"
  set +a
fi

HOST="${HOST:-0.0.0.0}"
PORT="${PORT:-8080}"

echo "[webh] Starting central server with $PYTHON_BIN on http://${HOST}:${PORT}"
exec "$PYTHON_BIN" -m uvicorn server.main:app --host "$HOST" --port "$PORT"
