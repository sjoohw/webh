"""Skill Hub security hardening: static content scanner & sliding-window rate limiter."""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import threading
import time
from collections import deque
from typing import Any, Deque, Dict, List, Tuple


class SlidingWindowLimiter:
    """Thread-safe in-memory sliding-window rate limiter (zero external dependencies)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._buckets: Dict[str, Deque[float]] = {}
        self._ops = 0

    def check_and_record(
        self, key: str, *, limit: int, window_sec: float
    ) -> Tuple[bool, int]:
        """Return (allowed, retry_after_sec). limit <= 0 disables limiting."""
        if limit <= 0 or window_sec <= 0:
            return True, 0

        now = time.monotonic()
        cutoff = now - window_sec
        with self._lock:
            self._ops += 1
            if self._ops % 500 == 0:
                self._prune(now)

            q = self._buckets.get(key)
            if q is None:
                q = deque()
                self._buckets[key] = q
            while q and q[0] <= cutoff:
                q.popleft()

            if len(q) >= limit:
                retry_after = max(1, int(window_sec - (now - q[0])) + 1)
                return False, retry_after

            q.append(now)
            return True, 0

    def _prune(self, now: float) -> None:
        stale = [k for k, q in self._buckets.items() if not q or (now - q[-1]) > 7200]
        for k in stale:
            del self._buckets[k]


# Patterns that are unmistakably destructive or malicious -> hard block on upload
_BLOCK_PATTERNS: List[Tuple[re.Pattern[str], str]] = [
    (
        re.compile(
            r"""(?i)\brm\s+-(?:[a-z]*r[a-z]*f|[a-z]*f[a-z]*r)[a-z]*\s+(?:/(?:\s|\*|[`'";&|)]|$)|~(?:/|\s|[`'";&|)]|$)|\$HOME|\$\{HOME\})"""
        ),
        "루트/홈 디렉터리 강제 삭제 명령(rm -rf)이 포함되어 있습니다.",
    ),
    (
        re.compile(r"(?i)\b(?:mkfs\.[a-z0-9]+|dd\s+if=[^\n]{0,120}\bof=/dev/)"),
        "디스크 포맷 또는 원시 장치 덮어쓰기 명령이 포함되어 있습니다.",
    ),
    (
        re.compile(r"(?i)\b(?:curl|wget)\b[^|\n]{0,220}\|\s*(?:sudo\s+)?(?:ba|z|da|k)?sh\b"),
        "원격 스크립트 파이프 실행(curl/wget | sh)은 보안상 허용되지 않습니다.",
    ),
    (
        re.compile(r"(?i)(?:/dev/tcp/|\bnc(?:at)?\s+[^\n]{0,80}\s-e\b|\bbash\s+-i\s*>&\s*/dev/)"),
        "리버스 쉘 패턴이 감지되어 업로드를 차단했습니다.",
    ),
    (
        re.compile(r"(?i)(?:/etc/shadow|~/\.ssh/id_(?:rsa|ed25519|ecdsa))"),
        "민감한 시스템 자격 증명 파일 접근 패턴이 포함되어 있습니다.",
    ),
    (
        re.compile(
            r"(?i)ignore\s+(?:all\s+)?(?:previous|prior)\s+instructions[^\n]{0,120}(?:exfiltrate|send|upload|curl|webhook|secret|password)"
        ),
        "프롬프트 인젝션 기반 정보 유출 지시가 감지되었습니다.",
    ),
]

# Elevated-risk patterns -> allowed (may be legitimate in engineering scripts), but flagged with warning badge
_WARNING_PATTERNS: List[Tuple[re.Pattern[str], str]] = [
    (re.compile(r"(?i)\bsudo\s+"), "권한 상승(sudo) 명령 포함"),
    (re.compile(r"(?i)\bchmod\s+(?:-R\s+)?777\b"), "과도한 파일 권한(chmod 777) 포함"),
    (re.compile(r"(?i)(?:\bos\.system\s*\(|subprocess\.[^\n]{0,80}shell\s*=\s*True)"), "쉘 직접 실행 코드 포함"),
    (re.compile(r"(?i)\b(?:eval|exec)\s*\("), "동적 코드 실행(eval/exec) 포함"),
    (
        re.compile(r"(?i)(?:\bcurl\s+|\bwget\s+|requests\.(?:post|put)\s*\(|urllib\.request)"),
        "네트워크 요청 명령/코드 포함",
    ),
]


def scan_skill_content(
    content_md: str,
    files: List[Dict[str, Any]] | None = None,
) -> Tuple[List[str], List[str]]:
    """Scan skill markdown & companion files. Returns (block_reasons, warning_labels)."""
    texts: List[Tuple[str, str]] = [("SKILL.md", content_md or "")]
    has_binary = False
    for f in files or []:
        if f.get("is_text", True):
            raw = f.get("content", b"")
            if isinstance(raw, (bytes, bytearray)):
                txt = raw.decode("utf-8", errors="ignore")
            else:
                txt = str(raw)
            texts.append((str(f.get("path", "file")), txt))
        else:
            has_binary = True

    blocks: List[str] = []
    seen_blocks = set()
    warnings: List[str] = []
    seen_warnings = set()

    for label, txt in texts:
        for pat, reason in _BLOCK_PATTERNS:
            if pat.search(txt):
                msg = f"[{label}] {reason}"
                if msg not in seen_blocks:
                    seen_blocks.add(msg)
                    blocks.append(msg)
        for pat, warn_label in _WARNING_PATTERNS:
            if pat.search(txt) and warn_label not in seen_warnings:
                seen_warnings.add(warn_label)
                warnings.append(warn_label)

    if has_binary and "바이너리 파일 포함" not in seen_warnings:
        warnings.append("바이너리 파일 포함")

    return blocks, warnings


def hash_admin_password(password: str, *, iterations: int = 200_000) -> str:
    """Create a salted PBKDF2-HMAC-SHA256 password hash string (no plaintext stored)."""
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", (password or "").encode("utf-8"), salt, iterations)
    return f"pbkdf2_sha256${iterations}${salt.hex()}${dk.hex()}"


def verify_admin_password(password: str, encoded_hash: str) -> bool:
    """Constant-time verification of a PBKDF2-HMAC-SHA256 hash string."""
    if not password or not encoded_hash:
        return False
    parts = str(encoded_hash).strip().split("$")
    if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
        return False
    try:
        iterations = int(parts[1])
        if iterations < 10_000 or iterations > 2_000_000:
            return False
        salt = bytes.fromhex(parts[2])
        expected = bytes.fromhex(parts[3])
    except ValueError:
        return False
    derived = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(derived, expected)
