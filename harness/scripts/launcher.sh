#!/usr/bin/env bash
set -euo pipefail

# Ultra-fast 2-stage launcher script:
# 1) Parses <scheme>://start?port=...&token=...&server=...
# 2) Immediately writes the 1-time token into a chmod-600 file under ~/.agent-harness/run/<hostname>/
# 3) Spawns the Go binary in background (which unlinks the token file & checks self-update asynchronously)
#    and exits immediately so the URI/token is not held in `ps -ef`.

RAW_URI="${1:-}"
BASE_DIR="$HOME/.agent-harness"
BIN_PATH="$BASE_DIR/bin/agent-linux-amd64"
HOST_SHORT="$(hostname -s 2>/dev/null || hostname)"
RUN_DIR="$BASE_DIR/run/$HOST_SHORT"

mkdir -p "$RUN_DIR"
chmod 700 "$RUN_DIR"

urldecode() {
  local data="${1//+/ }"
  printf '%b' "${data//%/\\x}"
}

QUERY="${RAW_URI#*\?}"
PORT=""
TOKEN=""
SERVER=""

IFS='&' read -ra PAIRS <<< "$QUERY"
for kv in "${PAIRS[@]}"; do
  k="${kv%%=*}"
  v="$(urldecode "${kv#*=}")"
  case "$k" in
    port)   PORT="$v" ;;
    token)  TOKEN="$v" ;;
    server) SERVER="$v" ;;
  esac
done

if [[ ! "$PORT" =~ ^[0-9]+$ ]] || (( PORT < 1024 || PORT > 65535 )) || [[ -z "$TOKEN" ]]; then
  exit 1
fi

if [[ ! -x "$BIN_PATH" ]]; then
  exit 1
fi

# Write token to a chmod-600 file; Go binary reads and immediately unlinks it
TOK_FILE="$RUN_DIR/session_${PORT}_$$.tok"
(
  umask 077
  printf '%s' "$TOKEN" > "$TOK_FILE"
)

ARGS=(-port "$PORT" -token-file "$TOK_FILE")
if [[ -n "$SERVER" ]]; then
  ARGS+=(-allowed-origin "$SERVER" -server-url "$SERVER")
fi

nohup "$BIN_PATH" "${ARGS[@]}" >"$RUN_DIR/agent_${PORT}.log" 2>&1 </dev/null &
exit 0
