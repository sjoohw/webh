"""OpenAI-compatible LLM client with configurable custom headers and SSE streaming."""

from __future__ import annotations

import json
import time
from typing import Any, AsyncIterator, Dict, List, Optional

import httpx

from server.config import Settings


class LLMClientError(RuntimeError):
    """Raised when the upstream internal LLM endpoint returns an error."""


class LLMClient:
    def __init__(self, settings: Settings):
        self.settings = settings

    def build_user_headers(self, knox_id: Optional[str] = None) -> Dict[str, str]:
        """Build per-user LLM headers with {knox_id} template substitution and KNOX ID header."""
        kid = (knox_id or "").strip()
        resolved: Dict[str, str] = {}
        for k, v in self.settings.llm_custom_headers.items():
            if "{knox_id}" in v:
                resolved[k] = v.replace("{knox_id}", kid)
        if kid and self.settings.llm_knox_id_header:
            resolved[self.settings.llm_knox_id_header] = kid
        return resolved

    def _build_headers(self, extra_headers: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        headers: Dict[str, str] = {"Content-Type": "application/json"}
        if self.settings.llm_api_key:
            headers["Authorization"] = f"Bearer {self.settings.llm_api_key}"
        # Headers containing the {knox_id} placeholder are injected per-request via extra_headers
        headers.update(
            {k: v for k, v in self.settings.llm_custom_headers.items() if "{knox_id}" not in v}
        )
        if extra_headers:
            headers.update(extra_headers)
        return headers

    def _build_payload(
        self,
        *,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        temperature: float = 0.2,
        stream: bool = False,
        model: Optional[str] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "model": model or self.settings.llm_model,
            "messages": messages,
            "temperature": temperature,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        if stream:
            payload["stream"] = True
        return payload

    async def chat_completion(
        self,
        *,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        temperature: float = 0.2,
        extra_headers: Optional[Dict[str, str]] = None,
        model_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        base_url, model = self.settings.model_endpoint(model_id or "")
        url = f"{base_url}/chat/completions"
        payload = self._build_payload(
            messages=messages, tools=tools, temperature=temperature, stream=False, model=model
        )

        stream_timeout = httpx.Timeout(
            connect=30.0,
            read=max(120.0, float(self.settings.llm_timeout_sec)),
            write=60.0,
            pool=30.0,
        )
        async with httpx.AsyncClient(
            timeout=stream_timeout,
            verify=self.settings.llm_verify_ssl,
        ) as client:
            try:
                resp = await client.post(
                    url,
                    headers=self._build_headers(extra_headers),
                    json=payload,
                )
            except httpx.HTTPError as exc:
                raise LLMClientError(f"LLM 서버 연결 실패 ({url}): {exc}") from exc

        if resp.status_code >= 400:
            raise LLMClientError(
                f"LLM API 오류 (HTTP {resp.status_code}): {resp.text[:500]}"
            )

        data = resp.json()
        choices = data.get("choices") or []
        if not choices:
            raise LLMClientError("LLM 응답에 choices가 비어 있습니다.")
        return choices[0].get("message", {})

    async def chat_completion_stream(
        self,
        *,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        temperature: float = 0.2,
        extra_headers: Optional[Dict[str, str]] = None,
        model_id: Optional[str] = None,
    ) -> AsyncIterator[Dict[str, Any]]:
        """Stream OpenAI-compatible SSE chunks and yield delta events followed by final assembled message."""
        base_url, model = self.settings.model_endpoint(model_id or "")
        url = f"{base_url}/chat/completions"
        payload = self._build_payload(
            messages=messages, tools=tools, temperature=temperature, stream=True, model=model
        )

        stream_timeout = httpx.Timeout(
            connect=30.0,
            read=max(120.0, float(self.settings.llm_timeout_sec)),
            write=60.0,
            pool=30.0,
        )
        async with httpx.AsyncClient(
            timeout=stream_timeout,
            verify=self.settings.llm_verify_ssl,
        ) as client:
            try:
                async with client.stream(
                    "POST",
                    url,
                    headers=self._build_headers(extra_headers),
                    json=payload,
                ) as resp:
                    if resp.status_code >= 400:
                        body = await resp.aread()
                        raise LLMClientError(
                            f"LLM API 오류 (HTTP {resp.status_code}): {body.decode('utf-8', errors='replace')[:500]}"
                        )

                    content_type = (resp.headers.get("content-type") or "").lower()
                    # Graceful fallback if upstream ignores stream=True and replies with plain JSON
                    if "application/json" in content_type:
                        raw_body = await resp.aread()
                        data = json.loads(raw_body.decode("utf-8", errors="replace"))
                        choices = data.get("choices") or []
                        if not choices:
                            raise LLMClientError("LLM 응답에 choices가 비어 있습니다.")
                        msg = choices[0].get("message", {})
                        reasoning_full = msg.get("reasoning_content") or msg.get("reasoning")
                        if reasoning_full:
                            yield {"type": "reasoning", "content": reasoning_full}
                        if msg.get("content"):
                            yield {"type": "delta", "content": msg["content"]}
                        if isinstance(data.get("usage"), dict):
                            yield {"type": "usage", "usage": data["usage"]}
                        yield {"type": "message", "message": msg}
                        return

                    content_parts: List[str] = []
                    tool_calls_by_idx: Dict[int, Dict[str, Any]] = {}
                    last_keepalive = time.monotonic()

                    async for line in resp.aiter_lines():
                        line = line.strip()
                        if not line or line.startswith(":"):
                            continue
                        if not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if data_str == "[DONE]":
                            break
                        try:
                            chunk = json.loads(data_str)
                        except json.JSONDecodeError:
                            continue

                        if isinstance(chunk.get("usage"), dict):
                            yield {"type": "usage", "usage": chunk["usage"]}

                        choices = chunk.get("choices") or []
                        if not choices:
                            continue
                        delta = choices[0].get("delta") or {}

                        text_delta = delta.get("content")
                        reasoning_delta = delta.get("reasoning_content") or delta.get("reasoning")
                        if reasoning_delta:
                            yield {"type": "reasoning", "content": reasoning_delta}
                            now = time.monotonic()
                            if now - last_keepalive >= 2.0:
                                last_keepalive = now
                                yield {"type": "status", "label": "사내 LLM 심층 추론 중..."}
                        if text_delta:
                            content_parts.append(text_delta)
                            last_keepalive = time.monotonic()
                            yield {"type": "delta", "content": text_delta}

                        for tc_delta in delta.get("tool_calls") or []:
                            idx = int(tc_delta.get("index", 0))
                            slot = tool_calls_by_idx.setdefault(
                                idx,
                                {
                                    "id": "",
                                    "type": "function",
                                    "function": {"name": "", "arguments": ""},
                                },
                            )
                            if tc_delta.get("id"):
                                slot["id"] = tc_delta["id"]
                            if tc_delta.get("type"):
                                slot["type"] = tc_delta["type"]
                            fn_delta = tc_delta.get("function") or {}
                            if fn_delta.get("name"):
                                slot["function"]["name"] += fn_delta["name"]
                            if fn_delta.get("arguments"):
                                slot["function"]["arguments"] += fn_delta["arguments"]
                            now = time.monotonic()
                            if now - last_keepalive >= 2.0:
                                last_keepalive = now
                                tname = slot["function"].get("name") or "tool"
                                yield {"type": "status", "label": f"툴 호출 준비 중 ({tname})..."}

                    final_msg: Dict[str, Any] = {
                        "role": "assistant",
                        "content": "".join(content_parts) if content_parts else None,
                    }
                    if tool_calls_by_idx:
                        final_msg["tool_calls"] = [
                            tool_calls_by_idx[i] for i in sorted(tool_calls_by_idx.keys())
                        ]
                    elif final_msg["content"] is None:
                        final_msg["content"] = ""
                    yield {"type": "message", "message": final_msg}
            except httpx.HTTPError as exc:
                raise LLMClientError(f"LLM 서버 연결 실패 ({url}): {exc}") from exc
