"""Server-managed categorized skills loader (`Default/` + dynamic Tech category folders).

Directory structure under DEFAULT_SKILLS_DIR:
  default_skills/
    Default/                    # Default category (default_enabled=True)
      large-log-triage.md       # Flat markdown skill
      common-bundle/            # Multi-file skill bundle (contains SKILL.md)
        SKILL.md
        examples/run.sp
    <TechCategory>/             # Any other subfolder becomes a Tech category (default_enabled=False)
      corner-guide.md
      sram-margin/
        SKILL.md
        scripts/parse.py

Backward compatibility:
  Root-level .md files (except README.md) and root-level <slug>/SKILL.md folders
  are also recognized and grouped under the "Default" category.
"""

from __future__ import annotations

import base64
from datetime import date
import posixpath
import re
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from server.response_styles import is_response_style_managed_slug
from server.skill_domains import server_skill_domain

_CATALOG_CACHE_LOCK = threading.Lock()
# resolved_dir -> {"day": "YYYY-MM-DD", "scanned_at": monotonic, "skills": [...], "categories": [...]}
_CATALOG_CACHE: Dict[str, Dict[str, Any]] = {}

DEFAULT_CATEGORY = "Default"
_IGNORED_ROOT_FILES = {"readme.md"}
_IGNORED_DIRS = {".git", "__pycache__", "__MACOSX"}
_MAX_COMPANION_BYTES = 1 * 1024 * 1024  # 1 MB
_SAFE_SEGMENT_RE = re.compile(r"^[\w.\-]+$", re.UNICODE)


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


def _valid_segment(raw: str, strip_md: bool = False) -> Optional[str]:
    s = (raw or "").strip()
    if strip_md and s.lower().endswith(".md"):
        s = s[:-3]
    if not s or s in (".", "..") or ".." in s or "/" in s or "\\" in s:
        return None
    if not _SAFE_SEGMENT_RE.match(s):
        return None
    return s


def _fallback_desc(body: str, title: str) -> str:
    for ln in body.splitlines():
        s = ln.strip()
        if s and not s.startswith("#"):
            return s[:160]
    return f"{title} 기본 스킬"


def _is_default_category(category: str) -> bool:
    return category.strip().lower() == DEFAULT_CATEGORY.lower()


def _make_skill_key(category: str, name: str) -> str:
    """Canonical skill slug: '<name>' for Default category, '<Category>/<name>' for Tech categories."""
    if _is_default_category(category):
        return name
    return f"{category}/{name}"


def _build_skill_entry(
    *,
    category: str,
    name: str,
    content_md: str,
    comp_files: List[Dict[str, Any]],
    include_content: bool = False,
) -> Dict[str, Any]:
    meta, body = _parse_frontmatter_lite(content_md)
    title = meta.get("title") or name
    desc = meta.get("description") or _fallback_desc(body, title)
    default_on = _is_default_category(category)
    entry: Dict[str, Any] = {
        "slug": _make_skill_key(category, name),
        "name": name,
        "category": DEFAULT_CATEGORY if default_on else category,
        "domain": server_skill_domain({"domain": meta.get("domain"), "category": category}),
        "default_enabled": default_on,
        "title": title,
        "description": desc,
        "tags": meta.get("tags") or [],
        "files": comp_files,
        "file_count": len(comp_files),
        "is_default": True,
    }
    if include_content:
        entry["content_md"] = content_md
    return entry


def _scan_skills_in_dir(
    folder: Path, category: str, by_key: Dict[str, Dict[str, Any]], dir_keys: Dict[str, bool]
) -> None:
    try:
        entries = list(folder.iterdir())
    except OSError:
        return

    for entry in entries:
        ename = entry.name
        if ename.startswith(".") or ename in _IGNORED_DIRS or entry.is_symlink():
            continue

        if entry.is_dir():
            name = _valid_segment(ename)
            if not name:
                continue
            md_path = _find_dir_skill_md(entry)
            if not md_path:
                continue
            try:
                content_md = md_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            key = _make_skill_key(category, name)
            comp_files = _collect_companion_files(entry, md_path.name)
            by_key[key] = _build_skill_entry(
                category=category, name=name, content_md=content_md, comp_files=comp_files
            )
            dir_keys[key] = True
            continue

        if entry.is_file() and ename.lower().endswith(".md"):
            if ename.lower() in _IGNORED_ROOT_FILES:
                continue
            name = _valid_segment(ename, strip_md=True)
            if not name:
                continue
            key = _make_skill_key(category, name)
            if dir_keys.get(key):
                continue
            try:
                content_md = entry.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            by_key[key] = _build_skill_entry(
                category=category, name=name, content_md=content_md, comp_files=[]
            )


def invalidate_default_skill_cache(base_dir: Optional[Path] = None) -> None:
    with _CATALOG_CACHE_LOCK:
        if base_dir is None:
            _CATALOG_CACHE.clear()
        else:
            key = str(Path(base_dir).resolve())
            _CATALOG_CACHE.pop(key, None)


def _list_catalog_one(
    base_dir: Path,
    *,
    force_refresh: bool = False,
    min_refresh_interval_sec: float = 0.0,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Return (skills, categories) from DEFAULT_SKILLS_DIR using an in-memory cache.

    - Normal chat turns hit memory cache (0 disk/NFS I/O).
    - Automatically rescans once per day when date rolls over (midnight).
    - Page load / manual refresh passes force_refresh=True (with optional storm cooldown).
    """
    root = Path(base_dir)
    if not root.exists() or not root.is_dir():
        return [], []

    cache_key = str(root.resolve())
    today = date.today().isoformat()
    now = time.monotonic()

    with _CATALOG_CACHE_LOCK:
        cached = _CATALOG_CACHE.get(cache_key)
        if cached is not None and cached["day"] == today:
            if not force_refresh:
                return list(cached["skills"]), list(cached["categories"])
            if min_refresh_interval_sec > 0 and (now - cached["scanned_at"]) < min_refresh_interval_sec:
                return list(cached["skills"]), list(cached["categories"])

    by_key: Dict[str, Dict[str, Any]] = {}
    dir_keys: Dict[str, bool] = {}
    discovered_categories: Dict[str, bool] = {}  # category_name -> default_enabled

    try:
        top_entries = list(root.iterdir())
    except OSError:
        return [], []

    # 1) Scan category folders first so Default/<slug> takes precedence over legacy root/<slug>
    for entry in top_entries:
        ename = entry.name
        if ename.startswith(".") or ename in _IGNORED_DIRS or entry.is_symlink():
            continue
        if not entry.is_dir():
            continue

        # Direct SKILL.md inside top-level dir -> legacy root multi-file skill under Default
        if _find_dir_skill_md(entry) is not None:
            continue

        cat_name = _valid_segment(ename)
        if not cat_name:
            continue
        canonical_cat = DEFAULT_CATEGORY if _is_default_category(cat_name) else cat_name
        discovered_categories[canonical_cat] = _is_default_category(canonical_cat)
        _scan_skills_in_dir(entry, canonical_cat, by_key, dir_keys)

    # 2) Backward-compatible scan for legacy root-level .md and <slug>/SKILL.md -> Default
    for entry in top_entries:
        ename = entry.name
        if ename.startswith(".") or ename in _IGNORED_DIRS or entry.is_symlink():
            continue

        if entry.is_dir():
            md_path = _find_dir_skill_md(entry)
            if md_path is None:
                continue
            name = _valid_segment(ename)
            if not name:
                continue
            key = _make_skill_key(DEFAULT_CATEGORY, name)
            if key in by_key:
                continue
            try:
                content_md = md_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            comp_files = _collect_companion_files(entry, md_path.name)
            by_key[key] = _build_skill_entry(
                category=DEFAULT_CATEGORY, name=name, content_md=content_md, comp_files=comp_files
            )
            dir_keys[key] = True
            discovered_categories[DEFAULT_CATEGORY] = True
            continue

        if entry.is_file() and ename.lower().endswith(".md"):
            if ename.lower() in _IGNORED_ROOT_FILES:
                continue
            name = _valid_segment(ename, strip_md=True)
            if not name:
                continue
            key = _make_skill_key(DEFAULT_CATEGORY, name)
            if key in by_key:
                continue
            try:
                content_md = entry.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            by_key[key] = _build_skill_entry(
                category=DEFAULT_CATEGORY, name=name, content_md=content_md, comp_files=[]
            )
            discovered_categories[DEFAULT_CATEGORY] = True

    skills = sorted(
        (
            sk
            for sk in by_key.values()
            if not (sk["default_enabled"] and is_response_style_managed_slug(sk["slug"]))
        ),
        key=lambda x: (0 if x["default_enabled"] else 1, x["category"].lower(), x["name"].lower()),
    )

    counts: Dict[str, int] = {cat: 0 for cat in discovered_categories}
    for sk in skills:
        counts[sk["category"]] = counts.get(sk["category"], 0) + 1

    categories = [
        {
            "name": cat,
            "default_enabled": discovered_categories[cat],
            "count": counts.get(cat, 0),
        }
        for cat in sorted(
            discovered_categories.keys(),
            key=lambda c: (0 if _is_default_category(c) else 1, c.lower()),
        )
    ]
    with _CATALOG_CACHE_LOCK:
        _CATALOG_CACHE[cache_key] = {
            "day": today,
            "scanned_at": time.monotonic(),
            "skills": skills,
            "categories": categories,
        }
    return list(skills), list(categories)


SkillRoots = Union[Path, str, Sequence[Union[Path, str]]]


def _as_roots(base_dir: SkillRoots) -> List[Path]:
    if isinstance(base_dir, (str, Path)):
        return [Path(base_dir)]
    return [Path(p) for p in (base_dir or [])]


def list_default_skill_catalog(
    base_dir: SkillRoots,
    *,
    force_refresh: bool = False,
    min_refresh_interval_sec: float = 0.0,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Merge the catalogs of one or more skill roots (SERVER_SKILLS_DIR + SERVER_SKILLS_EXTRA_DIRS).

    Each root keeps its own cache. A slug found in an earlier root hides the same slug in later roots.
    """
    roots = _as_roots(base_dir)
    if len(roots) == 1:
        return _list_catalog_one(
            roots[0], force_refresh=force_refresh, min_refresh_interval_sec=min_refresh_interval_sec
        )
    by_slug: Dict[str, Dict[str, Any]] = {}
    cat_default: Dict[str, bool] = {}
    for root in roots:
        skills, categories = _list_catalog_one(
            root, force_refresh=force_refresh, min_refresh_interval_sec=min_refresh_interval_sec
        )
        for cat in categories:
            cat_default.setdefault(cat["name"], bool(cat["default_enabled"]))
        for sk in skills:
            by_slug.setdefault(sk["slug"], sk)
    skills = sorted(
        by_slug.values(),
        key=lambda x: (0 if x["default_enabled"] else 1, x["category"].lower(), x["name"].lower()),
    )
    counts: Dict[str, int] = {cat: 0 for cat in cat_default}
    for sk in skills:
        counts[sk["category"]] = counts.get(sk["category"], 0) + 1
    categories = [
        {"name": cat, "default_enabled": cat_default.get(cat, _is_default_category(cat)), "count": counts[cat]}
        for cat in sorted(counts.keys(), key=lambda c: (0 if _is_default_category(c) else 1, c.lower()))
    ]
    return skills, categories


def list_default_skills(base_dir: SkillRoots) -> List[Dict[str, Any]]:
    skills, _ = list_default_skill_catalog(base_dir)
    return skills


def _find_category_dir(root: Path, category: str) -> Optional[Path]:
    direct = root / category
    if direct.is_dir() and not direct.is_symlink() and _find_dir_skill_md(direct) is None:
        return direct
    if _is_default_category(category):
        try:
            for entry in root.iterdir():
                if (
                    entry.is_dir()
                    and not entry.is_symlink()
                    and _is_default_category(entry.name)
                    and _find_dir_skill_md(entry) is None
                ):
                    return entry
        except OSError:
            pass
    return None


def _resolve_skill_location(base_dir: Path, slug: str) -> Optional[Tuple[str, str, Optional[Path], Optional[Path]]]:
    """Resolve slug into (category, name, skill_dir_or_none, flat_md_or_none)."""
    raw = (slug or "").strip().replace("\\", "/").strip("/")
    if not raw or "\x00" in raw:
        return None
    parts = [p for p in raw.split("/") if p]
    if len(parts) == 1:
        name = _valid_segment(parts[0], strip_md=True)
        if not name:
            return None
        # Check Default/ subfolder first, then root (backward compat)
        def_dir = _find_category_dir(base_dir, DEFAULT_CATEGORY)
        search_roots = [d for d in (def_dir, base_dir) if d is not None]
        for sr in search_roots:
            cand_dir = sr / name
            if cand_dir.is_dir() and not cand_dir.is_symlink() and _find_dir_skill_md(cand_dir) is not None:
                return DEFAULT_CATEGORY, name, cand_dir, None
            cand_md = sr / f"{name}.md"
            if cand_md.is_file() and not cand_md.is_symlink() and cand_md.name.lower() not in _IGNORED_ROOT_FILES:
                return DEFAULT_CATEGORY, name, None, cand_md
        return None

    if len(parts) == 2:
        cat = _valid_segment(parts[0])
        name = _valid_segment(parts[1], strip_md=True)
        if not cat or not name:
            return None
        cat_dir = _find_category_dir(base_dir, cat)
        if cat_dir is None:
            return None
        canonical_cat = DEFAULT_CATEGORY if _is_default_category(cat_dir.name) else cat_dir.name
        cand_dir = cat_dir / name
        if cand_dir.is_dir() and not cand_dir.is_symlink() and _find_dir_skill_md(cand_dir) is not None:
            return canonical_cat, name, cand_dir, None
        cand_md = cat_dir / f"{name}.md"
        if cand_md.is_file() and not cand_md.is_symlink() and cand_md.name.lower() not in _IGNORED_ROOT_FILES:
            return canonical_cat, name, None, cand_md
        return None

    return None


def read_default_skill(base_dir: SkillRoots, slug: str, rel_path: str = "") -> Optional[Dict[str, Any]]:
    """Read a server default/tech skill's SKILL.md or a companion file; the first root that has the slug wins."""
    for root in _as_roots(base_dir):
        if root.is_dir() and _resolve_skill_location(root, slug) is not None:
            return _read_skill_one(root, slug, rel_path)
    return None


def _read_skill_one(base_dir: Path, slug: str, rel_path: str = "") -> Optional[Dict[str, Any]]:
    root = Path(base_dir)
    if not root.exists() or not root.is_dir():
        return None

    loc = _resolve_skill_location(root, slug)
    if loc is None:
        return None
    category, name, skill_dir, flat_md = loc

    try:
        real_root = root.resolve()
    except OSError:
        return None

    if rel_path:
        clean_rel = _normalize_rel_path(rel_path)
        if not clean_rel or skill_dir is None:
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
            "slug": _make_skill_key(category, name),
            "name": name,
            "category": category,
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

    if skill_dir is not None:
        md_path = _find_dir_skill_md(skill_dir)
        if md_path is None:
            return None
        try:
            content_md = md_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        comp_files = _collect_companion_files(skill_dir, md_path.name)
        return _build_skill_entry(
            category=category,
            name=name,
            content_md=content_md,
            comp_files=comp_files,
            include_content=True,
        )

    if flat_md is not None:
        try:
            content_md = flat_md.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        return _build_skill_entry(
            category=category,
            name=name,
            content_md=content_md,
            comp_files=[],
            include_content=True,
        )

    return None
