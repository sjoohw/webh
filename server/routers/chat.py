"""Chat & 3-tier Tool Relay router (SSE streaming + Server tools + Local Harness tools)."""

from __future__ import annotations

import json
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from server.config import Settings
from server.db import SkillDB
from server.default_skills import list_default_skills, read_default_skill
from server.llm import LLMClient, LLMClientError

router = APIRouter(prefix="/api/chat", tags=["chat"])

SERVER_TOOL_NAMES = {"search_skill_hub", "get_hub_skill"}
HYBRID_INSTALL_TOOL = "install_hub_skill"
LOCAL_TOOL_NAMES = {"read_file", "write_file", "list_dir", "run_cmd", "load_skill", HYBRID_INSTALL_TOOL}

TOOL_DEFINITIONS: List[Dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "사용자 PC의 지정된 workspace_path 하위 파일 내용을 읽습니다.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "workspace_path 기준 상대 경로 (예: sim/test.sp)",
                    }
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "사용자 PC의 지정된 workspace_path 하위에 파일을 생성하거나 수정합니다.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "workspace_path 기준 상대 경로"},
                    "content": {"type": "string", "description": "저장할 전체 파일 내용"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_dir",
            "description": "사용자 PC의 workspace_path 하위 디렉토리 파일 목록을 조회합니다.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "상대 경로 (비우면 workspace_path 루트)",
                    }
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_cmd",
            "description": "사용자 PC의 workspace_path에서 로그인 쉘 명령을 실행합니다.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "실행할 쉘 명령어"},
                    "timeout_sec": {
                        "type": "integer",
                        "description": "최대 실행 시간(초), 기본 60초",
                    },
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "load_skill",
            "description": "사용자 PC 로컬에 설치된 스킬의 전체 SKILL.md 본문 또는 부속 파일(예제 코드/스크립트)을 불러옵니다. 시스템 프롬프트의 로컬 스킬 목록 중 현재 작업에 유용한 스킬이 있으면 먼저 호출하세요.",
            "parameters": {
                "type": "object",
                "properties": {
                    "slug": {"type": "string", "description": "로컬 스킬의 slug(name)"},
                    "path": {
                        "type": "string",
                        "description": "스킬 내 부속 파일 상대 경로 (예: examples/run.sp). 생략하면 SKILL.md 본문과 부속 파일 목록을 반환합니다.",
                    },
                },
                "required": ["slug"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_skill_hub",
            "description": "사내 공용 Skill Hub에서 키워드로 스킬을 검색합니다. 사용자가 Hub에 관련 스킬이 있는지 찾거나 추천을 요청할 때 호출하세요.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "검색 키워드"},
                    "sort": {
                        "type": "string",
                        "enum": ["popular", "recent"],
                        "description": "정렬 기준 (popular: 좋아요순, recent: 최신순)",
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_hub_skill",
            "description": "사내 공용 Skill Hub의 특정 스킬(skill_id) 상세 본문(SKILL.md)을 조회합니다.",
            "parameters": {
                "type": "object",
                "properties": {
                    "skill_id": {"type": "integer", "description": "Skill Hub의 스킬 ID"}
                },
                "required": ["skill_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": HYBRID_INSTALL_TOOL,
            "description": "사내 공용 Skill Hub의 특정 스킬(skill_id)을 사용자 PC의 로컬 스킬(~/.agent-harness/skills/)에 즉시 설치합니다. 사용자가 Hub 스킬 설치를 원할 때 호출하세요.",
            "parameters": {
                "type": "object",
                "properties": {
                    "skill_id": {"type": "integer", "description": "설치할 Skill Hub 스킬 ID"}
                },
                "required": ["skill_id"],
            },
        },
    },
]


class LocalSkillMeta(BaseModel):
    slug: str
    title: str = ""
    description: str = ""
    files: List[str] = Field(default_factory=list)


class ExplicitSkillPayload(BaseModel):
    slug: str
    title: str = ""
    content_md: str


class MCPToolMeta(BaseModel):
    name: str
    description: str = ""
    input_schema: Dict[str, Any] = Field(default_factory=dict)
    server: str = ""


class ChatTurnRequest(BaseModel):
    messages: List[Dict[str, Any]] = Field(default_factory=list)
    workspace_path: str = ""
    user_id: str = ""
    knox_id: str = ""
    model: str = ""
    local_skills: List[LocalSkillMeta] = Field(default_factory=list)
    disabled_default_skills: List[str] = Field(default_factory=list)
    mcp_tools: List[MCPToolMeta] = Field(default_factory=list)
    explicit_skill: Optional[ExplicitSkillPayload] = None
    harness_connected: bool = False


def _resolve_active_default_skills(
    settings: Settings, payload: ChatTurnRequest
) -> List[Dict[str, Any]]:
    """Return server default skills enabled for this turn (all ON by default minus user-disabled & local overrides)."""
    disabled = {s.strip() for s in (payload.disabled_default_skills or []) if str(s).strip()}
    local_slugs = {sk.slug.strip() for sk in (payload.local_skills or []) if sk.slug.strip()}
    all_defaults = list_default_skills(settings.default_skills_dir)
    return [
        sk
        for sk in all_defaults
        if sk["slug"] not in disabled and sk["slug"] not in local_slugs
    ]


def _build_active_tools(
    payload: ChatTurnRequest, active_defaults: Optional[List[Dict[str, Any]]] = None
) -> List[Dict[str, Any]]:
    """Build OpenAI tool definitions: server tools + built-in local tools + dynamic local MCP tools."""
    if not payload.harness_connected:
        allowed = set(SERVER_TOOL_NAMES)
        if active_defaults:
            allowed.add("load_skill")
        return [t for t in TOOL_DEFINITIONS if t["function"]["name"] in allowed]

    tools: List[Dict[str, Any]] = list(TOOL_DEFINITIONS)
    seen_names = {t["function"]["name"] for t in tools}

    for mt in payload.mcp_tools:
        raw_name = (mt.name or "").strip()
        if not raw_name:
            continue
        exposed_name = raw_name if raw_name not in seen_names else f"mcp__{mt.server or 'local'}__{raw_name}"
        if exposed_name in seen_names:
            continue
        seen_names.add(exposed_name)
        schema = mt.input_schema if isinstance(mt.input_schema, dict) and mt.input_schema else {
            "type": "object",
            "properties": {},
        }
        if "type" not in schema:
            schema = {**schema, "type": "object"}
        desc = (mt.description or "").strip()
        if mt.server:
            desc = f"[MCP:{mt.server}] {desc}" if desc else f"[MCP:{mt.server}] {raw_name}"
        tools.append(
            {
                "type": "function",
                "function": {
                    "name": exposed_name,
                    "description": desc,
                    "parameters": schema,
                },
            }
        )
    return tools


def _user_llm_headers(llm: Any, knox_id: str) -> Optional[Dict[str, str]]:
    if hasattr(llm, "build_user_headers"):
        hdrs = llm.build_user_headers(knox_id)
        return hdrs or None
    return {"X-Knox-Id": knox_id} if knox_id else None


def _build_system_prompt(
    payload: ChatTurnRequest,
    knox_id: str = "",
    active_defaults: Optional[List[Dict[str, Any]]] = None,
) -> str:
    lines = [
        "당신은 DVC/SRAM2 HSPICE 및 사내 엔지니어링 워크플로우를 지원하는 LLM 에이전트입니다.",
        f"- 접속 사용자: {payload.user_id or knox_id or '미연결'}",
        f"- KNOX ID: {knox_id or '미설정'}",
        f"- 현재 작업 경로(Workspace): {payload.workspace_path or '미지정'}",
        "- 파일 읽기/쓰기 및 명령 실행은 반드시 로컬 툴(read_file, write_file, list_dir, run_cmd)을 통해 사용자 PC에서 수행합니다.",
        "- 사내 공용 Skill Hub 탐색 요청이 오면 search_skill_hub, get_hub_skill 툴을 사용해 정확한 ID·제목·작성자·좋아요 수를 안내하고, 사용자가 설치를 원하면 install_hub_skill(skill_id) 툴로 즉시 로컬에 설치해 주세요.",
    ]

    if active_defaults:
        lines.append("\n## 서버 기본 제공 스킬 (Progressive Disclosure · 기본 활성화)")
        lines.append(
            "아래 기본 스킬 중 현재 작업과 관련이 있으면 스스로 `load_skill(slug)` 툴을 호출해 본문을 읽고 절차를 따르세요:"
        )
        for sk in active_defaults:
            desc = sk.get("description") or sk.get("title") or sk["slug"]
            fpaths = [f["path"] for f in (sk.get("files") or []) if isinstance(f, dict) and f.get("path")]
            if fpaths:
                preview_files = ", ".join(fpaths[:6])
                more = f" 외 {len(fpaths) - 6}개" if len(fpaths) > 6 else ""
                lines.append(
                    f"- `{sk['slug']}`: {desc} (부속 파일: {preview_files}{more} — `load_skill(slug, path)`로 읽기 가능)"
                )
            else:
                lines.append(f"- `{sk['slug']}`: {desc}")

    if payload.local_skills:
        lines.append("\n## 사용자 PC에 설치된 로컬 스킬 목록 (Progressive Disclosure)")
        lines.append(
            "아래 스킬 중 현재 작업과 관련이 있으면 스스로 `load_skill(slug)` 툴을 호출해 본문을 읽고 절차를 따르세요:"
        )
        for sk in payload.local_skills:
            desc = sk.description or sk.title
            if sk.files:
                preview_files = ", ".join(sk.files[:6])
                more = f" 외 {len(sk.files) - 6}개" if len(sk.files) > 6 else ""
                lines.append(
                    f"- `{sk.slug}`: {desc} (부속 파일: {preview_files}{more} — `load_skill(slug, path)`로 읽기 가능)"
                )
            else:
                lines.append(f"- `{sk.slug}`: {desc}")

    if payload.mcp_tools:
        servers = sorted({t.server for t in payload.mcp_tools if t.server})
        srv_label = ", ".join(servers) if servers else "local"
        tool_names = [t.name for t in payload.mcp_tools]
        lines.append(f"\n## 연결된 로컬 MCP 툴 ({srv_label}, 총 {len(tool_names)}개)")
        lines.append(
            "- 제공된 MCP 툴은 사용자 본인 OS 계정으로 실행됩니다. PDK/ModelGuide 조회, 넷리스트 린트, HSPICE job 제출/결과 파싱 등에 적극 활용하세요."
        )
        if "get_managed_hspice_job" in tool_names:
            lines.append(
                "- HSPICE job 단순 상태 조회 시에는 부수효과가 없는 `get_managed_hspice_job(job_id)`를 사용하고, 자동 재제출(Retry)이 필요할 때만 `monitor_managed_hspice_job`을 호출하세요."
            )

    if payload.explicit_skill:
        lines.append(f"\n## 사용자가 명시적으로 호출한 스킬 (/{payload.explicit_skill.slug})")
        lines.append(payload.explicit_skill.content_md)

    return "\n".join(lines)


def _parse_tool_args(raw_args: Any) -> Dict[str, Any]:
    if isinstance(raw_args, dict):
        return raw_args
    try:
        parsed = json.loads(raw_args or "{}")
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, json.JSONDecodeError):
        return {}


def _execute_server_tool(
    db: SkillDB, settings: Settings, name: str, args: Dict[str, Any]
) -> str:
    if name == "load_skill":
        slug = str(args.get("slug", "")).strip()
        rel_path = str(args.get("path", "") or "").strip()
        res = read_default_skill(settings.default_skills_dir, slug, rel_path=rel_path)
        if not res:
            return json.dumps({"error": f"기본 스킬 '{slug}'을(를) 찾을 수 없습니다."}, ensure_ascii=False)
        return json.dumps(res, ensure_ascii=False)

    if name == "search_skill_hub":
        query = str(args.get("query", "")).strip()
        sort = str(args.get("sort", "popular"))
        items = db.list_skills(query=query, sort=sort, limit=10)
        summary = [
            {
                "id": it["id"],
                "slug": it["slug"],
                "title": it["title"],
                "description": it["description"],
                "tags": it["tags"],
                "author": it["author"],
                "like_count": it["like_count"],
            }
            for it in items
        ]
        return json.dumps({"count": len(summary), "skills": summary}, ensure_ascii=False)

    if name == "get_hub_skill":
        try:
            skill_id = int(args.get("skill_id"))
        except (TypeError, ValueError):
            return json.dumps({"error": "유효한 skill_id(정수)가 필요합니다."}, ensure_ascii=False)
        item = db.get_skill(skill_id)
        if not item:
            return json.dumps({"error": f"skill_id={skill_id} 스킬을 찾을 수 없습니다."}, ensure_ascii=False)
        return json.dumps(item, ensure_ascii=False)

    return json.dumps({"error": f"알 수 없는 서버 툴: {name}"}, ensure_ascii=False)


def _partition_tool_calls(
    db: SkillDB,
    tool_calls: List[Dict[str, Any]],
    default_skill_slugs: Optional[set] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Tuple[Dict[str, Any], str]]]:
    """Split LLM tool calls into server tools, local tools (including resolved hub installs), and immediate server errors."""
    server_calls: List[Dict[str, Any]] = []
    local_calls: List[Dict[str, Any]] = []
    immediate_errors: List[Tuple[Dict[str, Any], str]] = []
    default_slugs = default_skill_slugs or set()

    for tc in tool_calls:
        fn = tc.get("function") or {}
        fn_name = fn.get("name", "")
        if fn_name in SERVER_TOOL_NAMES:
            server_calls.append(tc)
        elif fn_name == "load_skill":
            parsed_args = _parse_tool_args(fn.get("arguments", "{}"))
            req_slug = str(parsed_args.get("slug", "")).strip()
            if req_slug and req_slug in default_slugs:
                server_calls.append(tc)
            else:
                local_calls.append(tc)
        elif fn_name == HYBRID_INSTALL_TOOL:
            parsed_args = _parse_tool_args(fn.get("arguments", "{}"))
            try:
                skill_id = int(parsed_args.get("skill_id"))
            except (TypeError, ValueError):
                immediate_errors.append(
                    (tc, json.dumps({"error": "유효한 skill_id(정수)가 필요합니다."}, ensure_ascii=False))
                )
                continue
            item = db.get_skill(skill_id, include_file_contents=True)
            if not item:
                immediate_errors.append(
                    (tc, json.dumps({"error": f"skill_id={skill_id} 스킬을 Hub에서 찾을 수 없습니다."}, ensure_ascii=False))
                )
                continue
            # Forward resolved skill payload (including companion files) to browser so harness saves via skill.save
            local_calls.append(
                {
                    "id": tc.get("id", ""),
                    "type": "function",
                    "function": {
                        "name": HYBRID_INSTALL_TOOL,
                        "arguments": json.dumps(
                            {
                                "skill_id": item["id"],
                                "slug": item["slug"],
                                "title": item["title"],
                                "content_md": item["content_md"],
                                "files": [
                                    {"path": f["path"], "content_b64": f["content_b64"]}
                                    for f in (item.get("files") or [])
                                    if "content_b64" in f
                                ],
                            },
                            ensure_ascii=False,
                        ),
                    },
                }
            )
        else:
            local_calls.append(tc)

    return server_calls, local_calls, immediate_errors


def _sse(event: str, data: Dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@router.post("/turn")
async def chat_turn(
    request: Request,
    payload: ChatTurnRequest,
    x_knox_id: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    """Run one LLM turn (non-streaming JSON); resolve server tools inline and return local tool calls for Browser Relay."""
    db: SkillDB = request.app.state.db
    llm: LLMClient = request.app.state.llm
    settings = request.app.state.settings

    knox_id = (payload.knox_id or x_knox_id or "").strip()
    extra_headers = _user_llm_headers(llm, knox_id)

    active_defaults = _resolve_active_default_skills(settings, payload)
    default_slugs = {sk["slug"] for sk in active_defaults}

    system_msg = {
        "role": "system",
        "content": _build_system_prompt(payload, knox_id, active_defaults=active_defaults),
    }
    working_messages: List[Dict[str, Any]] = [system_msg] + list(payload.messages)

    active_tools = _build_active_tools(payload, active_defaults=active_defaults)

    server_tool_logs: List[Dict[str, Any]] = []
    appended_messages: List[Dict[str, Any]] = []

    for _ in range(settings.max_server_tool_hops):
        try:
            assistant_msg = await llm.chat_completion(
                messages=working_messages,
                tools=active_tools,
                extra_headers=extra_headers,
                model_id=payload.model,
            )
        except LLMClientError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        tool_calls = assistant_msg.get("tool_calls") or []
        if not tool_calls:
            return {
                "status": "done",
                "assistant_message": assistant_msg,
                "appended_messages": appended_messages + [assistant_msg],
                "server_tool_logs": server_tool_logs,
            }

        server_calls, local_calls, immediate_errors = _partition_tool_calls(
            db, tool_calls, default_skill_slugs=default_slugs
        )

        working_messages.append(assistant_msg)
        appended_messages.append(assistant_msg)

        for tc, err_json in immediate_errors:
            fn_name = (tc.get("function") or {}).get("name", "")
            tool_msg = {
                "role": "tool",
                "tool_call_id": tc.get("id", ""),
                "name": fn_name,
                "content": err_json,
            }
            working_messages.append(tool_msg)
            appended_messages.append(tool_msg)
            server_tool_logs.append({"tool": fn_name, "arguments": {}, "result": err_json})

        for tc in server_calls:
            fn = tc.get("function") or {}
            fn_name = fn.get("name", "")
            parsed_args = _parse_tool_args(fn.get("arguments", "{}"))
            result_str = _execute_server_tool(db, settings, fn_name, parsed_args)
            tool_msg = {
                "role": "tool",
                "tool_call_id": tc.get("id", ""),
                "name": fn_name,
                "content": result_str,
            }
            working_messages.append(tool_msg)
            appended_messages.append(tool_msg)
            server_tool_logs.append(
                {
                    "tool": fn_name,
                    "arguments": parsed_args,
                    "result": result_str,
                }
            )

        if local_calls:
            return {
                "status": "tool_calls",
                "assistant_message": assistant_msg,
                "local_tool_calls": local_calls,
                "appended_messages": appended_messages,
                "server_tool_logs": server_tool_logs,
            }

    return {
        "status": "done",
        "assistant_message": {
            "role": "assistant",
            "content": "서버 툴 최대 호출 횟수에 도달했습니다. 질문을 더 구체적으로 입력해 주세요.",
        },
        "appended_messages": appended_messages,
        "server_tool_logs": server_tool_logs,
    }


@router.post("/stream")
async def chat_stream(
    request: Request,
    payload: ChatTurnRequest,
    x_knox_id: Optional[str] = Header(default=None),
) -> StreamingResponse:
    """Stream LLM tokens over SSE while resolving server tools inline and handing off local tools."""
    db: SkillDB = request.app.state.db
    llm: LLMClient = request.app.state.llm
    settings = request.app.state.settings

    knox_id = (payload.knox_id or x_knox_id or "").strip()
    extra_headers = _user_llm_headers(llm, knox_id)

    active_defaults = _resolve_active_default_skills(settings, payload)
    default_slugs = {sk["slug"] for sk in active_defaults}

    system_msg = {
        "role": "system",
        "content": _build_system_prompt(payload, knox_id, active_defaults=active_defaults),
    }
    working_messages: List[Dict[str, Any]] = [system_msg] + list(payload.messages)

    active_tools = _build_active_tools(payload, active_defaults=active_defaults)

    async def event_generator() -> AsyncIterator[str]:
        server_tool_logs: List[Dict[str, Any]] = []
        appended_messages: List[Dict[str, Any]] = []

        for _ in range(settings.max_server_tool_hops):
            yield _sse("status", {"stage": "thinking", "label": "사내 LLM 추론 중..."})

            assistant_msg: Optional[Dict[str, Any]] = None
            try:
                if hasattr(llm, "chat_completion_stream"):
                    async for ev in llm.chat_completion_stream(
                        messages=working_messages,
                        tools=active_tools,
                        extra_headers=extra_headers,
                        model_id=payload.model,
                    ):
                        if ev.get("type") == "delta":
                            yield _sse("delta", {"content": ev.get("content", "")})
                        elif ev.get("type") == "message":
                            assistant_msg = ev.get("message") or {}
                else:
                    assistant_msg = await llm.chat_completion(
                        messages=working_messages,
                        tools=active_tools,
                        extra_headers=extra_headers,
                        model_id=payload.model,
                    )
                    if assistant_msg.get("content"):
                        yield _sse("delta", {"content": assistant_msg["content"]})
            except LLMClientError as exc:
                yield _sse("error", {"detail": str(exc)})
                return

            assistant_msg = assistant_msg or {"role": "assistant", "content": ""}
            tool_calls = assistant_msg.get("tool_calls") or []
            if not tool_calls:
                yield _sse(
                    "done",
                    {
                        "assistant_message": assistant_msg,
                        "appended_messages": appended_messages + [assistant_msg],
                        "server_tool_logs": server_tool_logs,
                    },
                )
                return

            server_calls, local_calls, immediate_errors = _partition_tool_calls(
            db, tool_calls, default_skill_slugs=default_slugs
        )
            working_messages.append(assistant_msg)
            appended_messages.append(assistant_msg)

            for tc, err_json in immediate_errors:
                fn_name = (tc.get("function") or {}).get("name", "")
                tool_msg = {
                    "role": "tool",
                    "tool_call_id": tc.get("id", ""),
                    "name": fn_name,
                    "content": err_json,
                }
                working_messages.append(tool_msg)
                appended_messages.append(tool_msg)
                log_entry = {"tool": fn_name, "arguments": {}, "result": err_json}
                server_tool_logs.append(log_entry)
                yield _sse("server_tool_result", log_entry)

            for tc in server_calls:
                fn = tc.get("function") or {}
                fn_name = fn.get("name", "")
                parsed_args = _parse_tool_args(fn.get("arguments", "{}"))
                yield _sse(
                    "status",
                    {
                        "stage": "server_tool",
                        "tool": fn_name,
                        "label": (
                            f"기본 스킬 로드 중 ({parsed_args.get('slug', '')})..."
                            if fn_name == "load_skill"
                            else f"Skill Hub 조회 중 ({fn_name})..."
                        ),
                    },
                )
                result_str = _execute_server_tool(db, settings, fn_name, parsed_args)
                tool_msg = {
                    "role": "tool",
                    "tool_call_id": tc.get("id", ""),
                    "name": fn_name,
                    "content": result_str,
                }
                working_messages.append(tool_msg)
                appended_messages.append(tool_msg)
                log_entry = {
                    "tool": fn_name,
                    "arguments": parsed_args,
                    "result": result_str,
                }
                server_tool_logs.append(log_entry)
                yield _sse("server_tool_result", log_entry)

            if local_calls:
                yield _sse(
                    "tool_calls",
                    {
                        "assistant_message": assistant_msg,
                        "local_tool_calls": local_calls,
                        "appended_messages": appended_messages,
                        "server_tool_logs": server_tool_logs,
                    },
                )
                return

        yield _sse(
            "done",
            {
                "assistant_message": {
                    "role": "assistant",
                    "content": "서버 툴 최대 호출 횟수에 도달했습니다. 질문을 더 구체적으로 입력해 주세요.",
                },
                "appended_messages": appended_messages,
                "server_tool_logs": server_tool_logs,
            },
        )

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )
