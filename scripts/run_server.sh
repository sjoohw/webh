#!/usr/bin/env bash
set -euo pipefail

# Launcher for the central FastAPI server.
# Finds .venv/bin/python3 (or python), then python3/python on PATH.
# Override explicitly via PYTHON_BIN=/path/to/python3 if needed.

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

PYTHON_BIN="${PYTHON_BIN:-}"
if [[ -z "$PYTHON_BIN" ]]; then
  if [[ -x "$ROOT_DIR/.venv/bin/python3" ]]; then
    PYTHON_BIN="$ROOT_DIR/.venv/bin/python3"
  elif [[ -x "$ROOT_DIR/.venv/bin/python" ]]; then
    PYTHON_BIN="$ROOT_DIR/.venv/bin/python"
  elif command -v python3 >/dev/null 2>&1; then
    PYTHON_BIN="$(command -v python3)"
  elif command -v python >/dev/null 2>&1; then
    PYTHON_BIN="$(command -v python)"
  else
    echo "[ERROR] python3 실행 파일을 찾을 수 없습니다. (PYTHON_BIN=/경로/python3 bash scripts/run_server.sh 로 지정 가능)" >&2
    exit 1
  fi
fi

# Guard against accidentally running with Python < 3.9
"$PYTHON_BIN" -c 'import sys; assert sys.version_info >= (3, 9), f"Python 3.9+ required, got {sys.version}"'

# ENV_FILE overrides the .env location (relative paths are from the repo root)
ENV_PATH="${ENV_FILE:-.env}"
[[ "$ENV_PATH" = /* ]] || ENV_PATH="$ROOT_DIR/$ENV_PATH"
if [[ -f "$ENV_PATH" ]]; then
  set -a
  # shellcheck disable=SC1090
  source "$ENV_PATH"
  set +a
fi

HOST="${HOST:-0.0.0.0}"
PORT="${PORT:-8080}"

echo "[webh] Starting central server with $PYTHON_BIN on http://${HOST}:${PORT}"
exec "$PYTHON_BIN" -m uvicorn server.main:app --host "$HOST" --port "$PORT"
