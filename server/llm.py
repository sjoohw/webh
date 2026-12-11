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

    def __init__(self, message: str = "", *, status_code: Optional[int] = None, kind: str = "error"):
        super().__init__(message)
        self.status_code = status_code
        self.kind = kind  # "connect" | "http" | "rate_limit" | "error"


class LLMHealth:
    """Tiny in-memory record of recent upstream outcomes for the admin watchdog (no persistence).
    Rate limits (429) are normal pacing, so they are not counted as failures."""

    def __init__(self, window_sec: float = 900.0, max_events: int = 500):
        self.window_sec = window_sec
        self.max_events = max_events
        self._events: List[Tuple[float, bool, str, Optional[int], str]] = []  # (ts, ok, kind, status, msg)

    def record(self, ok: bool, kind: str = "", status: Optional[int] = None, msg: str = "") -> None:
        now = time.monotonic()
        self._events.append((now, ok, kind, status, (msg or "")[:300]))
        cutoff = now - self.window_sec
        if len(self._events) > self.max_events or self._events[0][0] < cutoff:
            self._events = [e for e in self._events if e[0] >= cutoff][-self.max_events :]

    def snapshot(self) -> Dict[str, Any]:
        cutoff = time.monotonic() - self.window_sec
        ev = [e for e in self._events if e[0] >= cutoff]
        fails = [e for e in ev if not e[1]]
        streak = 0  # failures since the most recent success
        for e in reversed(ev):
            if e[1]:
                break
            streak += 1
        last_fail = fails[-1] if fails else None
        return {
            "total": len(ev),
            "failures": len(fails),
            "auth_failures": sum(1 for e in fails if e[3] in (401, 403)),
            "connect_failures": sum(1 for e in fails if e[2] == "connect"),
            "fail_streak": streak,
            "last_error": last_fail[4] if last_fail else "",
            "last_status": last_fail[3] if last_fail else None,
        }


class LLMRateLimitError(LLMClientError):
    """Raised when the upstream LLM endpoint responds with a rate-limit error."""

    def __init__(
        self,
        message: str,
        *,
        retry_after: Optional[float] = None,
        status_code: Optional[int] = None,
    ):
        super().__init__(message, status_code=status_code, kind="rate_limit")
        self.retry_after = retry_after


class AdaptiveRpmPacer:
    """Per-user (Knox ID) smooth request pacer that keeps upstream calls under LLM_RATE_LIMIT_RPM.

    - Spreads requests evenly (GCRA) instead of bursting the whole minute's quota and then stalling.
    - Targets only ``safety_ratio`` of the configured RPM so window-boundary differences upstream
      don't trigger 429s.
    - On a 429 it halves that user's pace and holds new requests until the backoff ends; each success
      recovers the pace gradually.
    """

    def __init__(
        self,
        window_sec: float = 60.0,
        *,
        safety_ratio: float = 0.9,
        max_burst: int = 10,
        min_factor: float = 0.25,
        recover_step: float = 0.05,
    ):
        self.window_sec = float(window_sec)
        self.safety_ratio = float(safety_ratio)
        self.max_burst = int(max_burst)
        self.min_factor = float(min_factor)
        self.recover_step = float(recover_step)
        self._states: Dict[str, Dict[str, float]] = {}
        # Send times per key (for the per-user RPM shown in the web UI)
        self._sent: Dict[str, Deque[float]] = {}

    def _state(self, key: str) -> Dict[str, float]:
        st = self._states.get(key)
        if st is None:
            if len(self._states) > 2000:
                self._prune()
            st = {"tat": 0.0, "factor": 1.0, "hold_until": 0.0}
            self._states[key] = st
        return st

    def _prune(self) -> None:
        now = time.monotonic()
        stale = [
            k
            for k, st in self._states.items()
            if st["tat"] < now - self.window_sec and st["hold_until"] < now and st["factor"] >= 1.0
        ]
        for k in stale:
            self._states.pop(k, None)
            self._sent.pop(k, None)

    def _record(self, key: str, send_at: float) -> None:
        dq = self._sent.get(key)
        if dq is None:
            dq = self._sent[key] = deque(maxlen=2000)
        dq.append(send_at)

    def recent_count(self, key: str) -> int:
        """Requests sent for ``key`` within the last window (scheduled-but-not-yet-sent excluded)."""
        dq = self._sent.get(key)
        if not dq:
            return 0
        now = time.monotonic()
        cutoff = now - self.window_sec
        while dq and dq[0] <= cutoff:
            dq.popleft()
        return sum(1 for t in dq if t <= now)

    def effective_rpm(self, key: str, max_rpm: int) -> float:
        st = self._state(key)
        return max(1.0, float(max_rpm) * self.safety_ratio * st["factor"])

    def reserve(self, key: str, max_rpm: int) -> float:
        """Reserve the next send slot for ``key``; returns seconds to wait before sending."""
        st = self._state(key)
        if max_rpm <= 0:
            # Pacing disabled: still honor any 429 backoff hold.
            wait = max(0.0, st["hold_until"] - time.monotonic())
            self._record(key, time.monotonic() + wait)
            return wait
        rate = self.effective_rpm(key, max_rpm)
        interval = self.window_sec / rate
        # Up to 10% of the quota may go out back-to-back; burst + paced rate stays <= max_rpm.
        burst = max(1, min(self.max_burst, int(max_rpm * 0.1)))
        now = time.monotonic()
        earliest = max(now, st["hold_until"])
        new_tat = max(st["tat"], earliest) + interval
        start = max(earliest, new_tat - burst * interval)
        st["tat"] = new_tat
        self._record(key, start)
        return max(0.0, start - now)

    def on_rate_limited(self, key: str, wait_sec: float) -> None:
        st = self._state(key)
        st["factor"] = max(self.min_factor, st["factor"] * 0.5)
        until = time.monotonic() + max(0.0, float(wait_sec))
        st["hold_until"] = max(st["hold_until"], until)
        st["tat"] = max(st["tat"], until)

    def on_success(self, key: str) -> None:
        st = self._state(key)
        if st["factor"] < 1.0:
            st["factor"] = min(1.0, st["factor"] + self.recover_step)


class LLMClient:
    # Automatic backoff schedule on HTTP 429 / "API rate limit exceeded"
    rate_limit_retry_delays: Tuple[float, ...] = (10.0, 20.0, 35.0, 50.0, 60.0)
    rate_limit_tick_sec: float = 1.0
    # Waits shorter than this are absorbed silently (no status shown to the user)
    pace_quiet_sec: float = 3.0
    pace_status_label: str = "사내 LLM 응답 대기 중..."

    def __init__(self, settings: Settings):
        self.settings = settings
        self._client: Optional[httpx.AsyncClient] = None
        self._pacer = AdaptiveRpmPacer(window_sec=60.0)
        self.health = LLMHealth()

    def _record_failure(self, exc: BaseException) -> None:
        if isinstance(exc, LLMRateLimitError):
            return
        if isinstance(exc, LLMClientError):
            self.health.record(False, exc.kind, exc.status_code, str(exc))
        elif isinstance(exc, httpx.HTTPError):
            self.health.record(False, "connect", None, str(exc))

    def _compute_rate_limit_wait(self, attempt_idx: int, retry_after: Optional[float]) -> float:
        delays = self.rate_limit_retry_delays or (10.0, 20.0, 35.0, 50.0, 60.0)
        base = float(delays[min(attempt_idx, len(delays) - 1)])
        if retry_after is not None and retry_after > 0:
            # Respect upstream Retry-After when it asks for a longer wait (capped at 90s)
            return min(90.0, max(base, float(retry_after)))
        return base

    def _rpm_limit(self) -> int:
        return max(0, int(getattr(self.settings, "llm_rate_limit_rpm", 100) or 0))

    def _rate_key(self, extra_headers: Optional[Dict[str, str]]) -> str:
        """Upstream RPM quota is per Knox ID, so pace each user independently."""
        if not extra_headers:
            return ""
        hdr = self.settings.llm_knox_id_header
        if hdr:
            for k, v in extra_headers.items():
                if k.lower() == hdr.lower() and v:
                    return f"knox:{v}"
        return "hdr:" + "|".join(f"{k}={v}" for k, v in sorted(extra_headers.items()))

    def rpm_snapshot(self, knox_id: Optional[str] = None, *, key: Optional[str] = None) -> Dict[str, int]:
        """Current per-user requests in the last minute and the configured RPM limit."""
        k = key if key is not None else self._rate_key(self.build_user_headers(knox_id) or None)
        return {"rpm": self._pacer.recent_count(k), "limit": self._rpm_limit()}

    async def _paced_wait_events(self, wait_sec: float) -> AsyncIterator[Dict[str, Any]]:
        """Sleep ``wait_sec``; only long waits surface a neutral keepalive status."""
        if wait_sec <= 0:
            return
        if wait_sec <= self.pace_quiet_sec:
            await asyncio.sleep(wait_sec)
            return
        tick = max(0.005, float(self.rate_limit_tick_sec))
        remaining = wait_sec
        since_status = None
        while remaining > 0:
            if since_status is None or since_status >= 5.0:
                since_status = 0.0
                yield {"type": "status", "label": self.pace_status_label}
            step = min(tick, remaining)
            await asyncio.sleep(step)
            remaining -= step
            since_status += step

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
            raise LLMClientError(f"LLM 서버 연결 실패 ({url}): {exc}", kind="connect") from exc

        if resp.status_code >= 400:
            body_text = resp.text[:500]
            msg = f"LLM API 오류 (HTTP {resp.status_code}): {body_text}"
            if is_rate_limit_response(resp.status_code, body_text):
                raise LLMRateLimitError(
                    msg,
                    retry_after=parse_retry_after_seconds(resp.headers, body_text),
                    status_code=resp.status_code,
                )
            raise LLMClientError(msg, status_code=resp.status_code, kind="http")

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

        rpm_limit = self._rpm_limit()
        key = self._rate_key(extra_headers)
        max_retries = len(self.rate_limit_retry_delays)
        for attempt in range(max_retries + 1):
            pace_wait = self._pacer.reserve(key, rpm_limit)
            if pace_wait > 0:
                await asyncio.sleep(pace_wait)
            try:
                msg = await self._chat_completion_once(
                    url=url, payload=payload, extra_headers=extra_headers
                )
                self._pacer.on_success(key)
                self.health.record(True)
                return msg
            except LLMRateLimitError as exc:
                if attempt >= max_retries:
                    raise
                # Slow this user's pace down and hold until the backoff elapses; the next
                # reserve() absorbs the wait.
                self._pacer.on_rate_limited(key, self._compute_rate_limit_wait(attempt, exc.retry_after))
            except (LLMClientError, httpx.HTTPError) as exc:
                self._record_failure(exc)
                raise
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
                    raise LLMClientError(msg, status_code=resp.status_code, kind="http")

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
                    # Reasoning was already shown; keeping it would resend it every step and fill the context.
                    msg = {k: v for k, v in msg.items() if k not in ("reasoning_content", "reasoning")}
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
            raise LLMClientError(f"LLM 서버 연결 실패 ({url}): {exc}", kind="connect") from exc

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

        rpm_limit = self._rpm_limit()
        key = self._rate_key(extra_headers)
        max_retries = len(self.rate_limit_retry_delays)
        for attempt in range(max_retries + 1):
            pace_wait = self._pacer.reserve(key, rpm_limit)
            async for ev in self._paced_wait_events(pace_wait):
                yield ev
            yield {"type": "rpm", **self.rpm_snapshot(key=key)}
            try:
                async for ev in self._chat_completion_stream_once(
                    url=url, payload=payload, extra_headers=extra_headers
                ):
                    yield ev
                self._pacer.on_success(key)
                self.health.record(True)
                return
            except LLMRateLimitError as exc:
                if attempt >= max_retries:
                    raise
                # Transparently slow down and retry; the next reserve() absorbs the backoff wait.
                self._pacer.on_rate_limited(key, self._compute_rate_limit_wait(attempt, exc.retry_after))
            except (LLMClientError, httpx.HTTPError) as exc:
                self._record_failure(exc)
                raise
