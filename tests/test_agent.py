"""메인 Agent 그래프 테스트. LLM 은 가짜, 외부 API 는 실제 응답 파일 (기준 시각 2026-11-18 13:33)."""
from __future__ import annotations

import os
import unittest
from datetime import date
from unittest import mock

from app.agent import graph as graph_mod
from app.agent.evaluate import approx_illumination, choose_replan, pick_dates
from app.agent.graph import run_turn
from tests.fakes import offline_graph
from app.agent.state import ShootRequest
from app.domain.solar import altitude_crossings
from app.events import bus
from tests.fakes import FAKE_KEYS, NOW, FakeHttp

BASE = dict(mode="milkyway", origin="서울시청", spot="안반데기", date_expression="오늘")


class FakeAnalyzer:
    """이전 요청에 이번 턴의 변경분을 덮어쓰는 가짜 분석기."""

    def __init__(self, *turns: dict):
        self.turns = list(turns)
        self.calls: list[dict] = []

    def __call__(self, *, message, history, previous, now):
        self.calls.append({"message": message, "previous": previous, "history": list(history)})
        return ShootRequest(**{**(previous or {}), **self.turns.pop(0)})


class FakeWriter:
    def __init__(self, fail: bool = False):
        self.fail, self.payloads = fail, []

    def __call__(self, payload):
        self.payloads.append(payload)
        if self.fail:
            raise RuntimeError("LLM down")
        return "LLM 응답"


class AgentTestCase(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, FAKE_KEYS)
        env.start()
        self.addCleanup(env.stop)
        graph_mod._SESSIONS.clear()
        self.events: list[dict] = []
        self.addCleanup(bus.subscribe(self.events.append))
        self.http = FakeHttp()
        patcher = self.http.patch()
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_agent(self, *turns: dict, writer=None, session="s1"):
        analyzer, writer = FakeAnalyzer(*turns), writer or FakeWriter()
        g = offline_graph(analyzer, writer)
        states = [run_turn(g, session, f"turn{i}", now=NOW) for i in range(len(turns))]
        return states, analyzer, writer


class MainFlowTest(AgentTestCase):
    def test_tonight_milkyway_recommends_after_moonset(self):
        (state,), _, writer = self.run_agent(BASE)
        rec = writer.payloads[0]["recommendation"]
        self.assertEqual(rec["verdict"], "ok")
        self.assertEqual(rec["window"], {"start": "2026-11-19T00:55+09:00", "end": "2026-11-19T05:38+09:00", "minutes": 283})
        self.assertEqual(rec["latest_departure"], "2026-11-18T21:26+09:00")  # 00:55 - 30분 준비 - 179분 이동
        self.assertEqual([i["code"] for i in rec["issues"]], ["MOON"])
        self.assertEqual(state["answer"], "LLM 응답")
        self.assertEqual(state["replan_count"], 0)

    def test_node_order_and_events(self):
        self.run_agent(BASE)
        nodes = [e["node"] for e in self.events if e["type"] == "node_started"]
        self.assertEqual(nodes, ["analyze", "plan", "execute", "plan", "execute", "judge", "respond"])
        tools = {e["tool"] for e in self.events if e["type"] == "tool_finished"}
        self.assertEqual(tools, {"resolve_date", "geocode_place", "get_moon_phase", "get_sun_moon_times",
                                 "get_sky_forecast", "get_travel_time", "get_air_quality",  # 오늘 촬영 → 미세먼지 포함
                                 "list_calendar_events"})  # 날짜마다 기존 일정 조회 (F3023)

    def test_payload_only_contains_tool_values_and_rules(self):
        self.run_agent(BASE)
        p = self.run_agent(BASE, session="s2")[2].payloads[0]
        self.assertEqual(p["request"]["mode_label"], "은하수·별")
        self.assertIn("천문박명", p["rules"][0])
        self.assertEqual(p["tool_failures"], [])


class ReplanTest(AgentTestCase):
    def test_preferred_time_blocked_by_moon_replans_on_time_axis(self):
        """밤 9~11시는 달이 떠 있어 실패 → 시간대 축으로 넓혀 달 진 뒤를 추천."""
        (state,), _, writer = self.run_agent({**BASE, "preferred_start": "21:00", "preferred_end": "23:00"})
        self.assertEqual(state["replan_count"], 1)
        self.assertEqual(state["replan_history"][0]["axis"], "time")
        rec = writer.payloads[0]["recommendation"]
        self.assertEqual(rec["window"]["start"], "2026-11-19T00:55+09:00")

    def test_replan_reuses_tool_results(self):
        (state,), _, _ = self.run_agent({**BASE, "preferred_start": "21:00", "preferred_end": "23:00"})
        second_round = [t for t in state["trace"] if t["round"] == 1]
        self.assertTrue(second_round)
        self.assertTrue(all(t["cache_hit"] for t in second_round))
        self.assertEqual(self.http.count("getLCRiseSetInfo"), 2)  # 재계획에도 다시 부르지 않았다
        self.assertTrue(any(e["type"] == "replan" for e in self.events))

    def test_choose_replan_rules(self):
        moon_fail = [{"verdict": "fail", "issues": [{"code": "MOON"}]}]
        today = date(2026, 11, 18)
        d = choose_replan(moon_fail, mode="milkyway", tried={"dates": ["2026-11-18"], "axes": []}, replan_count=0,
                          today=today, spot_fixed=True, has_preferred=False)
        self.assertEqual(d["axis"], "date")
        self.assertNotIn("2026-11-18", d["dates"])
        cloudy = [{"verdict": "fail", "issues": [{"code": "CLOUDY"}]}]
        self.assertEqual(choose_replan(cloudy, mode="milkyway", tried={"axes": []}, replan_count=0, today=today,
                                       spot_fixed=False, has_preferred=False)["axis"], "place")
        self.assertIsNone(choose_replan(cloudy, mode="milkyway", tried={"axes": []}, replan_count=3, today=today,
                                        spot_fixed=False, has_preferred=False))  # 상한 3회
        tentative = [{"verdict": "tentative", "window": {"minutes": 300}, "issues": [{"code": "NO_FORECAST"}]}]
        self.assertIsNone(choose_replan(tentative, mode="milkyway", tried={"axes": []}, replan_count=0, today=today,
                                        spot_fixed=False, has_preferred=False))

    def test_distance_failure_never_triggers_date_replan(self):
        """브라우저 확인에서 발견: 거리 때문에 탈락했는데 날짜를 3번 바꿨다 → 날짜로는 거리가 안 줄어든다."""
        far = [{"verdict": "fail", "issues": [{"code": "MOON"}, {"code": "TOO_FAR"}]}]
        self.assertIsNone(choose_replan(far, mode="milkyway", tried={"axes": []}, replan_count=0,
                                        today=date(2026, 11, 18), spot_fixed=True, has_preferred=False))

    def test_user_chosen_spot_ignores_default_travel_limit(self):
        """사용자가 고른 촬영지는 기본 제한(180분)으로 탈락시키지 않는다. 직접 말한 제한은 지킨다."""
        from app.agent.evaluate import evaluate_candidate
        from tests.fakes import load
        sun = {"ok": True, "data": {"dark_night": {"start": "2026-11-18T18:43+09:00", "end": "2026-11-19T05:38+09:00"},
                                    "moon": {"up_during_dark_night": []}}}
        travel = {"ok": True, "data": {"distance_km": 230.0, "duration_min": 182, "traffic_basis": "realtime",
                                       "depart_at": "2026-11-18T13:33+09:00", "arrive_at": "2026-11-18T16:35+09:00"}}
        kw = dict(mode="milkyway", spot={"spot_id": "s", "name": "안반데기", "lat": 37.6262, "lon": 128.7393},
                  day=date(2026, 11, 18), sun_r=sun, moon_r=None, sky_r=None, travel_r=travel, now=NOW)
        fixed = evaluate_candidate(**kw, request={}, spot_fixed=True)
        self.assertNotIn("TOO_FAR", {i["code"] for i in fixed["issues"]})
        searched = evaluate_candidate(**kw, request={}, spot_fixed=False)
        self.assertIn("TOO_FAR", {i["code"] for i in searched["issues"]})
        told = evaluate_candidate(**kw, request={"max_travel_min": 120}, spot_fixed=True)
        self.assertIn("TOO_FAR", {i["code"] for i in told["issues"]})

    def test_short_moon_limited_window_also_searches_darker_dates(self):
        """이번 주말 실측: 달 때문에 89분뿐인 '잠정' → 달 없는 날짜를 추가로 찾는다 (한 번만)."""
        short = [{"verdict": "tentative", "window": {"minutes": 89},
                  "issues": [{"code": "MOON"}, {"code": "NO_FORECAST"}]}]
        kw = dict(mode="milkyway", replan_count=0, today=date(2026, 11, 18), spot_fixed=False, has_preferred=False)
        d = choose_replan(short, tried={"dates": ["2026-11-21", "2026-11-22"], "axes": []}, **kw)
        self.assertEqual(d["axis"], "date")
        self.assertIn("89분", d["reason"])
        self.assertIsNone(choose_replan(short, tried={"dates": [], "axes": ["date"]}, **kw))
        self.assertIsNone(choose_replan(short, tried={"axes": []}, **{**kw, "mode": "sunset"}))

    def test_milkyway_date_axis_looks_past_full_moon(self):
        """11/18 기준 10일 안은 보름(11/24 무렵) 전후라 밝다 → 30일 안의 그믐(12월 초)을 골라야 한다."""
        dates = pick_dates("milkyway", date(2026, 11, 18), set())
        for d in dates:
            self.assertLess(approx_illumination(date.fromisoformat(d)), 10)
            self.assertGreater(date.fromisoformat(d), date(2026, 11, 28))
        self.assertEqual(pick_dates("sunset", date(2026, 11, 18), {"2026-11-18"}), ["2026-11-19", "2026-11-20"])


class ConversationTest(AgentTestCase):
    def test_missing_origin_is_asked_then_remembered(self):
        (first, second), analyzer, _ = self.run_agent(
            {"mode": "milkyway", "spot": "안반데기", "date_expression": "오늘", "origin": None},
            {"origin": "서울시청"})
        self.assertEqual(first["final_kind"], "clarify")
        self.assertIn("출발", first["answer"])
        self.assertEqual(analyzer.calls[1]["previous"]["spot"], "안반데기")  # 이전 요청을 기억
        self.assertEqual(second["final_kind"], "answer")
        self.assertEqual([h["role"] for h in second["history"]], ["user", "assistant", "user", "assistant"])

    def test_sea_parting_plans_tide_lookup(self):
        """바다갈라짐: 후보지(제부도) 물때를 조회하고 판정 근거에 예보지점·간조가 들어간다."""
        (state,), _, writer = self.run_agent({"mode": "sea_parting", "origin": "서울시청", "date_expression": "오늘",
                                               "max_travel_min": 60})
        tools = [t["tool"] for t in state["trace"]]
        self.assertIn("get_tide_extremes", tools)
        ev = state["evaluations"][0]
        self.assertEqual(ev["spot"]["name"], "제부도")
        self.assertEqual(ev["facts"]["tide"]["station"], "안산")
        self.assertEqual([t["time"][11:16] for t in ev["facts"]["tide"]["low_tides"]], ["04:10", "16:16"])

    def test_ambiguous_spot_is_asked(self):
        (state,), _, _ = self.run_agent({**BASE, "spot": "중앙시장"})
        self.assertEqual(state["final_kind"], "clarify")
        self.assertIn("여러 곳", state["answer"])


def _all_cloudy(name: str) -> dict:
    import copy
    from tests.fakes import load
    body = copy.deepcopy(load(name))
    for it in body["response"]["body"]["items"]["item"]:
        if it["category"] == "SKY":
            it["fcstValue"] = "4"
    return body


class RequiredGapTest(AgentTestCase):
    def test_smalltalk_needs_no_tools(self):
        """정의서 4.2: Tool 이 필요 없는 요청(인사·사용법)은 계획이 다르다 — Tool 호출 없이 안내."""
        (state,), _, writer = self.run_agent({"intent": "smalltalk", "reason": "인사말", "mode": None})
        self.assertEqual(state["trace"], [])
        self.assertEqual(self.http.calls, [])
        self.assertEqual(writer.payloads, [])  # 응답 LLM 도 부르지 않는다
        self.assertIn("골든타임", state["answer"])
        nodes = [e["node"] for e in self.events if e["type"] == "node_started"]
        self.assertEqual(nodes, ["analyze", "respond"])

    def test_llm_decision_and_reason_are_logged(self):
        """F3012: LLM 이 내린 판단(의도 분류)과 이유가 이벤트에 남는다."""
        self.run_agent({**BASE, "intent": "plan", "reason": "장소와 날짜를 말하며 가능 여부를 물음"})
        decision = next(e for e in self.events if e["type"] == "llm_decision")
        self.assertEqual((decision["intent"], decision["reason"]), ("plan", "장소와 날짜를 말하며 가능 여부를 물음"))
        self.assertEqual(decision["extracted"]["spot"], "안반데기")

    def test_rule_overrides_wrong_smalltalk_label(self):
        (state,), _, _ = self.run_agent({**BASE, "intent": "smalltalk"})  # 일정 항목이 있는데 smalltalk 로 잘못 분류
        self.assertTrue(state["trace"])
        self.assertTrue(next(e for e in self.events if e["type"] == "llm_decision")["overridden_by_rule"])

    def test_replan_limit_stops_with_reason(self):
        """4.2: 재계획이 상한에 도달하면 멈추고 사유와 함께 응답한다 (날씨를 모두 '흐림'으로 만들어 재현)."""
        from tests.fakes import FakeResponse
        self.http.overrides["getVilageFcst"] = FakeResponse(_all_cloudy("kma_forecast"))
        self.http.overrides["getUltraSrtFcst"] = FakeResponse(_all_cloudy("kma_ultra"))
        (state,), _, writer = self.run_agent(BASE)
        self.assertEqual(state["replan_count"], 3)
        self.assertEqual([r["axis"] for r in state["replan_history"]], ["date", "date", "date"])
        self.assertIn("상한(3회)", writer.payloads[-1]["stop_reason"])
        self.assertTrue(any(e["type"] == "replan_limit" for e in self.events))


class ScenarioFixTest(AgentTestCase):
    """대표 시나리오 검증(4.7)에서 찾은 차이의 회귀 테스트."""

    def test_depart_time_not_in_message_is_dropped(self):
        """S3: '9시에서 11시 사이에 찍고 싶어' 를 LLM 이 출발 21:00 으로도 채웠다 → 문장에 출발 표현이 없으면 버린다."""
        (state,), _, _ = self.run_agent({**BASE, "depart_time": "21:00", "preferred_start": "21:00", "preferred_end": "23:00"})
        self.assertIsNone(state["request"]["depart_time"])
        decision = next(e for e in self.events if e["type"] == "llm_decision")
        self.assertEqual(decision["dropped_by_rule"][0]["field"], "depart_time")
        self.assertEqual(state["replan_history"][0]["axis"], "time")  # 이제 시간대 축으로 재계획

    def test_guide_intent_wins_over_wants_plan(self):
        """S7: intent=guide 인데 wants_plan=true 를 함께 내서 출발지를 되물었다."""
        (state,), _, _ = self.run_agent({"intent": "guide", "wants_plan": True, "mode": "milkyway",
                                         "guide_question": "은하수 셔터 속도는?"})
        self.assertNotEqual(state["final_kind"], "clarify")
        self.assertEqual(state["phase"], "guide")

    def test_own_plan_on_calendar_is_not_a_conflict(self):
        """S1: 앞서 등록한 같은 장소 계획의 일정 때문에 같은 질문이 BUSY 로 탈락했다."""
        import tempfile
        from pathlib import Path
        from app.plans import PlanStore
        from app.tools import ToolContext, add_to_calendar, calendar, use_context
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = PlanStore(Path(tmp.name) / "p.db")
        calendar.set_plan_store(store)
        self.addCleanup(calendar.set_plan_store, None)
        plan, _ = store.create({"title": "안반데기 은하수", "date": "2026-11-18", "start": "2026-11-19T00:55+09:00",
                                "end": "2026-11-19T05:38+09:00", "spot": {"name": "안반데기", "lat": 37.6229, "lon": 128.7391}})
        with mock.patch.dict(os.environ, {"LOCAL_CALENDAR_DB": str(Path(tmp.name) / "cal.db")}),                 use_context(ToolContext(session_id="cal")):
            add_to_calendar(plan_id=plan["plan_id"])
            (state,), _, writer = self.run_agent(BASE)
        rec = writer.payloads[-1]["recommendation"]
        self.assertEqual(rec["verdict"], "ok")
        self.assertNotIn("BUSY", [i["code"] for i in rec["issues"]])
        self.assertEqual(rec["facts"]["calendar"]["same_plan"][0]["title"], "📷 안반데기 은하수")


class ResilienceTest(AgentTestCase):
    def test_writer_failure_falls_back_to_template(self):
        (state,), _, _ = self.run_agent(BASE, writer=FakeWriter(fail=True))
        self.assertIn("추천: 안반데기마을", state["answer"])
        self.assertIn("기준:", state["answer"])

    def test_analyzer_failure_returns_error_message(self):
        def broken(**kw):
            raise RuntimeError("timeout")
        state = run_turn(offline_graph(broken, FakeWriter()), "s9", "hi", now=NOW)
        self.assertEqual(state["final_kind"], "error")
        self.assertIn("LLM 오류", state["answer"])

    def test_weather_api_down_still_answers_without_inventing(self):
        from tests.fakes import TIMEOUT_ERROR
        self.http.overrides["getVilageFcst"] = TIMEOUT_ERROR
        self.http.overrides["getUltraSrtFcst"] = TIMEOUT_ERROR
        (state,), _, writer = self.run_agent(BASE)
        p = writer.payloads[-1]
        rec = p["recommendation"]  # 날씨를 지어내지 않고, 천문 조건만으로 '잠정' 추천하며 이유를 남긴다
        self.assertEqual(rec["verdict"], "tentative")
        self.assertIn("DATA_MISSING", {i["code"] for i in rec["issues"]})
        self.assertEqual(rec["window"]["start"], "2026-11-19T00:55+09:00")
        self.assertTrue(any(f["code"] == "TIMEOUT" for f in p["tool_failures"]))


class SolarTest(unittest.TestCase):
    def test_matches_kasi_to_the_minute(self):
        """천문연 2026-11-18 대관령(37.6833, 128.7333): 일출 07:08, 일몰 17:12, 천문박명 05:37/18:43."""
        lat, lon, day = 37.683333, 128.733333, date(2026, 11, 18)
        sun = altitude_crossings(day, lat, lon, -0.833)
        astro = altitude_crossings(day, lat, lon, -18)
        self.assertEqual([f"{t:%H:%M}" for t in (sun["rising"], sun["setting"], astro["rising"], astro["setting"])],
                         ["07:08", "17:12", "05:37", "18:43"])


if __name__ == "__main__":
    unittest.main()


class StreamingWriter(FakeWriter):
    """stream 을 지원하는 가짜 Writer. fail_after 개 조각을 보낸 뒤 실패할 수 있다."""

    def __init__(self, chunks=("LLM ", "응답"), fail_after: int | None = None):
        super().__init__()
        self.chunks, self.fail_after = list(chunks), fail_after

    def stream(self, payload, on_delta):
        self.payloads.append(payload)
        for i, c in enumerate(self.chunks):
            if self.fail_after is not None and i >= self.fail_after:
                raise RuntimeError("stream cut")
            on_delta(c)
        return "".join(self.chunks)


class StreamingTest(AgentTestCase):
    """NF3005: 응답 LLM 의 토큰을 answer_delta 이벤트로 흘려보낸다."""

    def test_deltas_join_to_final_answer(self):
        (state,), _, _ = self.run_agent(BASE, writer=StreamingWriter())
        deltas = [e["text"] for e in self.events if e["type"] == "answer_delta"]
        self.assertEqual(deltas, ["LLM ", "응답"])
        self.assertEqual("".join(deltas), state["answer"])
        call = next(e for e in self.events if e["type"] == "llm_call" and e["purpose"] == "respond")
        self.assertTrue(call["streamed"])
        self.assertIn("first_token_ms", call)

    def test_stream_failure_resets_to_fallback(self):
        (state,), _, _ = self.run_agent(BASE, writer=StreamingWriter(fail_after=1))
        reset = next(e for e in self.events if e["type"] == "answer_reset")
        self.assertEqual(reset["text"], state["answer"])
        self.assertIn("추천: 안반데기마을", state["answer"])

    def test_plain_writer_emits_no_deltas(self):
        self.run_agent(BASE)
        self.assertFalse([e for e in self.events if e["type"] == "answer_delta"])

    def test_logging_agent_skips_deltas(self):
        from app.logging_agent.agent import LoggingAgent
        store = mock.Mock()
        agent = LoggingAgent(store)
        agent.on_event({"type": "answer_delta", "run_id": "r1", "text": "x"})
        self.assertNotIn("r1", agent._buffers)
