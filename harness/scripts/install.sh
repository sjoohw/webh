#!/usr/bin/env bash
set -euo pipefail

# No-sudo 1-line installer for user-space (~/.agent-harness & ~/.local/share/applications)
SERVER_URL="${SERVER_URL:-__SERVER_URL__}"
SCHEME="${AGENT_SCHEME:-__AGENT_SCHEME__}"
HOST_SHORT="$(hostname -s 2>/dev/null || hostname)"

BASE_DIR="$HOME/.agent-harness"
BIN_DIR="$BASE_DIR/bin"
SKILLS_DIR="$BASE_DIR/skills"
RUN_DIR="$BASE_DIR/run/$HOST_SHORT"
APP_DIR="$HOME/.local/share/applications"

mkdir -p "$BIN_DIR" "$SKILLS_DIR" "$RUN_DIR" "$APP_DIR"
chmod 700 "$BASE_DIR" "$SKILLS_DIR" "$RUN_DIR"
# Remember the web UI address for `agent mcp` / `agent sync` (opencode, Hermes)
echo "$SERVER_URL" > "$BASE_DIR/server_url"
chmod 600 "$BASE_DIR/server_url"

TMP_BIN="$BIN_DIR/agent-linux-amd64.${HOST_SHORT}.$$.new"
TMP_LAUNCHER="$BIN_DIR/launcher.sh.${HOST_SHORT}.$$.new"
trap 'rm -f "$TMP_BIN" "$TMP_LAUNCHER"' EXIT

echo "[1/3] 로컬 하네스 바이너리 및 런처 다운로드 중... ($SERVER_URL)"
curl -fsSL "$SERVER_URL/bin/agent" -o "$TMP_BIN"
chmod 700 "$TMP_BIN"
mv -f "$TMP_BIN" "$BIN_DIR/agent-linux-amd64"

curl -fsSL "$SERVER_URL/launcher.sh" -o "$TMP_LAUNCHER"
chmod 700 "$TMP_LAUNCHER"
mv -f "$TMP_LAUNCHER" "$BIN_DIR/launcher.sh"

echo "[2/3] XDG 커스텀 URL 스킴 등록 중... (${SCHEME}://)"
DESKTOP_FILE="$APP_DIR/${SCHEME}.desktop"
cat << EOF > "$DESKTOP_FILE"
[Desktop Entry]
Name=Internal LLM Local Harness (${SCHEME})
Comment=User-space Local Bridge for Internal LLM Agent
Exec=$BIN_DIR/launcher.sh %u
Terminal=false
Type=Application
MimeType=x-scheme-handler/${SCHEME};
NoDisplay=true
EOF

if command -v xdg-mime >/dev/null 2>&1; then
  xdg-mime default "${SCHEME}.desktop" "x-scheme-handler/${SCHEME}" || true
fi
if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database "$APP_DIR" >/dev/null 2>&1 || true
fi

echo "[3/3] 설치 완료!"
echo "  - 설치 경로: $BASE_DIR"
echo "  - 런타임   : $RUN_DIR"
echo "  - URL 스킴 : ${SCHEME}://"
echo "이제 브라우저 탭으로 돌아가면 자동으로 로컬 하네스가 연결됩니다."
