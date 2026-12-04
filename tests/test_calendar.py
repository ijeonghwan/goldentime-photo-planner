"""F3023 Google Calendar Tool: 계획 id 만 받아 저장된 계획으로 일정을 만든다. Google API 는 가짜로 대체."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httplib2
from fastapi.testclient import TestClient
from googleapiclient.errors import HttpError

from app.api.main import create_app
from app.logging_agent import LogStore
from app.plans import PlanStore
from app.tools import REGISTRY, ToolContext, add_to_calendar, calendar, use_context

PLAN = {"title": "안반데기마을 은하수·별", "date": "2026-11-18", "start": "2026-11-19T00:55+09:00",
        "end": "2026-11-19T05:38+09:00", "mode": "milkyway",
        "spot": {"name": "안반데기마을", "lat": 37.6229, "lon": 128.7391},
        "summary": "달이 지는 00:55 이후 촬영", "reasons": ["월령 9.2 달이 372분 떠 있음", "00:00 맑음 강수확률 0%"]}


class FakeService:
    def __init__(self, error: HttpError | None = None):
        self.inserted, self.error = [], error

    def events(self):
        return self

    def insert(self, calendarId, body):
        self.inserted.append((calendarId, body))
        return self

    def execute(self):
        if self.error:
            raise self.error
        return {"id": f"evt{len(self.inserted)}", "htmlLink": "https://calendar.google.com/event?eid=x"}


def http_error(status: int) -> HttpError:
    return HttpError(httplib2.Response({"status": status}), b'{"error": "x"}')


class CalendarTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.store = PlanStore(self.tmp / "p.db")
        calendar.set_plan_store(self.store)
        self.addCleanup(calendar.set_plan_store, None)
        self.plan, _ = self.store.create(PLAN)
        self.service = FakeService()
        for p in (mock.patch.dict(os.environ, {"CALENDAR_BACKEND": "google"}),  # 가짜 Google API 로 시험
                  mock.patch.object(calendar, "load_credentials", lambda: object()),
                  mock.patch.object(calendar, "build_service", lambda creds: self.service)):
            p.start()
            self.addCleanup(p.stop)

    def call(self, **kw):
        with use_context(ToolContext(session_id="cal")):
            return add_to_calendar(**kw)


class ToolTest(CalendarTestCase):
    def test_tool_takes_only_plan_id(self):
        props = REGISTRY["add_to_calendar"].args_model.model_json_schema()["properties"]
        self.assertEqual(list(props), ["plan_id"])

    def test_creates_event_from_stored_plan(self):
        res = self.call(plan_id=self.plan["plan_id"])
        self.assertTrue(res["ok"], res)
        self.assertEqual((res["data"]["event_id"], res["data"]["already_registered"]), ("evt1", False))
        cal_id, body = self.service.inserted[0]
        self.assertEqual(cal_id, "primary")
        # Google 은 초까지 있는 RFC3339 만 받는다 (초 없이 보냈다가 실제 호출에서 400 Bad Request)
        self.assertEqual(body["start"], {"dateTime": "2026-11-19T00:55:00+09:00", "timeZone": "Asia/Seoul"})
        self.assertEqual(body["end"]["dateTime"], "2026-11-19T05:38:00+09:00")
        self.assertEqual(body["location"], "안반데기마을")
        self.assertIn("월령 9.2", body["description"])
        self.assertEqual(body["extendedProperties"]["private"]["golden_time_plan_id"], self.plan["plan_id"])
        self.assertEqual(self.store.get(self.plan["plan_id"])["calendar_event_id"], "evt1")

    def test_second_call_does_not_duplicate(self):
        self.call(plan_id=self.plan["plan_id"])
        res = self.call(plan_id=self.plan["plan_id"])
        self.assertTrue(res["data"]["already_registered"])
        self.assertEqual(len(self.service.inserted), 1)

    def test_unknown_plan_and_malformed_id(self):
        self.assertEqual(self.call(plan_id="pln_000000000000")["error"]["code"], "NOT_FOUND")
        bad = self.call(plan_id="2026-11-19T00:55")  # LLM 이 시각 같은 다른 값을 넘기면 외부 호출 전에 거절
        self.assertEqual(bad["error"]["code"], "INVALID_ARGUMENT")
        self.assertEqual(self.service.inserted, [])

    def test_google_errors_are_mapped(self):
        for status, code in ((401, "AUTH_REQUIRED"), (403, "AUTH_FAILED"), (429, "RATE_LIMITED"), (500, "UPSTREAM_ERROR")):
            with self.subTest(status=status):
                plan, _ = self.store.create({**PLAN, "title": f"t{status}"})
                self.service.error = http_error(status)
                res = self.call(plan_id=plan["plan_id"])
                self.assertEqual(res["error"]["code"], code)
                self.assertIsNone(self.store.get(plan["plan_id"])["calendar_event_id"])  # 실패하면 기록하지 않는다


class CredentialTest(unittest.TestCase):
    def test_missing_client_file_and_token(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        client, token = Path(tmp.name) / "client.json", Path(tmp.name) / "token.json"
        with mock.patch.dict(os.environ, {"GOOGLE_CLIENT_FILE": str(client), "GOOGLE_TOKEN_FILE": str(token),
                                          "CALENDAR_BACKEND": "google"}):
            self.assertEqual(calendar.connection_status()["client_configured"], False)
            with self.assertRaises(Exception) as ctx:
                calendar.load_credentials()
            self.assertEqual(ctx.exception.code.value, "NOT_CONFIGURED")
            client.write_text("{}", encoding="utf-8")
            with self.assertRaises(Exception) as ctx:
                calendar.load_credentials()
            self.assertEqual(ctx.exception.code.value, "AUTH_REQUIRED")
            status = calendar.connection_status()
            self.assertEqual((status["client_configured"], status["connected"]), (True, False))


class ApiTest(CalendarTestCase):
    def setUp(self):
        super().setUp()
        self.client = TestClient(create_app(graph=object(), log_store=LogStore(self.tmp / "l.db"), plan_store=self.store,
                                            diagnoser=lambda *a: None))
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def test_register_via_api(self):
        r = self.client.post(f"/api/plans/{self.plan['plan_id']}/calendar")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["event_id"], "evt1")
        self.assertEqual(self.client.get(f"/api/plans/{self.plan['plan_id']}").json()["calendar_event_id"], "evt1")

    def test_auth_required_is_409_with_guidance(self):
        def need_auth():
            raise calendar.ToolError(calendar.ErrorCode.AUTH_REQUIRED, "Google 계정이 아직 연결되지 않았습니다.")
        with mock.patch.object(calendar, "load_credentials", need_auth):
            r = self.client.post(f"/api/plans/{self.plan['plan_id']}/calendar")
        self.assertEqual(r.status_code, 409)
        self.assertIn("연결", r.json()["error"]["message"])

    def test_unknown_plan_is_404(self):
        self.assertEqual(self.client.post("/api/plans/pln_000000000000/calendar").status_code, 404)


if __name__ == "__main__":
    unittest.main()


class LocalBackendTest(unittest.TestCase):
    """정의서 4.6 F3023: 로컬 저장소 구현체로 먼저 동작하고, Google 로 바꿔도 Tool 입출력이 같다."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = PlanStore(Path(tmp.name) / "p.db")
        calendar.set_plan_store(self.store)
        self.addCleanup(calendar.set_plan_store, None)
        p = mock.patch.dict(os.environ, {"CALENDAR_BACKEND": "local", "LOCAL_CALENDAR_DB": str(Path(tmp.name) / "cal.db")})
        p.start()
        self.addCleanup(p.stop)
        self.plan, _ = self.store.create(PLAN)

    def call(self, fn, **kw):
        with use_context(ToolContext(session_id="cal-local")):
            return fn(**kw)

    def test_register_and_list_locally(self):
        from app.tools import list_calendar_events
        reg = self.call(add_to_calendar, plan_id=self.plan["plan_id"])
        self.assertEqual((reg["data"]["backend"], reg["data"]["already_registered"]), ("local", False))
        listed = self.call(list_calendar_events, date="2026-11-18")["data"]  # 밤 계획은 다음 날 새벽까지 본다
        self.assertEqual([(e["title"], e["start"], e["end"]) for e in listed["busy"]],
                         [("📷 안반데기마을 은하수·별", "2026-11-19T00:55+09:00", "2026-11-19T05:38+09:00")])
        self.assertEqual(self.call(list_calendar_events, date="2026-11-20")["data"]["events"], [])

    def test_same_output_shape_for_local_and_google(self):
        from app.tools import list_calendar_events
        local = self.call(add_to_calendar, plan_id=self.plan["plan_id"])["data"]
        plan2, _ = self.store.create({**PLAN, "title": "다른 계획"})
        service = FakeService()
        service.list = lambda **kw: type("R", (), {"execute": lambda self: {"items": [
            {"id": "g1", "summary": "저녁 약속", "start": {"dateTime": "2026-11-18T19:00:00+09:00"},
             "end": {"dateTime": "2026-11-18T21:00:00+09:00"}},
            {"id": "g2", "summary": "생일", "start": {"date": "2026-11-18"}, "end": {"date": "2026-11-19"}}]}})()
        with mock.patch.dict(os.environ, {"CALENDAR_BACKEND": "google"}),                 mock.patch.object(calendar, "load_credentials", lambda: object()),                 mock.patch.object(calendar, "build_service", lambda c: service):
            google = self.call(add_to_calendar, plan_id=plan2["plan_id"])["data"]
            listed = self.call(list_calendar_events, date="2026-11-18")["data"]
        self.assertEqual(set(local), set(google))  # 등록 출력 키가 같다
        self.assertEqual([e["title"] for e in listed["busy"]], ["저녁 약속"])  # 종일 일정은 시간을 막지 않는다
        self.assertEqual(set(listed["events"][0]), {"event_id", "title", "start", "end", "all_day", "plan_id"})


class BusyJudgeTest(unittest.TestCase):
    """F3023: 조회한 일정이 제약 적합성 판단에 반영된다."""

    def test_existing_event_is_removed_from_window(self):
        from datetime import date as d
        from app.agent.evaluate import evaluate_candidate
        from tests.fakes import NOW, SPOT
        sun = {"ok": True, "data": {"dark_night": {"start": "2026-11-18T18:43+09:00", "end": "2026-11-19T05:38+09:00"},
                                    "moon": {"up_during_dark_night": []}}}
        sky = {"ok": True, "data": {"precision": "hourly", "weather_warnings": [], "am_pm": [], "hourly": [
            {"time": f"2026-11-{dd}T{h:02d}:00+09:00", "sky": "맑음", "sky_code": 1, "precip_type": "없음", "pop": 0}
            for dd, hours in (("18", range(18, 24)), ("19", range(0, 6))) for h in hours]}}
        cal = {"ok": True, "data": {"backend": "local", "busy": [
            {"event_id": "e", "title": "회식", "start": "2026-11-18T18:00+09:00", "end": "2026-11-19T01:00+09:00",
             "all_day": False, "plan_id": None}]}}
        ev = evaluate_candidate(mode="milkyway", spot={"spot_id": "s", "name": "a", **SPOT}, day=d(2026, 11, 18),
                                sun_r=sun, moon_r=None, sky_r=sky, travel_r=None, request={}, now=NOW, cal_r=cal)
        self.assertEqual(ev["window"]["start"], "2026-11-19T01:00+09:00")  # 회식이 끝난 뒤부터
        busy = next(i for i in ev["issues"] if i["code"] == "BUSY")
        self.assertIn("'회식'", busy["detail"])
