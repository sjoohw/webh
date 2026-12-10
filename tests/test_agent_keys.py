"""Agent keys: an OS account with a key cannot be used by sending its name alone."""

from __future__ import annotations

import getpass
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from server.config import Settings
from server.main import create_app
from server.security import hash_admin_password


class TestAgentKeys(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        cfg = Settings(
            db_path=base / "hub.db",
            skill_hub_admins=["boss"],
            admin_access_password_hash=hash_admin_password("pw-1234"),
        )
        self.cfg = cfg
        self.app = create_app(cfg)
        self.keys = self.app.state.agent_keys
        self.keys.owner_check = False  # trust-on-first-use mode unless a test turns the owner check on
        # stands in for the agent's own ~/.agent-harness/verify folder
        self.own_dir = base / "home" / ".agent-harness" / "verify"
        self.own_dir.mkdir(parents=True)
        self.client = TestClient(self.app)

    def tearDown(self):
        self.tmp.cleanup()

    def issue(self, user, key=None):
        h = {"X-Agent-User": user}
        if key:
            h["X-Agent-Key"] = key
        return self.client.post("/api/agent-key/issue", headers=h)

    def test_accounts_without_key_work_as_before(self):
        r = self.client.get("/api/skills", headers={"X-Agent-User": "kim"})
        self.assertEqual(r.status_code, 200)

    def test_key_required_once_issued(self):
        r = self.issue("kim")
        self.assertEqual(r.json()["status"], "issued")
        key = r.json()["key"]
        self.assertEqual(self.client.get("/api/skills", headers={"X-Agent-User": "kim"}).status_code, 401)
        self.assertEqual(self.client.get("/api/skills", headers={"X-Agent-User": "KIM", "X-Agent-Key": "x" * 40}).status_code, 401)
        self.assertEqual(self.client.get("/api/skills", headers={"X-Agent-User": "kim", "X-Agent-Key": key}).status_code, 200)
        # other accounts unaffected; requests without an account name unaffected
        self.assertEqual(self.client.get("/api/skills", headers={"X-Agent-User": "lee"}).status_code, 200)
        self.assertEqual(self.client.get("/api/skills").status_code, 200)

    def test_impostor_cannot_get_a_second_key(self):
        key = self.issue("kim").json()["key"]
        self.assertEqual(self.issue("kim").status_code, 409)
        self.assertEqual(self.issue("kim", "y" * 43).status_code, 409)
        self.assertEqual(self.issue("kim", key).json()["status"], "ok")

    def test_admin_reset_then_agent_reregisters_its_key(self):
        boss_key = self.issue("boss").json()["key"]
        kim_key = self.issue("kim").json()["key"]
        admin = {"X-Agent-User": "boss", "X-Agent-Key": boss_key}
        r = self.client.post("/api/admin/agent-keys/reset", headers=admin, json={"password": "wrong", "whoami": "kim"})
        self.assertEqual(r.status_code, 403)
        r = self.client.post("/api/admin/agent-keys/reset", headers=admin, json={"password": "pw-1234", "whoami": "kim"})
        self.assertTrue(r.json()["removed"])
        self.assertEqual(self.client.get("/api/skills", headers={"X-Agent-User": "kim"}).status_code, 200)
        self.assertEqual(self.issue("kim", kim_key).json()["status"], "registered")
        self.assertEqual(self.client.get("/api/skills", headers={"X-Agent-User": "kim"}).status_code, 401)

    def test_admin_list_shows_key_state(self):
        boss_key = self.issue("boss").json()["key"]
        h = {"X-Agent-User": "boss", "X-Agent-Key": boss_key, "X-Knox-Id": "boss.k"}
        self.client.post("/api/presence", headers=h, json={"client_id": "a"})
        r = self.client.post("/api/admin/access-pairs", headers=h, json={"password": "pw-1234"})
        self.assertEqual(r.status_code, 200)
        pairs = r.json()["report"]["pairs"] if "report" in r.json() else r.json()["pairs"]
        boss = [p for p in pairs if p["whoami"] == "boss"][0]
        self.assertTrue(boss["has_agent_key"])

    def test_admin_can_switch_key_check_off_and_on(self):
        boss_key = self.issue("boss").json()["key"]
        self.issue("kim")
        admin = {"X-Agent-User": "boss", "X-Agent-Key": boss_key}
        r = self.client.post("/api/admin/agent-keys/enforce", headers={"X-Agent-User": "kim"}, json={"password": "pw-1234", "enabled": False})
        self.assertNotEqual(r.status_code, 200)  # not an admin (and no key)
        r = self.client.post("/api/admin/agent-keys/enforce", headers=admin, json={"password": "wrong", "enabled": False})
        self.assertEqual(r.status_code, 403)
        r = self.client.post("/api/admin/agent-keys/enforce", headers=admin, json={"password": "pw-1234", "enabled": False})
        self.assertFalse(r.json()["enabled"])
        self.assertEqual(self.client.get("/api/skills", headers={"X-Agent-User": "kim"}).status_code, 200)
        r = self.client.post("/api/admin/access-pairs", headers=admin, json={"password": "pw-1234"})
        self.assertFalse(r.json()["agent_key_check"])
        # survives a restart
        self.assertFalse(create_app(self.cfg).state.agent_keys.enforced)
        self.client.post("/api/admin/agent-keys/enforce", headers=admin, json={"password": "pw-1234", "enabled": True})
        self.assertEqual(self.client.get("/api/skills", headers={"X-Agent-User": "kim"}).status_code, 401)

    # ---- owner check (no admin needed) ----
    def prove(self, user, file_owner, *, content=None, claim=None):
        """Agent side of the owner check. file_owner = account the OS reports as owning the file;
        claim = account named in the verify request (defaults to user)."""
        ch = self.client.post("/api/agent-key/challenge", headers={"X-Agent-User": user}).json()
        path = self.own_dir / ch["nonce"]
        path.write_text(content or ch["nonce"], encoding="utf-8")
        with mock.patch("server.agent_keys.file_owner_name", return_value=file_owner):
            r = self.client.post(
                "/api/agent-key/verify",
                headers={"X-Agent-User": claim or user},
                json={"nonce": ch["nonce"], "path": str(path.resolve())},
            )
        path.unlink(missing_ok=True)  # the agent cleans up its own folder
        return r

    def test_owner_check_issues_key_without_admin(self):
        self.keys.owner_check = True
        old_key = self.prove("kim", "kim").json()["key"]
        # lost key file: a plain request is told to verify, then gets a key again by itself
        self.assertEqual(self.issue("kim").json()["status"], "verify")
        r = self.prove("kim", "kim")
        self.assertEqual(r.status_code, 200)
        new_key = r.json()["key"]
        for k in (old_key, new_key):
            self.assertEqual(self.client.get("/api/skills", headers={"X-Agent-User": "kim", "X-Agent-Key": k}).status_code, 200)
        self.assertEqual(self.issue("kim", new_key).json()["status"], "ok")

    def test_owner_check_rejects_impostor(self):
        self.keys.owner_check = True
        self.prove("kim", "kim")
        self.assertEqual(self.prove("kim", "lee").status_code, 403)  # file created by lee, claiming kim
        self.assertEqual(self.prove("kim", "kim", content="wrong").status_code, 403)
        self.assertEqual(self.prove("kim", "lee", claim="lee").status_code, 403)  # someone else's one-time name
        # the file name must be the one-time name
        ch = self.client.post("/api/agent-key/challenge", headers={"X-Agent-User": "kim"}).json()
        r = self.client.post("/api/agent-key/verify", headers={"X-Agent-User": "kim"}, json={"nonce": ch["nonce"], "path": "/etc/passwd"})
        self.assertEqual(r.status_code, 403)
        # no first-use shortcut while owner checks are available; keyless accounts still work
        self.assertEqual(self.issue("park").json()["status"], "verify")
        self.assertEqual(self.client.get("/api/skills", headers={"X-Agent-User": "park"}).status_code, 200)

    @unittest.skipUnless(os.name == "posix", "file owners need POSIX")
    def test_owner_check_with_real_file_owner(self):
        self.keys.owner_check = True
        me = getpass.getuser()
        ch = self.client.post("/api/agent-key/challenge", headers={"X-Agent-User": me}).json()
        path = self.own_dir / ch["nonce"]
        path.write_text(ch["nonce"], encoding="utf-8")
        r = self.client.post("/api/agent-key/verify", headers={"X-Agent-User": me}, json={"nonce": ch["nonce"], "path": str(path)})
        self.assertEqual(r.status_code, 200, r.text)


if __name__ == "__main__":
    unittest.main()
