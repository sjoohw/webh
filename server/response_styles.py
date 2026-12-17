"""Korean-optimized response style registry (fluent / concise / caveman)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Dict, Optional, Set

RESPONSE_STYLES_DIR = Path(__file__).resolve().parent / "prompts" / "response_styles"

VALID_RESPONSE_STYLES = ("fluent", "concise", "caveman")

# Default/local skill slugs managed exclusively by Settings -> Response Style
# (hidden from the regular server Default skills list to avoid duplicate/conflicting toggles)
STYLE_OVERRIDE_SLUGS: Dict[str, tuple] = {
    "fluent": ("fluent-korean", "fluent_korean", "korean-fluent"),
    "concise": ("concise-korean", "concise_korean"),
    "caveman": ("caveman-korean", "caveman_korean"),
}

FLUENT_STYLE_SLUGS: Set[str] = set(STYLE_OVERRIDE_SLUGS["fluent"])
RESPONSE_STYLE_MANAGED_SLUGS: Set[str] = {
    slug for slugs in STYLE_OVERRIDE_SLUGS.values() for slug in slugs
}

_FALLBACK_PROMPTS: Dict[str, str] = {
    "fluent": (
        "## 응답 스타일: 유창 (Fluent Korean)\n"
        "- 자연스럽고 명확한 한국어 존댓말로 배경·원인·해결 절차를 구조화해 설명하세요.\n"
        "- 파일 경로, 파라미터, 명령어, 코드, 수치는 100% 정확하게 유지하세요."
    ),
    "concise": (
        "## 응답 스타일: 용건만 (Key Message · 한국어 최적화)\n"
        "- 인사·서론·마무리·배경 설명을 생략하고 핵심 결론(Key Message)과 조치만 개조식(불릿/표)으로 제시하세요.\n"
        "- 파일 경로, 파라미터, 명령어, 코드, 수치, 필수 체크리스트 표는 100% 정확하게 유지하세요."
    ),
    "caveman": (
        "## 응답 스타일: 단어만 (Caveman · 한국어 전보체)\n"
        "- 인사·존댓말·서술형 문장·불필요한 조사를 제거하고 `라벨: 핵심어 → 조치` 형태의 초압축 명사구/불릿만 출력하세요.\n"
        "- 코드, 명령어, 파일 경로, 줄 번호, 파라미터, 수치·단위, 필수 표는 절대 생략하지 말고 100% 정확하게 유지하세요."
    ),
}

_CACHE: Dict[str, str] = {}


def normalize_response_style(raw: str = "") -> str:
    val = str(raw or "").strip().lower()
    if val in VALID_RESPONSE_STYLES:
        return val
    return "fluent"


def _strip_frontmatter(md_text: str) -> str:
    text = (md_text or "").lstrip("\ufeff")
    m = re.match(r"^---\s*\r?\n.*?\r?\n---\s*\r?\n?(.*)$", text, flags=re.DOTALL)
    return (m.group(1) if m else text).strip()


def _read_server_override_style(style: str, default_skills_dir: Optional[Path]) -> str:
    """If the server's DEFAULT_SKILLS_DIR has a custom fluent-korean / concise-korean / caveman-korean, use it."""
    if not default_skills_dir:
        return ""
    roots = [default_skills_dir] if isinstance(default_skills_dir, (str, Path)) else list(default_skills_dir)
    slugs = STYLE_OVERRIDE_SLUGS.get(style, ())
    search_bases = [b for r in roots for b in (Path(r) / "Default", Path(r))]
    for base in search_bases:
        if not base.exists() or not base.is_dir():
            continue
        for slug in slugs:
            for cand in (base / f"{slug}.md", base / slug / "SKILL.md", base / slug / "skill.md"):
                if cand.is_file() and not cand.is_symlink():
                    try:
                        body = _strip_frontmatter(cand.read_text(encoding="utf-8", errors="replace"))
                        if body:
                            return body
                    except OSError:
                        pass
    return ""


def get_response_style_prompt(style: str, default_skills_dir: Optional[Path] = None) -> str:
    norm = normalize_response_style(style)
    override_body = _read_server_override_style(norm, default_skills_dir)
    if override_body:
        label = {"fluent": "유창 (Fluent Korean)", "concise": "용건만 (Key Message)", "caveman": "단어만 (Caveman)"}[norm]
        return f"## 응답 스타일: {label}\n{override_body}"
    if norm in _CACHE:
        return _CACHE[norm]
    md_path = RESPONSE_STYLES_DIR / f"{norm}.md"
    if md_path.is_file():
        try:
            body = _strip_frontmatter(md_path.read_text(encoding="utf-8"))
            if body:
                _CACHE[norm] = body
                return body
        except OSError:
            pass
    fallback = _FALLBACK_PROMPTS.get(norm, _FALLBACK_PROMPTS["fluent"])
    _CACHE[norm] = fallback
    return fallback


def is_response_style_managed_slug(slug: str) -> bool:
    """True when slug is controlled by Settings -> Response Style (hidden from Default skills UI)."""
    return str(slug or "").strip().lower() in RESPONSE_STYLE_MANAGED_SLUGS


def should_suppress_default_skill_for_style(slug: str, style: str) -> bool:
    """Suppress style-managed slugs from skill catalogs so Settings -> Response Style is single source of truth."""
    return is_response_style_managed_slug(slug)
