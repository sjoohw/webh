"""Central FastAPI Web Server entry point."""

from __future__ import annotations

import asyncio
import html
from contextlib import asynccontextmanager
import os
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
import time

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from server.chat_runs import ChatRunManager
from server.config import Settings, get_settings
from server.db import SkillDB
from server.llm import LLMClient
from server.agent_keys import AgentKeyStore
from server.routers import chat, ext, skills
from server.security import SlidingWindowLimiter, verify_admin_password
from server.watchdog import Watchdog

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "web" / "static"
# Reachable without the agent key (health checks, version check, and getting the key itself)
AGENT_KEY_EXEMPT_PATHS = {
    "/api/health",
    "/api/agent/version",
    "/api/agent-key/issue",
    "/api/agent-key/challenge",
    "/api/agent-key/verify",
}
# Requests counted as real work in the admin user list ("사용 횟수"): starting a chat turn
COUNTED_ACTION_PATHS = {"/api/chat/runs", "/api/chat/turn", "/api/chat/stream", "/api/chat/btw"}
SCRIPTS_DIR = BASE_DIR / "harness" / "scripts"


def _trim_oversized_server_log(log_path: Path, max_bytes: int = 20 * 1024 * 1024) -> None:
    """Keep unattended server.log bounded even when redirected via nohup >& server.log."""
    try:
        if not log_path.is_file():
            return
        st = log_path.stat()
        if st.st_size <= max_bytes:
            return
        keep_tail = 512 * 1024
        with log_path.open("rb") as f:
            f.seek(max(0, st.st_size - keep_tail))
            tail = f.read()
        with log_path.open("r+b") as f:
            f.seek(0)
            f.write(b"[DVCmate] --- auto-trimmed server.log (>20MB) ---\n")
            f.write(tail)
            f.truncate()
    except OSError:
        pass


def create_app(settings: Optional[Settings] = None) -> FastAPI:
    cfg = settings or get_settings()
    started_monotonic = time.monotonic()

    # In-memory active browser presence: client_id -> (user_key, last_seen_monotonic, client_active_runs)
    presence: Dict[str, Tuple[str, float, int]] = {}
    presence_ttl_sec = 75.0

    def _prune_presence() -> None:
        now = time.monotonic()
        stale = [cid for cid, (_, ts, _) in presence.items() if (now - ts) > presence_ttl_sec]
        for cid in stale:
            presence.pop(cid, None)
        if len(presence) > 5000:
            oldest = sorted(presence.items(), key=lambda kv: kv[1][1])
            for cid, _ in oldest[: len(presence) - 5000]:
                presence.pop(cid, None)

    @asynccontextmanager
    async def lifespan(app_inst: FastAPI):
        # Run initial daily backup & periodic self-healing maintenance in background
        async def _maintenance_loop() -> None:
            while True:
                try:
                    _prune_presence()
                    app_inst.state.chat_runs._prune()
                    if cfg.db_backup_keep_days > 0:
                        await asyncio.to_thread(
                            app_inst.state.db.backup_daily,
                            keep_days=cfg.db_backup_keep_days,
                        )
                    await asyncio.to_thread(_trim_oversized_server_log, BASE_DIR / "server.log")
                except Exception:
                    pass
                try:
                    # AI server admin: silent unless the admin must act
                    await app_inst.state.watchdog.tick()
                except Exception:
                    pass
                await asyncio.sleep(300)

        maint_task = asyncio.create_task(_maintenance_loop())
        # Seamless restart: tell the watchdog this process is ready to take over
        from server.run import signal_ready

        signal_ready()
        try:
            yield
        finally:
            maint_task.cancel()
            try:
                await maint_task
            except asyncio.CancelledError:
                pass
            llm_inst = getattr(app_inst.state, "llm", None)
            if llm_inst is not None and hasattr(llm_inst, "aclose"):
                await llm_inst.aclose()

    app = FastAPI(title=cfg.app_title, version=cfg.agent_version, lifespan=lifespan)

    app.state.settings = cfg
    app.state.db = SkillDB(cfg.db_path, journal_mode=cfg.sqlite_journal_mode)
    # Upload masking hides /user/<x> only when <x> is a known person (shared project dirs stay readable)
    skills.set_known_accounts_provider(app.state.db.known_os_accounts)
    app.state.llm = LLMClient(cfg)
    app.state.watchdog = Watchdog(cfg, app.state.db, app.state.llm, BASE_DIR)
    app.state.rate_limiter = SlidingWindowLimiter()
    app.state.chat_runs = ChatRunManager()
    app.state.agent_keys = AgentKeyStore(app.state.db)

    @app.middleware("http")
    async def add_csp_headers(request: Request, call_next):
        path = request.url.path
        knox_hdr = (request.headers.get("X-Knox-Id") or "").strip()
        agent_hdr = (request.headers.get("X-Agent-User") or "").strip()

        # 1) Blacklisted whoami -> immediate 404 Not Found across all app APIs
        if (
            path.startswith("/api/")
            and not path.startswith("/api/admin/")
            and path not in ("/api/health", "/api/agent/version")
            and agent_hdr
            and app.state.db.is_os_user_blacklisted(agent_hdr)
        ):
            return JSONResponse(status_code=404, content={"detail": "Not Found"})

        # 1-b) Accounts with an agent key must prove it (X-Agent-Key from their local agent), so a typed
        #      X-Agent-User alone cannot act as someone else. Accounts without a key work as before.
        if (
            path.startswith("/api/")
            and agent_hdr
            and path not in AGENT_KEY_EXEMPT_PATHS
            and not app.state.agent_keys.verify(agent_hdr, request.headers.get("X-Agent-Key"))
        ):
            return JSONResponse(
                status_code=401,
                content={
                    "error_code": "AGENT_KEY_MISMATCH",
                    "detail": "로컬 에이전트 확인에 실패했습니다. 페이지를 새로고침해 에이전트를 다시 연결해 주세요. "
                    "계속되면 관리자에게 에이전트 키 초기화를 요청하세요.",
                },
            )

        # 2) KNOX ID duplicate ownership conflict -> record attempt for audit & block usage with 409
        is_conflict_checked_path = (
            path.startswith("/api/chat/")
            or path == "/api/presence"
            or (request.method == "POST" and path in ("/api/skills", "/api/skills/extract"))
        )
        if is_conflict_checked_path and knox_hdr and agent_hdr:
            owner_whoami = app.state.db.check_knox_id_conflict(knox_hdr, agent_hdr)
            if owner_whoami:
                try:
                    app.state.db.record_access_identity_pair(knox_hdr, agent_hdr)
                except Exception:
                    pass
                return JSONResponse(
                    status_code=409,
                    content={
                        "error_code": "KNOX_ID_CONFLICT",
                        "owner_whoami": owner_whoami,
                        "knox_id": knox_hdr,
                        "detail": f"이미 {owner_whoami}가 사용 중입니다. 본인이 아닌 경우, 관리자에게 조치 요청해주세요.",
                    },
                )

        if (
            path.startswith("/api/")
            and not path.startswith("/api/admin/")
            and path not in ("/api/config", "/api/health", "/api/agent/version")
        ):
            if knox_hdr or agent_hdr:
                try:
                    app.state.db.record_access_identity_pair(knox_hdr, agent_hdr)
                    if request.method == "POST" and path in COUNTED_ACTION_PATHS:
                        app.state.db.count_access_action(knox_hdr, agent_hdr)
                except Exception:
                    pass
        try:
            response: Response = await call_next(request)
        except Exception as exc:
            app.state.watchdog.record_exception(exc)
            raise
        # Allow local WebSocket bridge (ws://127.0.0.1:*) while keeping strict 'self' policy
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self'; "
            "style-src 'self' 'unsafe-inline'; "
            "connect-src 'self' ws://127.0.0.1:* http://127.0.0.1:*; "
            "img-src 'self' data: blob:;"
        )
        if path == "/" or path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache, must-revalidate"
        return response

    app.include_router(skills.router)
    app.include_router(chat.router)
    app.include_router(ext.router)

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
        try:
            client_active_runs = max(0, min(50, int(body.get("active_runs") or 0)))
        except (TypeError, ValueError):
            client_active_runs = 0
        presence[client_id] = (user_key, time.monotonic(), client_active_runs)
        resp: Dict[str, Any] = {"ok": True}
        llm_inst = getattr(app.state, "llm", None)
        if hasattr(llm_inst, "rpm_snapshot"):
            try:
                snap = llm_inst.rpm_snapshot((request.headers.get("X-Knox-Id") or "").strip())
                resp["rpm"] = snap["rpm"]
                resp["rpm_limit"] = snap["limit"]
            except Exception:
                pass
        # Skill Hub comment notifications ride on the existing heartbeat (no extra polling)
        if agent_user:
            try:
                resp["hub_unread"] = app.state.db.count_unread_notifications(agent_user)
                if app.state.watchdog.is_admin(agent_user):
                    resp["hub_unread"] += app.state.watchdog.count_unread()
            except Exception:
                pass
        return resp

    def _is_admin_user(request: Request) -> bool:
        os_user = (request.headers.get("X-Agent-User") or "").strip().lower()
        if not os_user:
            return False
        admins = {a.strip().lower() for a in (cfg.skill_hub_admins or []) if a and a.strip()}
        return os_user in admins

    def _require_admin_user(request: Request) -> None:
        if not _is_admin_user(request):
            raise HTTPException(status_code=403, detail="관리자(SKILL_HUB_ADMINS)만 사용할 수 있습니다.")

    @app.get("/api/ops/watchdog")
    def watchdog_status(request: Request):
        _require_admin_user(request)
        return app.state.watchdog.status()

    @app.post("/api/ops/watchdog")
    async def watchdog_update(request: Request):
        _require_admin_user(request)
        try:
            body = await request.json()
        except Exception:
            body = {}
        body = body if isinstance(body, dict) else {}
        changes = {k: bool(body[k]) for k in ("enabled", "llm_explain") if k in body}
        await asyncio.to_thread(app.state.watchdog.set_settings, changes)
        return app.state.watchdog.status()

    @app.post("/api/ops/watchdog/check")
    async def watchdog_check_now(request: Request):
        _require_admin_user(request)
        await app.state.watchdog.tick(force=True)
        return app.state.watchdog.status()

    def _authorize_admin_access(request: Request, password: str) -> None:
        os_user = (request.headers.get("X-Agent-User") or "").strip()
        if not os_user:
            raise HTTPException(
                status_code=401,
                detail="관리자 인증(X-Agent-User)이 필요합니다.",
            )
        admins = {a.strip().lower() for a in (cfg.skill_hub_admins or []) if a and a.strip()}
        if os_user.lower() not in admins:
            raise HTTPException(
                status_code=403,
                detail="관리자(SKILL_HUB_ADMINS)만 접속 기록을 조회할 수 있습니다.",
            )
        client_ip = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip() or (
            request.client.host if request.client else "unknown"
        )
        ok_rl, retry_after = app.state.rate_limiter.check_and_record(
            f"admin_pw:{os_user.lower()}:{client_ip}",
            limit=10,
            window_sec=60,
        )
        if not ok_rl:
            raise HTTPException(
                status_code=429,
                detail=f"비밀번호 시도 횟수가 너무 많습니다. {retry_after}초 후 다시 시도해 주세요.",
                headers={"Retry-After": str(retry_after)},
            )
        if not cfg.admin_access_password_hash:
            raise HTTPException(
                status_code=503,
                detail="서버 .env에 ADMIN_ACCESS_PASSWORD_HASH가 설정되어 있지 않습니다.",
            )
        if not verify_admin_password(password, cfg.admin_access_password_hash):
            raise HTTPException(
                status_code=403,
                detail="관리자 비밀번호가 올바르지 않습니다.",
            )

    @app.post("/api/agent-key/issue")
    def issue_agent_key(request: Request):
        """Called by the local agent at start-up: first key for this OS account (trust on first use)."""
        os_user = (request.headers.get("X-Agent-User") or "").strip()
        if not os_user:
            raise HTTPException(status_code=401, detail="X-Agent-User(OS 계정) 헤더가 필요합니다.")
        status, key = app.state.agent_keys.issue(os_user, request.headers.get("X-Agent-Key"))
        if status == "conflict":
            raise HTTPException(
                status_code=409,
                detail="이 OS 계정에는 이미 다른 에이전트 키가 등록되어 있습니다. 관리자에게 키 초기화를 요청하세요.",
            )
        out = {"status": status}  # "verify" -> prove the account via /api/agent-key/challenge
        if key:
            out["key"] = key
        return out

    @app.post("/api/agent-key/challenge")
    def agent_key_challenge(request: Request):
        """Step 1 of the owner check: a one-time name the agent must use for a file it creates (own folder)."""
        os_user = (request.headers.get("X-Agent-User") or "").strip()
        if not os_user:
            raise HTTPException(status_code=401, detail="X-Agent-User(OS 계정) 헤더가 필요합니다.")
        try:
            return app.state.agent_keys.new_challenge(os_user)
        except RuntimeError as exc:
            raise HTTPException(status_code=501, detail=str(exc))
        except PermissionError as exc:
            raise HTTPException(status_code=429, detail=str(exc))

    @app.post("/api/agent-key/verify")
    async def agent_key_verify(request: Request):
        """Step 2: the file exists and its owner is this OS account -> a new key for this machine."""
        os_user = (request.headers.get("X-Agent-User") or "").strip()
        body = await request.json()
        body = body if isinstance(body, dict) else {}
        nonce = str(body.get("nonce") or "")
        file_path = str(body.get("path") or "")[:1024]
        try:
            key = await asyncio.to_thread(app.state.agent_keys.complete_challenge, os_user, nonce, file_path)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        return {"status": "issued", "key": key}

    @app.post("/api/admin/agent-keys/reset")
    async def reset_agent_key(request: Request):
        body = await request.json()
        body = body if isinstance(body, dict) else {}
        _authorize_admin_access(request, str(body.get("password") or ""))
        target = str(body.get("whoami") or "").strip()
        if not target:
            raise HTTPException(status_code=400, detail="초기화할 whoami를 입력해 주세요.")
        removed = app.state.agent_keys.reset(target)
        return {"ok": True, "whoami": target, "removed": removed}

    @app.post("/api/admin/agent-keys/enforce")
    async def set_agent_key_enforce(request: Request):
        """Admin switch: turn the agent-key requirement off (e.g. if owner checks fail on site) or back on."""
        body = await request.json()
        body = body if isinstance(body, dict) else {}
        _authorize_admin_access(request, str(body.get("password") or ""))
        on = await asyncio.to_thread(app.state.agent_keys.set_enforced, bool(body.get("enabled")))
        return {"ok": True, "enabled": on}

    def _with_live_status(report: Dict) -> Dict:
        """Annotate access pairs with who is online / running an answer right now (in-memory, cheap)."""
        _prune_presence()
        online: Dict[str, int] = {}
        for user_key, _, cnt in presence.values():
            online[user_key] = max(online.get(user_key, 0), int(cnt or 0))
        running = app.state.chat_runs.active_owner_keys()
        n_online = n_running = 0
        for p in report.get("pairs", []):
            keys = {str(p.get("knox_id") or "").strip().lower(), str(p.get("whoami") or "").strip().lower()} - {""}
            is_running = any(online.get(k, 0) > 0 or k in running for k in keys)
            is_online = is_running or any(k in online for k in keys)
            p["live"] = "running" if is_running else ("online" if is_online else "")
            p["has_agent_key"] = app.state.agent_keys.has_key(p.get("whoami"))
            n_online += is_online
            n_running += is_running
        # Live users first, then the usual order
        report["pairs"] = sorted(report.get("pairs", []), key=lambda p: {"running": 0, "online": 1}.get(p["live"], 2))
        report["live"] = {"online": n_online, "running": n_running}
        report["agent_key_check"] = app.state.agent_keys.enforced
        return report

    def _render_access_pairs_response(report: Dict, fmt: str):
        report = _with_live_status(report)
        if str(fmt or "").strip().lower() in ("text", "txt", "tsv"):
            lines = [f"# Access Identity Pairs (total={report['count']})"]
            an = report["anomalies"]
            if an["multi_knox_per_whoami"]:
                lines.append("# [ALERT] Multi KNOX ID per whoami:")
                for item in an["multi_knox_per_whoami"]:
                    lines.append(f"#   whoami={item['whoami']} -> knox_ids={', '.join(item['knox_ids'])}")
            if an["multi_whoami_per_knox"]:
                lines.append("# [ALERT] Multi whoami per KNOX ID:")
                for item in an["multi_whoami_per_knox"]:
                    lines.append(f"#   knox_id={item['knox_id']} -> whoamis={', '.join(item['whoamis'])}")
            lines.append("knox_id\twhoami\tfirst_seen_at\tlast_seen_at\taction_count")
            for p in report["pairs"]:
                lines.append(
                    f"{p['knox_id'] or '-'}\t{p['whoami'] or '-'}\t{p['first_seen_at']}\t{p['last_seen_at']}\t{p['action_count']}"
                )
            return PlainTextResponse("\n".join(lines) + "\n")
        return report

    @app.get("/api/admin/access-pairs")
    def admin_access_pairs_get(request: Request, format: str = "json"):
        """Admin-only audit list of deduplicated (knox_id, whoami) access pairs (CLI header auth)."""
        password = (request.headers.get("X-Admin-Password") or "").strip()
        _authorize_admin_access(request, password)
        return _render_access_pairs_response(app.state.db.list_access_identity_pairs(), format)

    @app.post("/api/admin/access-pairs")
    async def admin_access_pairs_post(request: Request):
        """Admin-only audit list via JSON body password (keeps password out of URLs/headers)."""
        body = {}
        try:
            parsed = await request.json()
            if isinstance(parsed, dict):
                body = parsed
        except Exception:
            body = {}
        password = str(body.get("password") or request.headers.get("X-Admin-Password") or "").strip()
        fmt = str(body.get("format") or "json")
        _authorize_admin_access(request, password)
        return _render_access_pairs_response(app.state.db.list_access_identity_pairs(), fmt)

    @app.post("/api/admin/blacklist")
    async def admin_manage_blacklist(request: Request):
        """Admin-only: add or remove a whoami ID from the blacklist (404 block)."""
        body = {}
        try:
            parsed = await request.json()
            if isinstance(parsed, dict):
                body = parsed
        except Exception:
            body = {}
        password = str(body.get("password") or request.headers.get("X-Admin-Password") or "").strip()
        _authorize_admin_access(request, password)

        actor = (request.headers.get("X-Agent-User") or "").strip()
        target = str(body.get("whoami") or body.get("os_user") or "").strip()
        action = str(body.get("action") or "add").strip().lower()
        reason = str(body.get("reason") or "").strip()
        if not target:
            raise HTTPException(status_code=400, detail="대상 whoami ID를 입력해 주세요.")

        admins = {a.strip().lower() for a in (cfg.skill_hub_admins or []) if a and a.strip()}
        if action == "add":
            if target.lower() in admins or target.lower() == actor.lower():
                raise HTTPException(status_code=400, detail="관리자 계정은 Blacklist에 등록할 수 없습니다.")
            entry = app.state.db.add_blacklist_user(target, reason=reason, added_by=actor)
            return {
                "ok": True,
                "action": "add",
                "entry": entry,
                "report": _with_live_status(app.state.db.list_access_identity_pairs()),
            }
        if action in ("remove", "delete", "unban"):
            removed = app.state.db.remove_blacklist_user(target)
            return {
                "ok": True,
                "action": "remove",
                "removed": removed,
                "report": _with_live_status(app.state.db.list_access_identity_pairs()),
            }
        raise HTTPException(status_code=400, detail="유효하지 않은 action입니다 (add 또는 remove).")

    @app.post("/api/admin/access-pairs/delete")
    async def admin_delete_access_pair(request: Request):
        """Admin-only: delete a specific (knox_id, whoami) pair to resolve KNOX ID ownership conflicts."""
        body = {}
        try:
            parsed = await request.json()
            if isinstance(parsed, dict):
                body = parsed
        except Exception:
            body = {}
        password = str(body.get("password") or request.headers.get("X-Admin-Password") or "").strip()
        _authorize_admin_access(request, password)

        knox_id = str(body.get("knox_id") or "").strip()
        whoami = str(body.get("whoami") or body.get("os_user") or "").strip()
        if not knox_id and not whoami:
            raise HTTPException(status_code=400, detail="삭제할 페어 정보가 필요합니다.")
        deleted = app.state.db.delete_access_identity_pair(knox_id, whoami)
        return {
            "ok": True,
            "deleted": deleted,
            "report": _with_live_status(app.state.db.list_access_identity_pairs()),
        }

    @app.get("/api/health")
    def health():
        _prune_presence()
        online_user_keys = {u for u, _, _ in presence.values()}
        server_llm_runs = app.state.chat_runs.active_count()
        client_active_runs = sum(cnt for _, _, cnt in presence.values())
        active_user_keys = {u for u, _, cnt in presence.values() if cnt > 0} | app.state.chat_runs.active_owner_keys()
        return {
            "status": "ok",
            "version": cfg.agent_version,
            "web_ui_version": cfg.web_ui_version,
            "git_commit": cfg.git_commit,
            "scheme": cfg.agent_scheme,
            "uptime_sec": int(max(0, time.monotonic() - started_monotonic)),
            "online_users": len(online_user_keys),
            "online_tabs": len(presence),
            "active_runs": max(server_llm_runs, client_active_runs),
            "active_llm_runs": server_llm_runs,
            "active_users": len(active_user_keys),
            "db_journal_mode": app.state.db.journal_mode,
            "db_is_nfs": app.state.db.is_nfs,
            "last_backup_at": app.state.db.last_backup_at,
        }

    @app.get("/api/config")
    def client_config(request: Request):
        knox_hdr = (request.headers.get("X-Knox-Id") or "").strip()
        agent_hdr = (request.headers.get("X-Agent-User") or "").strip()
        conflict_owner = (
            app.state.db.check_knox_id_conflict(knox_hdr, agent_hdr)
            if (knox_hdr and agent_hdr)
            else None
        )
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
            "default_python_venv": cfg.agent_python_venv,
            "llm_image_max_kb": cfg.llm_image_max_kb,
            "llm_image_max_dim": cfg.llm_image_max_dim,
            "max_local_tool_hops": cfg.max_local_tool_hops,
            "max_server_tool_hops": cfg.max_server_tool_hops,
            "is_admin": _is_admin_user(request),
            "knox_conflict_owner": conflict_owner or "",
            "knox_conflict_message": (
                f"이미 {conflict_owner}가 사용 중입니다. 본인이 아닌 경우, 관리자에게 조치 요청해주세요."
                if conflict_owner
                else ""
            ),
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

    @app.get("/help/agents", response_class=HTMLResponse)
    @app.get("/api/help", response_class=HTMLResponse)
    def serve_external_agent_help(request: Request):
        """How to use DVCmate from opencode / Hermes (agent mcp, agent sync), with this server's URL filled in."""
        page = STATIC_DIR / "help_agents.html"
        if not page.exists():
            raise HTTPException(status_code=404, detail="help page not found")
        content = page.read_text(encoding="utf-8").replace("__SERVER_URL__", html.escape(_public_url(request)))
        return HTMLResponse(content)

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
