"""F3021 비교 기준선: 단일 Agent (ReAct).

Planner·Worker 로 나누기 전 구조를 재현한다. LLM 하나가 Tool 을 직접 고르고, 결과를 읽고, 다시 Tool 을 부르는
반복으로 계획·실행·판단을 모두 한다. 메인 Agent 와 같은 Tool·같은 판단 기준(rules.py)·같은 이벤트 형식을 쓰므로
로깅 Agent 가 두 구조의 실행을 같은 기준으로 집계한다.
"""
from __future__ import annotations

import dataclasses
import json
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage

from app.agent.graph import session_context
from app.agent.llm import WEEKDAY, _chat_model
from app.config import KST
from app.core import use_context
from app.domain import rules
from app.events import bus
from app.tools import REGISTRY

MAX_ITERATIONS = 12          # LLM ↔ Tool 반복 상한 (무한 루프 방지)
TOOL_RESULT_CHARS = 4000     # LLM 에 넘기는 Tool 결과 길이 상한

SYSTEM = f"""너는 자연현상(은하수·일출·일몰) 촬영 플래너다. 제공된 Tool 로 정보를 모아 촬영 일정을 추천한다.
판단 기준 (이 기준으로만 판단하고 값을 지어내지 말 것):
- 은하수: {rules.RULES_TEXT['milkyway']}
- 일몰: {rules.RULES_TEXT['sunset']}
- 일출: {rules.RULES_TEXT['sunrise']}
- 공통: {rules.RULES_TEXT['common']}, 이동시간 제한을 말하지 않으면 {rules.DEFAULT_MAX_TRAVEL_MIN}분
절차: 날짜 표현은 resolve_date 로 바꾸고, 출발지·촬영지는 geocode_place 또는 search_spots 로 찾고,
해·달 시각(get_sun_moon_times), 월령(get_moon_phase), 날씨(get_sky_forecast), 이동시간(get_travel_time)을 확인한다.
조건이 맞지 않으면 장소·날짜·시간대 중 하나를 바꿔 다시 찾는다 (최대 {rules.MAX_REPLANS}회).
마지막에 한국어로 추천 장소·날짜·촬영 가능 시간·출발 시각과 근거를 짧게 답한다."""


def tool_schemas() -> list[dict]:
    return [{"type": "function", "function": {"name": s.name, "description": s.description,
                                              "parameters": s.args_model.model_json_schema()}}
            for s in REGISTRY.values()]


def _search_key(name: str, args: dict) -> tuple | None:
    """'재탐색' 판정용: 날씨·해달 조회의 (위치, 날짜)."""
    if name in ("get_sky_forecast", "get_sun_moon_times"):
        return (round(float(args.get("lat", 0)), 3), round(float(args.get("lon", 0)), 3), str(args.get("date")))
    return None


def run_single_agent(session_id: str, message: str, now: datetime | None = None, run_id: str | None = None,
                     model=None) -> dict:
    """단일 Agent 1턴. 반환: answer, iterations, replans(재탐색 횟수), tool_calls."""
    now = (now or datetime.now(KST)).astimezone(KST)
    run_id = run_id or f"run_{uuid.uuid4().hex[:12]}"
    meta = {"session_id": session_id, "run_id": run_id}
    started = time.perf_counter()
    bus.publish({"type": "run_started", **meta, "user_message": message, "now": now.isoformat(), "architecture": "single"})

    ctx = session_context(session_id, now, run_id)
    llm = (model or _chat_model()).bind_tools(tool_schemas())
    messages = [SystemMessage(SYSTEM),
                SystemMessage(f"현재 시각: {now:%Y-%m-%d %H:%M} ({WEEKDAY[now.weekday()]}). 날짜는 직접 계산하지 말고 resolve_date 를 쓸 것."),
                HumanMessage(message)]
    seen: set = set()
    replans, tool_calls, iterations = 0, 0, 0
    answer = ""
    status = "completed"

    def call_tool(tc: dict) -> tuple[dict, dict]:
        spec = REGISTRY.get(tc["name"])
        if spec is None:
            return tc, {"ok": False, "error": {"code": "INVALID_ARGUMENT", "message": f"없는 Tool: {tc['name']}"}}
        with use_context(dataclasses.replace(ctx, step_id=f"single:{tc['name']}:{tc['id'][-6:]}")):
            return tc, spec.run(**(tc.get("args") or {}))

    try:
        with ThreadPoolExecutor(max_workers=6) as pool:
            while iterations < MAX_ITERATIONS:
                iterations += 1
                t0 = time.perf_counter()
                ok = False
                try:
                    ai = llm.invoke(messages)
                    ok = True
                finally:
                    bus.publish({"type": "llm_call", **meta, "purpose": "react", "ok": ok,
                                 "elapsed_ms": round((time.perf_counter() - t0) * 1000)})
                messages.append(ai)
                if not ai.tool_calls:
                    answer = str(ai.content).strip()
                    break
                # 이미 본 (위치, 날짜) 가 있는 상태에서 새 (위치, 날짜) 를 조회하면 '재탐색'(재계획) 1회로 센다
                keys = {k for tc in ai.tool_calls if (k := _search_key(tc["name"], tc.get("args") or {}))}
                if seen and keys - seen:
                    replans += 1
                    bus.publish({"type": "replan", **meta, "round": replans, "axis": "llm", "reason": "LLM 이 새 위치·날짜를 조회"})
                seen |= keys
                for tc, res in pool.map(call_tool, ai.tool_calls):
                    tool_calls += 1
                    text = json.dumps({k: v for k, v in res.items() if k != "meta"}, ensure_ascii=False, default=str)
                    messages.append(ToolMessage(text[:TOOL_RESULT_CHARS], tool_call_id=tc["id"]))
            else:
                answer = "반복 상한에 도달해 답을 만들지 못했습니다."
                status = "iteration_limit"
    except Exception as e:
        bus.publish({"type": "run_finished", **meta, "status": "failed", "final_kind": "error", "error": type(e).__name__,
                     "elapsed_ms": round((time.perf_counter() - started) * 1000), "architecture": "single"})
        raise
    bus.publish({"type": "run_finished", **meta, "status": "completed", "final_kind": "answer", "answer": answer,
                 "replan_count": replans, "has_recommendation": None, "iterations": iterations, "single_status": status,
                 "elapsed_ms": round((time.perf_counter() - started) * 1000), "architecture": "single"})
    return {"session_id": session_id, "run_id": run_id, "answer": answer, "iterations": iterations,
            "replans": replans, "tool_calls": tool_calls, "status": status}
