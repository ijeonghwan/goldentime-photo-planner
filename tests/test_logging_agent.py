"""로깅 Agent 테스트: 실제 메인 Agent 실행(가짜 LLM + 실제 응답 파일)을 임시 SQLite 에 기록한다."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.agent import graph as graph_mod
from app.agent.graph import run_turn
from tests.fakes import offline_graph
from app.events import EventBus, bus
from app.logging_agent import LoggingAgent, LogStore, summarize
from tests.fakes import FAKE_KEYS, NOW, FakeHttp
from tests.test_agent import BASE, FakeAnalyzer, FakeWriter


class LoggingTestCase(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, FAKE_KEYS)
        env.start()
        self.addCleanup(env.stop)
        graph_mod._SESSIONS.clear()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = LogStore(Path(tmp.name) / "test.db")
        self.agent = LoggingAgent(self.store).start()
        self.addCleanup(self.agent.stop)
        patcher = FakeHttp().patch()
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_turns(self, *turns, session="sess-1"):
        g = offline_graph(FakeAnalyzer(*turns), FakeWriter())
        return [run_turn(g, session, f"메시지{i}", now=NOW) for i in range(len(turns))]


class RecordTest(LoggingTestCase):
    def test_run_is_saved_with_rule_based_summary(self):
        (state,) = self.run_turns(BASE)
        listing = self.store.list_runs()
        self.assertEqual(listing["total"], 1)
        run = listing["items"][0]
        self.assertEqual(run["run_id"], state["run_id"])
        self.assertEqual((run["session_id"], run["status"], run["final_kind"]), ("sess-1", "completed", "answer"))
        self.assertEqual((run["tool_calls"], run["tool_failures"], run["llm_calls"], run["replans"]), (9, 0, 2, 0))
        self.assertEqual(run["user_message"], "메시지0")
        self.assertEqual(run["summary"]["node_sequence"],
                         ["analyze", "plan", "execute", "plan", "execute", "judge", "respond"])
        self.assertEqual(run["summary"]["llm"]["by_purpose"], {"analyze": 1, "respond": 1})

    def test_detail_has_ordered_events(self):
        (state,) = self.run_turns(BASE)
        detail = self.store.get_run(state["run_id"])
        types = [e["type"] for e in detail["events"]]
        self.assertEqual(types[0], "run_started")
        self.assertEqual(types[-1], "run_finished")
        self.assertIn("tool_finished", types)
        self.assertTrue(all(e["run_id"] == state["run_id"] for e in detail["events"]))

    def test_replan_and_cache_hits_are_counted(self):
        self.run_turns({**BASE, "preferred_start": "21:00", "preferred_end": "23:00"})
        run = self.store.list_runs()["items"][0]
        self.assertEqual(run["replans"], 1)
        self.assertEqual(run["summary"]["replans"][0]["axis"], "time")
        self.assertGreater(run["cache_hits"], 0)

    def test_clarify_run_is_needs_input(self):
        self.run_turns({**BASE, "origin": None})
        self.assertEqual(self.store.list_runs()["items"][0]["status"], "needs_input")

    def test_runs_grouped_by_session(self):
        self.run_turns({**BASE, "origin": None}, {"origin": "서울시청"}, session="A")
        self.run_turns(BASE, session="B")
        self.assertEqual(self.store.list_runs(session_id="A")["total"], 2)
        sessions = {s["session_id"]: s["run_count"] for s in self.store.list_sessions()}
        self.assertEqual(sessions, {"A": 2, "B": 1})


class DeleteAndNoUpdateTest(LoggingTestCase):
    def test_delete_run_removes_events(self):
        (state,) = self.run_turns(BASE)
        self.assertTrue(self.store.delete_run(state["run_id"]))
        self.assertIsNone(self.store.get_run(state["run_id"]))
        self.assertFalse(self.store.delete_run(state["run_id"]))
        with self.store._conn() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM run_events").fetchone()[0], 0)

    def test_delete_session(self):
        self.run_turns({**BASE, "origin": None}, {"origin": "서울시청"}, session="A")
        self.assertEqual(self.store.delete_session("A"), 2)
        self.assertEqual(self.store.list_runs()["total"], 0)

    def test_store_has_no_update_api(self):
        public = {n for n in dir(LogStore) if not n.startswith("_")}
        self.assertEqual(public, {"save_run", "save_diagnosis", "list_runs", "list_sessions", "get_run", "delete_run",
                                  "delete_session"})  # 수정(update) 계열 없음

    def test_same_run_id_is_never_overwritten(self):
        (state,) = self.run_turns(BASE)
        self.store.save_run({"run_id": state["run_id"], "session_id": "x", "status": "tampered"}, [])
        self.assertEqual(self.store.get_run(state["run_id"])["status"], "completed")


class SafetyTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = LogStore(Path(tmp.name) / "t.db")
        self.bus = EventBus()

    def test_keys_are_masked_before_saving(self):
        with mock.patch.dict(os.environ, {"DATA_GO_KR_KEY": "SECRET-KEY-123"}):
            agent = LoggingAgent(self.store, self.bus).start()
            self.bus.publish({"type": "run_started", "run_id": "r1", "session_id": "s", "user_message": "hi"})
            self.bus.publish({"type": "tool_finished", "run_id": "r1", "tool": "x", "ok": False,
                              "error_code": "AUTH_FAILED", "error_detail": "serviceKey=SECRET-KEY-123"})
            self.bus.publish({"type": "run_finished", "run_id": "r1", "session_id": "s", "status": "completed"})
        detail = self.store.get_run("r1")
        self.assertNotIn("SECRET-KEY-123", str(detail))
        self.assertEqual(detail["status"], "completed_with_failures")

    def test_store_failure_does_not_reach_main_agent(self):
        agent = LoggingAgent(self.store, self.bus).start()
        with mock.patch.object(self.store, "save_run", side_effect=OSError("disk full")):
            self.bus.publish({"type": "run_started", "run_id": "r2", "session_id": "s"})
            self.bus.publish({"type": "run_finished", "run_id": "r2", "session_id": "s", "status": "completed"})
        self.assertIn("disk full", agent.last_error)

    def test_events_without_run_are_ignored(self):
        LoggingAgent(self.store, self.bus).start()
        self.bus.publish({"type": "tool_finished", "tool": "x", "ok": True})
        self.assertEqual(self.store.list_runs()["total"], 0)

    def test_summarize_failed_run(self):
        s = summarize([{"type": "run_started", "run_id": "r", "session_id": "s", "ts": "t0"},
                       {"type": "run_finished", "run_id": "r", "session_id": "s", "status": "failed", "ts": "t1"}])
        self.assertEqual(s["status"], "failed")


if __name__ == "__main__":
    unittest.main()
