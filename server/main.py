"""Central FastAPI Web Server entry point."""

from __future__ import annotations

from pathlib import Path
from typing import Dict, Optional, Tuple
import time

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from server.chat_runs import ChatRunManager
from server.config import Settings, get_settings
from server.db import SkillDB
from server.llm import LLMClient
from server.routers import chat, skills
from server.security import SlidingWindowLimiter

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "web" / "static"
SCRIPTS_DIR = BASE_DIR / "harness" / "scripts"


def create_app(settings: Optional[Settings] = None) -> FastAPI:
    cfg = settings or get_settings()
    app = FastAPI(title=cfg.app_title, version=cfg.agent_version)

    app.state.settings = cfg
    app.state.db = SkillDB(cfg.db_path)
    app.state.llm = LLMClient(cfg)
    app.state.rate_limiter = SlidingWindowLimiter()
    app.state.chat_runs = ChatRunManager()
    # In-memory active browser presence: client_id -> (user_key, last_seen_monotonic)
    presence: Dict[str, Tuple[str, float]] = {}
    presence_ttl_sec = 75.0

    def _prune_presence() -> None:
        now = time.monotonic()
        stale = [cid for cid, (_, ts) in presence.items() if (now - ts) > presence_ttl_sec]
        for cid in stale:
            presence.pop(cid, None)
        if len(presence) > 5000:
            oldest = sorted(presence.items(), key=lambda kv: kv[1][1])
            for cid, _ in oldest[: len(presence) - 5000]:
                presence.pop(cid, None)

    @app.middleware("http")
    async def add_csp_headers(request: Request, call_next):
        response: Response = await call_next(request)
        # Allow local WebSocket bridge (ws://127.0.0.1:*) while keeping strict 'self' policy
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self'; "
            "style-src 'self' 'unsafe-inline'; "
            "connect-src 'self' ws://127.0.0.1:* http://127.0.0.1:*; "
            "img-src 'self' data: blob:;"
        )
        if request.url.path == "/" or request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache, must-revalidate"
        return response

    app.include_router(skills.router)
    app.include_router(chat.router)

    def _public_url(request: Request) -> str:
        if cfg.server_public_url:
            return cfg.server_public_url
        return str(request.base_url).rstrip("/")

    @app.post("/api/presence")
    async def presence_ping(request: Request):
        _prune_presence()
        body = {}
        try:
            parsed = await request.json()
            if isinstance(parsed, dict):
                body = parsed
        except Exception:
            body = {}
        client_id = str(body.get("client_id") or "").strip()[:80]
        if not client_id:
            client_id = request.client.host if request.client else "unknown"
        if body.get("leaving"):
            presence.pop(client_id, None)
            return {"ok": True}
        knox = (request.headers.get("X-Knox-Id") or "").strip().lower()
        agent_user = (request.headers.get("X-Agent-User") or "").strip().lower()
        client_ip = request.client.host if request.client else ""
        user_key = knox or agent_user or client_ip or client_id
        presence[client_id] = (user_key, time.monotonic())
        return {"ok": True}

    @app.get("/api/health")
    def health():
        _prune_presence()
        online_user_keys = {u for u, _ in presence.values()}
        return {
            "status": "ok",
            "version": cfg.agent_version,
            "web_ui_version": cfg.web_ui_version,
            "git_commit": cfg.git_commit,
            "scheme": cfg.agent_scheme,
            "online_users": len(online_user_keys),
            "online_tabs": len(presence),
            "active_runs": app.state.chat_runs.active_count(),
            "active_users": app.state.chat_runs.active_users_count(),
        }

    @app.get("/api/config")
    def client_config(request: Request):
        return {
            "app_title": cfg.app_title,
            "agent_scheme": cfg.agent_scheme,
            "agent_version": cfg.agent_version,
            "web_ui_version": cfg.web_ui_version,
            "git_commit": cfg.git_commit,
            "server_url": _public_url(request),
            "llm_model": cfg.llm_model,
            "llm_models": cfg.llm_models,
            "llm_default_model": cfg.llm_default_model
            or (cfg.llm_models[0]["id"] if cfg.llm_models else ""),
            "skill_zip_max_bytes": cfg.skill_zip_max_bytes,
            "skill_zip_max_uncompressed_bytes": cfg.skill_zip_max_uncompressed_bytes,
            "skill_zip_max_file_bytes": cfg.skill_zip_max_file_bytes,
            "skill_zip_max_files": cfg.skill_zip_max_files,
            "local_mcp_servers": cfg.local_mcp_servers,
            "job_monitor_filters": cfg.job_monitor_filters,
            "local_env_script": cfg.local_env_script,
            "max_local_tool_hops": cfg.max_local_tool_hops,
            "max_server_tool_hops": cfg.max_server_tool_hops,
        }

    @app.get("/api/agent/version")
    def agent_version():
        return {"version": cfg.agent_version, "scheme": cfg.agent_scheme}

    @app.get("/install.sh", response_class=PlainTextResponse)
    def serve_install_script(request: Request):
        script_path = SCRIPTS_DIR / "install.sh"
        if not script_path.exists():
            raise HTTPException(status_code=404, detail="install.sh not found")
        content = script_path.read_text(encoding="utf-8")
        content = content.replace("__SERVER_URL__", _public_url(request))
        content = content.replace("__AGENT_SCHEME__", cfg.agent_scheme)
        content = content.replace("__LOCAL_ENV_SCRIPT__", cfg.local_env_script)
        return PlainTextResponse(content, media_type="text/x-shellscript")

    @app.get("/launcher.sh", response_class=PlainTextResponse)
    def serve_launcher_script(request: Request):
        script_path = SCRIPTS_DIR / "launcher.sh"
        if not script_path.exists():
            raise HTTPException(status_code=404, detail="launcher.sh not found")
        content = script_path.read_text(encoding="utf-8")
        content = content.replace("__SERVER_URL__", _public_url(request))
        content = content.replace("__AGENT_SCHEME__", cfg.agent_scheme)
        content = content.replace("__LOCAL_ENV_SCRIPT__", cfg.local_env_script)
        return PlainTextResponse(content, media_type="text/x-shellscript")

    @app.get("/bin/agent")
    def serve_agent_binary():
        bin_path = Path(cfg.agent_bin_path)
        if not bin_path.exists():
            raise HTTPException(
                status_code=404,
                detail=(
                    f"Go 단일 바이너리({bin_path.name})가 아직 빌드되지 않았습니다. "
                    "harness/ 디렉토리에서 `CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -o agent-linux-amd64 .`를 실행해 주세요."
                ),
            )
        return FileResponse(
            str(bin_path),
            media_type="application/octet-stream",
            filename="agent-linux-amd64",
        )

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/")
    def index():
        index_file = STATIC_DIR / "index.html"
        if not index_file.exists():
            raise HTTPException(status_code=404, detail="Web UI index.html not found")
        html = index_file.read_text(encoding="utf-8")
        for asset in ("styles.css", "relay.js", "app.js"):
            p = STATIC_DIR / asset
            if p.exists():
                ver = int(p.stat().st_mtime)
                html = html.replace(f"/static/{asset}", f"/static/{asset}?v={ver}")
        return HTMLResponse(html)

    return app


app = create_app()
