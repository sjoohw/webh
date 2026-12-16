"""Skill Hub CRUD, Top 5, Tags, Like Toggle, Conversation Extraction, and MD Parsing."""

from __future__ import annotations

import base64
import binascii
import io
import posixpath
import re
import urllib.parse
import zipfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from fastapi import APIRouter, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from server.config import Settings
from server.db import (
    DuplicateSkillError,
    SkillDB,
    bump_version,
    SKILL_DOMAINS,
    disabled_domains,
    normalize_category,
    normalize_co_authors,
    normalize_domain,
    normalize_version,
    slugify,
)
from server.skill_domains import server_skill_domain
from server.default_skills import list_default_skill_catalog, read_default_skill
from server.llm import LLMClient, LLMClientError
from server.security import SlidingWindowLimiter, scan_skill_content

router = APIRouter(prefix="/api/skills", tags=["skills"])

EXTRACT_PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "extract_skill.txt"
SKILL_AUTHORING_SLUG = "skill-authoring"

_USER_ID_RE = re.compile(r"^[a-zA-Z0-9._-]{1,64}$")
_PRIVATE_IPV4_RE = re.compile(
    r"\b(?:10\.(?:\d{1,3}\.){2}\d{1,3}"
    r"|172\.(?:1[6-9]|2\d|3[0-1])\.\d{1,3}\.\d{1,3}"
    r"|192\.168\.\d{1,3}\.\d{1,3})\b"
)
_INLINE_SECRET_RE = re.compile(
    r"(?i)\b(password|passwd|api[_-]?key|secret|access[_-]?token)\s*([:=])\s*['\"]?([^\s'\"`,;]{6,})['\"]?"
)
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-+/=]{12,}")


_PERSONAL_PATH_RE = re.compile(r"/(user|home)/([a-zA-Z0-9._-]+)")

# Set at app start-up: returns the lowercased OS accounts the server has seen (SkillDB.known_os_accounts).
_known_accounts_provider: Optional[Callable[[], set]] = None


def set_known_accounts_provider(provider: Optional[Callable[[], set]]) -> None:
    global _known_accounts_provider
    _known_accounts_provider = provider


def mask_sensitive_paths(text: str, *, extra_accounts: Optional[set] = None) -> str:
    """Mask personal paths, internal RFC1918 IPs, and inline secrets.

    /home/<x> is always personal. /user/<x> is shared by personal AND project/team directories
    (anyone can create folders there, servers live there too), so it is masked only when <x> is a
    known person's OS account (or the uploader's). Without an account source, fall back to masking all."""
    accounts: Optional[set] = None
    if _known_accounts_provider is not None:
        try:
            accounts = set(_known_accounts_provider())
        except Exception:
            accounts = None
    if accounts is not None and extra_accounts:
        accounts |= {str(a).strip().lower() for a in extra_accounts if str(a).strip()}

    def _sub(m: "re.Match[str]") -> str:
        if m.group(1) == "home" or accounts is None or m.group(2).lower() in accounts:
            return "<WORKSPACE_PATH>"
        return m.group(0)

    masked = _PERSONAL_PATH_RE.sub(_sub, text)
    masked = _PRIVATE_IPV4_RE.sub("<INTERNAL_IP>", masked)
    masked = _BEARER_RE.sub("Bearer <SECRET>", masked)
    masked = _INLINE_SECRET_RE.sub(r"\1\2<SECRET>", masked)
    return masked


def _yaml_scalar(value: str) -> str:
    cleaned = re.sub(r"[\r\n]+", " ", value).strip()
    if any(ch in cleaned for ch in (":", "#", "'", '"', "[", "]", "{", "}")):
        escaped = cleaned.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return cleaned


def parse_frontmatter(md_text: str) -> Tuple[Dict[str, Any], str]:
    """Parse minimal YAML frontmatter from SKILL.md without external YAML library."""
    text = md_text.lstrip("\ufeff")
    match = re.match(r"^---\s*\r?\n(.*?)\r?\n---\s*\r?\n?(.*)$", text, flags=re.DOTALL)
    if not match:
        return {}, text

    raw_meta, body = match.group(1), match.group(2)
    meta: Dict[str, Any] = {}
    for line in raw_meta.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, val = line.split(":", 1)
        key = key.strip().lower()
        val = val.strip()
        if key in ("tags", "co_authors"):
            if val.startswith("[") and val.endswith("]"):
                inner = val[1:-1]
                meta[key] = [
                    t.strip().strip("'\"") for t in inner.split(",") if t.strip().strip("'\"")
                ]
            else:
                meta[key] = [t.strip() for t in val.split(",") if t.strip()]
        else:
            meta[key] = val.strip("'\"")
    return meta, body


def build_skill_md(
    *,
    slug: str,
    title: str,
    description: str,
    tags: List[str],
    author: str,
    body: str,
    category: str = "Default",
    version: str = "1.0",
    co_authors: Optional[List[str]] = None,
    domain: str = "hspice",
) -> str:
    tags_str = ", ".join(_yaml_scalar(t) for t in tags if t.strip())
    cat_clean = normalize_category(category)
    co_list = normalize_co_authors(co_authors, primary_author=author)
    co_line = (
        f"co_authors: [{', '.join(_yaml_scalar(c) for c in co_list)}]\n"
        if co_list
        else ""
    )
    body_clean = body.strip()
    return (
        "---\n"
        f"name: {_yaml_scalar(slug)}\n"
        f"title: {_yaml_scalar(title)}\n"
        f"description: {_yaml_scalar(description)}\n"
        f"domain: {normalize_domain(domain)}\n"
        f"category: {_yaml_scalar(cat_clean)}\n"
        f"tags: [{tags_str}]\n"
        f"author: {_yaml_scalar(author)}\n"
        f"{co_line}"
        f"version: {_yaml_scalar(version)}\n"
        "---\n\n"
        f"{body_clean}\n"
    )


_IGNORED_SEGMENTS = {"__MACOSX", ".git", "__pycache__"}
_IGNORED_BASENAMES = {".DS_Store", "Thumbs.db"}


def _is_ignored_zip_entry(raw_name: str) -> bool:
    norm = raw_name.replace("\\", "/").strip("/")
    if not norm:
        return True
    parts = norm.split("/")
    if any(p in _IGNORED_SEGMENTS for p in parts):
        return True
    base = parts[-1]
    if base in _IGNORED_BASENAMES or base.endswith(".pyc"):
        return True
    return False


def _normalize_rel_path(raw_path: str) -> str:
    """Validate and normalize a companion file relative path (POSIX style)."""
    if not raw_path or "\x00" in raw_path:
        raise HTTPException(status_code=400, detail="유효하지 않은 파일 경로입니다.")
    s = raw_path.replace("\\", "/").strip()
    if s.startswith("/") or re.match(r"^[a-zA-Z]:", s):
        raise HTTPException(status_code=400, detail=f"절대 경로는 허용되지 않습니다: {raw_path}")
    while s.startswith("./"):
        s = s[2:]
    parts = [p for p in s.split("/") if p != ""]
    if not parts or any(p in (".", "..") for p in parts):
        raise HTTPException(status_code=400, detail=f"상위 디렉토리 참조(..)가 포함된 경로는 허용되지 않습니다: {raw_path}")
    cleaned = posixpath.normpath("/".join(parts))
    if cleaned in (".", "..") or cleaned.startswith("../") or cleaned.startswith("/"):
        raise HTTPException(status_code=400, detail=f"허용되지 않는 파일 경로입니다: {raw_path}")
    if len(cleaned) > 240:
        raise HTTPException(status_code=400, detail=f"파일 경로가 너무 깁니다: {cleaned[:60]}...")
    return cleaned


def _decode_and_mask_file(raw_bytes: bytes) -> Tuple[bytes, bool]:
    """Return (possibly masked bytes, is_text). UTF-8 text files are auto-masked."""
    if b"\x00" not in raw_bytes:
        try:
            text = raw_bytes.decode("utf-8")
            masked = mask_sensitive_paths(text)
            return masked.encode("utf-8"), True
        except UnicodeDecodeError:
            pass
    return raw_bytes, False


def _format_mb(n_bytes: int) -> str:
    mb = n_bytes / (1024 * 1024)
    return f"{mb:.1f}MB" if mb >= 1 else f"{max(1, n_bytes // 1024)}KB"


class SkillFileInput(BaseModel):
    path: str = Field(..., min_length=1, max_length=240)
    content_b64: Optional[str] = None
    content_text: Optional[str] = None


class SkillCreateRequest(BaseModel):
    slug: Optional[str] = None
    title: str = Field(..., min_length=1, max_length=200)
    description: str = Field(..., min_length=1, max_length=1000)
    content_md: str = Field(..., min_length=1)
    category: Optional[str] = "Default"
    domain: Optional[str] = None
    version: Optional[str] = None
    tags: List[str] = Field(default_factory=list)
    author: Optional[str] = None
    co_authors: List[str] = Field(default_factory=list)
    files: List[SkillFileInput] = Field(default_factory=list)


class SkillUpdateRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    description: str = Field(..., min_length=1, max_length=1000)
    content_md: str = Field(..., min_length=1)
    category: Optional[str] = "Default"
    domain: Optional[str] = None
    version: Optional[str] = None
    base_version: Optional[str] = Field(default=None, max_length=24)
    force_overwrite: bool = False
    tags: List[str] = Field(default_factory=list)
    co_authors: Optional[List[str]] = None
    files: Optional[List[SkillFileInput]] = None


class SkillMergeRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    description: str = Field(default="", max_length=1000)
    content_md: str = Field(..., min_length=1)
    category: Optional[str] = None
    tags: List[str] = Field(default_factory=list)
    files: Optional[List[SkillFileInput]] = None
    base_version: Optional[str] = Field(default=None, max_length=24)
    model: Optional[str] = None


class LikeRequest(BaseModel):
    user_id: Optional[str] = None


class CommentRequest(BaseModel):
    content: str = Field(..., min_length=1, max_length=2000)
    parent_id: Optional[int] = None


class NotificationReadRequest(BaseModel):
    ids: Optional[List[int]] = None
    admin_alert_ids: Optional[List[int]] = None


COMMENT_RATE_LIMIT_PER_MIN = 10


class ExtractRequest(BaseModel):
    messages: List[Dict[str, Any]] = Field(default_factory=list)
    user_id: Optional[str] = None
    title: Optional[str] = None
    category: Optional[str] = None
    domain: Optional[str] = None
    purpose: Optional[str] = None
    model: Optional[str] = None


class ParseMdRequest(BaseModel):
    filename: str = "uploaded-skill.md"
    content_md: str = Field(..., min_length=1)


class SimilarSkillsRequest(BaseModel):
    title: str = ""
    description: str = ""
    tags: List[str] = Field(default_factory=list)
    content_md: str = ""
    category: str = ""
    exclude_id: Optional[int] = None
    limit: int = Field(default=3, ge=1, le=10)


def _get_db(request: Request) -> SkillDB:
    return request.app.state.db


def _get_llm(request: Request) -> LLMClient:
    return request.app.state.llm


def _get_settings(request: Request) -> Settings:
    return request.app.state.settings


_FALLBACK_LIMITER = SlidingWindowLimiter()


def _get_limiter(request: Request) -> SlidingWindowLimiter:
    return getattr(request.app.state, "rate_limiter", _FALLBACK_LIMITER)


def _client_ip(request: Request) -> str:
    xff = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    if xff:
        return xff
    return request.client.host if request.client and request.client.host else "unknown"


def _clean_optional_identity(raw: Optional[str]) -> str:
    val = (raw or "").strip()
    if not val:
        return ""
    if not _USER_ID_RE.match(val):
        raise HTTPException(
            status_code=400,
            detail="유효하지 않은 계정명/KNOX ID 형식입니다.",
        )
    return val


def _is_admin(settings: Settings, os_user: Optional[str]) -> bool:
    """Admin check strictly uses OS whoami (X-Agent-User), never user-editable KNOX ID."""
    admins = {a.lower() for a in (settings.skill_hub_admins or []) if a}
    uid = (os_user or "").strip().lower()
    return bool(uid and uid in admins)


DEFAULT_CATEGORY_ADMIN_ONLY_DETAIL = (
    "'Default' 카테고리는 서버 관리자만 지정할 수 있습니다. 공정/Tech명 등 다른 카테고리를 입력해 주세요."
)


def _enforce_default_category_admin_only(
    settings: Settings,
    os_user: Optional[str],
    category: str,
    existing_category: Optional[str] = None,
) -> None:
    """Only Skill Hub admins (OS whoami) may put a skill into the reserved Default category.

    ``category`` must already be normalized (empty / any "default" spelling -> "Default").
    Keeping an existing Default skill in Default (no category change) is allowed for its editors.
    """
    if category != "Default" or _is_admin(settings, os_user):
        return
    if existing_category is not None and normalize_category(existing_category) == "Default":
        return
    raise HTTPException(status_code=403, detail=DEFAULT_CATEGORY_ADMIN_ONLY_DETAIL)


def _can_delete_skill(
    skill: Dict[str, Any],
    settings: Settings,
    os_user: Optional[str],
    _knox_id: Optional[str] = None,
) -> bool:
    """Only OS whoami (X-Agent-User) grants admin or author delete permission (KNOX ID ignored)."""
    uid = (os_user or "").strip().lower()
    if not uid:
        return False
    if _is_admin(settings, uid):
        return True
    author_os = str(skill.get("author_os_user") or "").strip().lower()
    if author_os:
        return uid == author_os
    legacy_author = str(skill.get("author") or "").strip().lower()
    return bool(legacy_author and uid == legacy_author)


def _can_edit_skill(
    skill: Dict[str, Any],
    settings: Settings,
    os_user: Optional[str],
    _knox_id: Optional[str] = None,
) -> bool:
    """OS whoami (X-Agent-User) grants edit/update permission to author, co-authors, or admins."""
    if _can_delete_skill(skill, settings, os_user, _knox_id):
        return True
    uid = (os_user or "").strip().lower()
    if not uid:
        return False
    co_set = {str(c).strip().lower() for c in (skill.get("co_authors") or []) if str(c).strip()}
    return uid in co_set


def _annotate_permissions(
    items: List[Dict[str, Any]],
    settings: Settings,
    os_user: Optional[str],
    knox_id: Optional[str],
) -> List[Dict[str, Any]]:
    for it in items:
        it["can_delete"] = _can_delete_skill(it, settings, os_user, knox_id)
        it["can_edit"] = _can_edit_skill(it, settings, os_user, knox_id)
    return items


def _prepare_validated_files(
    file_inputs: List[SkillFileInput], settings: Settings
) -> List[Dict[str, Any]]:
    """Validate, decode, and mask companion skill files before DB persistence."""
    if not file_inputs:
        return []
    if len(file_inputs) > settings.skill_zip_max_files:
        raise HTTPException(
            status_code=400,
            detail=f"스킬 부속 파일은 최대 {settings.skill_zip_max_files}개까지 등록할 수 있습니다.",
        )

    prepared: List[Dict[str, Any]] = []
    seen_lower: set = set()
    total_bytes = 0

    for item in file_inputs:
        rel_path = _normalize_rel_path(item.path)
        if rel_path.lower() == "skill.md":
            raise HTTPException(
                status_code=400,
                detail="SKILL.md는 메인 본문으로 저장되므로 부속 파일 목록에 중복 포함할 수 없습니다.",
            )
        if rel_path.lower() in seen_lower:
            raise HTTPException(status_code=400, detail=f"중복된 부속 파일 경로입니다: {rel_path}")
        seen_lower.add(rel_path.lower())

        if item.content_b64 is not None:
            try:
                raw = base64.b64decode(item.content_b64, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise HTTPException(
                    status_code=400, detail=f"부속 파일({rel_path})의 base64 인코딩이 올바르지 않습니다."
                ) from exc
        elif item.content_text is not None:
            raw = item.content_text.encode("utf-8")
        else:
            raise HTTPException(
                status_code=400, detail=f"부속 파일({rel_path})의 내용이 비어 있습니다."
            )

        if len(raw) > settings.skill_zip_max_file_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"부속 파일 '{rel_path}' 크기가 단일 파일 제한({_format_mb(settings.skill_zip_max_file_bytes)})을 초과했습니다.",
            )

        masked_bytes, is_text = _decode_and_mask_file(raw)
        total_bytes += len(masked_bytes)
        if total_bytes > settings.skill_zip_max_uncompressed_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"부속 파일 전체 크기가 제한({_format_mb(settings.skill_zip_max_uncompressed_bytes)})을 초과했습니다.",
            )

        prepared.append({"path": rel_path, "content": masked_bytes, "is_text": is_text})

    return prepared


def _require_os_user(header_user: Optional[str], body_user: Optional[str] = None, *, action: str = "이 기능") -> str:
    """Hub identity (upload author, likes, comments) is the OS account (whoami via the local agent) only.
    KNOX ID is a user-typed value used solely as the LLM API header, so it never identifies a user here."""
    h = (header_user or "").strip()
    b = (body_user or "").strip()
    if h and b and h != b:
        raise HTTPException(
            status_code=400,
            detail="접속 계정명과 요청 사용자 정보가 일치하지 않습니다.",
        )
    if not h:
        raise HTTPException(
            status_code=400,
            detail=f"{action}은(는) 로컬 에이전트 연결(OS 계정 확인) 후 이용할 수 있습니다.",
        )
    if not _USER_ID_RE.match(h):
        raise HTTPException(status_code=400, detail="유효하지 않은 계정명 형식입니다.")
    return h


def _llm_extra_headers(llm: Any, knox_id: Optional[str]) -> Optional[Dict[str, str]]:
    kid = (knox_id or "").strip()
    if not kid:
        return None
    if hasattr(llm, "build_user_headers"):
        return llm.build_user_headers(kid) or None
    return {"X-Knox-Id": kid}


@router.get("")
def list_skills(
    request: Request,
    q: Optional[str] = Query(default=None),
    tag: Optional[str] = Query(default=None),
    category: Optional[str] = Query(default=None),
    domain: Optional[str] = Query(default=None),
    sort: str = Query(default="recent"),
    limit: int = Query(default=50, ge=1, le=200),
    x_agent_user: Optional[str] = Header(default=None),
    x_knox_id: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    sort_mode = sort if sort in ("popular", "used", "recent") else "recent"
    db = _get_db(request)
    settings = _get_settings(request)
    items = db.list_skills(
        query=q,
        tag=tag,
        category=category,
        domain=domain,
        sort=sort_mode,
        limit=limit,
        user_id=x_agent_user,
        knox_id=x_knox_id,
    )
    _annotate_permissions(items, settings, x_agent_user, x_knox_id)
    return {"items": items, "count": len(items)}


@router.get("/top5")
def get_top5_skills(
    request: Request,
    x_agent_user: Optional[str] = Header(default=None),
    x_knox_id: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    db = _get_db(request)
    settings = _get_settings(request)
    items = db.get_top5(user_id=x_agent_user, knox_id=x_knox_id)
    _annotate_permissions(items, settings, x_agent_user, x_knox_id)
    contributors = db.get_top_contributors(limit=5)
    return {"items": items, "contributors": contributors}


@router.get("/tags")
def get_popular_tags(
    request: Request,
    limit: int = Query(default=20, ge=1, le=50),
) -> Dict[str, Any]:
    db = _get_db(request)
    return {"items": db.list_popular_tags(limit=limit)}


@router.get("/categories")
def get_skill_categories(
    request: Request,
    limit: int = Query(default=50, ge=1, le=100),
    domain: Optional[str] = Query(default=None),
) -> Dict[str, Any]:
    db = _get_db(request)
    return {"items": db.list_categories(limit=limit, domain=domain)}


@router.get("/domains")
def get_skill_domains(request: Request) -> Dict[str, Any]:
    """Skill counts for enabled domains in fixed order."""
    db = _get_db(request)
    enabled = [d for d in SKILL_DOMAINS if d not in disabled_domains()]
    return {"items": [r for r in db.list_domains() if r["domain"] in enabled], "domains": enabled}


@router.get("/usage/top")
def get_top_used_skills(
    request: Request,
    days: int = Query(default=30, ge=1, le=400),
    limit: int = Query(default=20, ge=1, le=100),
    action: Optional[str] = Query(default=None, description="install | read | load"),
    actor: Optional[str] = Query(default=None, description="user | llm"),
) -> Dict[str, Any]:
    """Most-used Hub skills in the last `days` days, with install/read/load and user/LLM breakdown."""
    db = _get_db(request)
    items = db.top_used_skills(days=days, limit=limit, action=action, actor=actor)
    return {"days": days, "items": items, "count": len(items)}


@router.post("/similar")
def find_similar_skills(
    request: Request,
    payload: SimilarSkillsRequest,
    x_agent_user: Optional[str] = Header(default=None),
    x_knox_id: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    """Return existing Skill Hub entries similar to a draft before publishing (duplicate guard)."""
    db = _get_db(request)
    settings = _get_settings(request)
    items = db.find_similar_skills(
        title=payload.title,
        description=payload.description,
        tags=payload.tags,
        content_md=payload.content_md,
        category=payload.category,
        exclude_id=payload.exclude_id,
        limit=payload.limit,
    )
    _annotate_permissions(items, settings, x_agent_user, x_knox_id)
    return {"items": items, "count": len(items)}


@router.get("/defaults")
def get_default_skills(
    request: Request,
    refresh: Optional[str] = Query(default=None),
) -> Dict[str, Any]:
    """List server-managed categorized skills (Default ON + Tech categories).

    - refresh=page: rescan on page load with 3s cooldown to prevent thundering herd
    - refresh=1 / true: immediate rescan (manual refresh button)
    - omitted: serve from server memory cache (auto-invalidates at midnight)
    """
    settings = _get_settings(request)
    r_val = str(refresh or "").strip().lower()
    if r_val in ("1", "true", "force"):
        items, categories = list_default_skill_catalog(settings.default_skills_dir, force_refresh=True)
    elif r_val == "page":
        items, categories = list_default_skill_catalog(
            settings.default_skills_dir,
            force_refresh=True,
            min_refresh_interval_sec=3.0,
        )
    else:
        items, categories = list_default_skill_catalog(settings.default_skills_dir)
    disabled = disabled_domains()
    items = [sk for sk in items if server_skill_domain(sk) not in disabled]
    return {"items": items, "categories": categories, "count": len(items), "disabled_domains": sorted(disabled)}


@router.get("/defaults/{slug:path}")
def get_default_skill_detail(
    request: Request,
    slug: str,
    path: Optional[str] = Query(default=None),
) -> Dict[str, Any]:
    """Read a server default/tech skill's SKILL.md or one of its companion files."""
    settings = _get_settings(request)
    res = read_default_skill(settings.default_skills_dir, slug, rel_path=path or "")
    if not res:
        raise HTTPException(status_code=404, detail="기본 스킬 또는 부속 파일을 찾을 수 없습니다.")
    if "error" in res:
        raise HTTPException(status_code=400, detail=res["error"])
    return res


@router.post("", status_code=201)
def create_skill(
    request: Request,
    payload: SkillCreateRequest,
    x_agent_user: Optional[str] = Header(default=None),
    x_knox_id: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    os_user = _require_os_user(x_agent_user, payload.author, action="스킬 업로드")
    author = os_user
    db = _get_db(request)
    settings = _get_settings(request)
    limiter = _get_limiter(request)

    # 1) Content size & storage quota guards
    if len(payload.content_md.encode("utf-8")) > settings.skill_content_max_bytes:
        raise HTTPException(
            status_code=413,
            detail=f"SKILL.md 본문 크기가 제한({_format_mb(settings.skill_content_max_bytes)})을 초과했습니다.",
        )
    if settings.skill_hub_max_total > 0 and db.count_skills() >= settings.skill_hub_max_total:
        raise HTTPException(
            status_code=507,
            detail=f"Skill Hub 최대 등록 한도({settings.skill_hub_max_total}개)에 도달했습니다. 관리자에게 문의해 주세요.",
        )
    if settings.skill_hub_max_db_mb > 0 and db.db_path.exists():
        db_size_mb = db.db_path.stat().st_size / (1024 * 1024)
        if db_size_mb >= settings.skill_hub_max_db_mb:
            raise HTTPException(
                status_code=507,
                detail="Skill Hub 저장소 용량 한도에 도달했습니다. 관리자에게 문의해 주세요.",
            )

    # 2) Sliding-window upload rate limiting (per actor + per IP)
    actor_key = f"upload:actor:{os_user.lower()}"
    ok_actor, retry_actor = limiter.check_and_record(
        actor_key,
        limit=settings.skill_upload_rate_limit,
        window_sec=settings.skill_upload_rate_window_sec,
    )
    if not ok_actor:
        raise HTTPException(
            status_code=429,
            detail=f"단시간 내 스킬 업로드 횟수 제한을 초과했습니다. {retry_actor}초 후 다시 시도해 주세요.",
            headers={"Retry-After": str(retry_actor)},
        )
    ip_key = f"upload:ip:{_client_ip(request)}"
    ok_ip, retry_ip = limiter.check_and_record(
        ip_key,
        limit=settings.skill_upload_ip_rate_limit,
        window_sec=settings.skill_upload_rate_window_sec,
    )
    if not ok_ip:
        raise HTTPException(
            status_code=429,
            detail=f"요청이 너무 많습니다. {retry_ip}초 후 다시 시도해 주세요.",
            headers={"Retry-After": str(retry_ip)},
        )

    meta, body = parse_frontmatter(payload.content_md)
    slug = slugify(payload.slug or meta.get("name") or payload.title)
    raw_tags = payload.tags or meta.get("tags") or []
    tags = [str(t).strip()[:32] for t in raw_tags if str(t).strip()][: settings.skill_max_tags]
    category = normalize_category(payload.category or meta.get("category") or "Default")
    domain = normalize_domain(payload.domain or meta.get("domain"))
    version = normalize_version(payload.version or meta.get("version") or "1.0")
    co_authors = normalize_co_authors(
        payload.co_authors if payload.co_authors else meta.get("co_authors"),
        primary_author=author,
        author_os_user=os_user,
    )
    masked_body = mask_sensitive_paths(body if meta else payload.content_md, extra_accounts={os_user})
    full_md = build_skill_md(
        slug=slug,
        title=payload.title.strip(),
        description=payload.description.strip(),
        category=category,
        tags=tags,
        author=author,
        co_authors=co_authors,
        body=masked_body,
        version=version,
        domain=domain,
    )
    validated_files = _prepare_validated_files(payload.files, settings)

    # 3) Static security scan (blocks destructive/malicious patterns, flags elevated-risk warnings)
    block_reasons, security_warnings = scan_skill_content(full_md, validated_files)
    if block_reasons:
        raise HTTPException(
            status_code=400,
            detail=f"보안 정책상 업로드가 차단되었습니다: {'; '.join(block_reasons[:3])}",
        )
    _enforce_default_category_admin_only(settings, os_user, category)

    try:
        created = db.create_skill(
            slug=slug,
            title=payload.title.strip(),
            description=payload.description.strip(),
            content_md=full_md,
            category=category,
            domain=domain,
            version=version,
            tags=tags,
            author=author,
            author_os_user=os_user,
            author_knox_id="",
            co_authors=co_authors,
            security_warnings=security_warnings,
            files=validated_files,
        )
    except DuplicateSkillError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    created["can_delete"] = _can_delete_skill(created, settings, os_user)
    created["can_edit"] = _can_edit_skill(created, settings, os_user)
    return created


def _comment_identity(x_agent_user: Optional[str]) -> str:
    """Comments use the OS account (whoami from the local agent) only. KNOX ID is a user-typed value
    used solely as the LLM API header, so it never decides who wrote/owns a comment."""
    os_user = _clean_optional_identity(x_agent_user)
    if not os_user:
        raise HTTPException(
            status_code=400,
            detail="댓글은 로컬 에이전트 연결(OS 계정 확인) 후 이용할 수 있습니다.",
        )
    return os_user


@router.get("/notifications")
def list_comment_notifications(
    request: Request,
    x_agent_user: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    os_user = _clean_optional_identity(x_agent_user)
    db = _get_db(request)
    out: Dict[str, Any] = {
        "unread": db.count_unread_notifications(os_user),
        "items": db.list_notifications(os_user),
    }
    wd = getattr(request.app.state, "watchdog", None)
    if wd is not None and wd.is_admin(os_user):
        out["admin_alerts"] = wd.list_alerts()
        out["unread"] += wd.count_unread()
    return out


@router.post("/notifications/read")
def read_comment_notifications(
    request: Request,
    payload: Optional[NotificationReadRequest] = None,
    x_agent_user: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    os_user = _clean_optional_identity(x_agent_user)
    db = _get_db(request)
    alert_ids = payload.admin_alert_ids if payload else None
    marked = 0
    if not alert_ids or (payload and payload.ids):
        marked = db.mark_notifications_read(os_user, ids=(payload.ids if payload else None))
    unread = db.count_unread_notifications(os_user)
    wd = getattr(request.app.state, "watchdog", None)
    if wd is not None and wd.is_admin(os_user):
        read_all = not payload or (not payload.ids and not alert_ids)
        if read_all or alert_ids:
            marked += wd.mark_read(None if read_all else alert_ids)
        unread += wd.count_unread()
    return {"marked": marked, "unread": unread}


@router.get("/{skill_id}")
def get_skill(
    request: Request,
    skill_id: int,
    include_files: bool = Query(default=False),
    x_agent_user: Optional[str] = Header(default=None),
    x_knox_id: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    db = _get_db(request)
    settings = _get_settings(request)
    item = db.get_skill(
        skill_id,
        user_id=x_agent_user,
        knox_id=x_knox_id,
        include_file_contents=include_files,
    )
    if not item:
        raise HTTPException(status_code=404, detail="스킬을 찾을 수 없습니다.")
    item["can_delete"] = _can_delete_skill(item, settings, x_agent_user, x_knox_id)
    item["can_edit"] = _can_edit_skill(item, settings, x_agent_user, x_knox_id)
    return item


@router.put("/{skill_id}")
def update_skill(
    request: Request,
    skill_id: int,
    payload: SkillUpdateRequest,
    x_agent_user: Optional[str] = Header(default=None),
    x_knox_id: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    """Update an existing Skill Hub item (strictly verified via OS whoami / X-Agent-User)."""
    os_user = _clean_optional_identity(x_agent_user)
    if not os_user:
        raise HTTPException(
            status_code=401,
            detail="스킬 수정은 로컬 에이전트 연결(OS whoami 확인) 후 작성자, 공동 저자 또는 관리자만 가능합니다.",
        )
    db = _get_db(request)
    settings = _get_settings(request)
    existing = db.get_skill(skill_id)
    if not existing:
        raise HTTPException(status_code=404, detail="스킬을 찾을 수 없습니다.")
    if not _can_edit_skill(existing, settings, os_user):
        raise HTTPException(
            status_code=403,
            detail="작성자 본인, 등록된 공동 저자 또는 Skill Hub 관리자(whoami)만 이 스킬을 수정할 수 있습니다.",
        )
    if len(payload.content_md.encode("utf-8")) > settings.skill_content_max_bytes:
        raise HTTPException(
            status_code=413,
            detail=f"SKILL.md 본문 크기가 제한({_format_mb(settings.skill_content_max_bytes)})을 초과했습니다.",
        )

    is_owner_or_admin = _can_delete_skill(existing, settings, os_user)
    meta, body = parse_frontmatter(payload.content_md)
    raw_tags = payload.tags or meta.get("tags") or []
    tags = [str(t).strip()[:32] for t in raw_tags if str(t).strip()][: settings.skill_max_tags]
    category = normalize_category(payload.category or meta.get("category") or existing.get("category") or "Default")
    _enforce_default_category_admin_only(settings, os_user, category, existing.get("category"))
    existing_domain = normalize_domain(existing.get("domain"))
    domain = normalize_domain(payload.domain or meta.get("domain"), default=existing_domain)
    existing_ver = normalize_version(existing.get("version") or "1.0")
    if not payload.force_overwrite and payload.base_version and payload.base_version.strip():
        base_ver = normalize_version(payload.base_version)
        if base_ver != existing_ver:
            updated_by = (existing.get("updated_by") or existing.get("author") or "").strip()
            actor_txt = f"@{updated_by}님이 " if updated_by else ""
            hub_snapshot = dict(existing)
            hub_snapshot["can_delete"] = is_owner_or_admin
            hub_snapshot["can_edit"] = True
            return JSONResponse(
                status_code=409,
                content={
                    "error_code": "SKILL_VERSION_CONFLICT",
                    "detail": (
                        f"버전 충돌 감지: 작업 기준 버전(v{base_ver}) 이후 "
                        f"{actor_txt}Skill Hub 스킬을 v{existing_ver}로 먼저 업데이트했습니다."
                    ),
                    "base_version": base_ver,
                    "hub_version": existing_ver,
                    "updated_by": updated_by,
                    "hub_skill": hub_snapshot,
                },
            )
    req_ver = normalize_version(payload.version) if payload.version and payload.version.strip() else ""

    if payload.co_authors is not None and is_owner_or_admin:
        next_co_authors = normalize_co_authors(
            payload.co_authors,
            primary_author=existing.get("author") or "",
            author_os_user=existing.get("author_os_user") or "",
        )
        co_authors_to_save: Optional[List[str]] = next_co_authors
    else:
        next_co_authors = list(existing.get("co_authors") or [])
        co_authors_to_save = None

    clean_title = payload.title.strip()
    clean_desc = payload.description.strip()
    masked_body = mask_sensitive_paths(body if meta else payload.content_md)
    existing_meta, existing_body_raw = parse_frontmatter(existing.get("content_md") or "")
    existing_body = mask_sensitive_paths(
        existing_body_raw if existing_meta else (existing.get("content_md") or "")
    )
    existing_files_raw = db.get_skill_files_raw(skill_id)
    if payload.files is not None:
        validated_files = _prepare_validated_files(payload.files, settings)
        scan_files = validated_files
        files_changed = (
            [(f["path"], bytes(f["content"])) for f in validated_files]
            != [(f["path"], bytes(f["content"])) for f in existing_files_raw]
        )
    else:
        validated_files = None
        scan_files = existing_files_raw
        files_changed = False

    existing_cat = normalize_category(existing.get("category") or "Default")
    existing_tags = [str(t).strip().lower() for t in (existing.get("tags") or []) if str(t).strip()]
    substantive_changed = (
        clean_title != (existing.get("title") or "").strip()
        or clean_desc != (existing.get("description") or "").strip()
        or category.lower() != existing_cat.lower()
        or domain != existing_domain
        or [t.lower() for t in tags] != existing_tags
        or masked_body.strip() != existing_body.strip()
        or files_changed
    )
    if req_ver and req_ver != existing_ver:
        next_version = req_ver
    elif substantive_changed:
        next_version = bump_version(existing_ver)
    else:
        next_version = existing_ver

    full_md = build_skill_md(
        slug=existing["slug"],
        title=clean_title,
        description=clean_desc,
        category=category,
        tags=tags,
        author=existing["author"],
        co_authors=next_co_authors,
        body=masked_body,
        version=next_version,
        domain=domain,
    )

    block_reasons, security_warnings = scan_skill_content(full_md, scan_files)
    if block_reasons:
        raise HTTPException(
            status_code=400,
            detail=f"보안 정책상 수정이 차단되었습니다: {'; '.join(block_reasons[:3])}",
        )

    try:
        updated = db.update_skill(
            skill_id,
            title=payload.title.strip(),
            description=payload.description.strip(),
            content_md=full_md,
            category=category,
            domain=domain,
            version=next_version,
            tags=tags,
            co_authors=co_authors_to_save,
            security_warnings=security_warnings,
            files=validated_files,
            user_id=os_user,
            knox_id=x_knox_id,
        )
    except DuplicateSkillError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not updated:
        raise HTTPException(status_code=404, detail="스킬을 찾을 수 없습니다.")
    updated["can_delete"] = _can_delete_skill(updated, settings, os_user)
    updated["can_edit"] = _can_edit_skill(updated, settings, os_user)
    return updated


@router.post("/{skill_id}/merge")
async def merge_conflicting_skill_versions(
    request: Request,
    skill_id: int,
    payload: SkillMergeRequest,
    x_agent_user: Optional[str] = Header(default=None),
    x_knox_id: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    """Use LLM to intelligently combine the latest Hub version and a conflicting local/edited version."""
    os_user = _clean_optional_identity(x_agent_user)
    if not os_user:
        raise HTTPException(
            status_code=401,
            detail="스킬 병합은 로컬 에이전트 연결(OS whoami 확인) 후 작성자, 공동 저자 또는 관리자만 가능합니다.",
        )
    db = _get_db(request)
    settings = _get_settings(request)
    llm = _get_llm(request)
    existing = db.get_skill(skill_id)
    if not existing:
        raise HTTPException(status_code=404, detail="스킬을 찾을 수 없습니다.")
    if not _can_edit_skill(existing, settings, os_user):
        raise HTTPException(
            status_code=403,
            detail="작성자 본인, 등록된 공동 저자 또는 Skill Hub 관리자(whoami)만 이 스킬을 병합·수정할 수 있습니다.",
        )
    if len(payload.content_md.encode("utf-8")) > settings.skill_content_max_bytes:
        raise HTTPException(
            status_code=413,
            detail=f"SKILL.md 본문 크기가 제한({_format_mb(settings.skill_content_max_bytes)})을 초과했습니다.",
        )

    hub_ver = normalize_version(existing.get("version") or "1.0")
    base_ver = normalize_version(payload.base_version) if payload.base_version and payload.base_version.strip() else hub_ver
    next_ver = bump_version(hub_ver)
    updated_by = (existing.get("updated_by") or existing.get("author") or "").strip()

    hub_meta, hub_body_raw = parse_frontmatter(existing.get("content_md") or "")
    hub_body = mask_sensitive_paths(hub_body_raw if hub_meta else (existing.get("content_md") or ""))
    loc_meta, loc_body_raw = parse_frontmatter(payload.content_md)
    loc_body = mask_sensitive_paths(loc_body_raw if loc_meta else payload.content_md)

    hub_title = (existing.get("title") or "").strip()
    loc_title = (payload.title or loc_meta.get("title") or hub_title).strip()
    hub_desc = (existing.get("description") or "").strip()
    loc_desc = (payload.description or loc_meta.get("description") or hub_desc).strip()
    merged_category = normalize_category(payload.category or loc_meta.get("category") or existing.get("category") or "Default")
    _enforce_default_category_admin_only(settings, os_user, merged_category, existing.get("category"))

    seen_tags = set()
    merged_tags: List[str] = []
    for raw_t in list(existing.get("tags") or []) + list(payload.tags or loc_meta.get("tags") or []):
        ts = str(raw_t).strip()[:32]
        if ts and ts.lower() not in seen_tags:
            seen_tags.add(ts.lower())
            merged_tags.append(ts)
    merged_tags = merged_tags[: settings.skill_max_tags]

    extra_headers = _llm_extra_headers(llm, x_knox_id)
    merge_sys_prompt = (
        "당신은 공동 저자들이 동시에 수정한 두 버전의 엔지니어링 SKILL.md 문서를 하나로 통합(Merge)하는 전문 편집기입니다.\n"
        "규칙:\n"
        "1. [Skill Hub 최신 버전]과 [내 로컬/수정 버전] 양쪽에 추가·보완된 핵심 절차, 명령어, 파라미터/옵션, 주의사항, 예외 처리를 누락 없이 모두 보존해 자연스럽게 통합하세요.\n"
        "2. 동일한 항목이 서로 다르게 수정된 경우 문맥상 더 정확하고 구체적인 내용을 반영하되, 조건별로 둘 다 유효하면 조건을 구분해 모두 병기하세요.\n"
        "3. 문서 구조(제목, 단계, 코드 블록)는 깔끔하고 일관되게 정리하고 중복 문장은 제거하세요.\n"
        "4. 응답 형식은 반드시 아래 순서를 정확히 지키세요 (코드 펜스로 전체를 감싸지 마세요):\n"
        "MERGE_SUMMARY: (두 버전의 어떤 변경사항들이 어떻게 통합되었는지 1~2문장 한국어 요약)\n"
        "TITLE: (통합된 스킬 제목)\n"
        "DESCRIPTION: (통합된 1줄 설명)\n"
        "---BODY---\n"
        "(YAML frontmatter를 제외한 순수 마크다운 본문 전체)"
    )
    merge_user_prompt = (
        f"## 1. Skill Hub 최신 버전 (v{hub_ver}, 최근 수정자: @{updated_by or existing.get('author', 'unknown')})\n"
        f"- 제목: {hub_title}\n"
        f"- 설명: {hub_desc}\n"
        f"- 본문:\n{hub_body}\n\n"
        f"## 2. 내 로컬/수정 버전 (작업 기준 v{base_ver}, 수정자: @{os_user})\n"
        f"- 제목: {loc_title}\n"
        f"- 설명: {loc_desc}\n"
        f"- 본문:\n{loc_body}\n"
    )

    try:
        llm_msg = await llm.chat_completion(
            messages=[
                {"role": "system", "content": merge_sys_prompt},
                {"role": "user", "content": merge_user_prompt},
            ],
            temperature=0.15,
            model_id=payload.model or None,
            extra_headers=extra_headers,
        )
    except LLMClientError as exc:
        raise HTTPException(status_code=502, detail=f"LLM 병합 호출 실패: {exc}") from exc

    raw_out = (llm_msg.get("content") or "").strip()
    raw_out = re.sub(r"^```(?:markdown|md)?\s*\n", "", raw_out)
    raw_out = re.sub(r"\n```\s*$", "", raw_out)

    merge_summary = f"Hub 최신 버전(v{hub_ver})과 내 수정본(기준 v{base_ver})의 변경 사항을 통합했습니다."
    merged_title = loc_title or hub_title
    merged_desc = loc_desc or hub_desc
    merged_body_raw = raw_out

    if "---BODY---" in raw_out:
        header_part, body_part = raw_out.split("---BODY---", 1)
        merged_body_raw = body_part.strip()
        for line in header_part.splitlines():
            s = line.strip()
            if s.upper().startswith("MERGE_SUMMARY:"):
                val = s.split(":", 1)[1].strip()
                if val:
                    merge_summary = val
            elif s.upper().startswith("TITLE:"):
                val = s.split(":", 1)[1].strip()
                if val:
                    merged_title = val[:200]
            elif s.upper().startswith("DESCRIPTION:"):
                val = s.split(":", 1)[1].strip()
                if val:
                    merged_desc = val[:1000]
    else:
        lines_out = raw_out.splitlines()
        while lines_out and lines_out[0].strip().upper().startswith(("MERGE_SUMMARY:", "TITLE:", "DESCRIPTION:")):
            s = lines_out.pop(0).strip()
            if s.upper().startswith("MERGE_SUMMARY:"):
                merge_summary = s.split(":", 1)[1].strip() or merge_summary
            elif s.upper().startswith("TITLE:"):
                merged_title = (s.split(":", 1)[1].strip() or merged_title)[:200]
            elif s.upper().startswith("DESCRIPTION:"):
                merged_desc = (s.split(":", 1)[1].strip() or merged_desc)[:1000]
        merged_body_raw = "\n".join(lines_out).strip()

    # Strip accidental YAML frontmatter if LLM still emitted one inside body
    parsed_fm, stripped_body = parse_frontmatter(merged_body_raw)
    if parsed_fm:
        merged_body_raw = stripped_body
        if parsed_fm.get("title") and merged_title == (loc_title or hub_title):
            merged_title = str(parsed_fm["title"]).strip()[:200]
        if parsed_fm.get("description") and merged_desc == (loc_desc or hub_desc):
            merged_desc = str(parsed_fm["description"]).strip()[:1000]

    merged_body = mask_sensitive_paths(merged_body_raw or loc_body or hub_body)

    # Companion files merge when local files were provided
    merged_files_out: Optional[List[Dict[str, Any]]] = None
    file_notes: List[str] = []
    if payload.files is not None:
        loc_validated = _prepare_validated_files(payload.files, settings)
        hub_files_raw = db.get_skill_files_raw(skill_id)
        hub_by_path = {f["path"]: f for f in hub_files_raw}
        loc_by_path = {f["path"]: f for f in loc_validated}
        all_paths = list(dict.fromkeys(list(hub_by_path.keys()) + list(loc_by_path.keys())))
        combined_raw: List[Dict[str, Any]] = []
        text_merges_used = 0

        for rel_path in all_paths:
            hf = hub_by_path.get(rel_path)
            lf = loc_by_path.get(rel_path)
            if hf and not lf:
                combined_raw.append(hf)
                file_notes.append(f"부속 파일 '{rel_path}'(Hub 유지)")
            elif lf and not hf:
                combined_raw.append(lf)
                file_notes.append(f"부속 파일 '{rel_path}'(로컬 추가)")
            elif hf and lf:
                h_bytes = bytes(hf["content"])
                l_bytes = bytes(lf["content"])
                if h_bytes == l_bytes:
                    combined_raw.append(lf)
                elif (
                    hf.get("is_text", True)
                    and lf.get("is_text", True)
                    and len(h_bytes) <= 12000
                    and len(l_bytes) <= 12000
                    and text_merges_used < 3
                ):
                    text_merges_used += 1
                    try:
                        f_msg = await llm.chat_completion(
                            messages=[
                                {
                                    "role": "system",
                                    "content": (
                                        f"두 버전의 부속 파일({rel_path}) 변경 사항을 누락 없이 통합한 최종 파일 원문만 출력하세요. "
                                        "설명이나 마크다운 코드 펜스(```) 없이 순수 파일 내용만 출력하세요."
                                    ),
                                },
                                {
                                    "role": "user",
                                    "content": (
                                        f"[Hub v{hub_ver} — {rel_path}]\n{h_bytes.decode('utf-8', errors='replace')}\n\n"
                                        f"[Local — {rel_path}]\n{l_bytes.decode('utf-8', errors='replace')}"
                                    ),
                                },
                            ],
                            temperature=0.1,
                            model_id=payload.model or None,
                            extra_headers=extra_headers,
                        )
                        merged_f_txt = (f_msg.get("content") or "").strip()
                        merged_f_txt = re.sub(r"^```[A-Za-z0-9_+-]*\s*\n", "", merged_f_txt)
                        merged_f_txt = re.sub(r"\n```\s*$", "", merged_f_txt)
                        m_bytes = (merged_f_txt + "\n").encode("utf-8") if merged_f_txt else l_bytes
                        combined_raw.append({"path": rel_path, "content": m_bytes, "is_text": True})
                        file_notes.append(f"부속 파일 '{rel_path}'(LLM 병합)")
                    except LLMClientError:
                        combined_raw.append(lf)
                        file_notes.append(f"부속 파일 '{rel_path}'(로컬 기준 반영)")
                else:
                    combined_raw.append(lf)
                    file_notes.append(f"부속 파일 '{rel_path}'(로컬 기준 반영)")

        merged_files_out = [
            {
                "path": f["path"],
                "size": len(bytes(f["content"])),
                "is_text": bool(f.get("is_text", True)),
                "content_b64": base64.b64encode(bytes(f["content"])).decode("ascii"),
            }
            for f in combined_raw
        ]

    if file_notes:
        merge_summary = f"{merge_summary} ({', '.join(file_notes[:4])})"

    co_authors = list(existing.get("co_authors") or [])
    full_md = build_skill_md(
        slug=existing["slug"],
        title=merged_title,
        description=merged_desc,
        category=merged_category,
        tags=merged_tags,
        author=existing["author"],
        co_authors=co_authors,
        body=merged_body,
        version=next_ver,
        domain=normalize_domain(existing.get("domain")),
    )
    return {
        "skill_id": skill_id,
        "slug": existing["slug"],
        "base_version": base_ver,
        "hub_version": hub_ver,
        "next_version": next_ver,
        "updated_by": updated_by,
        "title": merged_title,
        "description": merged_desc,
        "category": merged_category,
        "domain": normalize_domain(existing.get("domain")),
        "tags": merged_tags,
        "co_authors": co_authors,
        "content_md": full_md,
        "merge_summary": merge_summary,
        "files": merged_files_out,
    }


@router.delete("/{skill_id}")
def delete_skill(
    request: Request,
    skill_id: int,
    x_agent_user: Optional[str] = Header(default=None),
    x_knox_id: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    """Delete a skill from Skill Hub (strictly verified via OS whoami / X-Agent-User)."""
    os_user = _clean_optional_identity(x_agent_user)
    if not os_user:
        raise HTTPException(
            status_code=401,
            detail="스킬 삭제는 로컬 에이전트 연결(OS whoami 확인) 후 작성자 본인 또는 관리자만 가능합니다.",
        )
    db = _get_db(request)
    settings = _get_settings(request)
    item = db.get_skill(skill_id)
    if not item:
        raise HTTPException(status_code=404, detail="스킬을 찾을 수 없습니다.")
    if not _can_delete_skill(item, settings, os_user):
        raise HTTPException(
            status_code=403,
            detail="작성자 본인 또는 Skill Hub 관리자(whoami)만 이 스킬을 삭제할 수 있습니다.",
        )
    db.delete_skill(skill_id)
    return {"deleted": True, "skill_id": skill_id}


@router.get("/{skill_id}/files/{rel_path:path}")
def get_skill_file(
    request: Request,
    skill_id: int,
    rel_path: str,
) -> Dict[str, Any]:
    """Return a single companion file belonging to a skill for preview."""
    norm = _normalize_rel_path(rel_path)
    db = _get_db(request)
    f = db.get_skill_file(skill_id, norm)
    if not f:
        raise HTTPException(status_code=404, detail="부속 파일을 찾을 수 없습니다.")
    result: Dict[str, Any] = {
        "path": f["path"],
        "size": f["size"],
        "is_text": f["is_text"],
    }
    if f["is_text"]:
        result["content_text"] = f["content"].decode("utf-8", errors="replace")
    else:
        result["content_b64"] = base64.b64encode(f["content"]).decode("ascii")
    return result


@router.get("/{skill_id}/download")
def download_skill_package(
    request: Request,
    skill_id: int,
) -> Response:
    """Download a skill as a .zip package (containing SKILL.md + companion files)."""
    db = _get_db(request)
    item = db.get_skill(skill_id)
    if not item:
        raise HTTPException(status_code=404, detail="스킬을 찾을 수 없습니다.")
    raw_files = db.get_skill_files_raw(skill_id)

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("SKILL.md", item["content_md"].encode("utf-8"))
        for f in raw_files:
            zf.writestr(f["path"], f["content"])
    zip_bytes = buf.getvalue()

    slug = item["slug"] or f"skill-{skill_id}"
    ascii_name = re.sub(r"[^a-zA-Z0-9._-]+", "_", slug).strip("._-") or f"skill-{skill_id}"
    utf8_name = urllib.parse.quote(f"{slug}.zip")
    return Response(
        content=zip_bytes,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{ascii_name}.zip"; filename*=UTF-8\'\'{utf8_name}'
        },
    )


@router.get("/{skill_id}/related")
def get_related_skills(
    request: Request,
    skill_id: int,
    limit: int = Query(default=3, ge=1, le=8),
    x_agent_user: Optional[str] = Header(default=None),
    x_knox_id: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    """Return related/similar skills in Skill Hub for an existing skill (on-demand for preview modal)."""
    db = _get_db(request)
    settings = _get_settings(request)
    items = db.find_related_skills(skill_id, limit=limit)
    if items is None:
        raise HTTPException(status_code=404, detail="스킬을 찾을 수 없습니다.")
    _annotate_permissions(items, settings, x_agent_user, x_knox_id)
    return {"items": items, "count": len(items)}


class SkillUseIn(BaseModel):
    action: str = "install"  # install | read | load
    actor: str = "user"  # user | llm
    channel: str = "web"  # web | ext


@router.post("/{skill_id}/use")
def record_skill_use(
    request: Request,
    skill_id: int,
    payload: Optional[SkillUseIn] = None,
    x_agent_user: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    """Count one use of a Hub skill (aggregated per day; see SkillDB.record_skill_use).

    Clients already send at most one `load` per skill per day; the per-user limit below only stops
    a runaway client from inflating counts.
    """
    body = payload or SkillUseIn()
    limiter = _get_limiter(request)
    who = (x_agent_user or "").strip().lower() or (request.client.host if request.client else "anon")
    ok, retry = limiter.check_and_record(f"use:{who}", limit=60, window_sec=60)
    if not ok:
        raise HTTPException(
            status_code=429,
            detail=f"사용 기록 요청이 너무 많습니다. {retry}초 후 다시 시도해 주세요.",
            headers={"Retry-After": str(retry)},
        )
    db = _get_db(request)
    new_count = db.record_skill_use(skill_id, action=body.action, actor=body.actor, channel=body.channel)
    if new_count is None:
        raise HTTPException(status_code=404, detail="스킬을 찾을 수 없습니다.")
    return {"skill_id": skill_id, "use_count": new_count}


@router.get("/{skill_id}/usage")
def get_skill_usage(
    request: Request,
    skill_id: int,
    days: int = Query(default=30, ge=1, le=400),
) -> Dict[str, Any]:
    """Usage breakdown of one Hub skill: install / read / load, user vs LLM, web vs MCP, per day."""
    db = _get_db(request)
    stats = db.skill_usage_stats(skill_id, days=days)
    if stats is None:
        raise HTTPException(status_code=404, detail="스킬을 찾을 수 없습니다.")
    return stats


@router.post("/{skill_id}/like")
def toggle_like(
    request: Request,
    skill_id: int,
    payload: Optional[LikeRequest] = None,
    x_agent_user: Optional[str] = Header(default=None),
    x_knox_id: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    body_user = payload.user_id if payload else None
    os_user = _require_os_user(x_agent_user, body_user, action="좋아요")
    primary_user = os_user

    settings = _get_settings(request)
    limiter = _get_limiter(request)
    like_key = f"like:{os_user.lower()}"
    ok_like, retry_like = limiter.check_and_record(
        like_key,
        limit=settings.skill_like_rate_limit,
        window_sec=60,
    )
    if not ok_like:
        raise HTTPException(
            status_code=429,
            detail=f"좋아요 요청이 너무 빠릅니다. {retry_like}초 후 다시 시도해 주세요.",
            headers={"Retry-After": str(retry_like)},
        )

    db = _get_db(request)
    result = db.toggle_like(
        skill_id,
        user_id=primary_user,
        os_user=os_user,
        knox_id="",
    )
    if result is None:
        raise HTTPException(status_code=404, detail="스킬을 찾을 수 없습니다.")
    status, liked, like_count = result
    if status == "conflict":
        raise HTTPException(
            status_code=409,
            detail="이미 동일 OS 계정으로 좋아요를 눌렀습니다.",
        )
    return {
        "skill_id": skill_id,
        "user_id": primary_user,
        "os_user": os_user,
        "liked": liked,
        "like_count": like_count,
    }


@router.get("/{skill_id}/comments")
def list_skill_comments(
    request: Request,
    skill_id: int,
    x_agent_user: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    db = _get_db(request)
    if not db.get_skill(skill_id):
        raise HTTPException(status_code=404, detail="스킬을 찾을 수 없습니다.")
    os_user = _clean_optional_identity(x_agent_user)
    is_admin = _is_admin(_get_settings(request), os_user)
    comments = db.list_comments(skill_id)
    total = 0
    for c in [*comments, *[r for c in comments for r in c["replies"]]]:
        mine = SkillDB._same_identity(c.pop("os_user"), os_user)
        c["can_delete"] = (mine or is_admin) and not c["deleted"]
        c["mine"] = mine
        total += 0 if c["deleted"] else 1
    return {"skill_id": skill_id, "total": total, "comments": comments}


@router.post("/{skill_id}/comments", status_code=201)
def create_skill_comment(
    request: Request,
    skill_id: int,
    payload: CommentRequest,
    x_agent_user: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    os_user = _comment_identity(x_agent_user)
    content = payload.content.strip()
    if not content:
        raise HTTPException(status_code=400, detail="댓글 내용을 입력해 주세요.")
    limiter = _get_limiter(request)
    ok, retry = limiter.check_and_record(
        f"comment:{os_user.lower()}", limit=COMMENT_RATE_LIMIT_PER_MIN, window_sec=60
    )
    if not ok:
        raise HTTPException(
            status_code=429,
            detail=f"댓글 작성이 너무 빠릅니다. {retry}초 후 다시 시도해 주세요.",
            headers={"Retry-After": str(retry)},
        )
    db = _get_db(request)
    result = db.add_comment(
        skill_id,
        content,
        author=os_user,
        os_user=os_user,
        parent_id=payload.parent_id,
    )
    if result is None:
        raise HTTPException(status_code=404, detail="스킬 또는 원 댓글을 찾을 수 없습니다.")
    c = result["comment"]
    return {
        "id": c["id"],
        "parent_id": c["parent_id"],
        "author": c["author"],
        "content": c["content"],
        "created_at": c["created_at"],
        "notified": result["notified"],
    }


@router.delete("/{skill_id}/comments/{comment_id}")
def delete_skill_comment(
    request: Request,
    skill_id: int,
    comment_id: int,
    x_agent_user: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    os_user = _comment_identity(x_agent_user)
    db = _get_db(request)
    c = db.get_comment(comment_id)
    if not c or c["skill_id"] != skill_id or c["deleted"]:
        raise HTTPException(status_code=404, detail="댓글을 찾을 수 없습니다.")
    mine = SkillDB._same_identity(c["os_user"], os_user)
    if not mine and not _is_admin(_get_settings(request), os_user):
        raise HTTPException(status_code=403, detail="본인이 작성한 댓글만 삭제할 수 있습니다.")
    db.delete_comment(comment_id)
    return {"deleted": True, "id": comment_id}


@router.post("/extract")
async def extract_skill_from_chat(
    request: Request,
    payload: ExtractRequest,
    x_agent_user: Optional[str] = Header(default=None),
    x_knox_id: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    if not payload.messages:
        raise HTTPException(status_code=400, detail="추출할 대화 내용이 비어 있습니다.")

    author = (x_agent_user or payload.user_id or "anonymous").strip()
    user_title = (payload.title or "").strip()
    locked_category = normalize_category(payload.category or "Default")
    user_purpose = (payload.purpose or "").strip()

    # Build a bounded transcript (trim verbose tool outputs so long chats never timeout/overflow)
    transcript_lines: List[str] = []
    for msg in payload.messages:
        role = str(msg.get("role", "user")).strip().lower()
        content = msg.get("content") or ""
        if not isinstance(content, str) or not content.strip():
            continue
        text = content.strip()
        if role == "tool":
            tool_name = str(msg.get("name") or "tool")
            if len(text) > 600:
                text = text[:600] + "\n... [truncated]"
            transcript_lines.append(f"[TOOL:{tool_name}]\n{text}")
        else:
            if len(text) > 4000:
                text = text[:4000] + "\n... [truncated]"
            transcript_lines.append(f"[{role.upper()}]\n{text}")

    joined = "\n\n".join(transcript_lines)
    if len(joined) > 24000:
        joined = "... [이전 대화 일부 생략]\n\n" + joined[-24000:]
    transcript = mask_sensitive_paths(joined)

    system_prompt = EXTRACT_PROMPT_PATH.read_text(encoding="utf-8")
    # Same writing standard as chat Skill화: append the server `skill-authoring` guide when present
    guide = read_default_skill(_get_settings(request).default_skills_dir, SKILL_AUTHORING_SLUG) or {}
    if guide.get("content_md"):
        system_prompt += "\n\n# 작성 기준 (skill-authoring 가이드)\n" + parse_frontmatter(guide["content_md"])[1]
    llm = _get_llm(request)

    meta_hints: List[str] = []
    if user_title:
        meta_hints.append(f"- 지정된 Skill 제목: {user_title}")
    if locked_category != "Default":
        meta_hints.append(f"- 대상 Tech / 카테고리: {locked_category}")
    else:
        meta_hints.append(
            "- 대상 Tech / 카테고리: 대화에 특정 공정 노드/Tech명이 있으면 frontmatter의 `category:`에 그 Tech명을 정확히 기입하고, 공통 절차라면 `Default`로 기입하세요."
        )
    if user_purpose:
        meta_hints.append(f"- Skill화 취지 및 핵심 목표: {user_purpose}")
    hint_block = "\n".join(meta_hints)

    try:
        llm_msg = await llm.chat_completion(
            messages=[
                {"role": "system", "content": system_prompt},
                {
                    "role": "user",
                    "content": (
                        "아래 사용자 지정 정보와 대화 내용을 참고하여 재사용 가능한 표준 SKILL.md로 정제해 주세요.\n\n"
                        f"## 사용자 지정 정보\n{hint_block}\n\n"
                        f"## 대화 내용\n{transcript}"
                    ),
                },
            ],
            temperature=0.2,
            model_id=payload.model or None,
            extra_headers=_llm_extra_headers(llm, x_knox_id),
        )
        raw_md = (llm_msg.get("content") or "").strip()
        raw_md = re.sub(r"^```(?:markdown|md)?\s*\n", "", raw_md)
        raw_md = re.sub(r"\n```\s*$", "", raw_md)
    except LLMClientError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    raw_md = mask_sensitive_paths(raw_md)
    meta, body = parse_frontmatter(raw_md)
    title = user_title or meta.get("title") or "추출된 작업 스킬"
    slug = slugify(meta.get("name") or title)
    description = meta.get("description") or user_purpose[:160] or "대화에서 추출된 재사용 작업 절차"
    category = locked_category if locked_category != "Default" else normalize_category(meta.get("category") or "Default")
    tags = meta.get("tags") or []
    if category != "Default" and not any(t.lower() == category.lower() for t in tags):
        tags = [category] + list(tags)
    domain = normalize_domain(payload.domain or meta.get("domain"))
    full_md = build_skill_md(
        slug=slug,
        title=title,
        description=description,
        category=category,
        tags=tags,
        author=author,
        body=body if meta else raw_md,
        version=meta.get("version") or "1.0",
        domain=domain,
    )
    return {
        "slug": slug,
        "title": title,
        "description": description,
        "category": category,
        "domain": domain,
        "tags": tags,
        "author": author,
        "content_md": full_md,
    }


@router.post("/parse-md")
async def parse_uploaded_markdown(
    request: Request,
    payload: ParseMdRequest,
    x_knox_id: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    """Parse dropped .md file; auto-fill missing frontmatter via LLM or fallback."""
    settings = _get_settings(request)
    if len(payload.content_md.encode("utf-8")) > settings.skill_content_max_bytes:
        raise HTTPException(
            status_code=413,
            detail=f"마크다운 파일 크기가 제한({_format_mb(settings.skill_content_max_bytes)})을 초과했습니다.",
        )
    cleaned_md = mask_sensitive_paths(payload.content_md)
    meta, body = parse_frontmatter(cleaned_md)
    stem = Path(payload.filename).stem

    title = meta.get("title") or ""
    description = meta.get("description") or ""
    tags = meta.get("tags") or []
    slug = slugify(meta.get("name") or stem)

    if not title or not description:
        llm = _get_llm(request)
        try:
            llm_msg = await llm.chat_completion(
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "주어진 Markdown 문서를 보고 YAML frontmatter 형식(--- ... ---)으로 "
                            "name, title, description, tags 만 간결하게 출력하세요."
                        ),
                    },
                    {"role": "user", "content": cleaned_md[:4000]},
                ],
                temperature=0.1,
                extra_headers=_llm_extra_headers(llm, x_knox_id),
            )
            gen_meta, _ = parse_frontmatter((llm_msg.get("content") or "").strip())
            title = title or gen_meta.get("title") or ""
            description = description or gen_meta.get("description") or ""
            tags = tags or gen_meta.get("tags") or []
            if not meta.get("name") and gen_meta.get("name"):
                slug = slugify(gen_meta["name"])
        except LLMClientError:
            pass

    if not title:
        heading = re.search(r"^#\s+(.+)$", body, flags=re.MULTILINE)
        title = heading.group(1).strip() if heading else stem.replace("-", " ").replace("_", " ").title()
    if not description:
        first_para = next(
            (ln.strip() for ln in body.splitlines() if ln.strip() and not ln.strip().startswith("#")),
            f"{title} 작업 가이드",
        )
        description = first_para[:160]

    return {
        "slug": slug,
        "title": title,
        "description": description,
        "category": normalize_category(meta.get("category") or "Default"),
        "domain": normalize_domain(meta.get("domain")),
        "version": normalize_version(meta.get("version") or "1.0"),
        "co_authors": normalize_co_authors(meta.get("co_authors")),
        "tags": tags,
        "content_md": cleaned_md,
        "files": [],
    }


@router.post("/parse-zip")
async def parse_uploaded_zip(
    request: Request,
    x_filename: Optional[str] = Header(default=None),
    x_knox_id: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    """Parse an uploaded .zip skill package (SKILL.md + example code/scripts) without python-multipart."""
    settings = _get_settings(request)

    cl_header = request.headers.get("content-length")
    if cl_header:
        try:
            if int(cl_header) > settings.skill_zip_max_bytes:
                raise HTTPException(
                    status_code=413,
                    detail=f"ZIP 파일 크기가 최대 제한({_format_mb(settings.skill_zip_max_bytes)})을 초과했습니다.",
                )
        except ValueError:
            pass

    raw_zip = await request.body()
    if not raw_zip:
        raise HTTPException(status_code=400, detail="업로드된 ZIP 파일이 비어 있습니다.")
    if len(raw_zip) > settings.skill_zip_max_bytes:
        raise HTTPException(
            status_code=413,
            detail=f"ZIP 파일 크기가 최대 제한({_format_mb(settings.skill_zip_max_bytes)})을 초과했습니다.",
        )

    filename = urllib.parse.unquote(x_filename or "skill.zip")
    zip_stem = Path(filename).stem

    try:
        zf = zipfile.ZipFile(io.BytesIO(raw_zip), "r")
    except zipfile.BadZipFile as exc:
        raise HTTPException(status_code=400, detail="유효한 ZIP 압축 파일이 아닙니다.") from exc

    with zf:
        raw_entries: List[Tuple[str, zipfile.ZipInfo]] = []
        for info in zf.infolist():
            if info.is_dir():
                continue
            # Reject symlinks inside ZIP (Unix mode 0120000)
            unix_mode = (info.external_attr >> 16) & 0o170000
            if unix_mode == 0o120000:
                raise HTTPException(
                    status_code=400,
                    detail=f"보안상 심볼릭 링크({info.filename})가 포함된 ZIP은 업로드할 수 없습니다.",
                )
            if _is_ignored_zip_entry(info.filename):
                continue
            norm = _normalize_rel_path(info.filename)
            raw_entries.append((norm, info))

        if not raw_entries:
            raise HTTPException(status_code=400, detail="ZIP 안에 유효한 파일이 없습니다.")

        # Strip single common top-level wrapper folder (e.g. my-skill/SKILL.md -> SKILL.md)
        root_hint = ""
        first_parts = [p.split("/", 1) for p, _ in raw_entries]
        if all(len(parts) == 2 for parts in first_parts):
            common_root = first_parts[0][0]
            if all(parts[0] == common_root for parts in first_parts):
                root_hint = common_root
                raw_entries = [(parts[1], info) for parts, (_, info) in zip(first_parts, raw_entries)]

        # Enforce file count limit (main SKILL.md + up to skill_zip_max_files companions)
        if len(raw_entries) > settings.skill_zip_max_files + 1:
            raise HTTPException(
                status_code=400,
                detail=f"ZIP 내 파일 수가 최대 제한({settings.skill_zip_max_files}개 + SKILL.md)을 초과했습니다.",
            )

        # Read entries with strict decompressed size checks (ZIP bomb defense)
        extracted: Dict[str, bytes] = {}
        seen_lower: set = set()
        total_uncompressed = 0

        for rel_path, info in raw_entries:
            if rel_path.lower() in seen_lower:
                raise HTTPException(status_code=400, detail=f"ZIP 내 중복 경로가 있습니다: {rel_path}")
            seen_lower.add(rel_path.lower())

            with zf.open(info, "r") as fp:
                chunk = fp.read(settings.skill_zip_max_file_bytes + 1)
            if len(chunk) > settings.skill_zip_max_file_bytes:
                raise HTTPException(
                    status_code=413,
                    detail=f"ZIP 내 파일 '{rel_path}' 크기가 단일 파일 제한({_format_mb(settings.skill_zip_max_file_bytes)})을 초과했습니다.",
                )
            total_uncompressed += len(chunk)
            if total_uncompressed > settings.skill_zip_max_uncompressed_bytes:
                raise HTTPException(
                    status_code=413,
                    detail=f"ZIP 압축 해제 총 용량이 제한({_format_mb(settings.skill_zip_max_uncompressed_bytes)})을 초과했습니다.",
                )
            extracted[rel_path] = chunk

    # Locate main SKILL.md at root (case-insensitive), or single root .md fallback
    main_key = next((p for p in extracted if p.lower() == "skill.md"), None)
    if main_key is None:
        root_mds = [p for p in extracted if "/" not in p and p.lower().endswith(".md")]
        if len(root_mds) == 1:
            main_key = root_mds[0]
        else:
            raise HTTPException(
                status_code=400,
                detail="ZIP 패키지 루트에 SKILL.md(또는 단일 .md 파일)가 필요합니다.",
            )

    try:
        main_md_raw = extracted.pop(main_key).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise HTTPException(status_code=400, detail=f"{main_key} 파일은 UTF-8 텍스트여야 합니다.") from exc

    # Reuse parse_uploaded_markdown logic for frontmatter/LLM fill/masking
    parsed_md = await parse_uploaded_markdown(
        request,
        ParseMdRequest(filename=f"{root_hint or zip_stem}.md", content_md=main_md_raw),
        x_knox_id=x_knox_id,
    )

    companion_files: List[Dict[str, Any]] = []
    total_companion_bytes = 0
    for rel_path in sorted(extracted.keys()):
        masked_bytes, is_text = _decode_and_mask_file(extracted[rel_path])
        total_companion_bytes += len(masked_bytes)
        companion_files.append(
            {
                "path": rel_path,
                "size": len(masked_bytes),
                "is_text": is_text,
                "content_b64": base64.b64encode(masked_bytes).decode("ascii"),
            }
        )

    parsed_md["files"] = companion_files
    parsed_md["total_bytes"] = len(parsed_md["content_md"].encode("utf-8")) + total_companion_bytes
    return parsed_md
