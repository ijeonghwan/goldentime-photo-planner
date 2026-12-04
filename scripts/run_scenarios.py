"""정의서 4.7 대표 시나리오 검증: 실제 API·LLM 으로 실행하고 결과·로그·기대 차이를 기록한다.

산출물: docs/scenario_verification.md, docs/logs/<id>.json (실행 로그 전체)
실행 로그는 data/app.db 에도 저장되어 화면의 '로그' 탭에서 볼 수 있다.

사용법: python scripts/run_scenarios.py [S1 S2 ...]
"""
from __future__ import annotations

import copy
import json
import os
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.stdout.reconfigure(encoding="utf-8")

import requests  # noqa: E402

from app.agent.graph import build_graph, run_turn  # noqa: E402
from app.config import KST  # noqa: E402
from app.logging_agent import LoggingAgent, LogStore  # noqa: E402
from app.logging_agent.anomaly import LLMDiagnoser  # noqa: E402

LOG_DIR = ROOT / "docs" / "logs"
FIRST_RUN_FINDINGS = """## 1차 실행에서 찾은 차이와 수정

같은 시나리오를 처음 실행했을 때 3건이 기대와 달랐다. 원인을 찾아 고친 뒤 다시 실행한 결과가 위 표다.

| # | 1차 실행 결과 | 원인 | 수정 | 회귀 테스트 |
|---|---|---|---|---|
| S1 | 재계획 1회 (기대 0회) — 오늘 밤이 `BUSY` 로 탈락 | 앞서 실제로 등록한 같은 촬영(안반데기 00:55~05:38)의 Google 캘린더 일정을 '기존 일정' 으로 읽어 자기 자신과 충돌 | 플래너가 같은 장소(1km 이내)로 만든 계획의 일정은 충돌로 보지 않고 '이미 계획된 촬영' 으로 표시 | `test_own_plan_on_calendar_is_not_a_conflict` |
| S3 | 시간대 축 대신 날짜 재계획 3회, 추천 없음 | 분석 LLM 이 "밤 9시에서 11시 사이에 찍고 싶어" 를 **출발 시각 21:00** 으로도 채움 (요청에 없던 조건) → 21시 출발이면 모든 날짜가 도착 불가 | 문장에 'N시 출발' 같은 표현이 있을 때만 출발 시각을 받고, 버린 값은 `llm_decision.dropped_by_rule` 로 기록 | `test_depart_time_not_in_message_is_dropped` |
| S7 | 가이드 질문에 출발지를 되물음 | 분석 LLM 이 `intent=guide` 와 `wants_plan=true` 를 함께 냄 | 의도가 guide 이고 새 일정 정보가 없으면 가이드로만 답함 | `test_guide_intent_wins_over_wants_plan` |
"""
REAL_GET = requests.get

SCENARIOS = [
    {"id": "S1", "case": "한 번에 충족", "message": "오늘 밤 안반데기에서 은하수 볼 수 있어? 서울시청 출발",
     "expect": "재계획 없이 달이 진 뒤 구간을 추천하고, 늦어도 출발할 시각을 역산해 제시", "check": {"kind": "answer", "replans": 0, "rec": True}},
    {"id": "S2", "case": "재계획 (날짜 축)", "message": "이번 주말에 서울시청에서 출발해서 은하수 찍고 싶어. 3시간 이내로",
     "expect": "보름 직전 달 때문에 주말은 짧음 → 달이 어두운 날짜로 재계획, 요청 날짜 결과와 비교", "check": {"kind": "answer", "axis": "date"}},
    {"id": "S3", "case": "재계획 (시간대 축)", "message": "오늘 밤 9시에서 11시 사이에 안반데기에서 은하수 찍고 싶어. 서울시청 출발",
     "expect": "21~23시는 달이 떠 있음 → 시간대를 넓혀 달 진 뒤를 추천", "check": {"kind": "answer", "axis": "time", "rec": True}},
    {"id": "S4", "case": "재계획 상한 도달", "message": "오늘 밤 안반데기에서 은하수 볼 수 있어? 서울시청 출발", "offline": True,
     "expect": "날씨가 계속 맞지 않아 날짜 재계획 3회 → 상한에서 멈추고 사유를 밝힘",
     "how": "저장된 실제 응답(tests/fixtures)의 하늘 상태를 모두 '흐림'으로 바꿔 재현 (실제 날씨로는 매번 재현되지 않음)",
     "check": {"kind": "answer", "replans": 3, "stop_reason": True}},
    {"id": "S5", "case": "Tool 하나 실패", "message": "오늘 밤 안반데기에서 은하수 볼 수 있어? 서울시청 출발", "fault": "weather_timeout",
     "expect": "기상청 예보가 모두 타임아웃 → 서비스는 멈추지 않고, 날씨를 지어내지 않은 채 '잠정' 으로 답함",
     "how": "기상청 단기·초단기·중기 호출에 타임아웃을 주입", "check": {"kind": "answer", "tool_failure": True}},
    {"id": "S6", "case": "Tool 불필요 (대화)", "message": "안녕! 이거 어떻게 쓰는 거야?",
     "expect": "Tool·응답 LLM 없이 사용 안내", "check": {"kind": "answer", "tools": 0}},
    {"id": "S7", "case": "Tool 불필요 (촬영 방법, RAG)", "message": "은하수 찍을 때 셔터 속도는 몇 초로 해야 해?",
     "expect": "외부 API 없이 가이드 문서 검색만으로 근거와 함께 답함", "check": {"kind": "answer", "only_tools": ["search_photo_guide"]}},
    {"id": "S8", "case": "되묻기 (조건 부족)", "message": "은하수 찍고 싶어",
     "expect": "출발지가 없어 이동시간을 계산할 수 없으므로 Tool 을 부르기 전에 되물음", "check": {"kind": "clarify", "tools": 0}},
    {"id": "S9", "case": "약한 일치 확인 (Worker)", "message": "오늘 밤 안반대기에서 은하수 볼 수 있어? 서울시청 출발",
     "expect": "'안반대기' 검색이 원주시 계곡 1건 → Worker 가 오타 가능성을 확인 → 강릉 안반데기인지 되물음", "check": {"kind": "clarify"}},
    {"id": "S10", "case": "바다갈라짐 (조석)", "message": "이번 주말에 무창포에서 바다갈라짐 보고 싶어. 서울시청 출발",
     "expect": "낮 간조 ±1시간과 일출·일몰을 겹쳐 추천, 플래너 기준·현장 통제 안내 명시", "check": {"kind": "answer", "rec": True}},
]


class _Resp:
    def __init__(self, body: dict, status: int = 200):
        self.status_code, self._body, self.text = status, body, json.dumps(body, ensure_ascii=False)

    def json(self):
        return self._body


def fault_get(kind: str):
    def get(url, params=None, headers=None, timeout=None):
        if kind == "weather_timeout" and any(k in url for k in ("getVilageFcst", "getUltraSrtFcst", "getMidLandFcst")):
            raise requests.Timeout("injected timeout")
        return REAL_GET(url, params=params, headers=headers, timeout=timeout)
    return get


def run_offline_limit(store: LogStore) -> dict:
    """S4: 저장된 실제 응답 + 하늘 상태 '흐림' 으로 재계획 상한을 재현 (LLM 도 가짜)."""
    from app.agent import graph as graph_mod
    from app.agent.state import ShootRequest
    from tests.fakes import FAKE_KEYS, NOW, FakeHttp, FakeResponse, load

    def cloudy(name):
        body = copy.deepcopy(load(name))
        for it in body["response"]["body"]["items"]["item"]:
            if it["category"] == "SKY":
                it["fcstValue"] = "4"
        return body

    graph_mod._SESSIONS.clear()
    with mock.patch.dict(os.environ, FAKE_KEYS):
        http = FakeHttp({"getVilageFcst": FakeResponse(cloudy("kma_forecast")),
                         "getUltraSrtFcst": FakeResponse(cloudy("kma_ultra"))})
        analyzer = lambda **kw: ShootRequest(mode="milkyway", origin="서울시청", spot="안반데기", date_expression="오늘",
                                             intent="plan", reason="(재현용 고정 분석)")
        writer = lambda payload: "(재현용) " + (payload.get("stop_reason") or "")
        with http.patch():
            return run_turn(build_graph(analyzer, writer, repairer=None, planner_llm=None), "scenario-S4", "m", now=NOW)


def check(sc: dict, state: dict, run: dict) -> list[str]:
    c, diffs = sc["check"], []
    if state.get("final_kind") != c["kind"]:
        diffs.append(f"응답 종류 {state.get('final_kind')} (기대 {c['kind']})")
    if "replans" in c and state.get("replan_count", 0) != c["replans"]:
        diffs.append(f"재계획 {state.get('replan_count', 0)}회 (기대 {c['replans']}회)")
    axes = [r["axis"] for r in state.get("replan_history", [])]
    if "axis" in c and c["axis"] not in axes:
        diffs.append(f"재계획 축 {axes or '없음'} (기대 {c['axis']} 포함)")
    rec = (state.get("final_payload") or {}).get("recommendation")
    if c.get("rec") and not rec:
        diffs.append("추천 없음 (기대: 추천)")
    if c.get("stop_reason") and not state.get("final_payload", {}).get("stop_reason"):
        diffs.append("멈춘 사유 없음")
    tools = [t["tool"] for t in state.get("trace", [])]
    if "tools" in c and len(tools) != c["tools"]:
        diffs.append(f"Tool {len(tools)}회 (기대 {c['tools']}회)")
    if "only_tools" in c and set(tools) != set(c["only_tools"]):
        diffs.append(f"Tool {sorted(set(tools))} (기대 {c['only_tools']} 만)")
    if c.get("tool_failure") and not run["tool_failures"]:
        diffs.append("Tool 실패가 기록되지 않음")
    return diffs


def main(argv: list[str]) -> None:
    selected = [s for s in SCENARIOS if not argv or s["id"] in argv]
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    store = LogStore()
    agent = LoggingAgent(store, diagnoser=LLMDiagnoser()).start()
    graph = build_graph()
    rows = []
    for sc in selected:
        print(f"▶ {sc['id']} [{sc['case']}] {sc['message']}")
        started = time.perf_counter()
        if sc.get("offline"):
            state = run_offline_limit(store)
        elif sc.get("fault"):
            with mock.patch("app.clients.http.requests.get", fault_get(sc["fault"])):
                state = run_turn(graph, f"scenario-{sc['id']}", sc["message"])
        else:
            state = run_turn(graph, f"scenario-{sc['id']}", sc["message"])
        elapsed = time.perf_counter() - started
        agent.wait_for_diagnoses(timeout=120)
        run = store.get_run(state["run_id"])
        (LOG_DIR / f"{sc['id']}.json").write_text(json.dumps(run, ensure_ascii=False, indent=1), encoding="utf-8")
        diffs = check(sc, state, run)
        rows.append({"sc": sc, "state": state, "run": run, "elapsed": elapsed, "diffs": diffs})
        print(f"   {state.get('final_kind')} · 재계획 {state.get('replan_count', 0)} · Tool {run['tool_calls']} · "
              f"LLM {run['llm_calls']} · {elapsed:.1f}s · {'일치' if not diffs else '차이: ' + '; '.join(diffs)}")
    agent.stop()
    write_report(rows)


def write_report(rows: list[dict]) -> None:
    now = datetime.now(KST)
    lines = [
        "# 대표 시나리오 검증 (정의서 4.7)",
        "",
        f"> 실행: {now:%Y-%m-%d %H:%M} KST · 실제 API + GMS LLM (S4 제외) · `python scripts/run_scenarios.py` 로 재현",
        "> 실행 로그 전체: `docs/logs/<id>.json` (화면의 '로그' 탭에서도 같은 기록을 볼 수 있다)",
        "",
        "## 요약",
        "",
        "| # | 경우 | 요청 | 결과 | 재계획 | Tool | LLM | 소요 | 기대와 차이 |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        sc, st, run = r["sc"], r["state"], r["run"]
        rec = (st.get("final_payload") or {}).get("recommendation")
        result = {"answer": "추천" if rec and rec["verdict"] == "ok" else "잠정" if rec else "답변", "clarify": "되물음"}.get(
            st.get("final_kind"), st.get("final_kind"))
        axes = "·".join(x["axis"] for x in st.get("replan_history", [])) or "-"
        lines.append(f"| {sc['id']} | {sc['case']} | {sc['message']} | {result} | {st.get('replan_count', 0)} ({axes}) | "
                     f"{run['tool_calls']} | {run['llm_calls']} | {r['elapsed']:.1f}s | {'없음' if not r['diffs'] else '⚠ ' + '; '.join(r['diffs'])} |")
    lines += ["", FIRST_RUN_FINDINGS, "## 시나리오별 기록", ""]
    for r in rows:
        sc, st, run = r["sc"], r["state"], r["run"]
        s = run["summary"]
        lines += [f"### {sc['id']} · {sc['case']}", "",
                  f"- **요청:** {sc['message']}",
                  f"- **기대한 동작:** {sc['expect']}"]
        if sc.get("how"):
            lines.append(f"- **재현 방법:** {sc['how']}")
        lines += [f"- **실행 흐름:** {' → '.join(s['node_sequence'])}",
                  f"- **Tool 호출:** " + (", ".join(f"{k} {v['calls']}회" + (f"(실패 {v['failures']})" if v["failures"] else "")
                                                   + (f"(재사용 {v['cache_hits']})" if v["cache_hits"] else "")
                                                   for k, v in s["per_tool"].items()) or "없음"),
                  f"- **LLM:** {s['llm']['calls']}회 {s['llm']['by_purpose']}"]
        for d in s.get("llm_decisions", []):
            lines.append(f"- **LLM 판단:** {d['node']} → {d['intent']} — {d['reason']}")
        for rp in st.get("replan_history", []):
            lines.append(f"- **재계획 {rp['round']} ({rp['axis']}):** {rp['reason']}")
        if (st.get("final_payload") or {}).get("stop_reason"):
            lines.append(f"- **멈춘 사유:** {st['final_payload']['stop_reason']}")
        lines.append(f"- **이상 징후:** {run.get('anomaly_status')} {[a['code'] for a in run['anomalies']] or ''}")
        lines.append(f"- **기대와 실제의 차이:** {'없음' if not r['diffs'] else '; '.join(r['diffs'])}")
        lines += ["", "<details><summary>최종 응답</summary>", "", st.get("answer", ""), "", "</details>", ""]
    out = ROOT / "docs" / "scenario_verification.md"
    out.write_text("\n".join(lines), encoding="utf-8")
    print(f"\n리포트: {out}")


if __name__ == "__main__":
    main(sys.argv[1:])
