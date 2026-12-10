"""AI server admin (watchdog): admin-only alerts, auto-resolve, admin KNOX header, settings."""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from server.config import Settings
from server.llm import LLMHealth
from server.main import create_app


class FakeLLM:
    def __init__(self):
        self.health = LLMHealth()
        self.calls = []

    def build_user_headers(self, knox_id=None):
        return {"X-Knox": knox_id or ""}

    async def chat_completion(self, *, messages, tools=None, temperature=0.2, extra_headers=None, model_id=None):
        self.calls.append(extra_headers)
        return {"content": '{"what": "쉬운 설명", "impact": "영향", "todo": "할 일"}'}


class TestWatchdog(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.bin_path = base / "agent-linux-amd64"
        self.bin_path.write_bytes(b"bin")
        cfg = Settings(
            db_path=base / "hub.db",
            agent_bin_path=self.bin_path,
            skill_hub_admins=["boss"],
            db_backup_keep_days=7,
        )
        self.app = create_app(cfg)
        self.wd = self.app.state.watchdog
        self.real_agent_keys = self.wd.agent_keys
        self.wd.agent_keys = None  # temp dirs are private, which the verify-folder check would report
        self.llm = FakeLLM()
        self.wd.llm = self.llm
        self.client = TestClient(self.app)
        self.admin = {"X-Agent-User": "boss", "X-Knox-Id": "boss.knox"}
        self.user = {"X-Agent-User": "kim", "X-Knox-Id": "kim.knox"}
        # record identity pairs
        self.client.post("/api/presence", headers=self.admin, json={"client_id": "a"})
        self.client.post("/api/presence", headers=self.user, json={"client_id": "b"})

    def tearDown(self):
        self.tmp.cleanup()

    def tick(self, force=False):
        return asyncio.run(self.wd.tick(force=force))

    @unittest.skipUnless(os.name == "posix", "the verify-folder check only runs on POSIX servers")
    def test_alerts_when_agent_verify_folder_unreachable(self):
        self.wd.agent_keys = self.real_agent_keys
        self.real_agent_keys.verify_dir = None
        self.tick()
        r = self.client.get("/api/skills/notifications", headers=self.admin).json()
        titles = [a["title"] for a in r.get("admin_alerts", [])]
        self.assertIn("에이전트 키 확인 폴더를 쓸 수 없습니다", titles)

    def test_silent_when_healthy_and_alerts_only_admins(self):
        self.tick()
        self.assertEqual(self.wd.list_alerts(), [])

        self.bin_path.unlink()
        for _ in range(3):
            self.llm.health.record(False, "http", 401, "HTTP 401 unauthorized")
        self.tick()
        keys = {a["key"] for a in self.wd.list_alerts()}
        self.assertEqual(keys, {"agent_bin_missing", "llm_auth"})

        # Admin sees them in the bell (unread counted), normal user does not
        admin_n = self.client.get("/api/skills/notifications", headers=self.admin).json()
        self.assertEqual(admin_n["unread"], 2)
        self.assertEqual(len(admin_n["admin_alerts"]), 2)
        a = admin_n["admin_alerts"][0]
        for field in ("what", "impact", "todo", "commands"):
            self.assertTrue(a[field])
        user_n = self.client.get("/api/skills/notifications", headers=self.user).json()
        self.assertNotIn("admin_alerts", user_n)
        self.assertEqual(user_n["unread"], 0)
        pres = self.client.post("/api/presence", headers=self.admin, json={"client_id": "a"}).json()
        self.assertEqual(pres["hub_unread"], 2)

        # Reading one alert; then fixing the problem auto-resolves (no new unread)
        r = self.client.post("/api/skills/notifications/read", headers=self.admin, json={"admin_alert_ids": [a["id"]]})
        self.assertEqual(r.json()["unread"], 1)
        self.bin_path.write_bytes(b"bin")
        self.llm.health.record(True)
        self.tick()
        alerts = self.wd.list_alerts()
        self.assertTrue(all(x["resolved"] for x in alerts))

        # Same problem recurring within a day: reopened silently, not re-notified
        self.client.post("/api/skills/notifications/read", headers=self.admin, json={})
        self.bin_path.unlink()
        self.tick()
        self.assertEqual(self.wd.count_unread(), 0)
        self.assertFalse(next(x for x in self.wd.list_alerts() if x["key"] == "agent_bin_missing")["resolved"])

    def test_llm_state_unknown_without_traffic_is_not_resolved(self):
        for _ in range(3):
            self.llm.health.record(False, "http", 403, "forbidden")
        self.tick()
        self.llm.health = LLMHealth()  # events aged out, no new traffic
        self.tick()
        self.assertFalse(self.wd.list_alerts()[0]["resolved"])

    def test_repeated_error_explained_with_admin_knox(self):
        for _ in range(3):
            try:
                raise ValueError("boom")
            except ValueError as exc:
                self.wd.record_exception(exc)
        self.tick()
        alerts = self.wd.list_alerts()
        self.assertEqual(len(alerts), 1)
        self.assertTrue(alerts[0]["key"].startswith("error:"))
        self.assertEqual(alerts[0]["what"], "쉬운 설명")
        self.assertEqual(self.llm.calls, [{"X-Knox": "boss.knox"}])

    def test_settings_admin_only_and_switch_off(self):
        self.assertEqual(self.client.get("/api/ops/watchdog", headers=self.user).status_code, 403)
        st = self.client.get("/api/ops/watchdog", headers=self.admin).json()
        self.assertEqual(st["settings"], {"enabled": True, "llm_explain": True})
        self.assertEqual(st["admin_knox_id"], "boss.knox")

        st = self.client.post("/api/ops/watchdog", headers=self.admin, json={"enabled": False}).json()
        self.assertFalse(st["settings"]["enabled"])
        self.bin_path.unlink()
        self.assertFalse(self.tick())
        self.assertEqual(self.wd.list_alerts(), [])

        # "지금 점검" runs even when switched off
        st = self.client.post("/api/ops/watchdog/check", headers=self.admin, json={}).json()
        self.assertEqual(st["open_alerts"], 1)
        self.assertTrue(st["last_check_at"])


    def _ids(self):
        return {a["key"] for a in self.wd.list_alerts() if not a["resolved"]}

    def _set_pair_times(self, knox, os_user, first, last):
        with self.app.state.db.connect() as conn:
            conn.execute(
                "UPDATE access_identity_pairs SET first_seen_at=?, last_seen_at=? WHERE knox_id=? AND os_user=?",
                (first, last, knox, os_user),
            )

    def test_knox_typo_fix_is_silent(self):
        # kim mistyped then fixed once: old ID never used again
        self.client.post("/api/presence", headers={"X-Agent-User": "lee", "X-Knox-Id": "lee.typo"}, json={"client_id": "c"})
        self.client.post("/api/presence", headers={"X-Agent-User": "lee", "X-Knox-Id": "lee.knox"}, json={"client_id": "c"})
        self._set_pair_times("lee.typo", "lee", "2026-12-01 09:00:00", "2026-12-01 09:01:00")
        self._set_pair_times("lee.knox", "lee", "2026-12-01 09:02:00", "2026-12-09 09:00:00")
        self.tick()
        self.assertEqual(self._ids(), set())

    def test_borrowing_someone_elses_knox_is_blocked_and_alerted(self):
        r = self.client.post("/api/presence", headers={"X-Agent-User": "park", "X-Knox-Id": "kim.knox"}, json={"client_id": "d"})
        self.assertEqual(r.status_code, 409)
        self.tick()
        self.assertIn("identity:knox:kim.knox", self._ids())

    def test_switching_back_and_forth_is_alerted(self):
        self.client.post("/api/presence", headers={"X-Agent-User": "choi", "X-Knox-Id": "choi.a"}, json={"client_id": "e"})
        self.client.post("/api/presence", headers={"X-Agent-User": "choi", "X-Knox-Id": "choi.b"}, json={"client_id": "e"})
        from datetime import datetime, timedelta, timezone
        now = datetime.now(timezone.utc)
        fmt = lambda d: d.strftime("%Y-%m-%d %H:%M:%S")
        self._set_pair_times("choi.a", "choi", fmt(now - timedelta(days=5)), fmt(now - timedelta(hours=1)))
        self._set_pair_times("choi.b", "choi", fmt(now - timedelta(days=3)), fmt(now - timedelta(hours=2)))
        self.tick()
        self.assertIn("identity:os:choi", self._ids())

if __name__ == "__main__":
    unittest.main()
