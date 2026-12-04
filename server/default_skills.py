"""Server-managed default skills directory loader (flat .md or <slug>/SKILL.md bundles)."""

from __future__ import annotations

import base64
import posixpath
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_IGNORED_ROOT_FILES = {"readme.md"}
_IGNORED_DIRS = {".git", "__pycache__", "__MACOSX"}
_MAX_COMPANION_BYTES = 1 * 1024 * 1024  # 1 MB
_SAFE_SLUG_RE = re.compile(r"^[\w.\-]+$", re.UNICODE)


def _parse_frontmatter_lite(md_text: str) -> Tuple[Dict[str, Any], str]:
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


def _find_dir_skill_md(skill_dir: Path) -> Optional[Path]:
    for name in ("SKILL.md", "skill.md"):
        cand = skill_dir / name
        if cand.is_file() and not cand.is_symlink():
            return cand
    try:
        for child in skill_dir.iterdir():
            if child.is_file() and not child.is_symlink() and child.name.lower() == "skill.md":
                return child
    except OSError:
        return None
    return None


def _collect_companion_files(skill_dir: Path, main_md_name: str) -> List[Dict[str, Any]]:
    files: List[Dict[str, Any]] = []
    main_lower = main_md_name.lower()
    try:
        for p in skill_dir.rglob("*"):
            if p.is_symlink() or not p.is_file():
                continue
            rel_parts = p.relative_to(skill_dir).parts
            if any(part in _IGNORED_DIRS or part.startswith(".") for part in rel_parts):
                continue
            rel_posix = "/".join(rel_parts)
            if rel_posix.lower() == main_lower:
                continue
            try:
                sz = p.stat().st_size
            except OSError:
                continue
            files.append({"path": rel_posix, "size": int(sz)})
    except OSError:
        pass
    files.sort(key=lambda x: x["path"])
    return files


def _normalize_rel_path(raw: str) -> Optional[str]:
    if not raw or "\x00" in raw:
        return None
    s = raw.replace("\\", "/").strip()
    if s.startswith("/") or re.match(r"^[a-zA-Z]:", s):
        return None
    while s.startswith("./"):
        s = s[2:]
    parts = [p for p in s.split("/") if p != ""]
    if not parts or any(p in (".", "..") for p in parts):
        return None
    cleaned = posixpath.normpath("/".join(parts))
    if cleaned in (".", "..") or cleaned.startswith("../") or cleaned.startswith("/"):
        return None
    return cleaned


def _valid_slug(raw: str) -> Optional[str]:
    s = (raw or "").strip()
    if s.lower().endswith(".md"):
        s = s[:-3]
    if not s or s in (".", "..") or ".." in s or "/" in s or "\\" in s:
        return None
    if not _SAFE_SLUG_RE.match(s):
        return None
    return s


def list_default_skills(base_dir: Path) -> List[Dict[str, Any]]:
    """Scan server default skills directory dynamically (supports flat .md and <slug>/SKILL.md)."""
    root = Path(base_dir)
    if not root.exists() or not root.is_dir():
        return []

    by_slug: Dict[str, Dict[str, Any]] = {}
    is_dir_skill: Dict[str, bool] = {}

    try:
        entries = list(root.iterdir())
    except OSError:
        return []

    for entry in entries:
        name = entry.name
        if name.startswith(".") or name in _IGNORED_DIRS or entry.is_symlink():
            continue

        if entry.is_dir():
            slug = _valid_slug(name)
            if not slug:
                continue
            md_path = _find_dir_skill_md(entry)
            if not md_path:
                continue
            try:
                content_md = md_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            meta, body = _parse_frontmatter_lite(content_md)
            comp_files = _collect_companion_files(entry, md_path.name)
            title = meta.get("title") or slug
            desc = meta.get("description") or _fallback_desc(body, title)
            by_slug[slug] = {
                "slug": slug,
                "title": title,
                "description": desc,
                "tags": meta.get("tags") or [],
                "files": comp_files,
                "file_count": len(comp_files),
                "is_default": True,
            }
            is_dir_skill[slug] = True
            continue

        if entry.is_file() and name.lower().endswith(".md"):
            if name.lower() in _IGNORED_ROOT_FILES:
                continue
            slug = _valid_slug(name[:-3])
            if not slug or is_dir_skill.get(slug):
                continue
            try:
                content_md = entry.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            meta, body = _parse_frontmatter_lite(content_md)
            title = meta.get("title") or slug
            desc = meta.get("description") or _fallback_desc(body, title)
            by_slug[slug] = {
                "slug": slug,
                "title": title,
                "description": desc,
                "tags": meta.get("tags") or [],
                "files": [],
                "file_count": 0,
                "is_default": True,
            }

    return sorted(by_slug.values(), key=lambda x: x["slug"])


def _fallback_desc(body: str, title: str) -> str:
    for ln in body.splitlines():
        s = ln.strip()
        if s and not s.startswith("#"):
            return s[:160]
    return f"{title} 기본 스킬"


def read_default_skill(base_dir: Path, slug: str, rel_path: str = "") -> Optional[Dict[str, Any]]:
    """Read a server default skill's SKILL.md or one of its companion files safely."""
    clean_slug = _valid_slug(slug)
    if not clean_slug:
        return None
    root = Path(base_dir)
    if not root.exists() or not root.is_dir():
        return None

    try:
        real_root = root.resolve()
    except OSError:
        return None

    skill_dir = root / clean_slug
    is_dir = skill_dir.is_dir() and not skill_dir.is_symlink()

    if rel_path:
        clean_rel = _normalize_rel_path(rel_path)
        if not clean_rel or not is_dir:
            return None
        target = (skill_dir / clean_rel).resolve()
        try:
            real_skill_dir = skill_dir.resolve()
            target.relative_to(real_skill_dir)
            real_skill_dir.relative_to(real_root)
        except ValueError:
            return None
        if not target.is_file() or target.is_symlink():
            return None
        try:
            raw = target.read_bytes()
        except OSError:
            return None
        if len(raw) > _MAX_COMPANION_BYTES:
            return {"error": "부속 파일 크기가 허용 한도(1MB)를 초과했습니다."}
        is_text = b"\x00" not in raw
        text_val = ""
        if is_text:
            try:
                text_val = raw.decode("utf-8")
            except UnicodeDecodeError:
                is_text = False
        res: Dict[str, Any] = {
            "slug": clean_slug,
            "path": clean_rel,
            "size": len(raw),
            "is_text": is_text,
            "is_default": True,
        }
        if is_text:
            res["content"] = text_val
        else:
            res["content_b64"] = base64.b64encode(raw).decode("ascii")
        return res

    if is_dir:
        md_path = _find_dir_skill_md(skill_dir)
        if md_path:
            try:
                content_md = md_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                return None
            meta, body = _parse_frontmatter_lite(content_md)
            comp_files = _collect_companion_files(skill_dir, md_path.name)
            title = meta.get("title") or clean_slug
            return {
                "slug": clean_slug,
                "title": title,
                "description": meta.get("description") or _fallback_desc(body, title),
                "tags": meta.get("tags") or [],
                "content_md": content_md,
                "files": comp_files,
                "file_count": len(comp_files),
                "is_default": True,
            }

    flat_path = root / f"{clean_slug}.md"
    if flat_path.is_file() and not flat_path.is_symlink() and flat_path.name.lower() not in _IGNORED_ROOT_FILES:
        try:
            content_md = flat_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        meta, body = _parse_frontmatter_lite(content_md)
        title = meta.get("title") or clean_slug
        return {
            "slug": clean_slug,
            "title": title,
            "description": meta.get("description") or _fallback_desc(body, title),
            "tags": meta.get("tags") or [],
            "content_md": content_md,
            "files": [],
            "file_count": 0,
            "is_default": True,
        }

    return None
