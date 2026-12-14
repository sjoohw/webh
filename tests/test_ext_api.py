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
        (skills / "TCAD" / "mesh-guide").mkdir(parents=True)
        (skills / "TCAD" / "mesh-guide" / "SKILL.md").write_text(
            "---\ndomain: tcad\ndescription: TCAD mesh 간격 설정과 측정 절차\n---\nbody\n", encoding="utf-8"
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

    def test_find_skills_is_domain_first(self):
        r = self.client.post(
            "/api/ext/find_skills",
            headers=self.user,
            json={
                "query": "TCAD mesh 측정 절차",
                "local_skills": [
                    {"slug": "my-spice-measure", "title": "측정 절차 메모", "description": "측정", "domain": "hspice"},
                    {"slug": "my-unknown-measure", "title": "측정 메모", "description": "mesh 측정"},
                    {"slug": "my-tcad-measure", "title": "TCAD 측정 메모", "description": "mesh 측정", "domain": "tcad"},
                ],
            },
        )
        data = r.json()
        self.assertEqual(data["domains"], ["tcad"])
        slugs = [s["slug"] for s in data["skills"]]
        self.assertIn("TCAD/mesh-guide", slugs)
        self.assertIn("my-tcad-measure", slugs)
        # HSPICE skills (Tech folder, or a local skill with no domain) are left out of a TCAD request
        self.assertNotIn("SRAM/snm-measure", slugs)
        self.assertNotIn("my-spice-measure", slugs)
        # a local skill with no Domain (older agent) is never hidden
        self.assertIn("my-unknown-measure", slugs)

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

    def test_hub_read_via_mcp_is_counted_as_ext(self):
        item = self.app.state.db.create_skill(
            slug="tcad-mesh", title="TCAD mesh", description="mesh 간격", content_md="body",
            tags=[], author="lee", category="TCAD", domain="tcad",
        )
        sid = item["id"] if isinstance(item, dict) else int(item)
        r = self.client.post("/api/ext/tool", headers=self.user, json={"name": "get_hub_skill", "args": {"skill_id": sid}})
        self.assertEqual(r.json()["result"]["use_count"], 1)
        st = self.client.get(f"/api/skills/{sid}/usage").json()["recent"]
        self.assertEqual(st["by_channel"], {"web": 0, "ext": 1})
        self.assertEqual(st["by_action"]["read"], 1)
        self.assertEqual(st["by_actor"]["llm"], 1)

    def test_help_page_has_server_url(self):
        for path in ("/help/agents", "/api/help"):
            r = self.client.get(path)
            self.assertEqual(r.status_code, 200)
            self.assertIn("http://testserver/install.sh", r.text)
            self.assertNotIn("__SERVER_URL__", r.text)


class TestDomainDetection(unittest.TestCase):
    def test_detect_query_domains(self):
        from server.skill_domains import detect_query_domains, server_skill_domain

        self.assertEqual(detect_query_domains("HSPICE 넷리스트 transient 돌려줘")[0], ["hspice"])
        self.assertEqual(detect_query_domains("KLayout으로 TEG pad 배치")[0], ["teg"])
        self.assertEqual(detect_query_domains("sdevice 도핑 프로파일 확인")[0], ["tcad"])
        self.assertEqual(detect_query_domains("이거 다시 정리해줘")[0], [])
        # whole-token match: "padding" / ".spec" are not keywords
        self.assertEqual(detect_query_domains("css padding and .spec file")[0], [])
        self.assertEqual(server_skill_domain({"category": "Default"}), "common")
        self.assertEqual(server_skill_domain({"category": "SRAM"}), "hspice")
        self.assertEqual(server_skill_domain({"category": "SRAM", "domain": "TEG"}), "teg")

    def test_chat_prompt_is_domain_first(self):
        from server.routers.chat import ChatTurnRequest, _build_system_prompt

        defaults = [
            {"slug": "common-log", "title": "로그", "description": "공통", "category": "Default"},
            {"slug": "SRAM/snm", "title": "SNM", "description": "HSPICE SNM", "category": "SRAM"},
            {"slug": "TCAD/mesh", "title": "Mesh", "description": "mesh", "category": "TCAD", "domain": "tcad"},
        ]
        tcad = ChatTurnRequest(messages=[{"role": "user", "content": "TCAD mesh 설정 알려줘"}])
        prompt = _build_system_prompt(tcad, active_defaults=list(defaults))
        self.assertIn("`TCAD/mesh`", prompt)
        self.assertIn("`common-log`", prompt)
        self.assertNotIn("`SRAM/snm`", prompt)
        self.assertNotIn("SPICE 작업 기본 하네스", prompt)
        self.assertIn("요청 Domain", prompt)

        plain = ChatTurnRequest(messages=[{"role": "user", "content": "안녕"}])
        prompt = _build_system_prompt(plain, active_defaults=list(defaults))
        self.assertIn("`SRAM/snm`", prompt)
        self.assertIn("SPICE 작업 기본 하네스", prompt)
        self.assertNotIn("요청 Domain", prompt)


if __name__ == "__main__":
    unittest.main()
