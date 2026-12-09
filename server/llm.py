"""OpenAI-compatible LLM client with configurable custom headers and SSE streaming."""

from __future__ import annotations

import asyncio
from collections import deque
import json
import re
import time
from typing import Any, AsyncIterator, Deque, Dict, List, Optional, Tuple

import httpx

from server.config import Settings

_RATE_LIMIT_RE = re.compile(
    r"(rate[\s_-]?limit|too\s+many\s+requests|quota\s+exceeded|limit\s+exceeded|tokens?\s+per\s+min|requests?\s+per\s+min)",
    re.IGNORECASE,
)
_RETRY_AFTER_BODY_RE = re.compile(
    r"(?:retry|try\s+again|wait)\s+(?:after|in)\s+(\d+(?:\.\d+)?)\s*(s|sec|secs|second|seconds|ms|m|min|mins|minute|minutes)?",
    re.IGNORECASE,
)


def is_rate_limit_response(status_code: Optional[int], body_text: str = "") -> bool:
    if status_code == 429:
        return True
    return bool(_RATE_LIMIT_RE.search(body_text or ""))


def parse_retry_after_seconds(
    headers: Optional[Any] = None,
    body_text: str = "",
) -> Optional[float]:
    if headers is not None:
        raw = headers.get("retry-after") or headers.get("Retry-After")
        if raw is not None:
            try:
                val = float(str(raw).strip())
                if val > 0:
                    return min(90.0, max(1.0, val))
            except ValueError:
                pass
    m = _RETRY_AFTER_BODY_RE.search(body_text or "")
    if m:
        try:
            val = float(m.group(1))
            unit = (m.group(2) or "s").lower()
            if unit == "ms":
                val = val / 1000.0
            elif unit.startswith("m"):
                val = val * 60.0
            if val > 0:
                return min(90.0, max(1.0, val))
        except ValueError:
            pass
    return None


def _extract_error_message(err_obj: Any) -> str:
    if isinstance(err_obj, dict):
        msg = err_obj.get("message") or err_obj.get("detail") or err_obj.get("error")
        if msg:
            return str(msg)
        return json.dumps(err_obj, ensure_ascii=False)
    return str(err_obj)


class LLMClientError(RuntimeError):
    """Raised when the upstream internal LLM endpoint returns an error."""


class LLMRateLimitError(LLMClientError):
    """Raised when the upstream LLM endpoint responds with a rate-limit error."""

    def __init__(
        self,
        message: str,
        *,
        retry_after: Optional[float] = None,
        status_code: Optional[int] = None,
    ):
        super().__init__(message)
        self.retry_after = retry_after
        self.status_code = status_code


class SlidingWindowRateLimiter:
    """Async sliding-window RPM pacer so upstream LLM calls stay within LLM_RATE_LIMIT_RPM."""

    def __init__(self, window_sec: float = 60.0):
        self.window_sec = float(window_sec)
        self._timestamps: Deque[float] = deque()
        self._lock: Optional[asyncio.Lock] = None
        self._lock_loop: Optional[asyncio.AbstractEventLoop] = None

    def _get_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._lock is None or self._lock_loop is not loop:
            self._lock = asyncio.Lock()
            self._lock_loop = loop
        return self._lock

    async def try_acquire(self, max_rpm: int) -> float:
        """Reserve a slot if under max_rpm; otherwise return seconds until the next slot opens."""
        if max_rpm <= 0:
            return 0.0
        async with self._get_lock():
            now = time.monotonic()
            cutoff = now - self.window_sec
            while self._timestamps and self._timestamps[0] <= cutoff:
                self._timestamps.popleft()
            if len(self._timestamps) < max_rpm:
                self._timestamps.append(now)
                return 0.0
            oldest = self._timestamps[0]
            return max(0.02, self.window_sec - (now - oldest) + 0.05)


class LLMClient:
    # Automatic backoff schedule on HTTP 429 / "API rate limit exceeded"
    rate_limit_retry_delays: Tuple[float, ...] = (10.0, 20.0, 35.0, 50.0, 60.0)
    rate_limit_tick_sec: float = 1.0

    def __init__(self, settings: Settings):
        self.settings = settings
        self._client: Optional[httpx.AsyncClient] = None
        self._rate_limiter = SlidingWindowRateLimiter(window_sec=60.0)

    def _compute_rate_limit_wait(self, attempt_idx: int, retry_after: Optional[float]) -> float:
        delays = self.rate_limit_retry_delays or (10.0, 20.0, 35.0, 50.0, 60.0)
        base = float(delays[min(attempt_idx, len(delays) - 1)])
        if retry_after is not None and retry_after > 0:
            # Respect upstream Retry-After when it asks for a longer wait (capped at 90s)
            return min(90.0, max(base, float(retry_after)))
        return base

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            timeout = httpx.Timeout(
                connect=30.0,
                read=max(120.0, float(self.settings.llm_timeout_sec)),
                write=60.0,
                pool=30.0,
            )
            limits = httpx.Limits(
                max_connections=100,
                max_keepalive_connections=40,
                keepalive_expiry=30.0,
            )
            self._client = httpx.AsyncClient(
                timeout=timeout,
                limits=limits,
                verify=self.settings.llm_verify_ssl,
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
        self._client = None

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

    async def _chat_completion_once(
        self,
        *,
        url: str,
        payload: Dict[str, Any],
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        client = self._get_client()
        try:
            resp = await client.post(
                url,
                headers=self._build_headers(extra_headers),
                json=payload,
            )
        except httpx.HTTPError as exc:
            raise LLMClientError(f"LLM 서버 연결 실패 ({url}): {exc}") from exc

        if resp.status_code >= 400:
            body_text = resp.text[:500]
            msg = f"LLM API 오류 (HTTP {resp.status_code}): {body_text}"
            if is_rate_limit_response(resp.status_code, body_text):
                raise LLMRateLimitError(
                    msg,
                    retry_after=parse_retry_after_seconds(resp.headers, body_text),
                    status_code=resp.status_code,
                )
            raise LLMClientError(msg)

        data = resp.json()
        if isinstance(data, dict) and data.get("error"):
            err_msg = _extract_error_message(data.get("error"))
            if is_rate_limit_response(resp.status_code, err_msg):
                raise LLMRateLimitError(
                    f"LLM API 오류: {err_msg[:500]}",
                    retry_after=parse_retry_after_seconds(resp.headers, err_msg),
                    status_code=resp.status_code,
                )
            raise LLMClientError(f"LLM API 오류: {err_msg[:500]}")

        choices = data.get("choices") or []
        if not choices:
            raise LLMClientError("LLM 응답에 choices가 비어 있습니다.")
        return choices[0].get("message", {})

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

        rpm_limit = max(0, int(getattr(self.settings, "llm_rate_limit_rpm", 100) or 0))
        max_retries = len(self.rate_limit_retry_delays)
        for attempt in range(max_retries + 1):
            while rpm_limit > 0:
                pace_wait = await self._rate_limiter.try_acquire(rpm_limit)
                if pace_wait <= 0:
                    break
                await asyncio.sleep(pace_wait)
            try:
                return await self._chat_completion_once(
                    url=url, payload=payload, extra_headers=extra_headers
                )
            except LLMRateLimitError as exc:
                if attempt >= max_retries:
                    raise
                wait_sec = self._compute_rate_limit_wait(attempt, exc.retry_after)
                await asyncio.sleep(wait_sec)
        raise LLMClientError("LLM 요청에 실패했습니다.")

    async def _chat_completion_stream_once(
        self,
        *,
        url: str,
        payload: Dict[str, Any],
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> AsyncIterator[Dict[str, Any]]:
        client = self._get_client()
        emitted_output = False
        try:
            async with client.stream(
                "POST",
                url,
                headers=self._build_headers(extra_headers),
                json=payload,
            ) as resp:
                if resp.status_code >= 400:
                    body = await resp.aread()
                    body_text = body.decode("utf-8", errors="replace")[:500]
                    msg = f"LLM API 오류 (HTTP {resp.status_code}): {body_text}"
                    if is_rate_limit_response(resp.status_code, body_text):
                        raise LLMRateLimitError(
                            msg,
                            retry_after=parse_retry_after_seconds(resp.headers, body_text),
                            status_code=resp.status_code,
                        )
                    raise LLMClientError(msg)

                content_type = (resp.headers.get("content-type") or "").lower()
                # Graceful fallback if upstream ignores stream=True and replies with plain JSON
                if "application/json" in content_type:
                    raw_body = await resp.aread()
                    body_str = raw_body.decode("utf-8", errors="replace")
                    data = json.loads(body_str)
                    if isinstance(data, dict) and data.get("error"):
                        err_msg = _extract_error_message(data.get("error"))
                        if is_rate_limit_response(resp.status_code, err_msg):
                            raise LLMRateLimitError(
                                f"LLM API 오류: {err_msg[:500]}",
                                retry_after=parse_retry_after_seconds(resp.headers, err_msg),
                                status_code=resp.status_code,
                            )
                        raise LLMClientError(f"LLM API 오류: {err_msg[:500]}")
                    choices = data.get("choices") or []
                    if not choices:
                        raise LLMClientError("LLM 응답에 choices가 비어 있습니다.")
                    msg = choices[0].get("message", {})
                    reasoning_full = msg.get("reasoning_content") or msg.get("reasoning")
                    if reasoning_full:
                        emitted_output = True
                        yield {"type": "reasoning", "content": reasoning_full}
                    if msg.get("content"):
                        emitted_output = True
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
                        # Some gateways return plain JSON error body even with text/event-stream header
                        if line.startswith("{"):
                            try:
                                err_obj = json.loads(line)
                            except json.JSONDecodeError:
                                err_obj = None
                            if isinstance(err_obj, dict) and err_obj.get("error"):
                                err_msg = _extract_error_message(err_obj.get("error"))
                                if not emitted_output and is_rate_limit_response(resp.status_code, err_msg):
                                    raise LLMRateLimitError(
                                        f"LLM API 오류: {err_msg[:500]}",
                                        retry_after=parse_retry_after_seconds(resp.headers, err_msg),
                                        status_code=resp.status_code,
                                    )
                                raise LLMClientError(f"LLM API 오류: {err_msg[:500]}")
                        continue
                    data_str = line[5:].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue

                    if isinstance(chunk, dict) and chunk.get("error"):
                        err_msg = _extract_error_message(chunk.get("error"))
                        if not emitted_output and is_rate_limit_response(resp.status_code, err_msg):
                            raise LLMRateLimitError(
                                f"LLM API 오류: {err_msg[:500]}",
                                retry_after=parse_retry_after_seconds(resp.headers, err_msg),
                                status_code=resp.status_code,
                            )
                        raise LLMClientError(f"LLM API 오류: {err_msg[:500]}")

                    if isinstance(chunk.get("usage"), dict):
                        yield {"type": "usage", "usage": chunk["usage"]}

                    choices = chunk.get("choices") or []
                    if not choices:
                        continue
                    delta = choices[0].get("delta") or {}

                    text_delta = delta.get("content")
                    reasoning_delta = delta.get("reasoning_content") or delta.get("reasoning")
                    if reasoning_delta:
                        emitted_output = True
                        yield {"type": "reasoning", "content": reasoning_delta}
                        now = time.monotonic()
                        if now - last_keepalive >= 2.0:
                            last_keepalive = now
                            yield {"type": "status", "label": "사내 LLM 심층 추론 중..."}
                    if text_delta:
                        emitted_output = True
                        content_parts.append(text_delta)
                        last_keepalive = time.monotonic()
                        yield {"type": "delta", "content": text_delta}

                    for tc_delta in delta.get("tool_calls") or []:
                        emitted_output = True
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

    async def chat_completion_stream(
        self,
        *,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        temperature: float = 0.2,
        extra_headers: Optional[Dict[str, str]] = None,
        model_id: Optional[str] = None,
    ) -> AsyncIterator[Dict[str, Any]]:
        """Stream OpenAI-compatible SSE chunks with automatic retry on rate-limit errors."""
        base_url, model = self.settings.model_endpoint(model_id or "")
        url = f"{base_url}/chat/completions"
        payload = self._build_payload(
            messages=messages, tools=tools, temperature=temperature, stream=True, model=model
        )

        rpm_limit = max(0, int(getattr(self.settings, "llm_rate_limit_rpm", 100) or 0))
        max_retries = len(self.rate_limit_retry_delays)
        for attempt in range(max_retries + 1):
            while rpm_limit > 0:
                pace_wait = await self._rate_limiter.try_acquire(rpm_limit)
                if pace_wait <= 0:
                    break
                remaining = pace_wait
                tick = max(0.005, float(self.rate_limit_tick_sec))
                last_shown = -1
                while remaining > 0:
                    disp = max(1, int(remaining + 0.999))
                    if disp != last_shown and (last_shown < 0 or disp <= 5 or disp % 2 == 0):
                        last_shown = disp
                        yield {
                            "type": "status",
                            "label": f"API 요청 한도({rpm_limit}/분) 보호 대기 — {disp}초 후 자동 실행...",
                        }
                    step = min(tick, remaining)
                    await asyncio.sleep(step)
                    remaining -= step
            try:
                async for ev in self._chat_completion_stream_once(
                    url=url, payload=payload, extra_headers=extra_headers
                ):
                    yield ev
                return
            except LLMRateLimitError as exc:
                if attempt >= max_retries:
                    raise
                wait_sec = self._compute_rate_limit_wait(attempt, exc.retry_after)
                remaining = wait_sec
                tick = max(0.005, float(self.rate_limit_tick_sec))
                last_shown = -1
                while remaining > 0:
                    disp = max(1, int(remaining + 0.999))
                    if disp != last_shown and (last_shown < 0 or disp <= 5 or disp % 2 == 0):
                        last_shown = disp
                        yield {
                            "type": "status",
                            "label": f"API 요청 한도 초과 — {disp}초 후 자동 재시도 ({attempt + 1}/{max_retries})...",
                        }
                    step = min(tick, remaining)
                    await asyncio.sleep(step)
                    remaining -= step
                yield {
                    "type": "status",
                    "label": f"API 요청 한도 대기 완료 — 이어서 재시도 중 ({attempt + 1}/{max_retries})...",
                }
