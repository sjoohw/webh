"""External agent bridge API (/api/ext).

Lets coding agents such as opencode / Hermes use DVCmate's know-how instead of the web chat:
the local Go agent runs as a stdio MCP server (`agent mcp`) and calls these endpoints.

Identity is the OS account only (X-Agent-User, filled in by the local agent from whoami), and the
account must have connected to the web UI at least once so its KNOX ID pair is registered.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel, Field

from server.agents_md import load_server_agents_md
from server.db import SkillDB, extract_query_terms, score_text_against_terms
from server.db import disabled_domains
from server.skill_domains import (
    allowed_domains,
    describe_detection,
    detect_query_domains,
    domain_allowed,
    server_skill_domain,
)
from server.default_skills import list_default_skills
from server.response_styles import get_response_style_prompt, should_suppress_default_skill_for_style
from server.routers.chat import SPICE_HARNESS_RULES, _execute_server_tool

router = APIRouter(prefix="/api/ext", tags=["external-agent"])

# Server-side tools an external agent may call through /api/ext/tool (read-only Skill Hub / default skills)
EXT_SERVER_TOOLS = {"load_skill", "search_skill_hub", "get_hub_skill", "get_hub_comments"}
FIND_SKILLS_LIMIT = 6
FIND_HUB_LIMIT = 4

NOT_REGISTERED_MSG = (
    "이 OS 계정({user})은 아직 DVCmate에 등록되지 않았습니다. "
    "브라우저로 DVCmate 웹 화면에 한 번 접속해 KNOX ID를 등록한 뒤 다시 시도하세요."
)


def knox_id_for_os_user(db: SkillDB, os_user: str) -> str:
    """Most recently used KNOX ID of this OS account ('' if it never used the web UI)."""
    u = (os_user or "").strip().lower()
    if not u:
        return ""
    with db.connect() as conn:
        r = conn.execute(
            "SELECT knox_id FROM access_identity_pairs WHERE lower(os_user) = ? AND knox_id != '' "
            "ORDER BY last_seen_at DESC LIMIT 1",
            (u,),
        ).fetchone()
    return str(r["knox_id"]).strip() if r else ""


def _require_user(request: Request, x_agent_user: Optional[str]) -> Tuple[str, str]:
    os_user = (x_agent_user or "").strip()
    if not os_user:
        raise HTTPException(status_code=401, detail="X-Agent-User(OS 계정) 헤더가 필요합니다.")
    knox = knox_id_for_os_user(request.app.state.db, os_user)
    if not knox:
        raise HTTPException(status_code=403, detail=NOT_REGISTERED_MSG.format(user=os_user))
    return os_user, knox


def _skill_meta(sk: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "slug": sk["slug"],
        "title": sk.get("title") or sk["slug"],
        "description": sk.get("description") or "",
        "category": sk.get("category") or "Default",
        "domain": server_skill_domain(sk),
        "default_enabled": bool(sk.get("default_enabled", True)),
        "tags": sk.get("tags") or [],
        "files": [f["path"] for f in (sk.get("files") or []) if isinstance(f, dict) and f.get("path")],
    }


def _server_skills(settings: Any) -> List[Dict[str, Any]]:
    return [
        sk
        for sk in list_default_skills(settings.default_skills_dir)
        if domain_allowed(server_skill_domain(sk), []) and not should_suppress_default_skill_for_style(sk["slug"], "fluent")
    ]


def build_external_rules(settings: Any, os_user: str) -> str:
    """Same working rules the web chat gives its LLM, worded for an external agent's own tools."""
    lines = [
        "# DVCmate 작업 지침 (DVC: HSPICE · TEG · TCAD)",
        "당신은 DVCmate(사내 DVC 엔지니어링 Skill Hub)에 연결된 엔지니어링 에이전트입니다. "
        "다루는 Domain은 HSPICE 회로 시뮬레이션, TEG 레이아웃, TCAD 소자·공정 시뮬레이션, 그리고 Domain에 매이지 않는 공통 작업입니다.",
        f"- 사용자 OS 계정: {os_user}",
        "",
        "## 스킬 활용 (가장 중요)",
        "- 작업을 시작하기 전에 `find_skills(query=사용자 요청 요약)`로 관련 스킬을 찾으세요. "
        "관련이 있으면 `load_skill(slug)`로 본문을 읽고 그 절차를 따르세요. 부속 파일은 `load_skill(slug, path)`로 읽습니다.",
        "- 아래 '스킬 목록'에 있는 스킬이 요청과 관련 있으면 find_skills 없이 바로 load_skill 해도 됩니다.",
        "- 스킬 본문에 나오는 read_file / grep_file / list_dir / write_file / run_cmd 는 "
        "당신이 가진 파일 읽기·검색·목록·쓰기·쉘 실행 도구로 바꿔서 수행하세요.",
        "- 사용자가 Skill Hub 탐색을 요청하면 `search_skill_hub`, `get_hub_skill`로 정확한 ID·제목·작성자·좋아요 수를 안내하고, "
        "설치를 원하면 `install_hub_skill(skill_id)`로 사용자 PC에 설치하세요. 댓글은 `get_hub_comments`/`post_hub_comment`.",
        "",
        "## 작업 방식",
        "- 대용량 로그·결과 파일(.lis, .log, .out, .csv, .gds 덤프 등)은 통째로 읽지 말고 검색(grep)으로 위치를 찾은 뒤 필요한 구간만 읽으세요.",
        "- 서로 독립적인 파일 읽기나 시뮬레이션 제출은 한 번에 병렬로 처리하세요.",
        "- 그래프·플롯은 작업 경로 안에 .png(또는 .svg)로 저장하고 경로를 알려 주세요.",
        "- 여러 선택지나 누락된 작업 조건(SPICE라면 노드명·Version·코너·측정항목, TEG라면 DUT·pad 규칙, TCAD라면 구조·mesh·물리 모델 등)이 있으면 사용자에게 짧게 확인하세요.",
        "- 3단계 이상의 복합 작업은 단계별 계획을 먼저 세우고 진행 상황을 갱신하세요.",
        "",
        "아래 하네스는 HSPICE(SPICE) 시뮬레이션 작업에만 적용합니다. TEG·TCAD·공통 작업에는 적용하지 마세요.",
        *SPICE_HARNESS_RULES,
    ]
    rpm = int(getattr(settings, "llm_rate_limit_rpm", 0) or 0)
    if rpm > 0:
        lines.append(f"\n## API 호출 한도 및 대량 Job 제출 원칙 (사내 LLM 분당 {rpm}회 기준)")
        lines.append(
            "- 수십~수백 개의 시뮬레이션 Job을 제출하거나 상태를 확인할 때는 Job마다 따로 호출하지 말고, "
            "셸/파이썬 스크립트·배열 Job(`bsub -J \"sim[1-N]\"`)·일괄 상태 조회(`bjobs`/`jjobs`)로 묶어 호출 횟수를 줄이세요."
        )
    server_agents = load_server_agents_md(getattr(settings, "server_agents_md_path", None))
    if server_agents:
        lines.append("\n## 팀 공용 상시 지침 (Server AGENTS.md)")
        lines.append(server_agents)
    style_prompt = get_response_style_prompt("fluent", default_skills_dir=settings.default_skills_dir)
    if style_prompt:
        lines.append("\n" + style_prompt)
    return "\n".join(lines)


@router.get("/bundle")
def ext_bundle(request: Request, x_agent_user: Optional[str] = Header(default=None)) -> Dict[str, Any]:
    """Everything the local bridge needs at start-up: rules, server skill index, MCP servers to proxy."""
    os_user, knox = _require_user(request, x_agent_user)
    settings = request.app.state.settings
    return {
        "os_user": os_user,
        "knox_id": knox,
        "disabled_domains": sorted(disabled_domains()),
        "rules_md": build_external_rules(settings, os_user),
        "skills": [_skill_meta(sk) for sk in _server_skills(settings)],
        "mcp_servers": list(getattr(settings, "local_mcp_servers", []) or []),
    }


class LocalSkillIn(BaseModel):
    slug: Optional[str] = ""
    title: Optional[str] = ""
    description: Optional[str] = ""
    tags: Optional[List[str]] = None  # the Go agent sends null when a skill has no tags
    domain: Optional[str] = ""


class FindSkillsRequest(BaseModel):
    query: str = ""
    local_skills: Optional[List[LocalSkillIn]] = None  # null when the PC has no local skills


@router.post("/find_skills")
def ext_find_skills(
    request: Request, payload: FindSkillsRequest, x_agent_user: Optional[str] = Header(default=None)
) -> Dict[str, Any]:
    """Skill auto-routing for one request: server (Default + Tech) and local skills ranked by relevance,
    plus Skill Hub recommendations — the same matching the web chat runs before each turn."""
    _require_user(request, x_agent_user)
    settings = request.app.state.settings
    db: SkillDB = request.app.state.db
    query = (payload.query or "").strip()[:2000]
    terms = extract_query_terms(query, max_terms=12)
    if not terms:
        return {"query": query, "skills": [], "hub": [], "hint": "검색어에서 키워드를 찾지 못했습니다. 핵심 단어로 다시 호출하세요."}

    # Domain-first: guess the request's Domain and keep only that Domain's skills + 공통
    detected, hits = detect_query_domains(query)
    local_slugs = {(s.slug or "").strip() for s in (payload.local_skills or []) if (s.slug or "").strip()}
    scored: List[Tuple[float, Dict[str, Any]]] = []
    for s in payload.local_skills or []:
        slug = (s.slug or "").strip()
        if not slug:
            continue
        if not domain_allowed(s.domain, detected):
            continue
        title, desc = s.title or slug, s.description or ""
        sc, _ = score_text_against_terms(terms, title=title, description=desc, category="", tags=s.tags or [])
        if sc > 0:
            scored.append((sc + 0.5, {"slug": slug, "title": title, "description": desc, "source": "local"}))
    for sk in _server_skills(settings):
        if sk["slug"] in local_slugs:
            continue
        if not domain_allowed(server_skill_domain(sk), detected):
            continue
        sc, _ = score_text_against_terms(
            terms,
            title=sk.get("title") or sk["slug"],
            description=sk.get("description") or "",
            category=sk.get("category") or "",
            tags=sk.get("tags") or [],
        )
        if sc > 0:
            meta = _skill_meta(sk)
            meta["source"] = "server"
            scored.append((sc, meta))
    scored.sort(key=lambda t: -t[0])
    skills = [m for _, m in scored[:FIND_SKILLS_LIMIT]]

    try:
        hub = db.recommend_skills(
            query,
            limit=FIND_HUB_LIMIT,
            exclude_slugs={m["slug"].lower() for m in skills},
            domains=allowed_domains(detected),
        )
    except Exception:
        hub = []
    hub_out = [
        {
            "skill_id": r["id"],
            "slug": r["slug"],
            "title": r["title"],
            "domain": r.get("domain", "hspice"),
            "description": r["description"],
            "like_count": r.get("like_count", 0),
            "use_count": r.get("use_count", 0),
        }
        for r in hub
    ]
    return {
        "query": query,
        "domains": detected,
        "domain_note": (
            f"{describe_detection(detected, hits)} Domain으로 추정해 이 Domain과 공통 스킬만 골랐습니다."
            if detected
            else "Domain을 특정할 키워드가 없어 전체 Domain에서 골랐습니다."
        ),
        "skills": skills,
        "hub": hub_out,
        "hint": "skills는 load_skill(slug)로, hub는 get_hub_skill(skill_id)로 읽으세요. 관련이 약하면 무시해도 됩니다.",
    }


class ExtToolRequest(BaseModel):
    name: str
    args: Dict[str, Any] = Field(default_factory=dict)


@router.post("/tool")
def ext_tool(
    request: Request, payload: ExtToolRequest, x_agent_user: Optional[str] = Header(default=None)
) -> Dict[str, Any]:
    _require_user(request, x_agent_user)
    if payload.name not in EXT_SERVER_TOOLS:
        raise HTTPException(status_code=400, detail=f"지원하지 않는 도구입니다: {payload.name}")
    raw = _execute_server_tool(
        request.app.state.db, request.app.state.settings, payload.name, payload.args, channel="ext"
    )
    try:
        return {"result": json.loads(raw)}
    except (TypeError, ValueError):
        return {"result": raw}
