"""FastAPI 테스트 (가짜 LLM + 실제 응답 파일 + 임시 SQLite)."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from app.agent import graph as graph_mod
from tests.fakes import offline_graph
from app.api.main import create_app
from app.logging_agent import LogStore
from app.plans import PlanStore
from tests.fakes import FAKE_KEYS, NOW, FakeHttp
from tests.test_agent import BASE, FakeAnalyzer, FakeWriter

PLAN = {"title": "안반데기 은하수", "date": "2026-11-21", "start": "2026-11-21T22:00+09:00",
        "end": "2026-11-22T04:00+09:00", "mode": "milkyway",
        "spot": {"name": "안반데기", "lat": 37.6262, "lon": 128.7393}, "reasons": ["달 없음"]}


class ApiTestCase(unittest.TestCase):
    turns: tuple = (BASE,)

    def setUp(self):
        for patcher in (mock.patch.dict(os.environ, FAKE_KEYS), FakeHttp().patch()):
            patcher.start()
            self.addCleanup(patcher.stop)
        graph_mod._SESSIONS.clear()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = Path(tmp.name) / "api.db"
        self.analyzer = FakeAnalyzer(*[dict(t) for t in self.turns])
        graph = offline_graph(self.analyzer, FakeWriter())
        # API 는 현재 시각으로 실행하므로, 응답 파일 기준 시각(NOW)으로 고정한다
        run_turn = graph_mod.run_turn
        p = mock.patch("app.api.routes.run_turn", lambda g, s, m, run_id=None: run_turn(g, s, m, now=NOW, run_id=run_id))
        p.start()
        self.addCleanup(p.stop)
        self.client = TestClient(create_app(graph=graph, log_store=LogStore(db), plan_store=PlanStore(db),
                                            diagnoser=lambda *a: (_ for _ in ()).throw(RuntimeError("no llm"))),
                                 raise_server_exceptions=False)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)


class ChatApiTest(ApiTestCase):
    def test_chat_returns_answer_recommendation_and_plan_suggestion(self):
        r = self.client.post("/api/chat", json={"message": "오늘 밤 안반데기 은하수"})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertTrue(body["session_id"].startswith("ses_"))
        self.assertEqual((body["final_kind"], body["answer"]), ("answer", "LLM 응답"))
        self.assertEqual(body["recommendation"]["window"]["start"], "2026-11-19T00:55+09:00")
        s = body["plan_suggestion"]
        self.assertEqual((s["date"], s["start"], s["mode"]), ("2026-11-18", "2026-11-19T00:55+09:00", "milkyway"))
        self.assertEqual(len(body["trace"]), 9)  # 미세먼지(오늘 촬영) + 기존 일정 조회 포함

    def test_chat_returns_origin_and_checklist(self):
        body = self.client.post("/api/chat", json={"message": "오늘 밤 안반데기 은하수"}).json()
        self.assertEqual(body["origin"]["name"], "서울특별시청")
        tl = body["checklist"]["timeline"]
        self.assertEqual([t["label"] for t in tl],
                         ["늦어도 출발", "도착 (이동 179분)", "달 짐", "촬영 시작", "촬영 끝"])
        self.assertEqual(tl[0]["time"], "2026-11-18T21:26+09:00")
        # 출발 전에 지나가는 천문박명 끝(18:43)은 시간표가 아니라 참고로
        self.assertEqual(body["checklist"]["notes"][0], "참고: 천문박명 끝 (하늘이 완전히 어두워짐) 18:43 (출발 전)")
        self.assertIn("튼튼한 삼각대, 릴리즈 또는 타이머", body["checklist"]["gear"])

    def test_chat_is_logged_without_internal_details(self):
        body = self.client.post("/api/chat", json={"message": "x", "session_id": "my-session"}).json()
        logs = self.client.get("/api/logs", params={"session_id": "my-session"}).json()
        self.assertEqual(logs["total"], 1)
        detail = self.client.get(f"/api/logs/{body['run_id']}").json()
        self.assertEqual(detail["status"], "completed")
        self.assertTrue(all("error_detail" not in e for e in detail["events"]))

    def test_suggestion_can_be_saved_as_plan(self):
        s = self.client.post("/api/chat", json={"message": "x"}).json()["plan_suggestion"]
        r = self.client.post("/api/plans", json=s)
        self.assertEqual(r.status_code, 201, r.text)
        self.assertEqual(r.json()["plan"]["spot"]["name"], "안반데기마을")

    def test_invalid_message(self):
        r = self.client.post("/api/chat", json={"message": ""})
        self.assertEqual(r.status_code, 422)
        self.assertEqual(r.json()["error"]["code"], "INVALID_ARGUMENT")


class StreamApiTest(ApiTestCase):
    def test_stream_sends_progress_then_result(self):
        with self.client.stream("POST", "/api/chat/stream", json={"message": "x"}) as r:
            self.assertEqual(r.headers["content-type"].split(";")[0], "text/event-stream")
            text = "".join(r.iter_text())
        events = []
        for block in text.strip().split("\n\n"):
            lines = dict(line.split(": ", 1) for line in block.split("\n"))
            events.append((lines["event"], json.loads(lines["data"])))
        names = [e for e, _ in events]
        self.assertEqual(names[0], "session")
        self.assertEqual(names[-1], "result")
        self.assertIn("node_started", names)
        self.assertIn("tool_finished", names)
        self.assertLess(names.index("run_started"), names.index("run_finished"))
        nodes = [d["node"] for e, d in events if e == "node_started"]
        self.assertEqual(nodes[0], "analyze")
        self.assertEqual(events[-1][1]["recommendation"]["verdict"], "ok")
        self.assertTrue(all("error_detail" not in d for _, d in events))


class PlanApiTest(ApiTestCase):
    def test_crud_and_overlap_warning(self):
        first = self.client.post("/api/plans", json=PLAN)
        self.assertEqual(first.status_code, 201)
        self.assertEqual(first.json()["warnings"], [])
        pid = first.json()["plan"]["plan_id"]

        second = self.client.post("/api/plans", json={**PLAN, "title": "육백마지기",
                                                      "start": "2026-11-22T02:00+09:00", "end": "2026-11-22T05:00+09:00"})
        self.assertEqual(second.status_code, 201)  # 겹쳐도 저장은 하고 경고만
        self.assertEqual([o["plan_id"] for o in second.json()["overlaps"]], [pid])
        self.assertIn("겹치는 계획이 1건", second.json()["warnings"][0])

        other_day = self.client.post("/api/plans", json={**PLAN, "date": "2026-11-22",
                                                         "start": "2026-11-22T22:00+09:00", "end": "2026-11-23T01:00+09:00"})
        self.assertEqual(other_day.json()["overlaps"], [])

        self.assertEqual(len(self.client.get("/api/plans", params={"date": "2026-11-21"}).json()["items"]), 2)
        updated = self.client.put(f"/api/plans/{pid}", json={**PLAN, "title": "수정됨", "end": "2026-11-22T01:00+09:00"})
        self.assertEqual(updated.json()["plan"]["title"], "수정됨")
        self.assertEqual(updated.json()["overlaps"], [])  # 01시에 끝나므로 02시 계획과 더는 안 겹친다
        self.assertEqual(self.client.delete(f"/api/plans/{pid}").status_code, 200)
        self.assertEqual(self.client.get(f"/api/plans/{pid}").json()["error"]["code"], "NOT_FOUND")

    def test_validation(self):
        bad = self.client.post("/api/plans", json={**PLAN, "end": "2026-11-21T21:00+09:00"})
        self.assertEqual(bad.status_code, 422)
        self.assertIn("end", bad.json()["error"]["message"])
        wrong_day = self.client.post("/api/plans", json={**PLAN, "start": "2026-11-25T22:00+09:00",
                                                         "end": "2026-11-25T23:00+09:00"})
        self.assertEqual(wrong_day.status_code, 422)
        self.assertEqual(self.client.put("/api/plans/pln_none", json=PLAN).status_code, 404)


class LogApiTest(ApiTestCase):
    turns = (BASE, BASE)

    def test_list_delete_and_no_update(self):
        a = self.client.post("/api/chat", json={"message": "1", "session_id": "S"}).json()
        self.client.post("/api/chat", json={"message": "2", "session_id": "S"})
        self.assertEqual(self.client.get("/api/logs/sessions").json()["items"][0]["run_count"], 2)
        self.assertEqual(self.client.put(f"/api/logs/{a['run_id']}", json={}).status_code, 405)
        self.assertEqual(self.client.patch(f"/api/logs/{a['run_id']}", json={}).status_code, 405)
        self.assertEqual(self.client.delete(f"/api/logs/{a['run_id']}").status_code, 200)
        self.assertEqual(self.client.delete(f"/api/logs/{a['run_id']}").status_code, 404)
        self.assertEqual(self.client.delete("/api/logs/sessions/S").json(), {"deleted_runs": 1})


class ErrorHidingTest(unittest.TestCase):
    def test_internal_error_message_is_generic(self):
        class Broken:
            def invoke(self, *a, **k):
                raise RuntimeError("secret internal detail")

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = Path(tmp.name) / "e.db"
        with TestClient(create_app(graph=Broken(), log_store=LogStore(db), plan_store=PlanStore(db),
                                   diagnoser=lambda *a: None),
                        raise_server_exceptions=False) as client:
            r = client.post("/api/chat", json={"message": "x"})
        self.assertEqual(r.status_code, 500)
        self.assertEqual(r.json(), {"error": {"code": "INTERNAL_ERROR", "message": "서버 오류가 발생했습니다."}})


if __name__ == "__main__":
    unittest.main()


class PlanIcsTest(ApiTestCase):
    def test_ics_download(self):
        plan_id = self.client.post("/api/plans", json=PLAN).json()["plan"]["plan_id"]
        r = self.client.get(f"/api/plans/{plan_id}.ics")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.headers["content-type"].startswith("text/calendar"))
        self.assertIn(f'filename="{plan_id}.ics"', r.headers["content-disposition"])
        text = r.text
        self.assertIn("DTSTART:20261121T130000Z", text)  # 22:00 KST
        self.assertIn("DTEND:20261121T190000Z", text)
        self.assertIn("GEO:37.626200;128.739300", text)
        self.assertIn("TRIGGER:-PT60M", text)
        self.assertEqual(self.client.get("/api/plans/pln_nope.ics").status_code, 404)
