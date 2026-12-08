"""Server-global AGENTS.md loader (always-on team instructions, hidden from Skill Hub & skill lists)."""

from __future__ import annotations

import re
import threading
from pathlib import Path
from typing import Dict, Optional, Tuple

MAX_AGENTS_MD_CHARS = 16_000

_AGENTS_CACHE_LOCK = threading.Lock()
# resolved_path -> (mtime_ns, size_bytes, cleaned_text)
_AGENTS_CACHE: Dict[str, Tuple[int, int, str]] = {}


def _strip_html_comments(text: str) -> str:
    return re.sub(r"<!--[\s\S]*?-->", "", text or "").strip()


def load_server_agents_md(path: Optional[Path]) -> str:
    """Read server-global AGENTS.md with mtime/size cache (re-reads only when modified on disk).

    Returns empty string if the file does not exist or contains only HTML comments/whitespace.
    """
    if not path:
        return ""
    p = Path(path)
    try:
        st = p.stat()
    except OSError:
        return ""
    if not p.is_file():
        return ""

    key = str(p.resolve())
    mtime_ns = int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9)))
    size_bytes = int(st.st_size)

    with _AGENTS_CACHE_LOCK:
        cached = _AGENTS_CACHE.get(key)
        if cached and cached[0] == mtime_ns and cached[1] == size_bytes:
            return cached[2]

    try:
        raw = p.read_text(encoding="utf-8", errors="replace").lstrip("\ufeff")
    except OSError:
        return ""
    cleaned = _strip_html_comments(raw)[:MAX_AGENTS_MD_CHARS]
    with _AGENTS_CACHE_LOCK:
        _AGENTS_CACHE[key] = (mtime_ns, size_bytes, cleaned)
    return cleaned


def sanitize_user_agents_md(raw: Optional[str]) -> str:
    text = str(raw or "").lstrip("\ufeff").strip()
    if not text:
        return ""
    return text[:MAX_AGENTS_MD_CHARS]
