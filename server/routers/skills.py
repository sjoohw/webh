"""Skill Hub CRUD, Top 5, Tags, Like Toggle, Conversation Extraction, and MD Parsing."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Header, HTTPException, Query, Request
from pydantic import BaseModel, Field

from server.db import SkillDB, slugify
from server.llm import LLMClient, LLMClientError

router = APIRouter(prefix="/api/skills", tags=["skills"])

EXTRACT_PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "extract_skill.txt"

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


def mask_sensitive_paths(text: str) -> str:
    """Mask personal home/user paths, internal RFC1918 IPs, and inline secrets."""
    masked = re.sub(r"/(?:user|home)/[a-zA-Z0-9._-]+", "<WORKSPACE_PATH>", text)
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
        if key == "tags":
            if val.startswith("[") and val.endswith("]"):
                inner = val[1:-1]
                meta["tags"] = [
                    t.strip().strip("'\"") for t in inner.split(",") if t.strip().strip("'\"")
                ]
            else:
                meta["tags"] = [t.strip() for t in val.split(",") if t.strip()]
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
    version: str = "1.0",
) -> str:
    tags_str = ", ".join(_yaml_scalar(t) for t in tags if t.strip())
    body_clean = body.strip()
    return (
        "---\n"
        f"name: {_yaml_scalar(slug)}\n"
        f"title: {_yaml_scalar(title)}\n"
        f"description: {_yaml_scalar(description)}\n"
        f"tags: [{tags_str}]\n"
        f"author: {_yaml_scalar(author)}\n"
        f"version: {_yaml_scalar(version)}\n"
        "---\n\n"
        f"{body_clean}\n"
    )


class SkillCreateRequest(BaseModel):
    slug: Optional[str] = None
    title: str = Field(..., min_length=1, max_length=200)
    description: str = Field(..., min_length=1, max_length=1000)
    content_md: str = Field(..., min_length=1)
    tags: List[str] = Field(default_factory=list)
    author: Optional[str] = None


class LikeRequest(BaseModel):
    user_id: Optional[str] = None


class ExtractRequest(BaseModel):
    messages: List[Dict[str, Any]] = Field(default_factory=list)
    user_id: Optional[str] = None


class ParseMdRequest(BaseModel):
    filename: str = "uploaded-skill.md"
    content_md: str = Field(..., min_length=1)


def _get_db(request: Request) -> SkillDB:
    return request.app.state.db


def _get_llm(request: Request) -> LLMClient:
    return request.app.state.llm


def _resolve_user(
    header_user: Optional[str],
    body_user: Optional[str] = None,
    knox_id: Optional[str] = None,
) -> str:
    h = (header_user or "").strip()
    b = (body_user or "").strip()
    k = (knox_id or "").strip()
    if h and b and h != b:
        raise HTTPException(
            status_code=400,
            detail="접속 계정명과 요청 사용자 정보가 일치하지 않습니다.",
        )
    user = h or b or k
    if not user:
        raise HTTPException(
            status_code=400,
            detail="사용자 식별 정보(OS 계정명 또는 KNOX ID)가 확인되지 않았습니다. 설정에서 KNOX ID를 입력하거나 로컬 에이전트를 연결해 주세요.",
        )
    if not _USER_ID_RE.match(user):
        raise HTTPException(
            status_code=400,
            detail="유효하지 않은 계정명/KNOX ID 형식입니다.",
        )
    return user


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
    sort: str = Query(default="recent"),
    limit: int = Query(default=50, ge=1, le=200),
    x_agent_user: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    sort_mode = "popular" if sort == "popular" else "recent"
    db = _get_db(request)
    items = db.list_skills(query=q, tag=tag, sort=sort_mode, limit=limit, user_id=x_agent_user)
    return {"items": items, "count": len(items)}


@router.get("/top5")
def get_top5_skills(
    request: Request,
    x_agent_user: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    db = _get_db(request)
    items = db.get_top5(user_id=x_agent_user)
    return {"items": items}


@router.get("/tags")
def get_popular_tags(
    request: Request,
    limit: int = Query(default=20, ge=1, le=50),
) -> Dict[str, Any]:
    db = _get_db(request)
    return {"items": db.list_popular_tags(limit=limit)}


@router.post("", status_code=201)
def create_skill(
    request: Request,
    payload: SkillCreateRequest,
    x_agent_user: Optional[str] = Header(default=None),
    x_knox_id: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    author = _resolve_user(x_agent_user, payload.author, x_knox_id)
    db = _get_db(request)

    meta, body = parse_frontmatter(payload.content_md)
    slug = slugify(payload.slug or meta.get("name") or payload.title)
    tags = payload.tags or meta.get("tags") or []
    masked_body = mask_sensitive_paths(body if meta else payload.content_md)
    full_md = build_skill_md(
        slug=slug,
        title=payload.title.strip(),
        description=payload.description.strip(),
        tags=tags,
        author=author,
        body=masked_body,
        version=meta.get("version") or "1.0",
    )

    created = db.create_skill(
        slug=slug,
        title=payload.title.strip(),
        description=payload.description.strip(),
        content_md=full_md,
        tags=tags,
        author=author,
    )
    return created


@router.get("/{skill_id}")
def get_skill(
    request: Request,
    skill_id: int,
    x_agent_user: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    db = _get_db(request)
    item = db.get_skill(skill_id, user_id=x_agent_user)
    if not item:
        raise HTTPException(status_code=404, detail="스킬을 찾을 수 없습니다.")
    return item


@router.post("/{skill_id}/like")
def toggle_like(
    request: Request,
    skill_id: int,
    payload: Optional[LikeRequest] = None,
    x_agent_user: Optional[str] = Header(default=None),
    x_knox_id: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    user_id = _resolve_user(x_agent_user, payload.user_id if payload else None, x_knox_id)
    db = _get_db(request)
    result = db.toggle_like(skill_id, user_id)
    if result is None:
        raise HTTPException(status_code=404, detail="스킬을 찾을 수 없습니다.")
    liked, like_count = result
    return {
        "skill_id": skill_id,
        "user_id": user_id,
        "liked": liked,
        "like_count": like_count,
    }


@router.post("/extract")
async def extract_skill_from_chat(
    request: Request,
    payload: ExtractRequest,
    x_agent_user: Optional[str] = Header(default=None),
    x_knox_id: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    if not payload.messages:
        raise HTTPException(status_code=400, detail="추출할 대화 내용이 비어 있습니다.")

    author = (x_agent_user or payload.user_id or x_knox_id or "anonymous").strip()
    transcript_lines: List[str] = []
    for msg in payload.messages:
        role = msg.get("role", "user")
        content = msg.get("content") or ""
        if isinstance(content, str) and content.strip():
            transcript_lines.append(f"[{role.upper()}]\n{content.strip()}")
    transcript = mask_sensitive_paths("\n\n".join(transcript_lines))

    system_prompt = EXTRACT_PROMPT_PATH.read_text(encoding="utf-8")
    llm = _get_llm(request)

    try:
        llm_msg = await llm.chat_completion(
            messages=[
                {"role": "system", "content": system_prompt},
                {
                    "role": "user",
                    "content": f"아래 대화를 표준 SKILL.md로 정제해 주세요.\n\n{transcript}",
                },
            ],
            temperature=0.2,
            extra_headers=_llm_extra_headers(llm, x_knox_id),
        )
        raw_md = (llm_msg.get("content") or "").strip()
        raw_md = re.sub(r"^```(?:markdown|md)?\s*\n", "", raw_md)
        raw_md = re.sub(r"\n```\s*$", "", raw_md)
    except LLMClientError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    raw_md = mask_sensitive_paths(raw_md)
    meta, body = parse_frontmatter(raw_md)
    title = meta.get("title") or "추출된 작업 스킬"
    slug = slugify(meta.get("name") or title)
    description = meta.get("description") or "대화에서 추출된 재사용 작업 절차"
    tags = meta.get("tags") or []
    full_md = build_skill_md(
        slug=slug,
        title=title,
        description=description,
        tags=tags,
        author=author,
        body=body if meta else raw_md,
        version=meta.get("version") or "1.0",
    )
    return {
        "slug": slug,
        "title": title,
        "description": description,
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
        "tags": tags,
        "content_md": cleaned_md,
    }
