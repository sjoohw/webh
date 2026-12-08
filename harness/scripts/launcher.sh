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

# Hydrate LSF / EDA environment for non-login GUI URI launches (bjobs/jjobs/LSF_ENVDIR)
LOCAL_ENV_SCRIPT="__LOCAL_ENV_SCRIPT__"
for _env_f in "$LOCAL_ENV_SCRIPT" "$HOME/.agent-harness/env.sh" "${LSF_ENVDIR:+$LSF_ENVDIR/profile.lsf}" /etc/profile.d/*lsf*.sh; do
  if [[ -n "$_env_f" && "$_env_f" != "__LOCAL_ENV_SCRIPT__" && -r "$_env_f" ]]; then
    # shellcheck disable=SC1090
    source "$_env_f" >/dev/null 2>&1 || true
  fi
done
if [[ -n "$LOCAL_ENV_SCRIPT" && "$LOCAL_ENV_SCRIPT" != "__LOCAL_ENV_SCRIPT__" && -r "$LOCAL_ENV_SCRIPT" ]]; then
  export _WEBH_ENV_LOADED=1
fi
if ! command -v bjobs >/dev/null 2>&1 && ! command -v jjobs >/dev/null 2>&1; then
  _csh_bin="$(command -v tcsh 2>/dev/null || command -v csh 2>/dev/null || true)"
  if [[ -n "$_csh_bin" ]]; then
    while IFS='=' read -r _k _v; do
      case "$_k" in
        PATH) [[ -n "$_v" ]] && export PATH="$_v:$PATH" ;;
        LSF_ENVDIR|LSF_BINDIR|LSF_LIBDIR|LSF_SERVERDIR|LSF_TOP) [[ -n "$_v" ]] && export "$_k=$_v" ;;
      esac
    done < <("$_csh_bin" -c 'env' 2>/dev/null || true)
  fi
fi

ARGS=(-port "$PORT" -token-file "$TOK_FILE")
if [[ -n "$SERVER" ]]; then
  ARGS+=(-allowed-origin "$SERVER" -server-url "$SERVER")
fi

nohup "$BIN_PATH" "${ARGS[@]}" >"$RUN_DIR/agent_${PORT}.log" 2>&1 </dev/null &
exit 0
