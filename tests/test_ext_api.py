"""External agent bridge API (/api/ext): OS-account identity, rules bundle, skill routing, server tools."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from server.config import Settings
from server.main import create_app


class TestExtApi(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        skills = base / "skills"
        (skills / "Default" / "large-log-triage").mkdir(parents=True)
        (skills / "Default" / "large-log-triage" / "SKILL.md").write_text(
            "---\ntitle: 대용량 로그 분석\ndescription: 대용량 .lis 로그를 grep으로 먼저 찾는 절차\n---\n# STEP 1\n",
            encoding="utf-8",
        )
        (skills / "Default" / "large-log-triage" / "notes.txt").write_text("companion", encoding="utf-8")
        (skills / "SRAM" / "snm-measure").mkdir(parents=True)
        (skills / "SRAM" / "snm-measure" / "SKILL.md").write_text(
            "---\ndescription: SRAM read SNM 측정 넷리스트 작성\n---\nbody\n", encoding="utf-8"
        )
        cfg = Settings(db_path=base / "hub.db", default_skills_dir=skills)
        self.app = create_app(cfg)
        self.client = TestClient(self.app)
        self.user = {"X-Agent-User": "kim"}
        # the account opened the web UI once -> KNOX pair registered
        self.client.post("/api/presence", headers={"X-Agent-User": "kim", "X-Knox-Id": "kim.knox"}, json={"client_id": "a"})

    def tearDown(self):
        self.tmp.cleanup()

    def test_requires_registered_os_account(self):
        self.assertEqual(self.client.get("/api/ext/bundle").status_code, 401)
        r = self.client.get("/api/ext/bundle", headers={"X-Agent-User": "stranger"})
        self.assertEqual(r.status_code, 403)
        self.assertIn("웹 화면에 한 번 접속", r.json()["detail"])

    def test_bundle_has_rules_and_skill_index(self):
        r = self.client.get("/api/ext/bundle", headers=self.user)
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertEqual(data["knox_id"], "kim.knox")
        self.assertIn("find_skills", data["rules_md"])
        self.assertIn("SPICE 작업 기본 하네스", data["rules_md"])
        by_slug = {s["slug"]: s for s in data["skills"]}
        self.assertTrue(by_slug["large-log-triage"]["default_enabled"])
        self.assertEqual(by_slug["large-log-triage"]["files"], ["notes.txt"])
        self.assertFalse(by_slug["SRAM/snm-measure"]["default_enabled"])

    def test_find_skills_ranks_server_tech_and_local(self):
        r = self.client.post(
            "/api/ext/find_skills",
            headers=self.user,
            json={"query": "SRAM read SNM 측정", "local_skills": [{"slug": "my-snm", "title": "내 SNM 측정 메모", "description": "SRAM SNM", "tags": None, "files": None}]},
        )
        self.assertEqual(r.status_code, 200)
        slugs = [s["slug"] for s in r.json()["skills"]]
        self.assertIn("SRAM/snm-measure", slugs)
        self.assertIn("my-snm", slugs)
        self.assertEqual({s["source"] for s in r.json()["skills"]}, {"server", "local"})

    def test_server_tools(self):
        r = self.client.post("/api/ext/tool", headers=self.user, json={"name": "load_skill", "args": {"slug": "large-log-triage"}})
        self.assertIn("STEP 1", r.json()["result"]["content_md"])
        r = self.client.post(
            "/api/ext/tool", headers=self.user, json={"name": "load_skill", "args": {"slug": "large-log-triage", "path": "notes.txt"}}
        )
        self.assertEqual(r.json()["result"]["content"], "companion")
        r = self.client.post("/api/ext/tool", headers=self.user, json={"name": "search_skill_hub", "args": {"query": ""}})
        self.assertEqual(r.json()["result"]["count"], 0)
        r = self.client.post("/api/ext/tool", headers=self.user, json={"name": "run_cmd", "args": {}})
        self.assertEqual(r.status_code, 400)

    def test_help_page_has_server_url(self):
        for path in ("/help/agents", "/api/help"):
            r = self.client.get(path)
            self.assertEqual(r.status_code, 200)
            self.assertIn("http://testserver/install.sh", r.text)
            self.assertNotIn("__SERVER_URL__", r.text)


if __name__ == "__main__":
    unittest.main()
