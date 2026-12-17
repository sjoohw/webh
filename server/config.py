"""Environment-driven configuration for the central FastAPI server."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Tuple

WEB_UI_VERSION = "1.9.0"


def _parse_positive_int(raw: Optional[str], default: int, *, min_val: int = 1, max_val: int = 500) -> int:
    try:
        val = int(str(raw or "").strip())
    except (TypeError, ValueError):
        return default
    return max(min_val, min(max_val, val))


def _detect_git_short_sha() -> str:
    """Read current short git commit SHA directly from .git without spawning subprocesses."""
    try:
        git_dir = Path(__file__).resolve().parent.parent / ".git"
        head_file = git_dir / "HEAD"
        if not head_file.is_file():
            return ""
        head = head_file.read_text(encoding="utf-8", errors="ignore").strip()
        if head.startswith("ref:"):
            ref_rel = head.split(":", 1)[1].strip()
            ref_path = git_dir / ref_rel
            if ref_path.is_file():
                sha = ref_path.read_text(encoding="utf-8", errors="ignore").strip()
                return sha[:7]
            packed = git_dir / "packed-refs"
            if packed.is_file():
                for line in packed.read_text(encoding="utf-8", errors="ignore").splitlines():
                    if line.endswith(f" {ref_rel}"):
                        return line.split(" ", 1)[0][:7]
            return ""
        return head[:7] if len(head) >= 7 else ""
    except OSError:
        return ""


def _parse_json_headers(raw: str) -> Dict[str, str]:
    raw = (raw or "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return {str(k): str(v) for k, v in parsed.items()}
    except json.JSONDecodeError:
        pass
    return {}


def _parse_llm_models(raw: str) -> List[Dict[str, str]]:
    """Parse LLM_MODELS env (JSON array of {id, name, base_url, model})."""
    raw = (raw or "").strip()
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return []
    models: List[Dict[str, str]] = []
    if isinstance(parsed, list):
        for item in parsed:
            if isinstance(item, dict) and str(item.get("id") or "").strip():
                models.append(
                    {
                        "id": str(item["id"]).strip(),
                        "name": str(item.get("name") or item["id"]).strip(),
                        "base_url": str(item.get("base_url") or "").strip().rstrip("/"),
                        "model": str(item.get("model") or "").strip(),
                    }
                )
    return models


def _parse_local_mcp_servers(raw: str) -> List[Dict[str, Any]]:
    """Parse LOCAL_MCP_SERVERS env (JSON array of {name, command, args?, env?})."""
    raw = (raw or "").strip()
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return []
    servers: List[Dict[str, Any]] = []
    if isinstance(parsed, list):
        for item in parsed:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            cmd = str(item.get("command") or "").strip()
            if not name or not cmd:
                continue
            raw_args = item.get("args") or []
            args = [str(a) for a in raw_args] if isinstance(raw_args, list) else []
            raw_env = item.get("env") or {}
            env = {str(k): str(v) for k, v in raw_env.items()} if isinstance(raw_env, dict) else {}
            servers.append({"name": name, "command": cmd, "args": args, "env": env})
    return servers


def _parse_token_list(raw: str) -> List[str]:
    out: List[str] = []
    seen = set()
    for part in re.split(r"[\s,]+", (raw or "").strip()):
        s = part.strip()
        if s and s.lower() not in seen:
            seen.add(s.lower())
            out.append(s)
    return out


def _parse_extra_skill_dirs(raw: str) -> List[Path]:
    """SERVER_SKILLS_EXTRA_DIRS: comma (or os.pathsep) separated folders; relative paths are from the repo root."""
    repo_root = Path(__file__).resolve().parent.parent
    out: List[Path] = []
    for part in re.split(r"[,%s]" % re.escape(os.pathsep), raw or ""):
        part = part.strip()
        if part:
            p = (repo_root / os.path.expanduser(part)).resolve()
            if p not in out:
                out.append(p)
    return out


def _sanitize_env_script_path(raw: str) -> str:
    """Allow only a single safe POSIX/Windows file path for LOCAL_ENV_SCRIPT."""
    s = (raw or "").strip()
    if not s or len(s) > 512:
        return ""
    if not re.fullmatch(r"[A-Za-z0-9_./:@~+-]+", s):
        return ""
    return s


def _parse_csv_set(raw: str) -> List[str]:
    out: List[str] = []
    seen = set()
    for part in (raw or "").split(","):
        s = part.strip()
        if s and s.lower() not in seen:
            seen.add(s.lower())
            out.append(s)
    return out


@dataclass
class Settings:
    # Internal OpenAI-compatible LLM endpoint
    llm_base_url: str = field(
        default_factory=lambda: os.getenv("LLM_BASE_URL", "http://localhost:8001/v1").rstrip("/")
    )
    llm_api_key: str = field(default_factory=lambda: os.getenv("LLM_API_KEY", ""))
    llm_model: str = field(default_factory=lambda: os.getenv("LLM_MODEL", "internal-llm"))
    # Multi-model registry (LLM_MODELS: JSON array); empty -> single LLM_BASE_URL/LLM_MODEL
    llm_models: List[Dict[str, str]] = field(
        default_factory=lambda: _parse_llm_models(os.getenv("LLM_MODELS", "[]"))
    )
    llm_default_model: str = field(default_factory=lambda: os.getenv("LLM_DEFAULT_MODEL", "").strip())
    llm_timeout_sec: float = field(
        default_factory=lambda: float(os.getenv("LLM_TIMEOUT_SEC", "120"))
    )
    # Custom headers sent to the internal LLM API (JSON object string in env)
    # Supports {knox_id} placeholder in values, e.g. {"X-User-Id":"{knox_id}"}
    llm_custom_headers: Dict[str, str] = field(
        default_factory=lambda: _parse_json_headers(os.getenv("LLM_CUSTOM_HEADERS", "{}"))
    )
    # Header name used to forward each user's personal KNOX ID to the internal LLM API
    llm_knox_id_header: str = field(
        default_factory=lambda: os.getenv("LLM_KNOX_ID_HEADER", "X-Knox-Id").strip()
    )
    llm_verify_ssl: bool = field(
        default_factory=lambda: os.getenv("LLM_VERIFY_SSL", "true").lower() not in ("0", "false", "no")
    )
    # Proactive LLM API rate limit (requests per minute; default 100, 0 disables pacing)
    llm_rate_limit_rpm: int = field(
        default_factory=lambda: _parse_positive_int(
            os.getenv("LLM_RATE_LIMIT_RPM"), 100, min_val=0, max_val=10000
        )
    )

    # Local harness custom URL scheme (configurable by target system)
    agent_scheme: str = field(default_factory=lambda: os.getenv("AGENT_SCHEME", "myagent").strip())
    agent_version: str = field(default_factory=lambda: os.getenv("AGENT_VERSION", "1.8.0").strip())
    web_ui_version: str = field(default_factory=lambda: os.getenv("WEB_UI_VERSION", WEB_UI_VERSION).strip() or WEB_UI_VERSION)
    git_commit: str = field(default_factory=_detect_git_short_sha)
    # Local stdio MCP servers launched by the Go agent under the user's OS account
    # JSON array of {"name":"hspice","command":"/path/to/run_hspice_mcp.sh","args":[]}
    local_mcp_servers: List[Dict[str, Any]] = field(
        default_factory=lambda: _parse_local_mcp_servers(os.getenv("LOCAL_MCP_SERVERS", "[]"))
    )
    # Relative AGENT_BIN_PATH is taken from the repo root (e.g. ../sharedworkspace/agent-linux-amd64 survives redeploys)
    agent_bin_path: Path = field(
        default_factory=lambda: (
            Path(__file__).resolve().parent.parent / os.getenv("AGENT_BIN_PATH", "harness/agent-linux-amd64")
        ).resolve()
    )

    # Storage & server metadata
    app_title: str = field(
        default_factory=lambda: os.getenv("APP_TITLE", "DVCmate")
    )
    # A relative DB_PATH is taken from the repo root, not the current directory, so the same .env works
    # whichever way the server is started (e.g. DB_PATH=../sharedworkspace/skill_hub.db outside the deploy dir)
    db_path: Path = field(
        default_factory=lambda: (Path(__file__).resolve().parent.parent / os.getenv("DB_PATH", "data/skill_hub.db")).resolve()
    )
    # Shared folder where local agents prove their OS account by creating a file (owner = whoami).
    # Must be reachable at the same path from users' machines (e.g. under /user/). Default: next to the DB.
    # SQLite journal mode: AUTO (uses DELETE on NFS, WAL on local disk), WAL, or DELETE
    sqlite_journal_mode: str = field(
        default_factory=lambda: os.getenv("SQLITE_JOURNAL_MODE", "AUTO").strip().upper() or "AUTO"
    )
    # Daily automatic SQLite hot backups retained in <db_dir>/backups/ (0 = disable)
    db_backup_keep_days: int = field(
        default_factory=lambda: _parse_positive_int(os.getenv("DB_BACKUP_KEEP_DAYS"), 7, min_val=0, max_val=90)
    )
    default_skills_dir: Path = field(
        default_factory=lambda: Path(
            os.getenv("SERVER_SKILLS_DIR")
            or os.getenv("DEFAULT_SKILLS_DIR")
            or str(Path(__file__).resolve().parent.parent / "skills")
        )
    )
    # Extra server skill roots with the same layout (Default/ + Tech folders), searched after
    # default_skills_dir; on a duplicate slug the earlier root wins.
    extra_skills_dirs: List[Path] = field(
        default_factory=lambda: _parse_extra_skill_dirs(os.getenv("SERVER_SKILLS_EXTRA_DIRS", ""))
    )
    server_agents_md_path: Path = field(
        default_factory=lambda: Path(
            os.getenv("SERVER_AGENTS_MD_PATH")
            or str(Path(__file__).resolve().parent / "prompts" / "AGENTS.md")
        )
    )
    server_public_url: str = field(
        default_factory=lambda: os.getenv("SERVER_PUBLIC_URL", "").rstrip("/")
    )
    max_server_tool_hops: int = field(
        default_factory=lambda: _parse_positive_int(os.getenv("MAX_SERVER_TOOL_HOPS"), 10, min_val=1, max_val=200)
    )
    max_local_tool_hops: int = field(
        default_factory=lambda: _parse_positive_int(os.getenv("MAX_LOCAL_TOOL_HOPS"), 40, min_val=1, max_val=500)
    )

    # Skill ZIP package upload limits (safe defaults for ~100 users / ~10 concurrent)
    skill_zip_max_bytes: int = field(
        default_factory=lambda: int(os.getenv("SKILL_ZIP_MAX_BYTES", str(2 * 1024 * 1024)))
    )
    skill_zip_max_uncompressed_bytes: int = field(
        default_factory=lambda: int(
            os.getenv("SKILL_ZIP_MAX_UNCOMPRESSED_BYTES", str(5 * 1024 * 1024))
        )
    )
    skill_zip_max_file_bytes: int = field(
        default_factory=lambda: int(os.getenv("SKILL_ZIP_MAX_FILE_BYTES", str(1 * 1024 * 1024)))
    )
    skill_zip_max_files: int = field(
        default_factory=lambda: int(os.getenv("SKILL_ZIP_MAX_FILES", "50"))
    )

    # Skill Hub abuse-prevention & moderation settings
    skill_hub_admins: List[str] = field(
        default_factory=lambda: _parse_csv_set(
            os.getenv("SKILL_HUB_ADMINS") or os.getenv("ADMIN_USERS") or ""
        )
    )
    # Salted PBKDF2-HMAC-SHA256 hash for admin-only access audit log (configured via .env only; never hardcoded)
    admin_access_password_hash: str = field(
        default_factory=lambda: os.getenv("ADMIN_ACCESS_PASSWORD_HASH", "").strip().strip("'\"")
    )
    skill_content_max_bytes: int = field(
        default_factory=lambda: int(os.getenv("SKILL_CONTENT_MAX_BYTES", str(200 * 1024)))
    )
    skill_max_tags: int = field(
        default_factory=lambda: int(os.getenv("SKILL_MAX_TAGS", "12"))
    )
    skill_hub_max_total: int = field(
        default_factory=lambda: int(os.getenv("SKILL_HUB_MAX_TOTAL", "2000"))
    )
    skill_hub_max_db_mb: int = field(
        default_factory=lambda: int(os.getenv("SKILL_HUB_MAX_DB_MB", "500"))
    )
    skill_upload_rate_limit: int = field(
        default_factory=lambda: int(os.getenv("SKILL_UPLOAD_RATE_LIMIT", "10"))
    )
    skill_upload_rate_window_sec: int = field(
        default_factory=lambda: int(os.getenv("SKILL_UPLOAD_RATE_WINDOW_SEC", "600"))
    )
    skill_upload_ip_rate_limit: int = field(
        default_factory=lambda: int(os.getenv("SKILL_UPLOAD_IP_RATE_LIMIT", "60"))
    )
    skill_like_rate_limit: int = field(
        default_factory=lambda: int(os.getenv("SKILL_LIKE_RATE_LIMIT", "30"))
    )
    # LLM self-rating (1-5) of Hub skills a chat turn used, run in the background after the turn while
    # the browser is idle: always until a skill has SKILL_RATING_WARMUP ratings, then on
    # SKILL_RATING_SAMPLE_RATE of turns (0 = off). At most SKILL_RATING_MAX_CONCURRENCY rating calls
    # run at once server-wide; extra requests are dropped, never queued.
    skill_rating_sample_rate: float = field(
        default_factory=lambda: min(1.0, max(0.0, float(os.getenv("SKILL_RATING_SAMPLE_RATE", "0.2") or 0)))
    )
    skill_rating_warmup: int = field(
        default_factory=lambda: max(0, int(os.getenv("SKILL_RATING_WARMUP", "10") or 0))
    )
    skill_rating_max_concurrency: int = field(
        default_factory=lambda: max(1, int(os.getenv("SKILL_RATING_MAX_CONCURRENCY", "2") or 1))
    )

    # Jobs panel filter (comma or space-separated queue/process names; empty = monitor all)
    job_monitor_filters: List[str] = field(
        default_factory=lambda: _parse_token_list(
            os.getenv("JOB_MONITOR_FILTERS") or os.getenv("MONITORING_JOB_LIST") or ""
        )
    )
    # Optional LSF / EDA shell environment init script sourced by local agent & Jobs polling
    # (e.g., /path/to/lsf/conf/profile.lsf). Never hardcode site-specific paths in repo.
    local_env_script: str = field(
        default_factory=lambda: _sanitize_env_script_path(os.getenv("LOCAL_ENV_SCRIPT", ""))
    )
    # Default Python venv applied to every local run_cmd when the user hasn't set a personal one.
    # Never shown in the UI (settings field stays blank unless the user enters a custom path).
    agent_python_venv: str = field(
        default_factory=lambda: _sanitize_env_script_path(os.getenv("AGENT_PYTHON_VENV", "")).rstrip("/")
    )
    # view_image: images are re-encoded to JPEG by the local agent, longest side <= max_dim,
    # encoded size <= max_kb (before base64). Keep small: the LLM API's request limit is tight.
    llm_image_max_kb: int = field(
        default_factory=lambda: _parse_positive_int(os.getenv("LLM_IMAGE_MAX_KB"), 200, min_val=20, max_val=5000)
    )
    llm_image_max_dim: int = field(
        default_factory=lambda: _parse_positive_int(os.getenv("LLM_IMAGE_MAX_DIM"), 1024, min_val=160, max_val=4096)
    )

    def model_endpoint(self, model_id: str = "") -> Tuple[str, str]:
        """Resolve (base_url, model) for a model id; unknown ids fall back to the default model."""
        if self.llm_models:
            default = (self.llm_default_model or self.llm_models[0]["id"]).strip()
            for want in ((model_id or default).strip(), default):
                for m in self.llm_models:
                    if m["id"] == want:
                        return m["base_url"], m["model"]
        return self.llm_base_url, self.llm_model

    @property
    def skill_roots(self) -> List[Path]:
        """Server skill roots in priority order: SERVER_SKILLS_DIR first, then SERVER_SKILLS_EXTRA_DIRS."""
        roots = [Path(self.default_skills_dir)]
        for p in self.extra_skills_dirs or []:
            if Path(p) not in roots:
                roots.append(Path(p))
        return roots


def get_settings() -> Settings:
    return Settings()
