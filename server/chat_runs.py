"""In-memory resumable background chat runs (survive browser page refreshes)."""

from __future__ import annotations

import asyncio
import json
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Awaitable, Callable, Dict, List, Optional, Tuple


def format_sse(event: str, data: Dict[str, Any], event_id: Optional[int] = None) -> str:
    prefix = f"id: {event_id}\n" if event_id is not None else ""
    return f"{prefix}event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@dataclass
class ChatRun:
    run_id: str
    owner_key: str
    created_at: float = field(default_factory=time.monotonic)
    finished_at: Optional[float] = None
    done: bool = False
    cancelled: bool = False
    events: List[Tuple[str, Dict[str, Any]]] = field(default_factory=list)
    cond: asyncio.Condition = field(default_factory=asyncio.Condition)
    task: Optional[asyncio.Task] = None

    async def emit(self, event: str, data: Dict[str, Any]) -> None:
        async with self.cond:
            if self.done:
                return
            self.events.append((event, data))
            self.cond.notify_all()

    async def finish(self) -> None:
        async with self.cond:
            self.done = True
            self.finished_at = time.monotonic()
            self.cond.notify_all()

    async def cancel(self) -> bool:
        if self.done:
            return False
        self.cancelled = True
        if self.task and not self.task.done():
            self.task.cancel()
        async with self.cond:
            if not self.done:
                self.events.append(
                    ("error", {"detail": "사용자가 실행을 중단했습니다.", "cancelled": True})
                )
                self.done = True
                self.finished_at = time.monotonic()
            self.cond.notify_all()
        return True


class ChatRunManager:
    """Manages resumable background LLM turn tasks with strict TTL & count bounds."""

    def __init__(self, *, ttl_sec: float = 600.0, max_runs: int = 100) -> None:
        self.ttl_sec = ttl_sec
        self.max_runs = max_runs
        self._runs: Dict[str, ChatRun] = {}

    def _prune(self) -> None:
        now = time.monotonic()
        expired = [
            rid
            for rid, r in self._runs.items()
            if r.done and r.finished_at is not None and (now - r.finished_at) > self.ttl_sec
        ]
        for rid in expired:
            del self._runs[rid]

        if len(self._runs) > self.max_runs:
            # Evict oldest finished runs first
            finished_sorted = sorted(
                (r for r in self._runs.values() if r.done),
                key=lambda r: r.finished_at or r.created_at,
            )
            for r in finished_sorted[: max(0, len(self._runs) - self.max_runs)]:
                self._runs.pop(r.run_id, None)

    def active_count(self) -> int:
        self._prune()
        return sum(1 for r in self._runs.values() if not r.done)

    def active_users_count(self) -> int:
        self._prune()
        return len({r.owner_key for r in self._runs.values() if not r.done and r.owner_key})

    def active_owner_keys(self) -> set:
        self._prune()
        return {r.owner_key for r in self._runs.values() if not r.done and r.owner_key}

    def create_run(
        self,
        *,
        owner_key: str,
        runner: Callable[[Callable[[str, Dict[str, Any]], Awaitable[None]]], Awaitable[None]],
    ) -> ChatRun:
        self._prune()
        run_id = secrets.token_urlsafe(24)
        run = ChatRun(run_id=run_id, owner_key=(owner_key or "").strip().lower())
        self._runs[run_id] = run

        async def _wrapper() -> None:
            try:
                await runner(run.emit)
            except asyncio.CancelledError:
                await run.emit("error", {"detail": "사용자가 실행을 중단했습니다.", "cancelled": True})
            except Exception as exc:  # pragma: no cover - defensive fallback
                await run.emit("error", {"detail": f"서버 실행 오류: {exc}"})
            finally:
                await run.finish()

        run.task = asyncio.create_task(_wrapper())
        return run

    def get_run(self, run_id: str, owner_key: str = "") -> Optional[ChatRun]:
        self._prune()
        run = self._runs.get(run_id)
        if not run:
            return None
        caller = (owner_key or "").strip().lower()
        if run.owner_key and caller and run.owner_key != caller:
            return None
        return run

    async def cancel_run(self, run_id: str, owner_key: str = "") -> Optional[bool]:
        run = self.get_run(run_id, owner_key=owner_key)
        if not run:
            return None
        return await run.cancel()

    async def stream_events(
        self,
        run: ChatRun,
        *,
        after: int = 0,
        keepalive_sec: float = 15.0,
    ) -> AsyncIterator[str]:
        idx = max(0, int(after))
        while True:
            batch: List[Tuple[int, str, Dict[str, Any]]] = []
            is_done = False
            async with run.cond:
                while idx >= len(run.events) and not run.done:
                    try:
                        await asyncio.wait_for(run.cond.wait(), timeout=keepalive_sec)
                    except asyncio.TimeoutError:
                        break
                while idx < len(run.events):
                    ev_name, payload = run.events[idx]
                    batch.append((idx, ev_name, payload))
                    idx += 1
                is_done = run.done and idx >= len(run.events)

            if not batch and not is_done:
                yield ": keepalive\n\n"
                continue

            for ev_idx, ev_name, payload in batch:
                yield format_sse(ev_name, payload, event_id=ev_idx)

            if is_done:
                break
