"""F3021 Planner·Worker 구조 (정의서 4.6 F3021 확인 항목)."""
from __future__ import annotations

import os
import unittest
from unittest import mock

from app.agent import graph as graph_mod
from app.agent.graph import run_turn
from app.agent.llm import PlannerDecision
from app.agent.worker import RepairProposal, apply_repair, classify_failure
from app.events import bus
from app.logging_agent import monitor
from tests.fakes import FAKE_KEYS, NOW, TIMEOUT_ERROR, FakeHttp, FakeResponse, load, offline_graph
from tests.test_agent import BASE, FakeAnalyzer, FakeWriter


class FakeRepairer:
    def __init__(self, proposal: RepairProposal):
        self.proposal, self.calls = proposal, []

    def __call__(self, **kw):
        self.calls.append(kw)
        return self.proposal


class FakePlanner:
    def __init__(self, axis: str):
        self.axis, self.calls = axis, []

    def __call__(self, **kw):
        self.calls.append(kw)
        return PlannerDecision(axis=self.axis, reason="자료 조회가 모두 실패해 판단")


class PWTestCase(unittest.TestCase):
    def setUp(self):
        p = mock.patch.dict(os.environ, FAKE_KEYS)
        p.start()
        self.addCleanup(p.stop)
        graph_mod._SESSIONS.clear()
        self.events = []
        self.addCleanup(bus.subscribe(self.events.append))
        self.http = FakeHttp()
        hp = self.http.patch()
        hp.start()
        self.addCleanup(hp.stop)

    def run_request(self, request, *, repairer=None, planner_llm=None, writer=None):  # TestCase.run 을 덮어쓰지 않게
        writer = writer or FakeWriter()
        state = run_turn(offline_graph(FakeAnalyzer(request), writer, repairer=repairer, planner_llm=planner_llm),
                         "pw", "m", now=NOW)
        return state, writer

    def llm_purposes(self):
        return [e["purpose"] for e in self.events if e["type"] == "llm_call"]

    def messages(self, kind=None):
        return [e for e in self.events if e["type"] == "agent_message" and (kind is None or e["kind"] == kind)]


class RuleTest(unittest.TestCase):
    def test_failure_classification(self):
        def failed(code):
            return {"ok": False, "error": {"code": code}}
        self.assertEqual(classify_failure("geocode_place", failed("AUTH_FAILED"), True), "fatal")
        self.assertEqual(classify_failure("geocode_place", failed("INVALID_ARGUMENT"), True), "invalid")  # 필수 인자 누락
        self.assertEqual(classify_failure("geocode_place", failed("NO_RESULT"), True), "repair")
        self.assertEqual(classify_failure("geocode_place", failed("NO_RESULT"), False), "report")
        self.assertEqual(classify_failure("get_sky_forecast", failed("NO_RESULT"), True), "report")  # 고칠 인자 없음
        self.assertEqual(classify_failure("get_tide_extremes", failed("NO_STATION"), True), "drop_spot")

    def test_fixed_args_cannot_change(self):
        proposal = RepairProposal(can_fix=True, new_values={"query": "안반데기", "limit": "99"}, reason="오타")
        self.assertEqual(apply_repair({"query": "안반대기", "limit": 5}, proposal, ["query"]), {"query": "안반데기", "limit": 5})
        same = RepairProposal(can_fix=True, new_values={"query": "안반대기"}, reason="")
        self.assertIsNone(apply_repair({"query": "안반대기", "limit": 5}, same, ["query"]))


class WorkerTest(PWTestCase):
    def test_normal_path_has_zero_worker_llm_calls(self):
        repairer = FakeRepairer(RepairProposal(can_fix=True, new_values={}, reason=""))
        state, _ = self.run_request(BASE, repairer=repairer)
        self.assertEqual(repairer.calls, [])
        self.assertNotIn("worker_repair", self.llm_purposes())
        kinds = [m["kind"] for m in self.messages()]
        self.assertEqual((kinds[0], kinds[-1]), ("task_list", "task_results"))

    def test_no_result_is_repaired_by_llm_and_retried_once(self):
        """'안반데귀'(오타, 실제 카카오 결과 0건) → 결과 없음 → Worker LLM 이 '안반데기' 로 고쳐 같은 Tool 재호출. 고정 인자(limit)는 그대로."""
        repairer = FakeRepairer(RepairProposal(can_fix=True, new_values={"query": "안반데기", "limit": "99"}, reason="오타 수정"))
        state, writer = self.run_request({**BASE, "spot": "안반데귀"}, repairer=repairer)
        self.assertEqual(len(repairer.calls), 1)
        self.assertEqual(repairer.calls[0]["editable"], ["query"])
        geocodes = [p for url, p in self.http.calls if "search/keyword" in url and p["query"].startswith("안반")]
        self.assertEqual([(p["query"], p["size"]) for p in geocodes], [("안반데귀", 5), ("안반데기", 5)])
        self.assertEqual(writer.payloads[-1]["recommendation"]["verdict"], "ok")
        repaired = self.messages("repaired")[0]
        self.assertEqual((repaired["from"], repaired["to"], repaired["changed"]), ("worker", "planner", {"query": "안반데기"}))
        self.assertEqual(self.llm_purposes().count("worker_repair"), 1)

    def test_weak_match_is_confirmed_with_user_not_silently_replaced(self):
        """실측: '안반대기' → 카카오가 원주시 계곡 '안반대기골' 1건 → 전에는 엉뚱한 곳을 추천했다.
        이제 Worker 가 오타 가능성을 LLM 에 묻고, 더 강한 일치를 '제안'으로 올리면 Planner 가 사용자에게 확인한다."""
        repairer = FakeRepairer(RepairProposal(can_fix=True, new_values={"query": "안반데기"}, reason="'안반데기' 의 오타로 보임"))
        state, writer = self.run_request({**BASE, "spot": "안반대기"}, repairer=repairer)
        self.assertEqual(state["final_kind"], "clarify")
        self.assertIn("원주시", state["answer"])
        self.assertIn("'안반데기마을'", state["answer"])
        self.assertEqual(self.llm_purposes().count("worker_verify"), 1)
        self.assertEqual(self.messages("suggestion")[0]["query"], "안반데기")

    def test_strong_match_needs_no_verification(self):
        repairer = FakeRepairer(RepairProposal(can_fix=False, reason=""))
        self.run_request(BASE, repairer=repairer)  # '안반데기' 는 15건 → 약한 일치 아님
        self.assertEqual(repairer.calls, [])

    def test_fatal_failure_never_calls_llm(self):
        repairer = FakeRepairer(RepairProposal(can_fix=True, new_values={"query": "x"}, reason=""))
        self.http.overrides["search/keyword"] = FakeResponse({"errorType": "AccessDeniedError"}, status=403)
        state, _ = self.run_request(BASE, repairer=repairer)
        self.assertEqual(repairer.calls, [])
        self.assertEqual(state["final_kind"], "clarify")  # 출발지를 찾지 못해 되묻는다

    def test_unfixable_failure_becomes_change_request_and_planner_moves_on(self):
        """이동 경로를 찾을 수 없음(고칠 인자 없음) → Worker 가 변경 요청 → Planner 가 다른 후보지로 재계획."""
        self.http.overrides["v1/directions"] = FakeResponse(load("kakao_directions_too_close"))
        state, _ = self.run_request({"mode": "milkyway", "origin": "서울시청", "date_expression": "오늘"})
        requests = self.messages("change_request")
        self.assertTrue(requests)
        self.assertEqual(requests[0]["kind"], "change_request")
        first = state["replan_history"][0]
        self.assertEqual(first["axis"], "place")
        self.assertIn("Worker 변경 요청 반영", first["reason"])
        self.assertTrue(self.messages("accepted_change_request"))


class PlannerLLMTest(PWTestCase):
    def test_planner_llm_only_when_rules_cannot_decide(self):
        planner = FakePlanner("stop")
        self.run_request(BASE, planner_llm=planner)  # 정상 경로: 규칙으로 충분
        self.assertEqual(planner.calls, [])

    def test_unknown_failure_asks_planner_llm(self):
        """해·달 시각 조회가 모두 실패(DATA_MISSING 뿐) → 규칙표로 축을 정할 수 없음 → Planner LLM."""
        self.http.overrides["getLCRiseSetInfo"] = TIMEOUT_ERROR
        planner = FakePlanner("stop")
        state, _ = self.run_request(BASE, planner_llm=planner)
        self.assertEqual(len(planner.calls), 1)
        self.assertEqual(state["replan_count"], 0)
        decision = next(e for e in self.events if e["type"] == "llm_decision" and e["node"] == "planner")
        self.assertEqual(decision["intent"], "stop")

    def test_planner_llm_date_choice_drives_replan(self):
        self.http.overrides["getLCRiseSetInfo"] = TIMEOUT_ERROR
        state, _ = self.run_request(BASE, planner_llm=FakePlanner("date"))
        self.assertEqual(state["replan_history"][0]["axis"], "date")
        self.assertIn("(Planner 판단)", state["replan_history"][0]["reason"])


class LoggingFeedbackTest(PWTestCase):
    def test_axis_mismatch_verdict_makes_planner_rebuild_tasks(self):
        """로깅 Agent 가 '시간대 축 불일치'로 판정 → Planner 가 그 축을 빼고 다른 축으로 작업 목록을 다시 구성."""
        class MismatchMonitor:
            def assess_live(self, run_id):
                return {"status": "anomalous", "unchecked": [], "anomalies": [{
                    "code": "REPLAN_AXIS_MISMATCH", "severity": "critical", "rule": "", "detail": "time 축 불일치",
                    "evidence": {"axes": ["time"], "persistent_issues": ["MOON"]}}]}

        monitor.set_monitor(MismatchMonitor())
        self.addCleanup(monitor.clear_monitor, monitor.get_monitor())
        state, _ = self.run_request({**BASE, "preferred_start": "21:00", "preferred_end": "23:00"})
        first = state["replan_history"][0]
        self.assertEqual(first["axis"], "date")  # 규칙대로면 time 이었을 재계획
        self.assertIn("로깅 Agent 판정 반영: time 축 제외", first["reason"])
        verdict = self.messages("anomaly_verdict")[0]
        self.assertEqual((verdict["from"], verdict["to"], verdict["action"]), ("logging_agent", "planner", "replan_other_axis"))


if __name__ == "__main__":
    unittest.main()
