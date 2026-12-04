"""F3020 이상 징후: 규칙 탐지 + 이상 건만 LLM 진단."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.agent import graph as graph_mod
from app.agent.graph import run_turn
from tests.fakes import offline_graph
from app.events import EventBus
from app.logging_agent import LoggingAgent, LogStore, summarize
from app.logging_agent import monitor
from app.logging_agent.anomaly import Diagnosis, assess, detect_anomalies, event_digest
from tests.fakes import FAKE_KEYS, NOW, TIMEOUT_ERROR, FakeHttp
from tests.test_agent import BASE, FakeAnalyzer, FakeWriter


def ev(type_, **kw):
    return {"type": type_, "run_id": "r", "session_id": "s", **kw}


def run_of(events):
    return summarize(events)


class RuleTest(unittest.TestCase):
    def test_normal_run_has_no_anomaly(self):
        events = [ev("run_started"), ev("plan_created", steps=[{"id": "a", "tool": "t"}]),
                  ev("tool_started", step_id="a", tool="t", args={"x": 1}),
                  ev("tool_finished", step_id="a", tool="t", ok=True, cache_hit=False, elapsed_ms=10),
                  ev("run_finished", status="completed", final_kind="answer", has_recommendation=True, elapsed_ms=5000)]
        self.assertEqual(detect_anomalies(run_of(events), events), [])

    def test_repeated_real_call_but_not_cache_reuse(self):
        call = [ev("tool_started", step_id="a", tool="t", args={"x": 1}),
                ev("tool_finished", step_id="a", tool="t", ok=False, cache_hit=False, error_code="TIMEOUT")]
        cached = [ev("tool_started", step_id="a", tool="t", args={"x": 1}),
                  ev("tool_finished", step_id="a", tool="t", ok=True, cache_hit=True)]
        plan = [ev("plan_created", steps=[{"id": "a", "tool": "t"}])]
        repeated = plan + call + call + [ev("run_finished", status="completed")]
        self.assertIn("REPEATED_CALL", [a["code"] for a in detect_anomalies(run_of(repeated), repeated)])
        reused = plan + call + cached + [ev("run_finished", status="completed")]
        self.assertNotIn("REPEATED_CALL", [a["code"] for a in detect_anomalies(run_of(reused), reused)])

    def test_unplanned_call(self):
        events = [ev("plan_created", steps=[{"id": "a", "tool": "t"}]),
                  ev("tool_started", step_id="zzz", tool="t", args={}),
                  ev("tool_finished", step_id="zzz", tool="t", ok=True, cache_hit=False),
                  ev("run_finished", status="completed")]
        found = {a["code"]: a for a in detect_anomalies(run_of(events), events)}
        self.assertEqual(found["UNPLANNED_CALL"]["severity"], "critical")

    def test_ineffective_replan_catches_the_browser_bug(self):
        """브라우저 확인 때의 버그 모양: 날짜 재계획 3회 후에도 추천 없음."""
        replans = [ev("replan", round=i, axis="date", reason="...") for i in (1, 2, 3)]
        events = [ev("run_started")] + replans + [ev("run_finished", status="completed", final_kind="answer",
                                                     has_recommendation=False)]
        codes = [a["code"] for a in detect_anomalies(run_of(events), events)]
        self.assertEqual(codes, ["REPLAN_LIMIT", "INEFFECTIVE_REPLAN"])

    def test_axis_mismatch_from_real_reproduction(self):
        """bae35a5 로직 실제 재현 로그: TOO_FAR 가 모든 라운드에 남았는데 날짜 축으로만 3회 재계획."""
        rounds = [[("11-18", ["MOON", "TOO_FAR"])], [("12-07", ["NO_FORECAST", "TOO_FAR"]), ("12-08", ["NO_FORECAST", "TOO_FAR"])],
                  [("12-09", ["NO_FORECAST", "TOO_FAR"])], [("12-06", ["NO_FORECAST", "TOO_FAR"])]]
        events = [ev("run_started")]
        for i, results in enumerate(rounds):
            events.append(ev("evaluated", round=i, results=[{"spot": "안반데기", "date": d, "verdict": "fail", "issues": iss}
                                                           for d, iss in results]))
            if i < 3:
                events.append(ev("replan", round=i + 1, axis="date", reason="..."))
        events.append(ev("run_finished", status="completed", has_recommendation=False))
        found = {a["code"]: a for a in detect_anomalies(run_of(events), events)}
        self.assertEqual(found["REPLAN_AXIS_MISMATCH"]["evidence"], {"persistent_issues": ["TOO_FAR"], "axes": ["date"]})
        self.assertIn("date 축은 TOO_FAR 을(를) 해결할 수 없음", found["REPLAN_AXIS_MISMATCH"]["detail"])

    def test_matching_axis_is_not_flagged(self):
        """달 때문에 날짜를 바꾼 건 정상 (date 축은 MOON 을 해결한다)."""
        events = [ev("evaluated", round=0, results=[{"spot": "a", "date": "d1", "verdict": "fail", "issues": ["MOON"]}]),
                  ev("replan", round=1, axis="date", reason="..."),
                  ev("evaluated", round=1, results=[{"spot": "a", "date": "d2", "verdict": "ok", "issues": ["MOON"]}]),
                  ev("run_finished", status="completed", has_recommendation=True)]
        self.assertNotIn("REPLAN_AXIS_MISMATCH", [a["code"] for a in detect_anomalies(run_of(events), events)])

    def test_successful_time_replan_is_not_flagged(self):
        """F3021 비교 실행의 오탐: 시간대 재계획으로 추천에 성공했는데, 추천 결과의 참고 이슈(MOON)로 불일치 판정."""
        events = [ev("evaluated", round=0, results=[{"spot": "a", "date": "d", "verdict": "fail", "issues": ["MOON", "PREFERRED_TIME"]}]),
                  ev("replan", round=1, axis="time", reason="..."),
                  ev("evaluated", round=1, results=[{"spot": "a", "date": "d", "verdict": "ok", "issues": ["MOON"]}]),
                  ev("run_finished", status="completed", has_recommendation=True)]
        self.assertEqual(detect_anomalies(run_of(events), events), [])

    def test_failure_rate_llm_failure_slow(self):
        tools = []
        for i, ok in enumerate([False, False, True]):
            tools += [ev("tool_started", step_id=f"s{i}", tool="t", args={"i": i}),
                      ev("tool_finished", step_id=f"s{i}", tool="t", ok=ok, cache_hit=False, error_code=None if ok else "TIMEOUT")]
        events = tools + [ev("llm_call", purpose="respond", ok=False), ev("run_finished", status="completed", elapsed_ms=45_000)]
        codes = {a["code"] for a in detect_anomalies(run_of(events), events)}
        self.assertEqual(codes, {"HIGH_FAILURE_RATE", "LLM_FAILURE", "SLOW_RUN"})

    def test_digest_is_bounded(self):
        events = [ev("tool_finished", tool="t", ok=True, cache_hit=False, elapsed_ms=1)] * 500
        lines = event_digest(events, limit=100)
        self.assertEqual(len(lines), 101)
        self.assertIn("생략", lines[50])


class UndeterminedTest(unittest.TestCase):
    """정의서 4.6 F3020: 근거가 되는 이벤트가 없으면 '이상 없음'이 아니라 '판정 불가'."""

    def test_no_events_is_undetermined(self):
        events = [ev("run_started"), ev("run_finished", status="completed")]
        v = assess(run_of(events), events)
        self.assertEqual(v["status"], "undetermined")
        self.assertEqual(v["unchecked"][0]["rule"], "ALL")

    def test_tool_calls_without_plan_cannot_check_unplanned_rule(self):
        """단일 Agent(ReAct)는 계획 이벤트를 남기지 않는다 → '계획에 없던 호출' 규칙은 판정 불가."""
        events = [ev("run_started"), ev("tool_started", step_id="x", tool="t", args={}),
                  ev("tool_finished", step_id="x", tool="t", ok=True, cache_hit=False),
                  ev("run_finished", status="completed", has_recommendation=None)]
        v = assess(run_of(events), events)
        self.assertEqual(v["status"], "undetermined")
        self.assertIn("UNPLANNED_CALL", [u["rule"] for u in v["unchecked"]])

    def test_complete_evidence_is_normal(self):
        events = [ev("run_started"), ev("plan_created", steps=[{"id": "a", "tool": "t"}]),
                  ev("tool_started", step_id="a", tool="t", args={}),
                  ev("tool_finished", step_id="a", tool="t", ok=True, cache_hit=False),
                  ev("node_finished", node="judge"),
                  ev("run_finished", status="completed", has_recommendation=True)]
        self.assertEqual(assess(run_of(events), events), {"status": "normal", "anomalies": [], "unchecked": []})


class FakeDiagnoser:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def __call__(self, run, anomalies, events):
        self.calls.append([a["code"] for a in anomalies])
        if self.fail:
            raise RuntimeError("llm down")
        return Diagnosis(cause="거리 탈락인데 날짜 축으로 재계획했다", evidence=["TOO_FAR 3회"],
                         suggestion="choose_replan 에서 TOO_FAR 만 남으면 재계획 중단", confidence="high")


class PipelineTest(unittest.TestCase):
    def setUp(self):
        for p in (mock.patch.dict(os.environ, FAKE_KEYS),):
            p.start()
            self.addCleanup(p.stop)
        graph_mod._SESSIONS.clear()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = LogStore(Path(tmp.name) / "a.db")

    def _agent(self, diagnoser):
        agent = LoggingAgent(self.store, diagnoser=diagnoser).start()
        self.addCleanup(agent.stop)
        return agent

    def test_normal_run_is_not_diagnosed(self):
        diag = FakeDiagnoser()
        agent = self._agent(diag)
        with FakeHttp().patch():
            run_turn(offline_graph(FakeAnalyzer(BASE), FakeWriter()), "s", "m", now=NOW)
        agent.wait_for_diagnoses()
        run = self.store.list_runs()["items"][0]
        self.assertEqual((run["anomaly_count"], diag.calls), (0, []))
        self.assertIsNone(self.store.get_run(run["run_id"])["diagnosis"])

    def test_anomalous_run_gets_llm_diagnosis(self):
        """날씨(단기·초단기)·월령·이동 API 실패 (3/7) → 실패율 이상 → 그 실행만 진단."""
        diag = FakeDiagnoser()
        agent = self._agent(diag)
        http = FakeHttp({"getVilageFcst": TIMEOUT_ERROR, "getLunPhInfo": TIMEOUT_ERROR, "v1/directions": TIMEOUT_ERROR,
                         "getUltraSrtFcst": TIMEOUT_ERROR})
        with http.patch():
            state = run_turn(offline_graph(FakeAnalyzer(BASE), FakeWriter()), "s", "m", now=NOW)
        agent.wait_for_diagnoses()
        detail = self.store.get_run(state["run_id"])
        self.assertIn("HIGH_FAILURE_RATE", [a["code"] for a in detail["anomalies"]])
        self.assertEqual(len(diag.calls), 1)
        self.assertEqual(detail["diagnosis"]["status"], "ok")
        self.assertEqual(detail["diagnosis"]["confidence"], "high")
        self.assertEqual(self.store.list_runs(anomalous=True)["total"], 1)

    def test_diagnosis_failure_is_recorded_not_raised(self):
        agent = self._agent(FakeDiagnoser(fail=True))
        bus = agent.bus
        for e in [ev("run_started", run_id="x"), ev("llm_call", run_id="x", purpose="respond", ok=False),
                  ev("run_finished", run_id="x", status="completed")]:
            bus.publish(e)
        agent.wait_for_diagnoses()
        self.assertEqual(self.store.get_run("x")["diagnosis"]["status"], "failed")

    def test_diagnosis_is_written_once(self):
        agent = self._agent(FakeDiagnoser())
        for e in [ev("run_started", run_id="y"), ev("llm_call", run_id="y", purpose="respond", ok=False),
                  ev("run_finished", run_id="y", status="completed")]:
            agent.bus.publish(e)
        agent.wait_for_diagnoses()
        self.store.save_diagnosis("y", "tampered", {"cause": "x"}, "t")
        self.assertEqual(self.store.get_run("y")["diagnosis"]["status"], "ok")

    def test_status_is_stored(self):
        self._agent(FakeDiagnoser())
        with FakeHttp().patch():
            state = run_turn(offline_graph(FakeAnalyzer(BASE), FakeWriter()), "s", "m", now=NOW)
        self.assertEqual(self.store.get_run(state["run_id"])["anomaly_status"], "normal")

    def test_main_agent_consults_live_verdict(self):
        """F3020: 판단 결과를 메인 Agent 가 참조 — 재계획 전에 anomaly_feedback 이벤트로 남는다."""
        agent = self._agent(FakeDiagnoser())
        with FakeHttp().patch():
            state = run_turn(offline_graph(FakeAnalyzer({**BASE, "preferred_start": "21:00", "preferred_end": "23:00"}),
                                         FakeWriter()), "s", "m", now=NOW)
        feedback = [e for e in self.store.get_run(state["run_id"])["events"] if e["type"] == "anomaly_feedback"]
        self.assertEqual([(f["action"], f["planned_axis"]) for f in feedback], [("continue", "time")])
        self.assertEqual(state["replan_count"], 1)

    def test_serious_live_anomaly_stops_replanning(self):
        class AlarmMonitor:
            def assess_live(self, run_id):
                return {"status": "anomalous", "unchecked": [], "anomalies": [
                    {"code": "REPEATED_CALL", "severity": "warning", "detail": "get_sky_forecast 2회", "rule": "", "evidence": {}}]}

        monitor.set_monitor(AlarmMonitor())
        self.addCleanup(monitor.clear_monitor, monitor.get_monitor())
        writer = FakeWriter()
        with FakeHttp().patch():
            state = run_turn(offline_graph(FakeAnalyzer({**BASE, "preferred_start": "21:00", "preferred_end": "23:00"}),
                                         writer), "s2", "m", now=NOW)
        self.assertEqual(state["replan_count"], 0)  # 시간대 재계획을 하려다 멈춤
        self.assertIn("로깅 Agent 가 이상 징후(REPEATED_CALL)", writer.payloads[-1]["stop_reason"])

    def test_stopped_agent_unregisters(self):
        agent = LoggingAgent(self.store, EventBus()).start()
        self.assertIs(monitor.get_monitor(), agent)
        agent.stop()
        self.assertIsNone(monitor.get_monitor())

    def test_logging_agent_core_works_without_llm(self):
        agent = LoggingAgent(self.store, EventBus()).start()  # diagnoser 없음 → 규칙 탐지만
        for e in [ev("run_started", run_id="z"), ev("llm_call", run_id="z", purpose="respond", ok=False),
                  ev("run_finished", run_id="z", status="completed")]:
            agent.bus.publish(e)
        run = self.store.get_run("z")
        self.assertEqual(run["anomaly_count"], 1)
        self.assertIsNone(run["diagnosis"])


if __name__ == "__main__":
    unittest.main()
