"""SQLite (WAL + FTS5) persistence layer for the shared Skill Hub."""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple


SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;

CREATE TABLE IF NOT EXISTS skills (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    slug        TEXT NOT NULL UNIQUE,
    title       TEXT NOT NULL,
    description TEXT NOT NULL,
    content_md  TEXT NOT NULL,
    tags        TEXT NOT NULL DEFAULT '[]',
    author      TEXT NOT NULL,
    like_count  INTEGER NOT NULL DEFAULT 0,
    created_at  DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at  DATETIME DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS skill_likes (
    skill_id    INTEGER NOT NULL REFERENCES skills(id) ON DELETE CASCADE,
    user_id     TEXT NOT NULL,
    created_at  DATETIME DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (skill_id, user_id)
);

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


class SkillDB:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def connect(self, *, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=10.0,
            isolation_level=None if immediate else "",
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 5000;")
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

    def _init_schema(self) -> None:
        with self.connect() as conn:
            conn.executescript(SCHEMA_SQL)

    @staticmethod
    def _row_to_dict(row: sqlite3.Row, liked_ids: Optional[set] = None) -> Dict[str, Any]:
        tags_raw = row["tags"] or "[]"
        try:
            tags = json.loads(tags_raw)
            if not isinstance(tags, list):
                tags = []
        except json.JSONDecodeError:
            tags = []
        d = {
            "id": row["id"],
            "slug": row["slug"],
            "title": row["title"],
            "description": row["description"],
            "content_md": row["content_md"],
            "tags": tags,
            "author": row["author"],
            "like_count": row["like_count"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
        if liked_ids is not None:
            d["liked_by_me"] = row["id"] in liked_ids
        return d

    def _get_user_liked_ids(self, conn: sqlite3.Connection, user_id: Optional[str]) -> set:
        if not user_id:
            return set()
        rows = conn.execute(
            "SELECT skill_id FROM skill_likes WHERE user_id = ?", (user_id,)
        ).fetchall()
        return {r["skill_id"] for r in rows}

    def create_skill(
        self,
        *,
        slug: str,
        title: str,
        description: str,
        content_md: str,
        tags: List[str],
        author: str,
    ) -> Dict[str, Any]:
        base_slug = slugify(slug or title)
        clean_tags = []
        seen = set()
        for t in tags:
            ts = str(t).strip()
            if ts and ts.lower() not in seen:
                seen.add(ts.lower())
                clean_tags.append(ts)
        tags_json = json.dumps(clean_tags, ensure_ascii=False)
        with self.connect(immediate=True) as conn:
            candidate = base_slug
            suffix = 2
            while conn.execute("SELECT 1 FROM skills WHERE slug = ?", (candidate,)).fetchone():
                candidate = f"{base_slug}-{suffix}"
                suffix += 1

            cur = conn.execute(
                """
                INSERT INTO skills (slug, title, description, content_md, tags, author)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (candidate, title.strip(), description.strip(), content_md, tags_json, author.strip()),
            )
            skill_id = cur.lastrowid
            row = conn.execute("SELECT * FROM skills WHERE id = ?", (skill_id,)).fetchone()
            return self._row_to_dict(row, liked_ids=set())

    def get_skill(self, skill_id: int, user_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM skills WHERE id = ?", (skill_id,)).fetchone()
            if not row:
                return None
            liked_ids = self._get_user_liked_ids(conn, user_id)
            return self._row_to_dict(row, liked_ids=liked_ids)

    def list_popular_tags(self, limit: int = 20) -> List[Dict[str, Any]]:
        with self.connect() as conn:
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
                return []

    def list_skills(
        self,
        *,
        query: Optional[str] = None,
        tag: Optional[str] = None,
        sort: str = "recent",
        limit: int = 50,
        user_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        order_clause = (
            "s.like_count DESC, s.created_at DESC, s.id DESC"
            if sort == "popular"
            else "s.created_at DESC, s.id DESC"
        )
        tag_filter_sql = " AND EXISTS (SELECT 1 FROM json_each(s.tags) j WHERE lower(j.value) = lower(?))"
        clean_tag = (tag or "").strip()

        with self.connect() as conn:
            liked_ids = self._get_user_liked_ids(conn, user_id)
            q = (query or "").strip()
            params: List[Any] = []

            if q:
                # Build safe FTS5 token query; fall back to LIKE if syntax fails or Korean substring needed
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
                        if clean_tag:
                            sql += tag_filter_sql
                            params.append(clean_tag)
                        sql += f" ORDER BY {order_clause} LIMIT ?"
                        params.append(limit)
                        rows = conn.execute(sql, params).fetchall()
                        if rows:
                            return [self._row_to_dict(r, liked_ids=liked_ids) for r in rows]
                    except sqlite3.OperationalError:
                        pass

                # Substring fallback (important for Korean partial words)
                like_pat = f"%{q}%"
                sql = """
                    SELECT s.* FROM skills s
                    WHERE (s.title LIKE ? OR s.description LIKE ? OR s.tags LIKE ? OR s.content_md LIKE ?)
                """
                params = [like_pat, like_pat, like_pat, like_pat]
                if clean_tag:
                    sql += tag_filter_sql
                    params.append(clean_tag)
                sql += f" ORDER BY {order_clause} LIMIT ?"
                params.append(limit)
                rows = conn.execute(sql, params).fetchall()
                return [self._row_to_dict(r, liked_ids=liked_ids) for r in rows]

            sql = "SELECT s.* FROM skills s WHERE 1=1"
            if clean_tag:
                sql += tag_filter_sql
                params.append(clean_tag)
            sql += f" ORDER BY {order_clause} LIMIT ?"
            params.append(limit)
            rows = conn.execute(sql, params).fetchall()
            return [self._row_to_dict(r, liked_ids=liked_ids) for r in rows]

    def get_top5(self, user_id: Optional[str] = None) -> List[Dict[str, Any]]:
        return self.list_skills(sort="popular", limit=5, user_id=user_id)

    def toggle_like(self, skill_id: int, user_id: str) -> Optional[Tuple[bool, int]]:
        """Atomically toggle a user's like on a skill using BEGIN IMMEDIATE."""
        uid = user_id.strip()
        with self.connect(immediate=True) as conn:
            exists = conn.execute("SELECT id FROM skills WHERE id = ?", (skill_id,)).fetchone()
            if not exists:
                return None

            existing_like = conn.execute(
                "SELECT 1 FROM skill_likes WHERE skill_id = ? AND user_id = ?",
                (skill_id, uid),
            ).fetchone()

            if existing_like:
                conn.execute(
                    "DELETE FROM skill_likes WHERE skill_id = ? AND user_id = ?",
                    (skill_id, uid),
                )
                liked = False
            else:
                conn.execute(
                    "INSERT OR IGNORE INTO skill_likes (skill_id, user_id) VALUES (?, ?)",
                    (skill_id, uid),
                )
                liked = True

            count_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM skill_likes WHERE skill_id = ?", (skill_id,)
            ).fetchone()
            new_count = int(count_row["cnt"])
            conn.execute(
                "UPDATE skills SET like_count = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (new_count, skill_id),
            )
            return liked, new_count
