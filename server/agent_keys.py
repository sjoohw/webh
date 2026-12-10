"""Per-OS-account agent keys: proof that a request really comes from that account's local agent.

The OS account name (X-Agent-User) alone can be typed by anyone. The account's local agent therefore
gets random keys from the server and keeps them in ~/.agent-harness/agent_key (readable only by that
account). Once an account has a key, every request naming it must carry one of its keys (X-Agent-Key).

How an agent proves it is really <whoami> (no admin needed):
  the server hands out a random one-time name; the agent creates a file with that name and content in
  its OWN folder (~/.agent-harness/verify/, or a shared sticky folder when one is configured) and tells
  the server where it is; the server checks the file's OWNER, which only the OS can set, and its content.
  Nobody can create a file owned by another account, so a typed name cannot pass.
Several keys per account are kept (one per home directory / machine), newest first.

If the server cannot check file owners (not POSIX), it falls back to trust-on-first-use.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
import secrets
import stat
import threading
import time
from pathlib import Path
from typing import Dict, Optional, Set, Tuple

log = logging.getLogger(__name__)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS agent_keys (
    os_user    TEXT NOT NULL,      -- lower-cased OS account
    key_hash   TEXT NOT NULL,      -- sha256 hex of the key
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (os_user, key_hash)
);
CREATE TABLE IF NOT EXISTS admin_settings (
    key    TEXT PRIMARY KEY,
    value  TEXT NOT NULL
);
"""
ENFORCE_SETTING = "agent_key_check"

MAX_KEYS_PER_USER = 10
CHALLENGE_TTL_SEC = 120
_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{32,128}$")
_NONCE_RE = re.compile(r"^[0-9a-f]{32}$")


def _norm(os_user: Optional[str]) -> str:
    return str(os_user or "").strip().lower()


def _hash(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def file_owner_name(path: Path) -> str:
    """OS account that owns the file ('' when unknown). Separate function so tests can replace it."""
    try:
        import pwd  # POSIX only
    except ImportError:
        return ""
    try:
        return pwd.getpwuid(os.lstat(path).st_uid).pw_name
    except (KeyError, OSError):
        return ""


class AgentKeyStore:
    def __init__(self, db) -> None:
        self.db = db
        self._cache: Dict[str, Set[str]] = {}
        self._challenges: Dict[str, Tuple[str, float]] = {}
        self._lock = threading.Lock()
        self.owner_check = os.name == "posix"  # file owners can be checked
        self.enforced = True  # admin switch: off = keys are still issued but never required
        with self.db.connect() as conn:
            conn.executescript(SCHEMA_SQL)
            self._reload(conn)
            row = conn.execute("SELECT value FROM admin_settings WHERE key = ?", (ENFORCE_SETTING,)).fetchone()
            if row is not None:
                self.enforced = row["value"] == "1"

    @property
    def can_verify(self) -> bool:
        return self.owner_check

    def _reload(self, conn) -> None:
        cache: Dict[str, Set[str]] = {}
        for r in conn.execute("SELECT os_user, key_hash FROM agent_keys").fetchall():
            cache.setdefault(str(r["os_user"]), set()).add(str(r["key_hash"]))
        self._cache = cache

    # ------------------------------------------------------------------ checks
    def has_key(self, os_user: Optional[str]) -> bool:
        return bool(self._cache.get(_norm(os_user)))

    def verify(self, os_user: Optional[str], key: Optional[str]) -> bool:
        """True when the account has no key yet, or the given key is one of its keys (0 DB queries)."""
        hashes = self._cache.get(_norm(os_user))
        if not hashes or not self.enforced:
            return True
        k = str(key or "").strip()
        if not k:
            return False
        h = _hash(k)
        return any(hmac.compare_digest(h, s) for s in hashes)

    def set_enforced(self, on: bool) -> bool:
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO admin_settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (ENFORCE_SETTING, "1" if on else "0"),
            )
        self.enforced = bool(on)
        return self.enforced

    def _add_key(self, u: str, key: str) -> None:
        h = _hash(key)
        with self.db.connect() as conn:
            conn.execute("INSERT OR IGNORE INTO agent_keys (os_user, key_hash) VALUES (?, ?)", (u, h))
            # keep only the newest keys of this account
            conn.execute(
                "DELETE FROM agent_keys WHERE os_user = ? AND key_hash NOT IN ("
                "SELECT key_hash FROM agent_keys WHERE os_user = ? ORDER BY created_at DESC, rowid DESC LIMIT ?)",
                (u, u, MAX_KEYS_PER_USER),
            )
            self._reload(conn)

    # ------------------------------------------------------------------ issuing
    def issue(self, os_user: Optional[str], presented_key: Optional[str]) -> Tuple[str, str]:
        """Plain request from an agent at start-up.

        "ok"        the presented key is valid
        "issued"    first key for this account, trust on first use (only when owner checks are impossible)
        "registered" the agent's own key adopted (same condition)
        "verify"    the agent must prove its account with the file-owner check
        """
        u = _norm(os_user)
        if not u:
            raise ValueError("OS 계정이 필요합니다.")
        presented = str(presented_key or "").strip()
        if presented and self.has_key(u) and self.verify(u, presented):
            return "ok", ""
        if self.can_verify:
            return "verify", ""
        if self.has_key(u):
            return "conflict", ""
        with self._lock:
            if self.has_key(u):
                return ("ok", "") if self.verify(u, presented) else ("conflict", "")
            if presented and _KEY_RE.match(presented):
                self._add_key(u, presented)
                return "registered", ""
            key = secrets.token_urlsafe(32)
            self._add_key(u, key)
            return "issued", key

    def new_challenge(self, os_user: Optional[str]) -> Dict[str, str]:
        if not self.can_verify:
            raise RuntimeError("이 서버는 파일 소유자 확인을 쓸 수 없습니다.")
        u = _norm(os_user)
        now = time.time()
        nonce = secrets.token_hex(16)
        with self._lock:
            self._challenges = {n: c for n, c in self._challenges.items() if now - c[1] < CHALLENGE_TTL_SEC}
            if sum(1 for c in self._challenges.values() if c[0] == u) >= 5:
                raise PermissionError("확인 요청이 너무 많습니다. 잠시 후 다시 시도하세요.")
            self._challenges[nonce] = (u, now)
        return {"nonce": nonce}

    def complete_challenge(self, os_user: Optional[str], nonce: str, file_path: str) -> str:
        """Check the file the agent created in its own folder; on success add and return a new key.

        Any location works because the proof is the OS-set owner + the fresh one-time content;
        the file name must be the nonce. The agent deletes the file itself."""
        u = _norm(os_user)
        nonce = str(nonce or "").strip()
        with self._lock:
            ch = self._challenges.pop(nonce, None)
        if not ch or ch[0] != u or time.time() - ch[1] > CHALLENGE_TTL_SEC or not _NONCE_RE.match(nonce):
            raise PermissionError("확인 요청이 없거나 만료되었습니다. 다시 시도하세요.")
        path = Path(str(file_path or ""))
        if not path.is_absolute() or path.name != nonce:
            raise PermissionError("확인 파일 경로가 올바르지 않습니다.")
        try:
            st = os.lstat(path)
            if not stat.S_ISREG(st.st_mode):
                raise PermissionError("확인 파일이 일반 파일이 아닙니다.")
            owner = file_owner_name(path)
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                content = f.read(256).strip()
        except FileNotFoundError:
            raise PermissionError("서버가 확인 파일을 찾지 못했습니다. 서버에서 이 계정 폴더가 보이는지 확인하세요.")
        except PermissionError as exc:
            if exc.errno is None:  # our own check above
                raise
            raise PermissionError("서버가 확인 파일을 읽을 권한이 없습니다 (계정 폴더가 다른 계정에 닫혀 있음).")
        except OSError as exc:
            raise PermissionError(f"확인 파일을 읽지 못했습니다: {exc}")
        if _norm(owner) != u or content != nonce:
            raise PermissionError("확인 파일의 소유자가 요청한 OS 계정과 다릅니다.")
        key = secrets.token_urlsafe(32)
        self._add_key(u, key)
        return key

    def reset(self, os_user: Optional[str]) -> bool:
        u = _norm(os_user)
        with self.db.connect() as conn:
            cur = conn.execute("DELETE FROM agent_keys WHERE os_user = ?", (u,))
            self._reload(conn)
        return cur.rowcount > 0
