"""SQLite (WAL + FTS5) persistence layer for the shared Skill Hub.

Designed for RHEL 8 compatibility (including system SQLite 3.26 without JSON1):
automatically probes FTS5 and json_each availability and falls back cleanly.
"""

from __future__ import annotations

import base64
from datetime import date, datetime
import json
import math
import os
import re
import sqlite3
import time
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple


CORE_SCHEMA_SQL = """
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 10000;

CREATE TABLE IF NOT EXISTS skills (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    slug              TEXT NOT NULL UNIQUE,
    title             TEXT NOT NULL,
    description       TEXT NOT NULL,
    content_md        TEXT NOT NULL,
    category          TEXT NOT NULL DEFAULT 'Default',
    domain            TEXT NOT NULL DEFAULT 'hspice',
    version           TEXT NOT NULL DEFAULT '1.0',
    tags              TEXT NOT NULL DEFAULT '[]',
    author            TEXT NOT NULL,
    author_os_user    TEXT NOT NULL DEFAULT '',
    author_knox_id    TEXT NOT NULL DEFAULT '',
    updated_by        TEXT NOT NULL DEFAULT '',
    co_authors        TEXT NOT NULL DEFAULT '[]',
    security_warnings TEXT NOT NULL DEFAULT '[]',
    like_count        INTEGER NOT NULL DEFAULT 0,
    use_count         INTEGER NOT NULL DEFAULT 0,
    last_used_at      DATETIME DEFAULT NULL,
    llm_rating_count  INTEGER NOT NULL DEFAULT 0,
    llm_rating_sum    INTEGER NOT NULL DEFAULT 0,
    created_at        DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at        DATETIME DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS skill_likes (
    skill_id    INTEGER NOT NULL REFERENCES skills(id) ON DELETE CASCADE,
    user_id     TEXT NOT NULL,
    os_user     TEXT NOT NULL DEFAULT '',
    knox_id     TEXT NOT NULL DEFAULT '',
    created_at  DATETIME DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (skill_id, user_id)
);

CREATE TABLE IF NOT EXISTS skill_files (
    skill_id    INTEGER NOT NULL REFERENCES skills(id) ON DELETE CASCADE,
    rel_path    TEXT NOT NULL,
    content     BLOB NOT NULL,
    size_bytes  INTEGER NOT NULL,
    is_text     INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (skill_id, rel_path)
);

CREATE TABLE IF NOT EXISTS access_identity_pairs (
    knox_id       TEXT NOT NULL COLLATE NOCASE,
    os_user       TEXT NOT NULL COLLATE NOCASE,
    first_seen_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    last_seen_at  DATETIME DEFAULT CURRENT_TIMESTAMP,
    hit_count     INTEGER NOT NULL DEFAULT 1,
    action_count  INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (knox_id, os_user)
);

CREATE TABLE IF NOT EXISTS skill_comments (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    skill_id    INTEGER NOT NULL REFERENCES skills(id) ON DELETE CASCADE,
    parent_id   INTEGER DEFAULT NULL REFERENCES skill_comments(id) ON DELETE CASCADE,
    author      TEXT NOT NULL,
    os_user     TEXT NOT NULL DEFAULT '',
    knox_id     TEXT NOT NULL DEFAULT '',
    content     TEXT NOT NULL,
    deleted     INTEGER NOT NULL DEFAULT 0,
    created_at  DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_skill_comments_skill ON skill_comments(skill_id, id);

CREATE TABLE IF NOT EXISTS skill_notifications (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    recipient_os    TEXT NOT NULL DEFAULT '' COLLATE NOCASE,
    recipient_knox  TEXT NOT NULL DEFAULT '' COLLATE NOCASE,
    skill_id        INTEGER NOT NULL REFERENCES skills(id) ON DELETE CASCADE,
    comment_id      INTEGER NOT NULL REFERENCES skill_comments(id) ON DELETE CASCADE,
    kind            TEXT NOT NULL,
    actor           TEXT NOT NULL DEFAULT '',
    created_at      DATETIME DEFAULT CURRENT_TIMESTAMP,
    read_at         DATETIME DEFAULT NULL
);
CREATE INDEX IF NOT EXISTS idx_skill_notif_os ON skill_notifications(recipient_os, read_at);
CREATE INDEX IF NOT EXISTS idx_skill_notif_knox ON skill_notifications(recipient_knox, read_at);

-- Skill usage, aggregated per day (one row per skill/day/action/actor/channel, UPSERTed):
-- a usage hit is a single-row write, and the table stays small no matter how often skills run.
CREATE TABLE IF NOT EXISTS skill_use_daily (
    skill_id  INTEGER NOT NULL REFERENCES skills(id) ON DELETE CASCADE,
    day       TEXT NOT NULL,
    action    TEXT NOT NULL,
    actor     TEXT NOT NULL,
    channel   TEXT NOT NULL DEFAULT 'web',
    count     INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (skill_id, day, action, actor, channel)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_skill_use_daily_day ON skill_use_daily(day);

-- LLM self-ratings (1-5) after using a Hub skill: star histogram + up to 20 distinct opinions per
-- skill (a repeated opinion bumps `count` instead of adding a row)
CREATE TABLE IF NOT EXISTS skill_llm_rating_hist (
    skill_id  INTEGER NOT NULL REFERENCES skills(id) ON DELETE CASCADE,
    stars     INTEGER NOT NULL,
    count     INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (skill_id, stars)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS skill_llm_rating_notes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    skill_id    INTEGER NOT NULL REFERENCES skills(id) ON DELETE CASCADE,
    stars       INTEGER NOT NULL,
    reason      TEXT NOT NULL DEFAULT '',
    model       TEXT NOT NULL DEFAULT '',
    count       INTEGER NOT NULL DEFAULT 1,
    stars_sum   INTEGER NOT NULL DEFAULT 0,
    created_at  DATETIME DEFAULT CURRENT_TIMESTAMP,
    last_at     DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_skill_llm_rating_notes ON skill_llm_rating_notes(skill_id, id);

CREATE TABLE IF NOT EXISTS blacklisted_users (
    os_user    TEXT PRIMARY KEY COLLATE NOCASE,
    reason     TEXT NOT NULL DEFAULT '',
    added_by   TEXT NOT NULL DEFAULT '',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
"""

FTS5_SCHEMA_SQL = """
CREATE VIRTUAL TABLE IF NOT EXISTS skills_fts USING fts5(
    title,
    description,
    tags,
    content_md,
    content='skills',
    content_rowid='id'
);

CREATE TRIGGER IF NOT EXISTS skills_ai AFTER INSERT ON skills BEGIN
    INSERT INTO skills_fts(rowid, title, description, tags, content_md)
    VALUES (new.id, new.title, new.description, new.tags, new.content_md);
END;

CREATE TRIGGER IF NOT EXISTS skills_ad AFTER DELETE ON skills BEGIN
    INSERT INTO skills_fts(skills_fts, rowid, title, description, tags, content_md)
    VALUES ('delete', old.id, old.title, old.description, old.tags, old.content_md);
END;

CREATE TRIGGER IF NOT EXISTS skills_au AFTER UPDATE ON skills BEGIN
    INSERT INTO skills_fts(skills_fts, rowid, title, description, tags, content_md)
    VALUES ('delete', old.id, old.title, old.description, old.tags, old.content_md);
    INSERT INTO skills_fts(rowid, title, description, tags, content_md)
    VALUES (new.id, new.title, new.description, new.tags, new.content_md);
END;
"""


def slugify(text: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9가-힣._-]+", "-", text.strip().lower())
    cleaned = re.sub(r"\.{2,}", ".", cleaned)
    cleaned = re.sub(r"-{2,}", "-", cleaned).strip("-.")
    return cleaned or "untitled-skill"


def is_default_category_alias(raw: Optional[str]) -> bool:
    """True for any spelling that would read as the reserved "Default" category.

    Covers case/whitespace/punctuation variants ("default", "DEFAULT", " De-fault. ", "d e f a u l t")
    and the Korean "디폴트".
    """
    text = str(raw or "").strip()
    if not text:
        return False
    collapsed = re.sub(r"[^0-9a-z가-힣]+", "", text.lower())
    return collapsed in ("default", "디폴트")


def normalize_category(raw: Optional[str]) -> str:
    cleaned = re.sub(r"[\r\n\t/\\]+", " ", str(raw or "")).strip()
    cleaned = re.sub(r"\s{2,}", " ", cleaned)[:64]
    if not cleaned or is_default_category_alias(cleaned):
        return "Default"
    return cleaned


# Top-level grouping above the free-text Tech category. Values are fixed; existing skills are HSPICE.
SKILL_DOMAINS = ("hspice", "teg", "tcad", "common")
DEFAULT_SKILL_DOMAIN = "hspice"
_DOMAIN_ALIASES = {
    "hspice": "hspice", "spice": "hspice", "spicemate": "hspice",
    "teg": "teg", "tegmate": "teg",
    "tcad": "tcad", "tcadmate": "tcad",
    "common": "common", "공통": "common", "general": "common",
}


def normalize_domain(raw: Optional[str], default: str = DEFAULT_SKILL_DOMAIN) -> str:
    """Map any accepted spelling to one of SKILL_DOMAINS; unknown or empty -> ``default``."""
    key = re.sub(r"[^0-9a-z가-힣]+", "", str(raw or "").strip().lower())
    return _DOMAIN_ALIASES.get(key, default)


def disabled_domains() -> set:
    """Deployment-wide opt-out for skill discovery. Common skills remain available."""
    raw = os.getenv("DVCMATE_DISABLED_DOMAINS", "")
    return {normalize_domain(v, default="") for v in raw.split(",")} - {"", "common"}


class DuplicateSkillError(ValueError):
    """Raised when a skill with the same title or slug already exists in the same category/Tech."""


def normalize_version(raw: Optional[str]) -> str:
    s = re.sub(r"[^0-9A-Za-z._-]+", "", str(raw or "").strip().lstrip("vV"))[:24]
    return s or "1.0"


def bump_version(current: Optional[str]) -> str:
    ver = normalize_version(current)
    m = re.match(r"^(.*?)(\d+)$", ver)
    if m:
        prefix, num = m.group(1), int(m.group(2))
        return f"{prefix}{num + 1}"
    return f"{ver}.1"


_CO_AUTHOR_RE = re.compile(r"^[a-zA-Z0-9._-]{1,64}$")


def normalize_co_authors(
    raw: Any,
    primary_author: str = "",
    author_os_user: str = "",
) -> List[str]:
    """Normalize a list/string of co-author OS user IDs (deduped, primary author excluded)."""
    if not raw:
        return []
    tokens: List[str] = []
    if isinstance(raw, str):
        tokens = [p.strip() for p in re.split(r"[,;\s]+", raw) if p.strip()]
    elif isinstance(raw, (list, tuple, set)):
        for item in raw:
            for p in re.split(r"[,;\s]+", str(item or "")):
                if p.strip():
                    tokens.append(p.strip())
    excluded = {
        s.strip().lower()
        for s in (primary_author, author_os_user)
        if s and s.strip()
    }
    seen: set = set()
    result: List[str] = []
    for tok in tokens:
        clean = tok.lstrip("@").strip()
        if not clean or not _CO_AUTHOR_RE.match(clean):
            continue
        low = clean.lower()
        if low in excluded or low in seen:
            continue
        seen.add(low)
        result.append(clean)
        if len(result) >= 30:
            break
    return result


def _escape_like(val: str) -> str:
    return val.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


_QUERY_STOPWORDS = frozenset({
    # Korean conversational / helper fillers
    "안녕", "안녕하세요", "고마워", "감사", "감사합니다", "부탁", "부탁해", "부탁합니다",
    "해줘", "해주세요", "알려줘", "알려주세요", "보여줘", "설명해줘", "정리해줘",
    "확인해줘", "찾아줘", "만들어줘", "작성해줘", "어떻게", "무엇", "관련", "대한",
    "있는지", "있어", "있나요", "없어", "그냥", "지금", "여기", "이거", "저거", "이것",
    "좀", "한번", "다시", "계속", "먼저", "다음", "현재", "파일", "내용", "결과",
    "스킬", "작업", "문제", "진행", "사용", "방법", "기준", "기본", "요약",
    # English common stopwords
    "the", "and", "for", "with", "that", "this", "from", "have", "what", "how",
    "can", "you", "please", "help", "show", "tell", "make", "create", "check",
    "about", "into", "when", "where", "which", "your", "file", "skill", "skills",
    "default", "using", "used", "need", "want", "find",
})

_KO_PARTICLE_SUFFIXES = (
    "에서는", "으로는", "에게는", "에서도", "으로서", "으로써",
    "에서", "으로", "에게", "까지", "부터", "처럼", "보다", "하고", "이랑", "라는",
    "은", "는", "이", "가", "을", "를", "의", "에", "로", "와", "과", "도", "만",
)

_TOKEN_EXTRACT_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._+-]{1,40}|[가-힣]{2,20}")


def extract_query_terms(text: str, max_terms: int = 12) -> List[str]:
    """Extract informative Korean/English/SPICE tokens for FTS5 and lightweight routing."""
    if not text:
        return []
    raw_tokens = _TOKEN_EXTRACT_RE.findall(str(text))
    terms: List[str] = []
    seen: set = set()
    for raw in raw_tokens:
        tok = raw.strip("._+-").lower()
        if len(tok) < 2:
            continue
        # Light Korean particle stripping (e.g. "수렴오류를" -> "수렴오류")
        if re.fullmatch(r"[가-힣]+", tok) and len(tok) >= 3:
            for suf in _KO_PARTICLE_SUFFIXES:
                if tok.endswith(suf) and len(tok) - len(suf) >= 2:
                    tok = tok[: -len(suf)]
                    break
        if len(tok) < 2 or tok in _QUERY_STOPWORDS or tok.isdigit():
            continue
        if tok in seen:
            continue
        seen.add(tok)
        terms.append(tok)
        if len(terms) >= max_terms:
            break
    return terms


_FRONTMATTER_RE = re.compile(r"\A\ufeff?---[ \t]*\r?\n.*?\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)


def strip_frontmatter(md: str) -> str:
    """Drop a leading YAML frontmatter block (name/title/category/tags/author...). Every Hub skill
    has the same keys there, so leaving it in makes unrelated skills look similar."""
    return _FRONTMATTER_RE.sub("", md or "", count=1)


# Skill-to-skill similarity (related skills / duplicate warning) = IDF-weighted Jaccard over each
# skill's title + tags + description terms. Terms every skill shares ("hspice", "sram") weigh ~0, and
# long tag lists / descriptions don't help because the score divides by the union of both sides.
SIMILAR_MIN_RATIO = 0.15  # realistic data: clearly similar pairs ~20-30%, unrelated same-domain pairs <= 6%
SIMILAR_MIN_SHARED = 2  # distinct shared terms that actually carry weight

# Terms found in more than this share of Hub skills (e.g. "hspice") say nothing about similarity
COMMON_TERM_MAX_DOC_RATIO = 0.4
COMMON_TERM_MIN_SKILLS = 20  # on tiny Hubs every term looks "common"; the strict rules below suffice


def score_text_against_terms(
    terms: List[str],
    *,
    title: str = "",
    description: str = "",
    tags: Optional[List[str]] = None,
    category: str = "",
    content_md: str = "",
) -> Tuple[float, List[str]]:
    """Compute weighted keyword overlap score and matched terms (case-insensitive)."""
    if not terms:
        return 0.0, []
    t_low = (title or "").lower()
    d_low = (description or "").lower()
    c_low = (category or "").lower()
    tag_list = [str(x).lower() for x in (tags or []) if str(x).strip()]
    tag_blob = " ".join(tag_list)
    body_low = strip_frontmatter(content_md or "")[:8000].lower()

    score = 0.0
    matched: List[str] = []
    for term in terms:
        hit = False
        if term in t_low:
            score += 4.0
            hit = True
        if any(term == tg or term in tg for tg in tag_list) or term in tag_blob:
            score += 3.0
            hit = True
        if c_low and c_low != "default" and (term == c_low or term in c_low):
            score += 2.5
            hit = True
        if term in d_low:
            score += 2.2
            hit = True
        if body_low and term in body_low:
            score += 1.0
            hit = True
        if hit:
            matched.append(term)
    return score, matched


_NETWORK_FS_TYPES = frozenset({
    "nfs", "nfs4", "autofs", "cifs", "smb", "smb3", "gpfs", "lustre", "ceph", "fuse.sshfs", "glusterfs",
})


def is_network_filesystem(target_path: Path) -> bool:
    """Detect whether target_path resides on NFS/network storage (Linux /proc/mounts)."""
    mounts_file = Path("/proc/mounts")
    if not mounts_file.is_file():
        return False
    try:
        resolved = str(Path(target_path).resolve())
        best_mp = ""
        best_fstype = ""
        for line in mounts_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            parts = line.split()
            if len(parts) < 3:
                continue
            mp = parts[1].replace("\\040", " ")
            fstype = parts[2].lower()
            if resolved == mp or resolved.startswith(mp.rstrip("/") + "/") or mp == "/":
                if len(mp) > len(best_mp):
                    best_mp = mp
                    best_fstype = fstype
        return best_fstype in _NETWORK_FS_TYPES
    except OSError:
        return False


class SkillDB:
    def __init__(self, db_path: Path, *, journal_mode: str = "AUTO"):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._requested_journal_mode = str(journal_mode or "AUTO").strip().upper()
        self.is_nfs = is_network_filesystem(self.db_path)
        self.journal_mode = "DELETE"
        self.last_backup_at: Optional[str] = None
        self.last_backup_error: str = ""
        self._has_fts5 = False
        self._has_json1 = False
        self._pair_last_write: Dict[Tuple[str, str], float] = {}
        self._blacklist_cache: set = set()
        self._knox_owner_cache: Dict[str, str] = {}
        # (cache key, skill count, term -> #skills, skill id -> (category, title/tags/desc terms))
        self._known_accounts_cache: Tuple[float, Optional[set]] = (0.0, None)
        self._term_index_cache: Tuple[Any, int, Dict[str, int], Dict[int, Tuple[str, frozenset]]] = (None, 0, {}, {})
        self._init_schema()

    @contextmanager
    def connect(self, *, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=15.0,
            isolation_level=None if immediate else "",
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 10000;")
        try:
            if immediate:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _configure_journal_mode(self, conn: sqlite3.Connection) -> None:
        want = self._requested_journal_mode
        if want not in ("WAL", "DELETE"):
            # AUTO: avoid WAL (-shm mmap lock issues) on NFS; use WAL on local disk
            want = "DELETE" if self.is_nfs else "WAL"
        try:
            row = conn.execute(f"PRAGMA journal_mode = {want};").fetchone()
            actual = str(row[0]).upper() if row and row[0] else want
        except sqlite3.OperationalError:
            try:
                row = conn.execute("PRAGMA journal_mode = DELETE;").fetchone()
                actual = str(row[0]).upper() if row and row[0] else "DELETE"
            except sqlite3.OperationalError:
                actual = "DELETE"
        self.journal_mode = actual
        try:
            conn.execute("PRAGMA synchronous = NORMAL;")
        except sqlite3.OperationalError:
            pass

    def backup_daily(self, *, keep_days: int = 7, force: bool = False) -> Optional[Path]:
        """Perform an online SQLite hot backup into <db_dir>/backups/ and rotate old files."""
        if keep_days <= 0 or not self.db_path.is_file():
            return None
        backup_dir = self.db_path.parent / "backups"
        today_str = date.today().isoformat()
        target = backup_dir / f"{self.db_path.stem}_{today_str}.db"
        if target.is_file() and not force:
            if not self.last_backup_at:
                self.last_backup_at = today_str
            return target
        tmp_path = backup_dir / f".{target.name}.tmp"
        try:
            backup_dir.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(backup_dir, 0o700)
            except OSError:
                pass
            src = sqlite3.connect(str(self.db_path), timeout=15.0)
            dst = sqlite3.connect(str(tmp_path), timeout=15.0)
            try:
                src.backup(dst)
            finally:
                dst.close()
                src.close()
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
            os.replace(tmp_path, target)
            self.last_backup_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            self.last_backup_error = ""

            # Rotate old backups, keeping newest `keep_days`
            pattern = f"{self.db_path.stem}_*.db"
            existing = sorted(backup_dir.glob(pattern), key=lambda p: p.name, reverse=True)
            for old_file in existing[keep_days:]:
                try:
                    old_file.unlink()
                except OSError:
                    pass
            return target
        except Exception as exc:
            self.last_backup_error = str(exc)
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass
            return None

    def _init_schema(self) -> None:
        with self.connect() as conn:
            self._configure_journal_mode(conn)
            conn.executescript(CORE_SCHEMA_SQL)
            # Keep the notification table small: drop notifications read more than 90 days ago
            conn.execute(
                "DELETE FROM skill_notifications WHERE recipient_os = '' "
                "OR (read_at IS NOT NULL AND read_at < datetime('now', '-90 days'))"
            )
            # Usage stats older than ~13 months are not shown anywhere; keep the table bounded
            conn.execute("DELETE FROM skill_use_daily WHERE day < date('now', 'localtime', '-400 days')")
            # Auto-migrate older SQLite DBs cleanly
            skill_cols = {r["name"] for r in conn.execute("PRAGMA table_info(skills)").fetchall()}
            for col_name, col_def in (
                ("category", "TEXT NOT NULL DEFAULT 'Default'"),
                ("domain", "TEXT NOT NULL DEFAULT 'hspice'"),
                ("version", "TEXT NOT NULL DEFAULT '1.0'"),
                ("author_os_user", "TEXT NOT NULL DEFAULT ''"),
                ("author_knox_id", "TEXT NOT NULL DEFAULT ''"),
                ("updated_by", "TEXT NOT NULL DEFAULT ''"),
                ("co_authors", "TEXT NOT NULL DEFAULT '[]'"),
                ("security_warnings", "TEXT NOT NULL DEFAULT '[]'"),
                ("use_count", "INTEGER NOT NULL DEFAULT 0"),
                ("last_used_at", "DATETIME DEFAULT NULL"),
                ("llm_rating_count", "INTEGER NOT NULL DEFAULT 0"),
                ("llm_rating_sum", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if col_name not in skill_cols:
                    conn.execute(f"ALTER TABLE skills ADD COLUMN {col_name} {col_def}")

            note_cols = {r["name"] for r in conn.execute("PRAGMA table_info(skill_llm_rating_notes)").fetchall()}
            for col_name, col_def in (
                ("count", "INTEGER NOT NULL DEFAULT 1"),
                ("stars_sum", "INTEGER NOT NULL DEFAULT 0"),
                ("last_at", "DATETIME DEFAULT NULL"),
            ):
                if col_name not in note_cols:
                    conn.execute(f"ALTER TABLE skill_llm_rating_notes ADD COLUMN {col_name} {col_def}")

            pair_cols = {r["name"] for r in conn.execute("PRAGMA table_info(access_identity_pairs)").fetchall()}
            if "action_count" not in pair_cols:
                conn.execute("ALTER TABLE access_identity_pairs ADD COLUMN action_count INTEGER NOT NULL DEFAULT 0")

            like_cols = {r["name"] for r in conn.execute("PRAGMA table_info(skill_likes)").fetchall()}
            for col_name, col_def in (
                ("os_user", "TEXT NOT NULL DEFAULT ''"),
                ("knox_id", "TEXT NOT NULL DEFAULT ''"),
            ):
                if col_name not in like_cols:
                    conn.execute(f"ALTER TABLE skill_likes ADD COLUMN {col_name} {col_def}")

            try:
                conn.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS idx_skill_likes_os_user "
                    "ON skill_likes(skill_id, lower(os_user)) WHERE os_user != ''"
                )
                conn.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS idx_skill_likes_knox_id "
                    "ON skill_likes(skill_id, lower(knox_id)) WHERE knox_id != ''"
                )
                conn.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS idx_skills_domain_category_title "
                    "ON skills(domain, lower(category), lower(trim(title)))"
                )
                conn.execute("DROP INDEX IF EXISTS idx_skills_category_title")
            except sqlite3.OperationalError:
                pass
            try:
                conn.executescript(FTS5_SCHEMA_SQL)
                self._has_fts5 = True
            except sqlite3.OperationalError:
                self._has_fts5 = False
            try:
                conn.execute("SELECT value FROM json_each('[\"ok\"]')").fetchall()
                self._has_json1 = True
            except sqlite3.OperationalError:
                self._has_json1 = False
            try:
                bl_rows = conn.execute("SELECT os_user FROM blacklisted_users").fetchall()
                self._blacklist_cache = {str(r["os_user"]).strip().lower() for r in bl_rows if r["os_user"]}
            except sqlite3.OperationalError:
                self._blacklist_cache = set()
            self._reload_knox_owner_cache(conn)

    @staticmethod
    def _parse_tags(raw: Optional[str]) -> List[str]:
        tags_raw = raw or "[]"
        try:
            tags = json.loads(tags_raw)
            if isinstance(tags, list):
                return [str(t) for t in tags if str(t).strip()]
        except json.JSONDecodeError:
            pass
        return []

    @staticmethod
    def _llm_rating_fields(row: sqlite3.Row, keys: Any) -> Dict[str, Any]:
        n = int(row["llm_rating_count"] or 0) if "llm_rating_count" in keys else 0
        total = int(row["llm_rating_sum"] or 0) if "llm_rating_sum" in keys else 0
        return {"llm_rating_count": n, "llm_rating_avg": round(total / n, 2) if n else None}

    @classmethod
    def _row_to_dict(cls, row: sqlite3.Row, liked_ids: Optional[set] = None) -> Dict[str, Any]:
        tags = cls._parse_tags(row["tags"])
        keys = row.keys()
        category = normalize_category(row["category"]) if "category" in keys else "Default"
        version = normalize_version(row["version"]) if "version" in keys else "1.0"
        co_authors = cls._parse_tags(row["co_authors"]) if "co_authors" in keys else []
        warnings = cls._parse_tags(row["security_warnings"]) if "security_warnings" in keys else []
        d = {
            "id": row["id"],
            "slug": row["slug"],
            "title": row["title"],
            "description": row["description"],
            "content_md": row["content_md"],
            "category": category,
            "domain": normalize_domain(row["domain"]) if "domain" in keys else DEFAULT_SKILL_DOMAIN,
            "version": version,
            "tags": tags,
            "author": row["author"],
            "author_os_user": row["author_os_user"] if "author_os_user" in keys else "",
            "author_knox_id": row["author_knox_id"] if "author_knox_id" in keys else "",
            "updated_by": (row["updated_by"] if "updated_by" in keys and row["updated_by"] else row["author"]),
            "co_authors": co_authors,
            "security_warnings": warnings,
            "like_count": row["like_count"],
            "use_count": int(row["use_count"] or 0) if "use_count" in keys else 0,
            "last_used_at": row["last_used_at"] if "last_used_at" in keys else None,
            **cls._llm_rating_fields(row, keys),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
        if liked_ids is not None:
            d["liked_by_me"] = row["id"] in liked_ids
        return d

    def _get_user_liked_ids(
        self,
        conn: sqlite3.Connection,
        user_id: Optional[str] = None,
        knox_id: Optional[str] = None,
    ) -> set:
        # "Liked by me" follows the OS account only (KNOX ID is ignored by design)
        os_u = (user_id or "").strip().lower()
        conds: List[str] = []
        params: List[Any] = []
        if os_u:
            conds.append("lower(os_user) = ? OR lower(user_id) = ?")
            params.extend([os_u, os_u])
        if not conds:
            return set()
        rows = conn.execute(
            f"SELECT DISTINCT skill_id FROM skill_likes WHERE {' OR '.join(conds)}",
            params,
        ).fetchall()
        return {r["skill_id"] for r in rows}

    def _attach_files_meta(
        self,
        conn: sqlite3.Connection,
        items: List[Dict[str, Any]],
        *,
        include_contents: bool = False,
    ) -> List[Dict[str, Any]]:
        if not items:
            return items
        ids = [it["id"] for it in items]
        placeholders = ",".join("?" for _ in ids)
        counts = {
            r["skill_id"]: int(r["n"])
            for r in conn.execute(
                f"SELECT skill_id, COUNT(*) AS n FROM skill_comments WHERE deleted = 0 AND skill_id IN ({placeholders}) GROUP BY skill_id",
                ids,
            ).fetchall()
        }
        for it in items:
            it["comment_count"] = counts.get(it["id"], 0)
        cols = "skill_id, rel_path, size_bytes, is_text, content" if include_contents else "skill_id, rel_path, size_bytes, is_text"
        rows = conn.execute(
            f"SELECT {cols} FROM skill_files WHERE skill_id IN ({placeholders}) ORDER BY rel_path ASC",
            ids,
        ).fetchall()
        by_skill: Dict[int, List[Dict[str, Any]]] = {sid: [] for sid in ids}
        for r in rows:
            entry: Dict[str, Any] = {
                "path": r["rel_path"],
                "size": int(r["size_bytes"]),
                "is_text": bool(r["is_text"]),
            }
            if include_contents:
                raw = bytes(r["content"])
                entry["content_b64"] = base64.b64encode(raw).decode("ascii")
            by_skill[r["skill_id"]].append(entry)
        for it in items:
            flist = by_skill.get(it["id"], [])
            it["files"] = flist
            it["file_count"] = len(flist)
        return items

    def create_skill(
        self,
        *,
        slug: str,
        title: str,
        description: str,
        content_md: str,
        tags: List[str],
        author: str,
        category: str = "Default",
        domain: str = DEFAULT_SKILL_DOMAIN,
        version: str = "1.0",
        author_os_user: str = "",
        author_knox_id: str = "",
        co_authors: Optional[List[str]] = None,
        security_warnings: Optional[List[str]] = None,
        files: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        base_slug = slugify(slug or title)
        clean_category = normalize_category(category)
        clean_domain = normalize_domain(domain)
        clean_version = normalize_version(version)
        clean_co_authors = normalize_co_authors(
            co_authors, primary_author=author, author_os_user=author_os_user
        )
        clean_tags = []
        seen = set()
        for t in tags:
            ts = str(t).strip()
            if ts and ts.lower() not in seen:
                seen.add(ts.lower())
                clean_tags.append(ts)
        tags_json = json.dumps(clean_tags, ensure_ascii=False)
        co_authors_json = json.dumps(clean_co_authors, ensure_ascii=False)
        warn_json = json.dumps(list(security_warnings or []), ensure_ascii=False)
        with self.connect(immediate=True) as conn:
            clean_title = title.strip()
            dup = conn.execute(
                """
                SELECT id, title, slug FROM skills
                WHERE domain = ? AND lower(category) = lower(?)
                  AND (lower(trim(title)) = lower(?) OR lower(slug) = lower(?))
                LIMIT 1
                """,
                (clean_domain, clean_category, clean_title, base_slug),
            ).fetchone()
            if dup:
                raise DuplicateSkillError(
                    f"Domain '{clean_domain}'의 카테고리 '{clean_category}' 내에 동일한 이름의 스킬('{dup['title']}')이 이미 존재합니다. 다른 스킬 이름을 입력해 주세요."
                )

            candidate = base_slug
            if conn.execute("SELECT 1 FROM skills WHERE slug = ?", (candidate,)).fetchone():
                prefixed = slugify(f"{clean_category}-{base_slug}")
                candidate = prefixed if not conn.execute("SELECT 1 FROM skills WHERE slug = ?", (prefixed,)).fetchone() else base_slug
                suffix = 2
                while conn.execute("SELECT 1 FROM skills WHERE slug = ?", (candidate,)).fetchone():
                    candidate = f"{prefixed}-{suffix}"
                    suffix += 1

            initial_updated_by = (author_os_user or author or "").strip()
            cur = conn.execute(
                """
                INSERT INTO skills (
                    slug, title, description, content_md, category, domain, version, tags,
                    author, author_os_user, author_knox_id, updated_by, co_authors, security_warnings
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    candidate,
                    clean_title,
                    description.strip(),
                    content_md,
                    clean_category,
                    clean_domain,
                    clean_version,
                    tags_json,
                    author.strip(),
                    (author_os_user or "").strip(),
                    (author_knox_id or "").strip(),
                    initial_updated_by,
                    co_authors_json,
                    warn_json,
                ),
            )
            skill_id = cur.lastrowid
            for f in files or []:
                raw_bytes = bytes(f["content"])
                conn.execute(
                    """
                    INSERT INTO skill_files (skill_id, rel_path, content, size_bytes, is_text)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        skill_id,
                        f["path"],
                        sqlite3.Binary(raw_bytes),
                        len(raw_bytes),
                        1 if f.get("is_text", True) else 0,
                    ),
                )
            row = conn.execute("SELECT * FROM skills WHERE id = ?", (skill_id,)).fetchone()
            item = self._row_to_dict(row, liked_ids=set())
            self._attach_files_meta(conn, [item], include_contents=False)
            return item

    def count_skills(self) -> int:
        with self.connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM skills").fetchone()
            return int(row["cnt"]) if row else 0

    def delete_skill(self, skill_id: int) -> bool:
        with self.connect(immediate=True) as conn:
            cur = conn.execute("DELETE FROM skills WHERE id = ?", (skill_id,))
            return cur.rowcount > 0

    def update_skill(
        self,
        skill_id: int,
        *,
        title: str,
        description: str,
        content_md: str,
        tags: List[str],
        category: str = "Default",
        domain: Optional[str] = None,
        version: Optional[str] = None,
        co_authors: Optional[List[str]] = None,
        security_warnings: Optional[List[str]] = None,
        files: Optional[List[Dict[str, Any]]] = None,
        user_id: Optional[str] = None,
        knox_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        clean_title = title.strip()
        clean_category = normalize_category(category)
        clean_tags = []
        seen = set()
        for t in tags:
            ts = str(t).strip()
            if ts and ts.lower() not in seen:
                seen.add(ts.lower())
                clean_tags.append(ts)
        tags_json = json.dumps(clean_tags, ensure_ascii=False)
        warn_json = json.dumps(list(security_warnings or []), ensure_ascii=False)

        with self.connect(immediate=True) as conn:
            existing = conn.execute("SELECT * FROM skills WHERE id = ?", (skill_id,)).fetchone()
            if not existing:
                return None

            existing_domain = (
                normalize_domain(existing["domain"]) if "domain" in existing.keys() else DEFAULT_SKILL_DOMAIN
            )
            clean_domain = normalize_domain(domain, default=existing_domain) if domain else existing_domain
            dup = conn.execute(
                """
                SELECT id, title FROM skills
                WHERE id != ? AND domain = ?
                  AND lower(category) = lower(?)
                  AND lower(trim(title)) = lower(?)
                LIMIT 1
                """,
                (skill_id, clean_domain, clean_category, clean_title),
            ).fetchone()
            if dup:
                raise DuplicateSkillError(
                    f"Domain '{clean_domain}'의 카테고리 '{clean_category}' 내에 동일한 이름의 스킬('{dup['title']}')이 이미 존재합니다. 다른 스킬 이름을 입력해 주세요."
                )

            existing_ver = normalize_version(existing["version"]) if "version" in existing.keys() else "1.0"
            if version is not None and str(version).strip():
                next_ver = normalize_version(version)
            else:
                next_ver = bump_version(existing_ver)

            if co_authors is not None:
                clean_co_authors = normalize_co_authors(
                    co_authors,
                    primary_author=existing["author"],
                    author_os_user=existing["author_os_user"] if "author_os_user" in existing.keys() else "",
                )
                co_authors_json = json.dumps(clean_co_authors, ensure_ascii=False)
            else:
                co_authors_json = existing["co_authors"] if "co_authors" in existing.keys() else "[]"

            editor_id = (user_id or knox_id or existing["author"] or "").strip()
            conn.execute(
                """
                UPDATE skills
                SET title = ?,
                    description = ?,
                    content_md = ?,
                    category = ?,
                    domain = ?,
                    version = ?,
                    tags = ?,
                    updated_by = ?,
                    co_authors = ?,
                    security_warnings = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (
                    clean_title,
                    description.strip(),
                    content_md,
                    clean_category,
                    clean_domain,
                    next_ver,
                    tags_json,
                    editor_id,
                    co_authors_json,
                    warn_json,
                    skill_id,
                ),
            )
            if files is not None:
                conn.execute("DELETE FROM skill_files WHERE skill_id = ?", (skill_id,))
                for f in files:
                    raw_bytes = bytes(f["content"])
                    conn.execute(
                        """
                        INSERT INTO skill_files (skill_id, rel_path, content, size_bytes, is_text)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (
                            skill_id,
                            f["path"],
                            sqlite3.Binary(raw_bytes),
                            len(raw_bytes),
                            1 if f.get("is_text", True) else 0,
                        ),
                    )
            row = conn.execute("SELECT * FROM skills WHERE id = ?", (skill_id,)).fetchone()
            liked_ids = self._get_user_liked_ids(conn, user_id, knox_id)
            item = self._row_to_dict(row, liked_ids=liked_ids)
            self._attach_files_meta(conn, [item], include_contents=False)
            return item

    def get_skill(
        self,
        skill_id: int,
        user_id: Optional[str] = None,
        *,
        knox_id: Optional[str] = None,
        include_file_contents: bool = False,
    ) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM skills WHERE id = ?", (skill_id,)).fetchone()
            if not row:
                return None
            liked_ids = self._get_user_liked_ids(conn, user_id, knox_id)
            item = self._row_to_dict(row, liked_ids=liked_ids)
            self._attach_files_meta(conn, [item], include_contents=include_file_contents)
            return item

    def get_skill_file(self, skill_id: int, rel_path: str) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT rel_path, content, size_bytes, is_text FROM skill_files WHERE skill_id = ? AND rel_path = ?",
                (skill_id, rel_path),
            ).fetchone()
            if not row:
                return None
            return {
                "path": row["rel_path"],
                "content": bytes(row["content"]),
                "size": int(row["size_bytes"]),
                "is_text": bool(row["is_text"]),
            }

    def get_skill_files_raw(self, skill_id: int) -> List[Dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT rel_path, content, size_bytes, is_text FROM skill_files WHERE skill_id = ? ORDER BY rel_path ASC",
                (skill_id,),
            ).fetchall()
            return [
                {
                    "path": r["rel_path"],
                    "content": bytes(r["content"]),
                    "size": int(r["size_bytes"]),
                    "is_text": bool(r["is_text"]),
                }
                for r in rows
            ]

    def list_popular_tags(self, limit: int = 20) -> List[Dict[str, Any]]:
        with self.connect() as conn:
            if self._has_json1:
                try:
                    rows = conn.execute(
                        """
                        SELECT lower(j.value) AS tag, COUNT(*) AS cnt
                        FROM skills s, json_each(s.tags) j
                        WHERE trim(j.value) != ''
                        GROUP BY lower(j.value)
                        ORDER BY cnt DESC, tag ASC
                        LIMIT ?
                        """,
                        (limit,),
                    ).fetchall()
                    return [{"tag": r["tag"], "count": int(r["cnt"])} for r in rows]
                except sqlite3.OperationalError:
                    pass

            # Fallback for older RHEL 8 SQLite builds without JSON1 extension
            rows = conn.execute("SELECT tags FROM skills").fetchall()
            counts: Counter = Counter()
            for r in rows:
                for tag in self._parse_tags(r["tags"]):
                    counts[tag.lower()] += 1
            ordered = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]
            return [{"tag": tag, "count": cnt} for tag, cnt in ordered]

    def list_categories(self, limit: int = 50, domain: Optional[str] = None) -> List[Dict[str, Any]]:
        clean_domain = normalize_domain(domain, default="") if domain else ""
        with self.connect() as conn:
            if clean_domain:
                rows = conn.execute(
                    """
                    SELECT category, COUNT(*) AS cnt
                    FROM skills
                    WHERE domain = ?
                    GROUP BY lower(category)
                    """,
                    (clean_domain,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT category, COUNT(*) AS cnt
                    FROM skills
                    GROUP BY lower(category)
                    """
                ).fetchall()
        items = [
            {"category": normalize_category(r["category"]), "count": int(r["cnt"])}
            for r in rows
        ]
        items.sort(key=lambda x: (0 if x["category"] == "Default" else 1, -x["count"], x["category"].lower()))
        return items[:limit]

    def list_domains(self) -> List[Dict[str, Any]]:
        """Skill count per Domain, always listing every Domain in fixed order (0 when empty)."""
        with self.connect() as conn:
            rows = conn.execute("SELECT domain, COUNT(*) AS cnt FROM skills GROUP BY domain").fetchall()
        counts: Dict[str, int] = {d: 0 for d in SKILL_DOMAINS}
        for r in rows:
            counts[normalize_domain(r["domain"])] += int(r["cnt"])
        return [{"domain": d, "count": counts[d]} for d in SKILL_DOMAINS]

    @staticmethod
    def _append_domain_filter(sql: str, params: List[Any], clean_domain: str) -> str:
        disabled = sorted(disabled_domains())
        if disabled:
            params.extend(disabled)
            sql += " AND s.domain NOT IN (" + ",".join("?" for _ in disabled) + ")"
        if not clean_domain:
            return sql
        params.append(clean_domain)
        return sql + " AND s.domain = ?"

    @staticmethod
    def _append_category_filter(sql: str, params: List[Any], clean_category: str) -> str:
        if not clean_category:
            return sql
        params.append(clean_category)
        return sql + " AND lower(s.category) = lower(?)"

    def _append_tag_filter(self, sql: str, params: List[Any], clean_tag: str) -> str:
        if not clean_tag:
            return sql
        if self._has_json1:
            params.append(clean_tag)
            return sql + " AND EXISTS (SELECT 1 FROM json_each(s.tags) j WHERE lower(j.value) = lower(?))"
        # Escaped LIKE pre-filter (exact case-insensitive match verified in Python)
        params.append(f'%"{_escape_like(clean_tag.lower())}"%')
        return sql + " AND lower(s.tags) LIKE ? ESCAPE '\\'"

    def _finalize_rows(
        self,
        conn: sqlite3.Connection,
        rows: List[sqlite3.Row],
        liked_ids: set,
        clean_tag: str,
        limit: int,
    ) -> List[Dict[str, Any]]:
        items = [self._row_to_dict(r, liked_ids=liked_ids) for r in rows]
        if clean_tag and not self._has_json1:
            target = clean_tag.lower()
            items = [it for it in items if any(t.lower() == target for t in it["tags"])]
        sliced = items[:limit]
        return self._attach_files_meta(conn, sliced, include_contents=False)

    def list_skills(
        self,
        *,
        query: Optional[str] = None,
        tag: Optional[str] = None,
        category: Optional[str] = None,
        domain: Optional[str] = None,
        sort: str = "recent",
        limit: int = 50,
        user_id: Optional[str] = None,
        knox_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        if sort == "popular":
            order_clause = "s.like_count DESC, s.use_count DESC, s.created_at DESC, s.id DESC"
        elif sort == "used":
            order_clause = "s.use_count DESC, s.like_count DESC, s.updated_at DESC, s.id DESC"
        else:
            order_clause = "s.created_at DESC, s.id DESC"
        clean_tag = (tag or "").strip()
        clean_category = (category or "").strip()
        clean_domain = normalize_domain(domain, default="") if domain else ""
        sql_limit = limit if (not clean_tag or self._has_json1) else max(limit * 3, 200)

        with self.connect() as conn:
            liked_ids = self._get_user_liked_ids(conn, user_id, knox_id)
            q = (query or "").strip()
            params: List[Any] = []

            if q:
                if self._has_fts5:
                    tokens = [re.sub(r'["\'*():^]', "", tok) for tok in q.split()]
                    fts_expr = " OR ".join(f'"{t}"*' for t in tokens if t)
                    if fts_expr:
                        try:
                            sql = """
                                SELECT s.* FROM skills s
                                JOIN skills_fts f ON s.id = f.rowid
                                WHERE skills_fts MATCH ?
                            """
                            params = [fts_expr]
                            sql = self._append_category_filter(sql, params, clean_category)
                            sql = self._append_domain_filter(sql, params, clean_domain)
                            sql = self._append_tag_filter(sql, params, clean_tag)
                            sql += f" ORDER BY {order_clause} LIMIT ?"
                            params.append(sql_limit)
                            rows = conn.execute(sql, params).fetchall()
                            results = self._finalize_rows(conn, rows, liked_ids, clean_tag, limit)
                            if results:
                                return results
                        except sqlite3.OperationalError:
                            pass

                # Substring fallback (important for Korean partial words & non-FTS5 builds)
                like_pat = f"%{_escape_like(q)}%"
                sql = """
                    SELECT s.* FROM skills s
                    WHERE (
                        s.title LIKE ? ESCAPE '\\'
                        OR s.description LIKE ? ESCAPE '\\'
                        OR s.category LIKE ? ESCAPE '\\'
                        OR s.tags LIKE ? ESCAPE '\\'
                        OR s.content_md LIKE ? ESCAPE '\\'
                    )
                """
                params = [like_pat, like_pat, like_pat, like_pat, like_pat]
                sql = self._append_category_filter(sql, params, clean_category)
                sql = self._append_domain_filter(sql, params, clean_domain)
                sql = self._append_tag_filter(sql, params, clean_tag)
                sql += f" ORDER BY {order_clause} LIMIT ?"
                params.append(sql_limit)
                rows = conn.execute(sql, params).fetchall()
                return self._finalize_rows(conn, rows, liked_ids, clean_tag, limit)

            sql = "SELECT s.* FROM skills s WHERE 1=1"
            sql = self._append_category_filter(sql, params, clean_category)
            sql = self._append_domain_filter(sql, params, clean_domain)
            sql = self._append_tag_filter(sql, params, clean_tag)
            sql += f" ORDER BY {order_clause} LIMIT ?"
            params.append(sql_limit)
            rows = conn.execute(sql, params).fetchall()
            return self._finalize_rows(conn, rows, liked_ids, clean_tag, limit)

    def get_top5(
        self,
        user_id: Optional[str] = None,
        knox_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        return self.list_skills(sort="popular", limit=5, user_id=user_id, knox_id=knox_id)

    def get_top_contributors(self, limit: int = 5) -> List[Dict[str, Any]]:
        """Return top Skill Hub contributors ranked by (skill_count, total_likes, total_uses)."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT author, author_os_user, co_authors, like_count, COALESCE(use_count, 0) AS use_count FROM skills"
            ).fetchall()

        stats: Dict[str, Dict[str, Any]] = {}

        def _credit(raw_name: str, *, is_co: bool, likes: int, uses: int) -> None:
            clean = (raw_name or "").strip().lstrip("@")
            if not clean:
                return
            key = clean.lower()
            entry = stats.get(key)
            if entry is None:
                entry = {
                    "author": clean,
                    "skill_count": 0,
                    "authored_count": 0,
                    "co_authored_count": 0,
                    "total_likes": 0,
                    "total_uses": 0,
                }
                stats[key] = entry
            entry["skill_count"] += 1
            if is_co:
                entry["co_authored_count"] += 1
            else:
                entry["authored_count"] += 1
            entry["total_likes"] += likes
            entry["total_uses"] += uses

        for r in rows:
            primary = (r["author"] or r["author_os_user"] or "").strip()
            os_author = (r["author_os_user"] or "").strip().lower()
            likes = int(r["like_count"] or 0)
            uses = int(r["use_count"] or 0)
            credited = set()
            if primary:
                _credit(primary, is_co=False, likes=likes, uses=uses)
                credited.add(primary.lower())
            if os_author:
                credited.add(os_author)
            for co in self._parse_tags(r["co_authors"]):
                co_clean = co.strip().lstrip("@")
                if co_clean and co_clean.lower() not in credited:
                    credited.add(co_clean.lower())
                    _credit(co_clean, is_co=True, likes=likes, uses=uses)

        ranked = sorted(
            stats.values(),
            key=lambda x: (-x["skill_count"], -x["total_likes"], -x["total_uses"], x["author"].lower()),
        )
        return ranked[: max(1, int(limit))]

    USE_ACTIONS = ("install", "read", "load")
    USE_ACTORS = ("user", "llm")
    USE_CHANNELS = ("web", "ext")

    def record_skill_use(
        self, skill_id: int, action: str = "install", actor: str = "user", channel: str = "web"
    ) -> Optional[int]:
        """Count one use of a Hub skill.

        action: install (copied to a local PC) | read (LLM read the Hub body) | load (an installed
        copy was actually applied). actor: user | llm. channel: web | ext (MCP agent).
        Bumps the skills.use_count total (used for ranking) and the per-day aggregate row in the
        same transaction: two single-row writes, no per-event rows.
        """
        action = action if action in self.USE_ACTIONS else "install"
        actor = actor if actor in self.USE_ACTORS else "user"
        channel = channel if channel in self.USE_CHANNELS else "web"
        with self.connect(immediate=True) as conn:
            cur = conn.execute(
                """
                UPDATE skills
                SET use_count = COALESCE(use_count, 0) + 1,
                    last_used_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (skill_id,),
            )
            if cur.rowcount <= 0:
                return None
            conn.execute(
                """
                INSERT INTO skill_use_daily (skill_id, day, action, actor, channel, count)
                VALUES (?, date('now', 'localtime'), ?, ?, ?, 1)
                ON CONFLICT(skill_id, day, action, actor, channel) DO UPDATE SET count = count + 1
                """,
                (skill_id, action, actor, channel),
            )
            row = conn.execute("SELECT use_count FROM skills WHERE id = ?", (skill_id,)).fetchone()
            return int(row["use_count"]) if row else None

    LLM_RATING_NOTES_KEEP = 20
    LLM_OPINION_SIMILAR = 0.55

    @staticmethod
    def _opinion_grams(text: str) -> frozenset:
        """Character bigrams of an opinion with spaces/punctuation removed (works for Korean too)."""
        t = re.sub(r"[^0-9a-z가-힣]+", "", str(text or "").lower())
        if len(t) < 2:
            return frozenset([t]) if t else frozenset()
        return frozenset(t[i : i + 2] for i in range(len(t) - 1))

    @classmethod
    def opinion_similarity(cls, a: str, b: str) -> float:
        ga, gb = cls._opinion_grams(a), cls._opinion_grams(b)
        if not ga or not gb:
            return 0.0
        return 2.0 * len(ga & gb) / (len(ga) + len(gb))

    def llm_opinions(self, skill_id: int, limit: int = 20) -> List[Dict[str, Any]]:
        """Distinct LLM opinions of a skill, most repeated first."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT id, stars, reason, count, stars_sum, COALESCE(last_at, created_at) AS last_at "
                "FROM skill_llm_rating_notes WHERE skill_id = ? AND reason != '' "
                "ORDER BY count DESC, last_at DESC, id DESC LIMIT ?",
                (skill_id, max(1, int(limit))),
            ).fetchall()
        out = []
        for r in rows:
            n = int(r["count"] or 1)
            total = int(r["stars_sum"] or 0) or int(r["stars"]) * n
            out.append({"id": int(r["id"]), "reason": r["reason"], "count": n, "stars": round(total / n, 1), "last_at": r["last_at"]})
        return out

    def record_llm_rating(
        self, skill_id: int, stars: int, reason: str = "", model: str = "", same_as: Optional[int] = None
    ) -> Optional[Dict[str, Any]]:
        """Store one LLM self-rating (1-5) of a Hub skill.

        Totals and the star histogram always move. The reason is merged into an existing opinion
        when the rater named it (`same_as`) or the text is similar enough with a star average within 1
        point; otherwise it becomes a new
        opinion, and past LLM_RATING_NOTES_KEEP opinions the least repeated (then oldest) is dropped.
        At most 20 short rows are compared per rating, so this stays a few cheap single-row writes.
        """
        stars = max(1, min(5, int(stars)))
        reason = re.sub(r"\s+", " ", str(reason or "")).strip()[:300]
        with self.connect(immediate=True) as conn:
            cur = conn.execute(
                "UPDATE skills SET llm_rating_count = COALESCE(llm_rating_count, 0) + 1, "
                "llm_rating_sum = COALESCE(llm_rating_sum, 0) + ? WHERE id = ?",
                (stars, skill_id),
            )
            if cur.rowcount <= 0:
                return None
            conn.execute(
                "INSERT INTO skill_llm_rating_hist (skill_id, stars, count) VALUES (?, ?, 1) "
                "ON CONFLICT(skill_id, stars) DO UPDATE SET count = count + 1",
                (skill_id, stars),
            )
            merged_id: Optional[int] = None
            if reason:
                notes = conn.execute(
                    "SELECT id, reason, stars, count, stars_sum FROM skill_llm_rating_notes WHERE skill_id = ?",
                    (skill_id,),
                ).fetchall()
                ids = {int(n["id"]) for n in notes}
                if same_as is not None and int(same_as) in ids:
                    merged_id = int(same_as)
                else:
                    best, best_id = 0.0, None
                    for n in notes:
                        # similar wording with an opposite verdict ("works" vs "needs fixing") stays apart
                        cnt = int(n["count"] or 1)
                        avg = (int(n["stars_sum"] or 0) or int(n["stars"]) * cnt) / cnt
                        if abs(avg - stars) > 1.0:
                            continue
                        sim = self.opinion_similarity(reason, n["reason"])
                        if sim > best:
                            best, best_id = sim, int(n["id"])
                    if best_id is not None and best >= self.LLM_OPINION_SIMILAR:
                        merged_id = best_id
                if merged_id is not None:
                    conn.execute(
                        "UPDATE skill_llm_rating_notes SET count = count + 1, "
                        "stars_sum = (CASE WHEN stars_sum > 0 THEN stars_sum ELSE stars * count END) + ?, "
                        "last_at = CURRENT_TIMESTAMP WHERE id = ?",
                        (stars, merged_id),
                    )
                else:
                    conn.execute(
                        "INSERT INTO skill_llm_rating_notes (skill_id, stars, reason, model, count, stars_sum, last_at) "
                        "VALUES (?, ?, ?, ?, 1, ?, CURRENT_TIMESTAMP)",
                        (skill_id, stars, reason, str(model or "")[:80], stars),
                    )
                    conn.execute(
                        "DELETE FROM skill_llm_rating_notes WHERE skill_id = ? AND id NOT IN ("
                        "SELECT id FROM skill_llm_rating_notes WHERE skill_id = ? "
                        "ORDER BY count DESC, COALESCE(last_at, created_at) DESC, id DESC LIMIT ?)",
                        (skill_id, skill_id, self.LLM_RATING_NOTES_KEEP),
                    )
            row = conn.execute(
                "SELECT llm_rating_count, llm_rating_sum FROM skills WHERE id = ?", (skill_id,)
            ).fetchone()
        n = int(row["llm_rating_count"] or 0)
        return {
            "skill_id": skill_id,
            "count": n,
            "avg": round(int(row["llm_rating_sum"] or 0) / n, 2) if n else None,
            "merged_into": merged_id,
        }

    def llm_rating_counts(self, skill_ids: List[int]) -> Dict[int, int]:
        """How many LLM ratings each skill already has (drives rating sampling)."""
        ids = [int(i) for i in skill_ids if i]
        if not ids:
            return {}
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT id, COALESCE(llm_rating_count, 0) AS n FROM skills WHERE id IN ({','.join('?' * len(ids))})",
                ids,
            ).fetchall()
        return {int(r["id"]): int(r["n"]) for r in rows}

    def llm_rating_stats(self, skill_id: int, top: int = 3) -> Dict[str, Any]:
        with self.connect() as conn:
            head = conn.execute(
                "SELECT COALESCE(llm_rating_count, 0) AS n, COALESCE(llm_rating_sum, 0) AS t FROM skills WHERE id = ?",
                (skill_id,),
            ).fetchone()
            hist_rows = conn.execute(
                "SELECT stars, count FROM skill_llm_rating_hist WHERE skill_id = ?", (skill_id,)
            ).fetchall()
        n = int(head["n"]) if head else 0
        hist = {str(k): 0 for k in range(1, 6)}
        for r in hist_rows:
            hist[str(int(r["stars"]))] = int(r["count"])
        return {
            "count": n,
            "avg": round(int(head["t"]) / n, 2) if n else None,
            "hist": hist,
            "top": self.llm_opinions(skill_id, limit=top),
        }

    @staticmethod
    def _empty_usage() -> Dict[str, Any]:
        return {
            "total": 0,
            "by_action": {a: 0 for a in SkillDB.USE_ACTIONS},
            "by_actor": {a: 0 for a in SkillDB.USE_ACTORS},
            "by_channel": {c: 0 for c in SkillDB.USE_CHANNELS},
        }

    def skill_usage_stats(self, skill_id: int, days: int = 30) -> Optional[Dict[str, Any]]:
        """Usage breakdown of one skill: all tracked time and the last `days` days, plus a daily series."""
        days = max(1, min(int(days or 30), 400))
        with self.connect() as conn:
            head = conn.execute(
                "SELECT COALESCE(use_count, 0) AS use_count, last_used_at FROM skills WHERE id = ?", (skill_id,)
            ).fetchone()
            if not head:
                return None
            rows = conn.execute(
                "SELECT day, action, actor, channel, count FROM skill_use_daily WHERE skill_id = ?",
                (skill_id,),
            ).fetchall()
            cutoff = conn.execute("SELECT date('now', 'localtime', ?) AS d", (f"-{days - 1} days",)).fetchone()["d"]
        tracked = self._empty_usage()
        recent = self._empty_usage()
        series: Dict[str, int] = {}
        for r in rows:
            n = int(r["count"] or 0)
            buckets = [tracked] + ([recent] if r["day"] >= cutoff else [])
            for b in buckets:
                b["total"] += n
                b["by_action"][r["action"]] = b["by_action"].get(r["action"], 0) + n
                b["by_actor"][r["actor"]] = b["by_actor"].get(r["actor"], 0) + n
                b["by_channel"][r["channel"]] = b["by_channel"].get(r["channel"], 0) + n
            if r["day"] >= cutoff:
                series[r["day"]] = series.get(r["day"], 0) + n
        return {
            "skill_id": skill_id,
            "use_count": int(head["use_count"]),
            "last_used_at": head["last_used_at"],
            "days": days,
            "tracked": tracked,
            "recent": recent,
            "daily": [{"day": d, "count": series[d]} for d in sorted(series)],
            "llm_rating": self.llm_rating_stats(skill_id),
        }

    def top_used_skills(
        self, days: int = 30, limit: int = 20, action: Optional[str] = None, actor: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """Most-used Hub skills over the last `days` days (from the daily aggregate)."""
        days = max(1, min(int(days or 30), 400))
        limit = max(1, min(int(limit or 20), 100))
        where = ["u.day >= date('now', 'localtime', ?)"]
        params: List[Any] = [f"-{days - 1} days"]
        if action in self.USE_ACTIONS:
            where.append("u.action = ?")
            params.append(action)
        if actor in self.USE_ACTORS:
            where.append("u.actor = ?")
            params.append(actor)
        sql = f"""
            SELECT s.id, s.slug, s.title, s.category, s.domain, s.author,
                   SUM(u.count) AS uses,
                   SUM(CASE WHEN u.action = 'install' THEN u.count ELSE 0 END) AS installs,
                   SUM(CASE WHEN u.action = 'read' THEN u.count ELSE 0 END) AS reads,
                   SUM(CASE WHEN u.action = 'load' THEN u.count ELSE 0 END) AS loads,
                   SUM(CASE WHEN u.actor = 'llm' THEN u.count ELSE 0 END) AS by_llm,
                   SUM(CASE WHEN u.actor = 'user' THEN u.count ELSE 0 END) AS by_user,
                   MAX(u.day) AS last_day
            FROM skill_use_daily u JOIN skills s ON s.id = u.skill_id
            WHERE {' AND '.join(where)}
            GROUP BY s.id
            ORDER BY uses DESC, s.id DESC
            LIMIT ?
        """
        params.append(limit)
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [{k: r[k] for k in r.keys()} for r in rows]

    @staticmethod
    def _profile_terms(title: str, description: str, tags: Any) -> frozenset:
        tag_str = " ".join(str(t) for t in tags) if isinstance(tags, (list, tuple)) else str(tags or "")
        return frozenset(extract_query_terms(f"{title or ''} {tag_str} {description or ''}", max_terms=400))

    def _term_index(self, conn: sqlite3.Connection) -> Tuple[int, Dict[str, int], Dict[int, Tuple[str, frozenset]]]:
        """Per-skill term sets (title/tags/description) + document frequency, rebuilt only when a skill is
        added/updated/deleted. One tiny query per call on a quiet Hub."""
        key = tuple(conn.execute("SELECT COUNT(*), MAX(updated_at), MAX(id) FROM skills").fetchone())
        cached = self._term_index_cache
        if cached[0] == key:
            return cached[1], cached[2], cached[3]
        df: Dict[str, int] = {}
        profiles: Dict[int, Tuple[str, frozenset]] = {}
        for r in conn.execute("SELECT id, category, title, description, tags FROM skills"):
            try:
                tags = json.loads(r["tags"] or "[]")
            except (TypeError, ValueError):
                tags = r["tags"] or ""
            terms = self._profile_terms(r["title"], r["description"], tags)
            profiles[int(r["id"])] = (str(r["category"] or "").lower(), terms)
            for t in terms:
                df[t] = df.get(t, 0) + 1
        self._term_index_cache = (key, len(profiles), df, profiles)
        return len(profiles), df, profiles

    def known_os_accounts(self, *, max_age_sec: float = 60.0) -> set:
        """Lowercased OS accounts (whoami) this server has seen: access audit pairs, skill authors /
        co-authors, likers and commenters. Used to tell personal /user/<account> paths apart from
        shared /user/<project> paths when masking uploads. Cached briefly (cheap DISTINCT scans)."""
        now = time.monotonic()
        cached_at, cached = self._known_accounts_cache
        if cached is not None and now - cached_at < max_age_sec:
            return cached
        accounts: set = set()
        with self.connect() as conn:
            for sql in (
                "SELECT DISTINCT os_user AS v FROM access_identity_pairs",
                "SELECT DISTINCT author_os_user AS v FROM skills",
                "SELECT DISTINCT os_user AS v FROM skill_likes",
                "SELECT DISTINCT os_user AS v FROM skill_comments",
            ):
                accounts.update(str(r["v"]).strip().lower() for r in conn.execute(sql) if r["v"])
            for r in conn.execute("SELECT co_authors FROM skills WHERE co_authors != '[]'"):
                try:
                    accounts.update(str(c).strip().lower() for c in json.loads(r["co_authors"] or "[]") if str(c).strip())
                except (TypeError, ValueError):
                    pass
        accounts.discard("")
        self._known_accounts_cache = (now, accounts)
        return accounts

    def _drop_common_terms(self, conn: sqlite3.Connection, terms: List[str]) -> List[str]:
        n, df, _ = self._term_index(conn)
        if n < COMMON_TERM_MIN_SKILLS:
            return terms
        return [t for t in terms if df.get(t, 0) / n <= COMMON_TERM_MAX_DOC_RATIO]

    def _similar_by_profile(
        self,
        source_terms: frozenset,
        *,
        limit: int,
        exclude_id: Optional[int] = None,
        only_category: str = "",
        prefer_category: str = "",
    ) -> List[Dict[str, Any]]:
        """Rank Hub skills by IDF-weighted Jaccard similarity of title/tags/description terms."""
        if not source_terms:
            return []
        strict_cat = (only_category or "").strip().lower()
        pref_cat = (prefer_category or "").strip().lower()
        with self.connect() as conn:
            n, df, profiles = self._term_index(conn)

            def w(t: str) -> float:
                # +1 counts the source skill itself when it isn't in the Hub yet (draft duplicate check)
                return math.log((n + 2) / (df.get(t, 0) + 1))

            src_w = {t: w(t) for t in source_terms}
            hits: List[Tuple[float, int, List[str]]] = []
            for sid, (cat, terms) in profiles.items():
                if exclude_id is not None and sid == int(exclude_id):
                    continue
                if strict_cat and cat != strict_cat:
                    continue
                shared = [t for t in source_terms if t in terms and src_w[t] > 0.05]
                if len(shared) < SIMILAR_MIN_SHARED:
                    continue
                inter = sum(src_w[t] for t in shared)
                union = sum(src_w.values()) + sum(w(t) for t in terms if t not in source_terms)
                ratio = inter / union if union > 0 else 0.0
                if ratio < SIMILAR_MIN_RATIO:
                    continue
                shared.sort(key=lambda t: -src_w[t])
                tie = 0.001 if (pref_cat and pref_cat != "default" and cat == pref_cat) else 0.0
                hits.append((ratio + tie, sid, shared))
            hits.sort(key=lambda h: (-h[0], -h[1]))
            hits = hits[:limit]
            if not hits:
                return []
            ids = [h[1] for h in hits]
            rows = {
                int(r["id"]): r
                for r in conn.execute(f"SELECT * FROM skills WHERE id IN ({','.join('?' * len(ids))})", ids).fetchall()
            }
        out: List[Dict[str, Any]] = []
        for ratio, sid, shared in hits:
            if sid not in rows:
                continue
            item = self._row_to_dict(rows[sid])
            out.append(
                {
                    "id": item["id"],
                    "slug": item["slug"],
                    "title": item["title"],
                    "category": item["category"],
                    "version": item["version"],
                    "description": item["description"],
                    "tags": item["tags"],
                    "author": item["author"],
                    "author_os_user": item.get("author_os_user", ""),
                    "co_authors": item.get("co_authors", []),
                    "like_count": item["like_count"],
                    "use_count": item["use_count"],
                    "last_used_at": item["last_used_at"],
                    "matched_terms": shared[:5],
                    "score": round(min(ratio, 1.0) * 100, 1),  # similarity %
                }
            )
        return out

    def recommend_skills(
        self,
        query_text: str,
        *,
        limit: int = 4,
        exclude_slugs: Optional[set] = None,
        exclude_id: Optional[int] = None,
        prefer_category: str = "",
        only_category: str = "",
        min_score: float = 2.0,
        domains: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """Fast pre-turn matcher (user question -> Hub skills) using SQLite FTS5 BM25 + weighted keyword
        scoring. Skill-to-skill similarity uses _similar_by_profile instead."""
        terms = extract_query_terms(query_text, max_terms=12)
        if not terms:
            return []
        with self.connect() as conn:
            terms = self._drop_common_terms(conn, terms)
        if not terms:
            return []

        excluded = {str(s).strip().lower() for s in (exclude_slugs or set()) if str(s).strip()}
        pref_cat = (prefer_category or "").strip().lower()
        strict_cat = (only_category or "").strip().lower()
        # Domain-first routing: keep only these Domains (None = all)
        dom_set = sorted({normalize_domain(d) for d in domains}) if domains else []
        dom_sql = f" AND s.domain IN ({','.join('?' * len(dom_set))})" if dom_set else ""
        cand_rows: List[sqlite3.Row] = []

        with self.connect() as conn:
            if self._has_fts5:
                fts_terms = [re.sub(r'["\'*():^]', "", t) for t in terms]
                fts_expr = " OR ".join(f'"{t}"*' for t in fts_terms if t)
                if fts_expr:
                    try:
                        sql = """
                            SELECT s.*
                            FROM skills s
                            JOIN skills_fts f ON s.id = f.rowid
                            WHERE skills_fts MATCH ?
                        """
                        params: List[Any] = [fts_expr]
                        if strict_cat:
                            sql += " AND lower(s.category) = ?"
                            params.append(strict_cat)
                        sql += dom_sql
                        params.extend(dom_set)
                        sql += " ORDER BY bm25(skills_fts, 4.0, 2.5, 3.0, 1.0) ASC LIMIT 30"
                        cand_rows = conn.execute(sql, params).fetchall()
                    except sqlite3.OperationalError:
                        cand_rows = []

            if not cand_rows:
                # Fallback for Korean partial compounds or non-FTS5 RHEL 8 builds
                like_conds: List[str] = []
                params = []
                for t in terms[:8]:
                    pat = f"%{_escape_like(t)}%"
                    like_conds.append(
                        "(lower(s.title) LIKE ? ESCAPE '\\' "
                        "OR lower(s.description) LIKE ? ESCAPE '\\' "
                        "OR lower(s.tags) LIKE ? ESCAPE '\\' "
                        "OR lower(s.category) LIKE ? ESCAPE '\\' "
                        "OR lower(s.content_md) LIKE ? ESCAPE '\\')"
                    )
                    params.extend([pat, pat, pat, pat, pat])
                if like_conds:
                    sql = f"SELECT s.* FROM skills s WHERE ({' OR '.join(like_conds)})"
                    if strict_cat:
                        sql += " AND lower(s.category) = ?"
                        params.append(strict_cat)
                    sql += dom_sql
                    params.extend(dom_set)
                    sql += " LIMIT 40"
                    cand_rows = conn.execute(sql, params).fetchall()

        scored: List[Tuple[float, Dict[str, Any]]] = []
        for row in cand_rows:
            if exclude_id is not None and int(row["id"]) == int(exclude_id):
                continue
            slug = str(row["slug"] or "")
            if slug.lower() in excluded:
                continue
            item = self._row_to_dict(row)
            if strict_cat and item["category"].lower() != strict_cat:
                continue
            if dom_set and item["domain"] not in dom_set:
                continue
            text_score, matched = score_text_against_terms(
                terms,
                title=item["title"],
                description=item["description"],
                tags=item["tags"],
                category=item["category"],
                content_md=item["content_md"],
            )
            if text_score < min_score or not matched:
                continue
            # Modest quality boost (only for actually matched skills)
            quality_boost = min(int(item.get("like_count") or 0), 20) * 0.08 + min(int(item.get("use_count") or 0), 50) * 0.04
            # LLM ratings nudge the order only once there are enough of them (avg 3 = neutral)
            if int(item.get("llm_rating_count") or 0) >= 5 and item.get("llm_rating_avg") is not None:
                quality_boost += (float(item["llm_rating_avg"]) - 3.0) * 0.15
            cat_boost = 1.2 if (pref_cat and pref_cat != "default" and item["category"].lower() == pref_cat) else 0.0
            total_score = round(text_score + quality_boost + cat_boost, 2)
            scored.append(
                (
                    total_score,
                    {
                        "id": item["id"],
                        "slug": item["slug"],
                        "title": item["title"],
                        "category": item["category"],
                        "domain": item["domain"],
                        "version": item["version"],
                        "description": item["description"],
                        "tags": item["tags"],
                        "author": item["author"],
                        "author_os_user": item.get("author_os_user", ""),
                        "co_authors": item.get("co_authors", []),
                        "like_count": item["like_count"],
                        "use_count": item["use_count"],
                        "last_used_at": item["last_used_at"],
                        "matched_terms": matched[:5],
                        "score": total_score,
                    },
                )
            )

        scored.sort(key=lambda pair: (-pair[0], -pair[1]["use_count"], -pair[1]["like_count"], -pair[1]["id"]))
        return [entry for _, entry in scored[:limit]]

    def find_similar_skills(
        self,
        *,
        title: str = "",
        description: str = "",
        tags: Optional[List[str]] = None,
        content_md: str = "",
        category: str = "",
        exclude_id: Optional[int] = None,
        limit: int = 3,
    ) -> List[Dict[str, Any]]:
        """Find existing Hub skills clearly similar to a draft within the SAME category/Tech only."""
        return self._similar_by_profile(
            self._profile_terms(title, description, tags or []),
            limit=limit,
            exclude_id=exclude_id,
            only_category=normalize_category(category),
        )

    def find_related_skills(
        self,
        skill_id: int,
        *,
        limit: int = 3,
    ) -> Optional[List[Dict[str, Any]]]:
        """Find clearly similar Hub skills for an existing skill (same Tech first on ties, cross-Tech allowed)."""
        item = self.get_skill(skill_id)
        if not item:
            return None
        return self._similar_by_profile(
            self._profile_terms(item.get("title") or "", item.get("description") or "", item.get("tags") or []),
            limit=limit,
            exclude_id=skill_id,
            prefer_category=item.get("category") or "",
        )

    def toggle_like(
        self,
        skill_id: int,
        user_id: str = "",
        *,
        os_user: str = "",
        knox_id: str = "",
    ) -> Optional[Tuple[str, bool, int]]:
        """Atomically toggle a like with dual-identity deduplication (OS whoami AND KNOX ID).

        Returns (status, liked, like_count) where status is 'liked', 'unliked', or 'conflict'.
        """
        os_u = (os_user or "").strip()
        knox_u = (knox_id or "").strip()
        fb_u = (user_id or "").strip()
        if not os_u and not knox_u:
            os_u = fb_u
        primary_uid = os_u or knox_u or fb_u
        if not primary_uid:
            return None

        with self.connect(immediate=True) as conn:
            exists = conn.execute("SELECT id, like_count FROM skills WHERE id = ?", (skill_id,)).fetchone()
            if not exists:
                return None

            conds: List[str] = []
            params: List[Any] = [skill_id]
            if os_u:
                conds.append("(os_user != '' AND lower(os_user) = lower(?)) OR lower(user_id) = lower(?)")
                params.extend([os_u, os_u])
            if knox_u:
                conds.append("(knox_id != '' AND lower(knox_id) = lower(?)) OR lower(user_id) = lower(?)")
                params.extend([knox_u, knox_u])

            matched = conn.execute(
                f"SELECT user_id, os_user, knox_id FROM skill_likes WHERE skill_id = ? AND ({' OR '.join(conds)})",
                params,
            ).fetchall()

            if matched:
                # Detect identity spoofing conflict (e.g. same OS whoami with a different KNOX ID, or vice versa)
                for r in matched:
                    row_os = (r["os_user"] or "").strip()
                    row_knox = (r["knox_id"] or "").strip()
                    if row_os and os_u and row_os.lower() != os_u.lower():
                        return "conflict", True, int(exists["like_count"])
                    if row_knox and knox_u and row_knox.lower() != knox_u.lower():
                        return "conflict", True, int(exists["like_count"])

                # Same user toggling their own like OFF
                for r in matched:
                    conn.execute(
                        "DELETE FROM skill_likes WHERE skill_id = ? AND user_id = ?",
                        (skill_id, r["user_id"]),
                    )
                status = "unliked"
                liked = False
            else:
                conn.execute(
                    """
                    INSERT INTO skill_likes (skill_id, user_id, os_user, knox_id)
                    VALUES (?, ?, ?, ?)
                    """,
                    (skill_id, primary_uid, os_u, knox_u),
                )
                status = "liked"
                liked = True

            count_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM skill_likes WHERE skill_id = ?", (skill_id,)
            ).fetchone()
            new_count = int(count_row["cnt"])
            conn.execute(
                "UPDATE skills SET like_count = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (new_count, skill_id),
            )
            return status, liked, new_count

    # ------------------------------------------------------------------ comments & notifications
    @staticmethod
    def _same_identity(os_a: str, os_b: str) -> bool:
        """Comment/notification identity is the OS account (whoami) only; KNOX ID is never used
        for ownership because users can type any value into it."""
        a, b = (os_a or "").strip().lower(), (os_b or "").strip().lower()
        return bool(a and a == b)

    @staticmethod
    def _recipient_where(os_user: str) -> Tuple[str, List[Any]]:
        uid = (os_user or "").strip().lower()
        if not uid:
            return "0", []
        return "(recipient_os = ?)", [uid]  # recipient_os is COLLATE NOCASE (index-friendly)

    def list_comments(self, skill_id: int) -> List[Dict[str, Any]]:
        """Return top-level comments with their replies (2 levels). Deleted comments stay in place
        as placeholders (content cleared, deleted=True) so the thread keeps its history."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT id, parent_id, author, os_user, content, deleted, created_at
                FROM skill_comments WHERE skill_id = ? ORDER BY id ASC
                """,
                (skill_id,),
            ).fetchall()
        tops: List[Dict[str, Any]] = []
        by_id: Dict[int, Dict[str, Any]] = {}
        for r in rows:
            item = {
                "id": r["id"],
                "parent_id": r["parent_id"],
                "author": r["author"],
                "os_user": r["os_user"],
                "content": "" if r["deleted"] else r["content"],
                "deleted": bool(r["deleted"]),
                "created_at": r["created_at"],
            }
            if r["parent_id"] is None:
                item["replies"] = []
                by_id[r["id"]] = item
                tops.append(item)
            elif r["parent_id"] in by_id:
                by_id[r["parent_id"]]["replies"].append(item)
        return tops

    def get_comment(self, comment_id: int) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            r = conn.execute("SELECT * FROM skill_comments WHERE id = ?", (comment_id,)).fetchone()
        return dict(r) if r else None

    def add_comment(
        self,
        skill_id: int,
        content: str,
        *,
        author: str,
        os_user: str,
        parent_id: Optional[int] = None,
    ) -> Optional[Dict[str, Any]]:
        """Insert a comment (depth max 2: replying to a reply attaches to its top-level comment)
        and fan out notifications. Returns {comment, notified} or None if skill/parent is missing.
        Identity (ownership + notification recipients) is the OS account only."""
        os_u = (os_user or "").strip()
        with self.connect(immediate=True) as conn:
            skill = conn.execute(
                "SELECT id, author, author_os_user, co_authors FROM skills WHERE id = ?", (skill_id,)
            ).fetchone()
            if not skill:
                return None
            top_id: Optional[int] = None
            if parent_id is not None:
                parent = conn.execute(
                    "SELECT id, parent_id, deleted FROM skill_comments WHERE id = ? AND skill_id = ?",
                    (parent_id, skill_id),
                ).fetchone()
                if not parent:
                    return None
                top_id = parent["parent_id"] if parent["parent_id"] is not None else parent["id"]
            cur = conn.execute(
                """
                INSERT INTO skill_comments (skill_id, parent_id, author, os_user, knox_id, content)
                VALUES (?, ?, ?, ?, '', ?)
                """,
                (skill_id, top_id, author, os_u, content),
            )
            comment_id = int(cur.lastrowid)

            # Recipients: skill owner always; for a reply also the thread starter + every other replier.
            recipients: List[Tuple[str, str]] = []  # (os account lowercased, kind)

            def add_recipient(r_os: str, kind: str) -> None:
                r_os = (r_os or "").strip().lower()
                if not r_os or self._same_identity(r_os, os_u):
                    return
                if any(e_os == r_os for e_os, _ in recipients):
                    return
                recipients.append((r_os, kind))

            if top_id is not None:
                thread = conn.execute(
                    """
                    SELECT os_user FROM skill_comments
                    WHERE (id = ? OR parent_id = ?) AND id != ? AND deleted = 0
                    ORDER BY id ASC
                    """,
                    (top_id, top_id, comment_id),
                ).fetchall()
                for t in thread:
                    add_recipient(t["os_user"], "reply")
            # Skill owner (legacy rows without author_os_user fall back to the author name, as skill delete does)
            add_recipient(skill["author_os_user"] or skill["author"], "skill_comment")
            # Co-authors count as owners too (stored as OS whoami IDs)
            try:
                co_list = json.loads(skill["co_authors"] or "[]")
            except (TypeError, ValueError):
                co_list = []
            for co in co_list if isinstance(co_list, list) else []:
                co_id = str(co or "").strip()
                if co_id:
                    add_recipient(co_id, "skill_comment")

            for r_os, kind in recipients:
                conn.execute(
                    """
                    INSERT INTO skill_notifications (recipient_os, recipient_knox, skill_id, comment_id, kind, actor)
                    VALUES (?, '', ?, ?, ?, ?)
                    """,
                    (r_os, skill_id, comment_id, kind, author),
                )
            row = conn.execute("SELECT * FROM skill_comments WHERE id = ?", (comment_id,)).fetchone()
        return {"comment": dict(row), "notified": len(recipients)}

    def delete_comment(self, comment_id: int) -> bool:
        """Soft-delete (keeps the thread shape) and drop its pending notifications."""
        with self.connect(immediate=True) as conn:
            cur = conn.execute(
                "UPDATE skill_comments SET deleted = 1, content = '' WHERE id = ? AND deleted = 0", (comment_id,)
            )
            conn.execute("DELETE FROM skill_notifications WHERE comment_id = ?", (comment_id,))
            return cur.rowcount > 0

    def count_unread_notifications(self, os_user: str = "") -> int:
        where, params = self._recipient_where(os_user)
        if where == "0":
            return 0
        with self.connect() as conn:
            r = conn.execute(
                f"SELECT COUNT(*) AS cnt FROM skill_notifications WHERE read_at IS NULL AND {where}", params
            ).fetchone()
        return int(r["cnt"])

    def list_notifications(self, os_user: str = "", *, limit: int = 30) -> List[Dict[str, Any]]:
        where, params = self._recipient_where(os_user)
        if where == "0":
            return []
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT n.id, n.skill_id, n.comment_id, n.kind, n.actor, n.created_at, n.read_at,
                       s.title AS skill_title, s.slug AS skill_slug, c.content AS snippet, c.parent_id
                FROM skill_notifications n
                JOIN skills s ON s.id = n.skill_id
                JOIN skill_comments c ON c.id = n.comment_id
                WHERE {where.replace('recipient_', 'n.recipient_')}
                ORDER BY n.id DESC LIMIT ?
                """,
                [*params, max(1, min(100, int(limit)))],
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["snippet"] = (d.get("snippet") or "")[:120]
            d["read"] = d.pop("read_at") is not None
            out.append(d)
        return out

    def mark_notifications_read(
        self, os_user: str = "", *, ids: Optional[List[int]] = None
    ) -> int:
        where, params = self._recipient_where(os_user)
        if where == "0":
            return 0
        sql = f"UPDATE skill_notifications SET read_at = CURRENT_TIMESTAMP WHERE read_at IS NULL AND {where}"
        if ids:
            clean = [int(i) for i in ids][:200]
            sql += f" AND id IN ({','.join('?' * len(clean))})"
            params = [*params, *clean]
        with self.connect(immediate=True) as conn:
            return conn.execute(sql, params).rowcount

    def record_access_identity_pair(
        self,
        knox_id: Optional[str],
        os_user: Optional[str],
        *,
        throttle_sec: float = 300.0,
    ) -> bool:
        """Record a deduplicated (knox_id, whoami/os_user) access pair for admin auditing.

        - Throttles repeated writes for the exact same pair in memory (default 5 min) so heartbeats
          create near-zero SQLite write overhead while new pairs are persisted immediately.
        - Avoids noisy partial rows when a complete (knox_id, os_user) pair already exists.
        """
        k = re.sub(r"[\r\n\t]+", " ", str(knox_id or "")).strip()[:128]
        o = re.sub(r"[\r\n\t]+", " ", str(os_user or "")).strip()[:128]
        if not k and not o:
            return False

        cache_key = (k.lower(), o.lower())
        now = time.monotonic()
        if throttle_sec > 0:
            last = self._pair_last_write.get(cache_key)
            if last is not None and (now - last) < throttle_sec:
                return False

        with self.connect(immediate=True) as conn:
            if k and not o:
                # Don't create a partial (knox_id, "") row if a complete pair for this knox_id already exists
                has_full = conn.execute(
                    "SELECT 1 FROM access_identity_pairs WHERE lower(knox_id) = lower(?) AND os_user != '' LIMIT 1",
                    (k,),
                ).fetchone()
                if has_full:
                    self._pair_last_write[cache_key] = now
                    return False
            elif o and not k:
                # Don't create a partial ("", os_user) row if a complete pair for this os_user already exists
                has_full = conn.execute(
                    "SELECT 1 FROM access_identity_pairs WHERE lower(os_user) = lower(?) AND knox_id != '' LIMIT 1",
                    (o,),
                ).fetchone()
                if has_full:
                    self._pair_last_write[cache_key] = now
                    return False
            else:
                # Complete pair seen: remove any earlier partial placeholders for this identity
                conn.execute(
                    "DELETE FROM access_identity_pairs WHERE (lower(knox_id) = lower(?) AND os_user = '') OR (knox_id = '' AND lower(os_user) = lower(?))",
                    (k, o),
                )

            cur = conn.execute(
                """
                UPDATE access_identity_pairs
                SET last_seen_at = CURRENT_TIMESTAMP,
                    hit_count = COALESCE(hit_count, 0) + 1
                WHERE lower(knox_id) = lower(?) AND lower(os_user) = lower(?)
                """,
                (k, o),
            )
            if cur.rowcount == 0:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO access_identity_pairs (knox_id, os_user, hit_count)
                    VALUES (?, ?, 1)
                    """,
                    (k, o),
                )

        if len(self._pair_last_write) > 5000:
            self._pair_last_write.clear()
        self._pair_last_write[cache_key] = now
        if k and o and k.lower() not in self._knox_owner_cache:
            self._knox_owner_cache[k.lower()] = o
        return True

    def count_access_action(self, knox_id: Optional[str], os_user: Optional[str]) -> bool:
        """Count one real action (a chat turn started) for a complete (knox_id, os_user) pair. Not throttled.
        hit_count stays the throttled access count used by the watchdog; action_count is what admins see."""
        k = re.sub(r"[\r\n\t]+", " ", str(knox_id or "")).strip()[:128]
        o = re.sub(r"[\r\n\t]+", " ", str(os_user or "")).strip()[:128]
        if not k or not o:
            return False
        with self.connect(immediate=True) as conn:
            cur = conn.execute(
                """
                UPDATE access_identity_pairs
                SET action_count = COALESCE(action_count, 0) + 1, last_seen_at = CURRENT_TIMESTAMP
                WHERE lower(knox_id) = lower(?) AND lower(os_user) = lower(?)
                """,
                (k, o),
            )
            if cur.rowcount == 0:
                conn.execute(
                    "INSERT OR IGNORE INTO access_identity_pairs (knox_id, os_user, action_count) VALUES (?, ?, 1)",
                    (k, o),
                )
        return True

    def _reload_knox_owner_cache(self, conn: sqlite3.Connection) -> None:
        """Load earliest (knox_id -> whoami) ownership map into RAM for 0-query middleware checks."""
        cache: Dict[str, str] = {}
        try:
            rows = conn.execute(
                """
                SELECT knox_id, os_user
                FROM access_identity_pairs
                WHERE knox_id != '' AND os_user != ''
                ORDER BY first_seen_at ASC, rowid ASC
                """
            ).fetchall()
            for r in rows:
                k_low = str(r["knox_id"] or "").strip().lower()
                owner = str(r["os_user"] or "").strip()
                if k_low and owner and k_low not in cache:
                    cache[k_low] = owner
        except sqlite3.OperationalError:
            pass
        self._knox_owner_cache = cache

    def is_os_user_blacklisted(self, os_user: Optional[str]) -> bool:
        u = str(os_user or "").strip().lower()
        return bool(u and u in self._blacklist_cache)

    def add_blacklist_user(self, os_user: str, *, reason: str = "", added_by: str = "") -> Dict[str, Any]:
        u = re.sub(r"[\r\n\t]+", " ", str(os_user or "")).strip()[:128]
        if not u:
            raise ValueError("차단할 whoami ID를 입력해 주세요.")
        clean_reason = re.sub(r"[\r\n]+", " ", str(reason or "")).strip()[:200]
        clean_by = re.sub(r"[\r\n\t]+", " ", str(added_by or "")).strip()[:128]
        with self.connect(immediate=True) as conn:
            cur = conn.execute(
                """
                UPDATE blacklisted_users
                SET reason = ?, added_by = ?, created_at = CURRENT_TIMESTAMP
                WHERE lower(os_user) = lower(?)
                """,
                (clean_reason, clean_by, u),
            )
            if cur.rowcount == 0:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO blacklisted_users (os_user, reason, added_by)
                    VALUES (?, ?, ?)
                    """,
                    (u, clean_reason, clean_by),
                )
            row = conn.execute(
                "SELECT os_user, reason, added_by, created_at FROM blacklisted_users WHERE lower(os_user) = lower(?)",
                (u,),
            ).fetchone()
        self._blacklist_cache.add(u.lower())
        return {
            "whoami": row["os_user"] if row else u,
            "reason": row["reason"] if row else clean_reason,
            "added_by": row["added_by"] if row else clean_by,
            "created_at": row["created_at"] if row else None,
        }

    def remove_blacklist_user(self, os_user: str) -> bool:
        u = str(os_user or "").strip()
        if not u:
            return False
        with self.connect(immediate=True) as conn:
            cur = conn.execute("DELETE FROM blacklisted_users WHERE lower(os_user) = lower(?)", (u,))
            removed = cur.rowcount > 0
        self._blacklist_cache.discard(u.lower())
        return removed

    def list_blacklisted_users(self) -> List[Dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT os_user, reason, added_by, created_at FROM blacklisted_users ORDER BY created_at DESC, os_user ASC"
            ).fetchall()
        self._blacklist_cache = {str(r["os_user"]).strip().lower() for r in rows if r["os_user"]}
        return [
            {
                "whoami": r["os_user"],
                "reason": r["reason"] or "",
                "added_by": r["added_by"] or "",
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def delete_access_identity_pair(self, knox_id: str, os_user: str) -> bool:
        k = str(knox_id or "").strip()
        o = str(os_user or "").strip()
        with self.connect(immediate=True) as conn:
            cur = conn.execute(
                "DELETE FROM access_identity_pairs WHERE lower(knox_id) = lower(?) AND lower(os_user) = lower(?)",
                (k, o),
            )
            deleted = cur.rowcount > 0
            if deleted:
                self._reload_knox_owner_cache(conn)
        self._pair_last_write.pop((k.lower(), o.lower()), None)
        return deleted

    def check_knox_id_conflict(self, knox_id: Optional[str], os_user: Optional[str]) -> Optional[str]:
        """O(1) in-memory ownership check: returns earliest owner whoami if `knox_id` belongs to someone else."""
        k_low = str(knox_id or "").strip().lower()
        o_low = str(os_user or "").strip().lower()
        if not k_low or not o_low:
            return None
        owner = self._knox_owner_cache.get(k_low)
        if owner and owner.lower() != o_low:
            return owner
        return None

    def list_access_identity_pairs(self) -> Dict[str, Any]:
        """Return all deduplicated (knox_id, os_user) pairs, blacklist, and multi-ID anomaly highlights."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT knox_id, os_user, first_seen_at, last_seen_at, hit_count, action_count
                FROM access_identity_pairs
                ORDER BY last_seen_at DESC, knox_id ASC, os_user ASC
                """
            ).fetchall()

        blacklisted = self.list_blacklisted_users()
        bl_set = {str(b["whoami"]).strip().lower() for b in blacklisted}

        pairs = [
            {
                "knox_id": r["knox_id"],
                "whoami": r["os_user"],
                "first_seen_at": r["first_seen_at"],
                "last_seen_at": r["last_seen_at"],
                "hit_count": int(r["hit_count"] or 0),
                "action_count": int(r["action_count"] or 0),
                "is_blacklisted": bool(r["os_user"] and str(r["os_user"]).strip().lower() in bl_set),
            }
            for r in rows
        ]

        by_os: Dict[str, List[str]] = {}
        by_knox: Dict[str, List[str]] = {}
        for p in pairs:
            k = (p["knox_id"] or "").strip()
            o = (p["whoami"] or "").strip()
            if k and o:
                by_os.setdefault(o.lower(), [])
                if k.lower() not in [x.lower() for x in by_os[o.lower()]]:
                    by_os[o.lower()].append(k)
                by_knox.setdefault(k.lower(), [])
                if o.lower() not in [x.lower() for x in by_knox[k.lower()]]:
                    by_knox[k.lower()].append(o)

        multi_knox_per_whoami = [
            {"whoami": o, "knox_ids": sorted(ks)}
            for o, ks in sorted(by_os.items())
            if len(ks) > 1
        ]
        multi_whoami_per_knox = [
            {"knox_id": k, "whoamis": sorted(os_list)}
            for k, os_list in sorted(by_knox.items())
            if len(os_list) > 1
        ]
        return {
            "count": len(pairs),
            "pairs": pairs,
            "blacklisted": blacklisted,
            "anomalies": {
                "multi_knox_per_whoami": multi_knox_per_whoami,
                "multi_whoami_per_knox": multi_whoami_per_knox,
            },
        }
