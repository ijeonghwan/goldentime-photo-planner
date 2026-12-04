"""메인 Agent (LangGraph): 분석 → 계획 → 실행 → 판단 → (재계획 ≤3) → 응답.

    START → analyze ─┬─(되물음·미지원·오류)──────────────────────────────┐
                     └→ plan ─┬→ execute ─┬─(context 단계)→ plan        │
                              │           └─(evaluate 단계)→ judge ─┬→ plan (재계획)
                              └─(되물음)──────────────────────────────┴→ respond → END

- LLM 은 analyze(요청 구조화)와 respond(문장 작성)에만 쓴다. 계획·판단은 코드로 한다 (F3008, 테스트 가능).
- Tool 결과는 세션 캐시에 남아 재계획 때 다시 호출하지 않는다 (F3009). trace 의 cache_hit 으로 확인할 수 있다.
"""
from __future__ import annotations

import dataclasses
import re
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from functools import wraps
from typing import Callable

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph

from app.agent.evaluate import choose_replan, evaluate_candidate, pick_dates, rank_key
from app.agent.llm import Analyzer, LLMAnalyzer, LLMPlanner, LLMWriter, Writer
from app.agent.worker import REPAIRABLE, LLMRepairer, apply_repair, classify_failure, spot_of, weak_match
from app.agent.state import MODE_LABEL, AgentState
from app.config import KST
from app.core import ToolContext, ToolError, use_context
from app.domain import rules
from app.domain.solar import golden_hours
from app.domain.timeutil import floor_hour, iso
from app.events import bus
from app.tools import REGISTRY

CACHE_TTL = timedelta(minutes=30)
# '9시 출발', '오후 3시 30분에 출발', '21:00 출발', '7시쯤 떠나' — 출발 시각을 직접 말한 경우만
DEPART_PATTERN = re.compile(r"(\d{1,2}\s*(시|:)\s*(\d{1,2}\s*분?)?|반)\s*(에|쯤|경|께)?\s*(출발|떠나|나가)")
SAME_PLAN_KM = 1.0
SMALLTALK_REPLY = ("안녕하세요! 골든타임은 은하수·일출·일몰·바다갈라짐을 **언제, 어디서** 찍을 수 있는지 "
                   "천문·날씨·물때·이동시간을 겹쳐 계산해 드려요.\n\n"
                   "- 일정: \"이번 주말 서울시청에서 은하수 찍고 싶어. 3시간 이내로\"\n"
                   "- 장소 지정: \"오늘 밤 안반데기에서 은하수 볼 수 있어? 서울역 출발\"\n"
                   "- 촬영 방법: \"일몰 찍을 때 화이트밸런스는 어떻게 맞춰?\"\n\n"
                   "출발지를 알려 주시면 늦어도 언제 출발해야 하는지도 계산해 드립니다.")
MAX_PARALLEL_TOOLS = 6
CANDIDATE_POOL = 15


# ── 세션별 Tool 컨텍스트 (캐시 유지) ───────────────────────
_SESSIONS: dict[str, dict] = {}


def session_context(session_id: str, now: datetime, run_id: str | None = None) -> ToolContext:
    entry = _SESSIONS.get(session_id)
    if entry is None or now - entry["created"] > CACHE_TTL:  # 예보가 오래되지 않도록 30분마다 캐시를 비운다
        entry = _SESSIONS[session_id] = {"created": now, "cache": {}}
    return ToolContext(session_id=session_id, now=now, cache=entry["cache"],
                       emit=lambda e: bus.publish({**e, "run_id": run_id}))


def _now(state: AgentState) -> datetime:
    return datetime.fromisoformat(state["now"])


def emit(state: AgentState, event: dict) -> None:
    """세션·실행 id 를 붙여 이벤트를 발행한다."""
    bus.publish({"session_id": state.get("session_id"), "run_id": state.get("run_id"), **event})


def message(state: AgentState, sender: str, receiver: str, kind: str, **payload) -> None:
    """Planner·Worker·로깅 Agent 사이의 메시지를 실행 로그에 남긴다 (F3021)."""
    emit(state, {"type": "agent_message", "from": sender, "to": receiver, "kind": kind, **payload})


def _llm_call(state: AgentState, purpose: str, fn: Callable, extra: dict | None = None):
    """LLM 호출 이벤트 (로깅 Agent 의 LLM 호출 수 집계, F3021 비교용). extra 는 호출 중에 채워도 된다."""
    started = time.perf_counter()
    ok = False
    try:
        result = fn()
        ok = True
        return result
    finally:
        emit(state, {"type": "llm_call", "purpose": purpose, "ok": ok,
                     "elapsed_ms": round((time.perf_counter() - started) * 1000), **(extra or {})})


def _node(name: str):
    """노드 시작·종료 이벤트 발행 (실행 시각화·로깅 Agent 용)."""
    def deco(fn: Callable[[AgentState], dict]):
        @wraps(fn)
        def wrapper(state: AgentState) -> dict:
            started = time.perf_counter()
            emit(state, {"type": "node_started", "node": name})
            update = fn(state)
            emit(state, {"type": "node_finished", "node": name,
                         "elapsed_ms": round((time.perf_counter() - started) * 1000),
                         "summary": update.pop("_summary", None)})
            return update
        return wrapper
    return deco


# ── analyze ───────────────────────────────────────────────
def make_analyze(analyzer: Analyzer):
    @_node("analyze")
    def analyze(state: AgentState) -> dict:
        now = _now(state)
        reset = {"phase": None, "context": {}, "round": {}, "plan": [], "results": {}, "trace": [], "evaluations": [],
                 "tried": {"spot_ids": [], "dates": [], "axes": []}, "replan_count": 0, "replan_history": [],
                 "next_axis": None, "final_kind": None, "final_payload": {}, "answer": "", "stop_reason": None,
                 "change_requests": [],
                 "history": [{"role": "user", "content": state["user_message"]}]}
        try:
            req = _llm_call(state, "analyze", lambda: analyzer(
                message=state["user_message"], history=state.get("history", []),
                previous=state.get("request"), now=now)).model_dump()
        except ToolError as e:
            return {**reset, "final_kind": "error", "final_payload": {"message": e.message}, "_summary": e.code.value}
        except Exception as e:  # LLM 장애도 Agent 를 멈추지 않는다 (NF3003)
            return {**reset, "final_kind": "error", "_summary": type(e).__name__,
                    "final_payload": {"message": "요청을 분석하는 중 LLM 오류가 발생했습니다. 잠시 후 다시 시도해 주세요."}}

        # 이번 턴에 일정 항목(출발지·촬영지·날짜)이 새로 나오면 LLM 의 wants_plan 과 상관없이 일정 요청으로 본다
        prev = state.get("request") or {}
        new_plan_info = any(req.get(k) and req.get(k) != prev.get(k) for k in ("origin", "spot", "date_expression"))
        if new_plan_info:
            req["wants_plan"] = True
            if req.get("intent") == "smalltalk":
                req["intent"] = "plan"
        # 요청에 없던 조건을 채우지 않는다 (F3005, 정의서 4.2): 출발 시각은 문장에 'N시 출발' 이 있을 때만
        # 실측: '밤 9시에서 11시 사이에 찍고 싶어' 를 출발 21:00 으로도 채워 모든 날짜가 '도착 불가' 가 됐다
        dropped = []
        if req.get("depart_time") and not DEPART_PATTERN.search(state["user_message"]):
            dropped.append({"field": "depart_time", "value": req["depart_time"], "why": "문장에 출발 시각 표현이 없음"})
            req["depart_time"] = None
        # LLM 이 내린 판단과 이유를 이벤트로 남긴다 (F3012)
        emit(state, {"type": "llm_decision", "node": "analyze", "intent": req.get("intent"), "reason": req.get("reason"),
                     "wants_plan": req.get("wants_plan"), "guide_question": req.get("guide_question"),
                     "extracted": {k: v for k, v in req.items()
                                   if v not in (None, "") and k not in ("intent", "reason", "wants_plan", "guide_question")},
                     "overridden_by_rule": new_plan_info, "dropped_by_rule": dropped})
        if req.get("intent") == "smalltalk" and not req.get("guide_question"):  # Tool 이 필요 없는 대화
            return {**reset, "request": {k: v for k, v in prev.items()} or None, "turn": req, "final_kind": "answer",
                    "final_payload": {"message": SMALLTALK_REPLY, "smalltalk": True}, "_summary": "smalltalk"}
        # 의도가 '촬영 방법 질문' 이고 새 일정 정보가 없으면 가이드로만 답한다
        # (실측: intent=guide 인데 wants_plan=true 를 함께 내서 출발지를 되물었다)
        if req.get("intent") == "guide" and req.get("guide_question") and not new_plan_info:
            req["wants_plan"] = False
        guide_only = bool(req.get("guide_question")) and not req.get("wants_plan", True)
        stored = {k: v for k, v in req.items() if k not in ("guide_question", "wants_plan", "intent", "reason")}  # 턴마다 새로 판단
        if guide_only:
            return {**reset, "request": stored, "turn": req, "_summary": "guide_only"}
        clarify = None
        if not req.get("mode"):
            clarify = "어떤 촬영을 계획할까요? (은하수·별 / 일몰 / 일출 / 바다갈라짐)"
        elif not req.get("origin"):
            clarify = "어디에서 출발하시나요? 이동시간을 계산하려면 출발지가 필요합니다."
        if clarify:
            return {**reset, "request": stored, "turn": req, "final_kind": "clarify", "final_payload": {"message": clarify},
                    "_summary": "clarify"}
        return {**reset, "request": stored, "turn": req, "_summary": req}

    return analyze


# ── plan ──────────────────────────────────────────────────
def _ref(step_id: str, *path):
    return {"$ref": step_id, "path": list(path)}


def _context_plan(req: dict) -> list[dict]:
    steps = [
        {"id": "date", "tool": "resolve_date", "args": {"expression": req.get("date_expression") or "오늘"},
         "purpose": "날짜 표현을 실제 날짜로 변환"},
        {"id": "origin", "tool": "geocode_place", "args": {"query": req["origin"]}, "purpose": "출발지 좌표"},
    ]
    if req.get("spot"):
        steps.append({"id": "spot", "tool": "geocode_place", "args": {"query": req["spot"]}, "purpose": "지정한 촬영지 좌표"})
    else:
        steps.append({"id": "spots", "tool": "search_spots", "purpose": "이동시간 안의 후보지 검색",
                      "args": {"mode": req["mode"], "origin_lat": _ref("origin", "places", 0, "lat"),
                               "origin_lon": _ref("origin", "places", 0, "lon"),
                               "max_travel_min": req.get("max_travel_min") or rules.DEFAULT_MAX_TRAVEL_MIN,
                               "limit": CANDIDATE_POOL}})
    return steps


def _depart_at(req: dict, mode: str, day: date, lat: float, lon: float) -> str | None:
    if not req.get("depart_time"):
        return None
    h, m = (int(x) for x in req["depart_time"].split(":"))
    depart = datetime(day.year, day.month, day.day, h, m, tzinfo=KST)
    if mode == "sunrise":  # 일출 촬영인데 출발 시각이 일출 이후면 전날 밤 출발로 본다
        g = golden_hours(day, lat, lon, rules.GOLDEN_LOW_ALT, rules.GOLDEN_HIGH_ALT)["morning"]
        if g and depart > g[0]:
            depart -= timedelta(days=1)
    return iso(depart)


def evaluation_plan(req: dict, rnd: dict) -> list[dict]:
    mode, steps, seen = req["mode"], [], set()
    for d in rnd["dates"]:
        steps.append({"id": f"cal@{d}", "tool": "list_calendar_events", "args": {"date": d}, "purpose": f"{d} 기존 일정"})
        if mode == "milkyway":
            steps.append({"id": f"moon@{d}", "tool": "get_moon_phase", "args": {"date": d}, "purpose": f"{d} 월령"})
    for spot in rnd["spots"]:
        for d in rnd["dates"]:
            key = f"{spot['spot_id']}@{d}"
            day = date.fromisoformat(d)
            steps.append({"id": f"sun:{key}", "tool": "get_sun_moon_times", "purpose": f"{spot['name']} {d} 해·달 시각",
                          "args": {"lat": spot["lat"], "lon": spot["lon"], "date": d}})
            if mode == "milkyway":
                window = {"start": _ref(f"sun:{key}", "dark_night", "start"), "end": _ref(f"sun:{key}", "dark_night", "end")}
            elif mode == "sea_parting":  # 낮 동안의 날씨 + 물때
                window = {"start": _ref(f"sun:{key}", "sun", "rise"), "end": _ref(f"sun:{key}", "sun", "set")}
                steps.append({"id": f"tide:{key}", "tool": "get_tide_extremes", "purpose": f"{spot['name']} {d} 물때",
                              "args": {"lat": spot["lat"], "lon": spot["lon"], "date": d}})
            else:
                g = golden_hours(day, spot["lat"], spot["lon"], rules.GOLDEN_LOW_ALT, rules.GOLDEN_HIGH_ALT)
                g = g["evening" if mode == "sunset" else "morning"]
                window = {"start": iso(floor_hour(g[0])), "end": iso(g[1])} if g else {}
            steps.append({"id": f"sky:{key}", "tool": "get_sky_forecast", "purpose": f"{spot['name']} {d} 촬영 시간대 날씨",
                          "args": {"lat": spot["lat"], "lon": spot["lon"], "date": d, **window}})
            if day == date.fromisoformat(rnd.get("today", d)) and f"air:{spot['spot_id']}" not in seen:
                seen.add(f"air:{spot['spot_id']}")  # 실시간 값이라 오늘 촬영일 때만 조회
                steps.append({"id": f"air:{spot['spot_id']}", "tool": "get_air_quality", "purpose": f"{spot['name']} 미세먼지",
                              "args": {"lat": spot["lat"], "lon": spot["lon"], "date": d}})
            depart = _depart_at(req, mode, day, spot["lat"], spot["lon"])
            tid = f"travel:{key}" if depart else f"travel:{spot['spot_id']}"
            if tid not in seen:
                seen.add(tid)
                args = {"origin_lat": rnd["origin"]["lat"], "origin_lon": rnd["origin"]["lon"],
                        "dest_lat": spot["lat"], "dest_lon": spot["lon"]}
                if depart:
                    args["depart_at"] = depart
                steps.append({"id": tid, "tool": "get_travel_time", "args": args, "purpose": f"{spot['name']}까지 이동시간"})
    return steps


def _clarify(message: str, summary: str) -> dict:
    return {"final_kind": "clarify", "final_payload": {"message": message}, "plan": [], "_summary": summary}


def _guide_step(state: AgentState) -> list[dict]:
    turn = state.get("turn") or {}
    if not turn.get("guide_question"):
        return []
    query = turn["guide_question"]
    # 일정 요청과 함께 온 질문만 그 촬영 모드로 좁히고 검색어에 촬영 종류를 붙인다 ('화이트밸런스는?' → '일몰 골든아워 화이트밸런스는?')
    # 가이드 질문만 있으면 이전 턴의 모드가 남아 있을 수 있어 좁히지 않는다
    args = {"query": query}
    if turn.get("wants_plan", True) and turn.get("mode"):
        label = MODE_LABEL.get(turn["mode"], "")
        args = {"query": query if label.split()[0] in query else f"{label} {query}", "mode": turn["mode"]}
    return [{"id": "guide", "tool": "search_photo_guide", "args": args, "purpose": "촬영 가이드 문서 검색"}]


def _plan(state: AgentState) -> dict:
    req = state["request"]
    turn = state.get("turn") or {}
    if state.get("phase") is None:
        if turn.get("guide_question") and not turn.get("wants_plan", True):
            steps = _guide_step(state)
            return {"phase": "guide", "plan": steps, "_summary": "가이드 검색"}
        steps = _context_plan(req) + _guide_step(state)
        return {"phase": "context", "plan": steps, "_summary": [s["tool"] for s in steps]}

    if state["phase"] == "context":
        res = state["results"]
        date_r, origin_r = res.get("date"), res.get("origin")
        if not date_r or not date_r["ok"]:
            return _clarify(f"날짜를 확인해 주세요: {(date_r or {}).get('error', {}).get('message', '날짜를 해석하지 못했습니다.')}", "date")
        if not origin_r or not origin_r["ok"]:
            return _clarify(f"출발지 '{req['origin']}' 을(를) 찾지 못했습니다. 다른 이름으로 알려 주세요.", "origin")
        if origin_r.get("suggestion"):
            sg = origin_r["suggestion"]
            return _clarify(f"출발지 '{req['origin']}' 으로는 {sg['found']['address']}의 '{sg['found']['name']}' 이(가) 나옵니다. "
                            f"'{sg['name']}'({sg['address']}) 을(를) 말씀하신 건가요?", "origin_suggestion")
        if origin_r["data"]["ambiguous"]:
            return _clarify(f"출발지 '{req['origin']}' 이(가) 여러 곳에 있습니다: {', '.join(origin_r['data']['regions'][:5])}. "
                            "어느 곳인가요?", "origin_ambiguous")
        origin = origin_r["data"]["places"][0]
        assumptions = []
        if not req.get("date_expression"):
            assumptions.append("날짜를 말하지 않아 오늘로 계획했습니다.")
        if not req.get("max_travel_min"):
            assumptions.append(f"이동시간 제한을 말하지 않아 {rules.DEFAULT_MAX_TRAVEL_MIN}분 이내로 찾았습니다.")
        if req.get("spot"):
            spot_r = res.get("spot")
            if not spot_r or not spot_r["ok"]:
                return _clarify(f"촬영지 '{req['spot']}' 을(를) 찾지 못했습니다.", "spot")
            if spot_r["data"]["ambiguous"]:
                return _clarify(f"촬영지 '{req['spot']}' 이(가) 여러 곳에 있습니다: {', '.join(spot_r['data']['regions'][:5])}. "
                                "어느 곳인가요?", "spot_ambiguous")
            if spot_r.get("suggestion"):  # Worker 가 오타 가능성을 올림 → 몰래 바꾸지 않고 사용자에게 확인
                sg = spot_r["suggestion"]
                return _clarify(f"'{req['spot']}' 으로는 {sg['found']['address']}의 '{sg['found']['name']}' 이(가) 나옵니다. "
                                f"{sg['address']}의 '{sg['name']}' 을(를) 말씀하신 건가요? 맞으면 '{sg['query']}' 라고 알려 주세요.",
                                "spot_suggestion")
            p = spot_r["data"]["places"][0]
            pool = [{"spot_id": f"user-{p.get('kakao_id') or 'spot'}", "name": p["name"], "lat": p["lat"],
                     "lon": p["lon"], "address": p["address"]}]
        else:
            spots_r = res.get("spots")
            if not spots_r or not spots_r["ok"]:
                msg = (spots_r or {}).get("error", {}).get("message", "후보지를 찾지 못했습니다.")
                return {"final_kind": "answer", "final_payload": {"message": msg, "no_candidates": True}, "plan": [],
                        "_summary": "no_candidates"}
            pool = spots_r["data"]["candidates"]

        dates = date_r["data"]["dates"][:2]
        rnd = {"dates": dates, "spots": pool[: rules.MAX_CANDIDATES_PER_ROUND], "use_preferred": True,
               "today": _now(state).date().isoformat(),
               "origin": {"name": origin["name"], "lat": origin["lat"], "lon": origin["lon"]}}
        context = {"dates": date_r["data"]["dates"], "date_interpretation": date_r["data"]["interpretation"],
                   "origin": rnd["origin"], "pool": pool, "spot_fixed": bool(req.get("spot")), "assumptions": assumptions}
        steps = evaluation_plan(req, rnd)
        return {"phase": "evaluate", "context": context, "round": rnd, "plan": steps,
                "tried": {"spot_ids": [s["spot_id"] for s in rnd["spots"]], "dates": dates, "axes": []},
                "_summary": f"{len(rnd['spots'])}곳 × {len(dates)}일, step {len(steps)}개"}

    # 재계획: judge 가 바꿔 둔 round 로 평가 계획을 다시 만든다
    steps = evaluation_plan(req, state["round"])
    return {"plan": steps, "_summary": f"재계획 step {len(steps)}개"}


@_node("plan")
def plan(state: AgentState) -> dict:
    update = _plan(state)
    if update.get("plan"):  # 계획한 step 목록을 남긴다 (이상 징후: '계획에 없던 호출' 판정용)
        emit(state, {"type": "plan_created", "round": state.get("replan_count", 0),
                     "steps": [{"id": st["id"], "tool": st["tool"]} for st in update["plan"]]})
        message(state, "planner", "worker", "task_list", round=state.get("replan_count", 0),
                tasks=[{"task_id": st["id"], "tool": st["tool"], "purpose": st["purpose"],
                        "fixed_args": sorted(k for k in st["args"] if k not in REPAIRABLE.get(st["tool"], []))}
                       for st in update["plan"]])
    return update


# ── execute ───────────────────────────────────────────────
class _MissingDependency(Exception):
    pass


def _resolve(value, results: dict):
    if isinstance(value, dict) and "$ref" in value:
        res = results.get(value["$ref"])
        if not res or not res.get("ok"):
            raise _MissingDependency(value["$ref"])
        cur = res["data"]
        try:
            for key in value["path"]:
                cur = cur[key]
        except (KeyError, IndexError, TypeError):
            raise _MissingDependency(value["$ref"])
        if cur is None:
            raise _MissingDependency(value["$ref"])
        return cur
    if isinstance(value, dict):
        return {k: _resolve(v, results) for k, v in value.items()}
    return value


def _deps(step: dict) -> set[str]:
    found = set()

    def walk(v):
        if isinstance(v, dict):
            if "$ref" in v:
                found.add(v["$ref"])
            else:
                for x in v.values():
                    walk(x)
    walk(step["args"])
    return found


def make_execute(repairer):
    """Worker. 정상 경로에서는 LLM 을 부르지 않는다. '결과 없음' 실패에서만 repairer(LLM)로 인자를 고쳐 1회 재호출."""

    @_node("execute")
    def execute(state: AgentState) -> dict:
        ctx = session_context(state["session_id"], _now(state), state.get("run_id"))
        results = dict(state.get("results") or {})
        pending = list(state["plan"])
        trace = list(state.get("trace") or [])
        round_no = state.get("replan_count", 0)
        change_requests = list(state.get("change_requests") or [])

        def call(step: dict, args: dict) -> dict:
            with use_context(dataclasses.replace(ctx, step_id=step["id"])):
                return REGISTRY[step["tool"]].run(**args)

        def _suggest(step: dict, args: dict, res: dict, weak: str) -> None:
            editable = REPAIRABLE[step["tool"]]
            try:
                proposal = _llm_call(state, "worker_verify", lambda: repairer(
                    tool=step["tool"], description=REGISTRY[step["tool"]].description, args=args,
                    error={"code": "WEAK_MATCH", "message": weak}, editable=editable))
            except Exception:
                return
            new_args = apply_repair(args, proposal, editable) if proposal.can_fix else None
            emit(state, {"type": "llm_decision", "node": "worker", "intent": "suggest" if new_args else "keep",
                         "reason": proposal.reason, "task_id": step["id"]})
            if not new_args:
                return
            alt = call(step, new_args)
            if alt["ok"] and (alt["data"].get("total_count") or 0) > (res["data"].get("total_count") or 0):
                top, alt_top = res["data"]["places"][0], alt["data"]["places"][0]
                res["suggestion"] = {"query": new_args["query"], "name": alt_top["name"], "address": alt_top["address"],
                                     "found": {"name": top["name"], "address": top["address"]}, "reason": proposal.reason}
                message(state, "worker", "planner", "suggestion", task_id=step["id"], **res["suggestion"])

        def run_step(step: dict) -> tuple[dict, dict, dict | None]:
            try:
                args = _resolve(step["args"], results)
            except _MissingDependency as e:
                return step, {"ok": False, "skipped": True,
                              "error": {"code": "DEPENDENCY_FAILED", "message": f"선행 단계({e})가 실패해 건너뛰었습니다.",
                                        "retryable": False}, "meta": {"cache_hit": False, "elapsed_ms": 0}}, None
            res = call(step, args)
            if res["ok"]:
                weak = weak_match(step["tool"], args, res) if repairer is not None else None
                if weak:  # 성공했지만 다른 곳일 수 있음 → LLM 에 오타 여부를 묻고, 더 강한 일치면 '제안'으로만 남긴다
                    _suggest(step, args, res, weak)
                return step, res, None
            handling = classify_failure(step["tool"], res, repairer is not None)
            if handling == "repair":
                editable = REPAIRABLE[step["tool"]]
                try:
                    proposal = _llm_call(state, "worker_repair", lambda: repairer(
                        tool=step["tool"], description=REGISTRY[step["tool"]].description, args=args,
                        error=res["error"], editable=editable))
                except Exception:
                    return step, res, None
                new_args = apply_repair(args, proposal, editable) if proposal.can_fix else None
                emit(state, {"type": "llm_decision", "node": "worker", "intent": "repair" if new_args else "give_up",
                             "reason": proposal.reason, "task_id": step["id"]})
                if new_args:
                    retried = call(step, new_args)
                    retried["repair"] = {"from": {k: args[k] for k in editable}, "to": {k: new_args[k] for k in editable},
                                         "reason": proposal.reason, "ok": retried["ok"]}
                    message(state, "worker", "planner", "repaired", task_id=step["id"], tool=step["tool"],
                            changed=retried["repair"]["to"], ok=retried["ok"], reason=proposal.reason)
                    return step, retried, None
                return step, res, None
            if handling == "drop_spot" and spot_of(step["id"]):
                return step, res, {"action": "drop_spot", "spot_id": spot_of(step["id"]), "task_id": step["id"],
                                   "reason": res["error"]["message"]}
            return step, res, None

        with ThreadPoolExecutor(max_workers=MAX_PARALLEL_TOOLS) as pool:
            while pending:  # 선행 결과가 준비된 step 끼리 병렬 실행
                ids = {s["id"] for s in pending}
                ready = [s for s in pending if not (_deps(s) & ids)]
                pending = [s for s in pending if s not in ready]
                for step, res, request in pool.map(run_step, ready):
                    results[step["id"]] = res
                    trace.append({"round": round_no, "step_id": step["id"], "tool": step["tool"], "purpose": step["purpose"],
                                  "ok": res["ok"], "error_code": None if res["ok"] else res["error"]["code"],
                                  "cache_hit": res["meta"].get("cache_hit", False), "elapsed_ms": res["meta"].get("elapsed_ms"),
                                  "repaired": bool(res.get("repair"))})
                    if request and request not in change_requests:
                        change_requests.append(request)
                        message(state, "worker", "planner", "change_request", **request)
        failed = [s["id"] for s in state["plan"] if not results[s["id"]]["ok"]]
        message(state, "worker", "planner", "task_results", round=round_no, total=len(state["plan"]),
                ok=len(state["plan"]) - len(failed), failed=failed,
                repaired=[s["id"] for s in state["plan"] if results[s["id"]].get("repair")])
        return {"results": results, "trace": trace, "change_requests": change_requests,
                "_summary": f"{len(state['plan'])}개 실행, 실패 {len(failed)}"}

    return execute


# ── judge ─────────────────────────────────────────────────
KNOWN_ISSUES = {"MOON", "CLOUDY", "NO_FORECAST", "TOO_FAR", "TOO_LATE", "WARNING", "PREFERRED_TIME", "TIDE", "BUSY",
                "HAZE", "NO_WINDOW", "NO_ROUTE"}  # 재계획 규칙표가 다루는 이슈


def make_judge(planner_llm):
    @_node("judge")
    def judge(state: AgentState) -> dict:
        return _judge(state, planner_llm)
    return judge


def _judge(state: AgentState, planner_llm) -> dict:
    req, rnd, res, now = state["request"], state["round"], state["results"], _now(state)
    evals = []
    for spot in rnd["spots"]:
        for d in rnd["dates"]:
            key = f"{spot['spot_id']}@{d}"
            evals.append(evaluate_candidate(
                mode=req["mode"], spot=spot, day=date.fromisoformat(d), sun_r=res.get(f"sun:{key}"),
                moon_r=res.get(f"moon@{d}"), sky_r=res.get(f"sky:{key}"),
                travel_r=res.get(f"travel:{key}") or res.get(f"travel:{spot['spot_id']}"),
                request=req, now=now, use_preferred=rnd.get("use_preferred", True),
                spot_fixed=state["context"]["spot_fixed"], air_r=res.get(f"air:{spot['spot_id']}"),
                tide_r=res.get(f"tide:{key}"), cal_r=_calendar_for(spot, res.get(f"cal@{d}"))))
    evals.sort(key=rank_key)
    emit(state, {"type": "evaluated", "round": state.get("replan_count", 0),  # 판정 근거 (이상 징후 진단용)
                 "results": [{"spot": e["spot"]["name"], "date": e["date"], "verdict": e["verdict"],
                              "minutes": (e["window"] or {}).get("minutes"),
                              "issues": [i["code"] for i in e["issues"]]} for e in evals]})
    all_evals = sorted(state.get("evaluations", []) + evals, key=rank_key)

    tried = state["tried"]
    count_now = state.get("replan_count", 0)
    replan_kw = dict(mode=req["mode"], tried=tried, replan_count=count_now, today=now.date(),
                     spot_fixed=state["context"]["spot_fixed"],
                     has_preferred=bool(req.get("preferred_start") or req.get("preferred_end")) and rnd.get("use_preferred", True))
    decision = choose_replan(evals, **replan_kw)
    pool_untried = [s for s in state["context"]["pool"] if s["spot_id"] not in tried["spot_ids"]]

    # Worker 의 변경 요청 반영: 쓸 수 없는 후보를 빼고, 다른 후보가 있으면 장소 축으로
    dropped = {r["spot_id"] for r in state.get("change_requests") or [] if r["action"] == "drop_spot"}
    round_dropped = [s for s in rnd["spots"] if s["spot_id"] in dropped]
    if round_dropped and not any(e["verdict"] == "ok" for e in evals) and count_now < rules.MAX_REPLANS \
            and pool_untried and not state["context"]["spot_fixed"]:
        note = (f"Worker 변경 요청 반영: {', '.join(s['name'] for s in round_dropped)} 제외 "
                f"({state['change_requests'][0]['reason']})")
        decision = ({**decision, "reason": f"{decision['reason']} [{note}]"} if decision and decision["axis"] == "place"
                    else {"axis": "place", "reason": f"{note}. 다른 후보지로 다시 찾습니다."})
        message(state, "planner", "worker", "accepted_change_request", dropped=[s["spot_id"] for s in round_dropped])

    # 규칙표로 원인을 알 수 없는 실패(자료 조회 실패뿐)면 Planner LLM 이 방향을 정한다
    failing = [e for e in evals if e["verdict"] == "fail"]
    unknown_only = failing and len(failing) == len(evals) and all(
        not ({i["code"] for i in e["issues"]} & KNOWN_ISSUES) for e in failing)
    if unknown_only and count_now < rules.MAX_REPLANS and planner_llm is not None:
        allowed = (["place"] if pool_untried and not state["context"]["spot_fixed"] else []) + ["date", "stop"]
        brief = [{"spot": e["spot"]["name"], "date": e["date"], "issues": [i["detail"] for i in e["issues"]]} for e in failing]
        try:
            choice = _llm_call(state, "planner_replan", lambda: planner_llm(evaluations=brief, allowed=allowed))
            emit(state, {"type": "llm_decision", "node": "planner", "intent": choice.axis, "reason": choice.reason})
            if choice.axis == "stop" or choice.axis not in allowed:
                decision = None
            elif choice.axis == "date":
                dates = pick_dates(req["mode"], now.date(), set(tried.get("dates", [])))
                decision = {"axis": "date", "dates": dates, "reason": f"(Planner 판단) {choice.reason}"} if dates else None
            else:
                decision = {"axis": "place", "reason": f"(Planner 판단) {choice.reason}"}
        except Exception:
            pass  # Planner LLM 실패 시 규칙 결정을 그대로 쓴다

    stop_reason = None
    if decision:  # 재계획 전에 로깅 Agent 의 실행 중 이상 판정을 참조한다 (F3020·F3021)
        decision, stop_reason = _apply_monitor(state, decision, evals, replan_kw)
    if decision and decision["axis"] == "place":
        untried = [s for s in state["context"]["pool"] if s["spot_id"] not in tried["spot_ids"]]
        if not untried:
            decision = choose_replan(evals, mode=req["mode"], tried={**tried, "axes": tried["axes"] + ["place"]},
                                     replan_count=state.get("replan_count", 0), today=now.date(), spot_fixed=True,
                                     has_preferred=False)
    if not decision:
        if stop_reason:
            return {"evaluations": all_evals, "next_axis": None, "final_kind": "answer", "stop_reason": stop_reason,
                    "_summary": stop_reason}
        count = state.get("replan_count", 0)
        if count >= rules.MAX_REPLANS and not any(e["verdict"] == "ok" for e in evals):
            emit(state, {"type": "replan_limit", "limit": rules.MAX_REPLANS, "replans": count,
                         "reason": f"재계획 상한({rules.MAX_REPLANS}회)에 도달해 더 찾지 않고 멈춤"})
        return {"evaluations": all_evals, "next_axis": None, "final_kind": "answer",
                "_summary": [(e["spot"]["name"], e["date"], e["verdict"]) for e in evals]}

    best_spots = [e["spot"] for e in evals if e["spot"]["spot_id"] not in dropped]
    best_spots = list({s["spot_id"]: s for s in best_spots}.values())[: rules.MAX_CANDIDATES_PER_ROUND]
    new_round = dict(rnd)
    if decision["axis"] == "time":
        new_round["use_preferred"] = False
    elif decision["axis"] == "place":
        new_round["spots"] = [s for s in state["context"]["pool"] if s["spot_id"] not in tried["spot_ids"]][: rules.MAX_CANDIDATES_PER_ROUND]
    else:
        new_round["dates"] = decision["dates"]
        new_round["spots"] = best_spots[:2]  # 날짜를 바꿀 땐 앞서 본 후보지 중 상위 2곳만
    new_tried = {"spot_ids": tried["spot_ids"] + [s["spot_id"] for s in new_round["spots"] if s["spot_id"] not in tried["spot_ids"]],
                 "dates": tried["dates"] + [d for d in new_round["dates"] if d not in tried["dates"]],
                 "axes": tried["axes"] + [decision["axis"]]}
    count = state.get("replan_count", 0) + 1
    entry = {"round": count, "axis": decision["axis"], "reason": decision["reason"],
             "before": {"dates": rnd["dates"], "spots": [s["name"] for s in rnd["spots"]], "use_preferred": rnd.get("use_preferred", True)},
             "after": {"dates": new_round["dates"], "spots": [s["name"] for s in new_round["spots"]],
                       "use_preferred": new_round.get("use_preferred", True)}}
    emit(state, {"type": "replan", **entry})
    message(state, "planner", "worker", "replan", round=count, axis=decision["axis"], reason=decision["reason"])
    return {"evaluations": all_evals, "round": new_round, "tried": new_tried, "replan_count": count,
            "replan_history": state.get("replan_history", []) + [entry], "next_axis": decision["axis"],
            "_summary": entry}


def _calendar_for(spot: dict, cal_r: dict | None) -> dict | None:
    """플래너가 같은 장소로 만든 계획의 일정은 '기존 일정' 에서 뺀다 (같은 촬영을 다시 물을 때 자기 자신과 충돌하지 않게).
    실측: 앞서 등록한 '안반데기 은하수' 일정 때문에 같은 질문이 BUSY 로 탈락했다."""
    if not cal_r or not cal_r.get("ok") or not cal_r["data"]["busy"]:
        return cal_r
    from app.tools.calendar import get_plan_store
    from app.tools.spots import haversine_km

    keep, same = [], []
    for e in cal_r["data"]["busy"]:
        plan = get_plan_store().get(e["plan_id"]) if e.get("plan_id") else None
        sp = (plan or {}).get("spot")
        if sp and haversine_km(sp["lat"], sp["lon"], spot["lat"], spot["lon"]) <= SAME_PLAN_KM:
            same.append(e)
        else:
            keep.append(e)
    if not same:
        return cal_r
    return {**cal_r, "data": {**cal_r["data"], "busy": keep, "same_plan": same}}


def _apply_monitor(state: AgentState, decision: dict, evals: list[dict] | None = None,
                   replan_kw: dict | None = None) -> tuple[dict | None, str | None]:
    """로깅 Agent(검증 담당)의 실행 중 판정을 반영한다.

    - 축 불일치(REPLAN_AXIS_MISMATCH): 그 축을 빼고 작업 목록을 다시 구성 (다른 축이 없으면 멈춤)
    - 반복 호출·계획에 없던 호출: 멈춤
    """
    from app.logging_agent.anomaly import SERIOUS_FOR_REPLAN
    from app.logging_agent.monitor import get_monitor

    m = get_monitor()
    if m is None:
        return decision, None
    try:
        verdict = m.assess_live(state["run_id"])
    except Exception:  # 로깅 Agent 문제로 메인 Agent 가 멈추면 안 된다
        return decision, None
    serious = [a for a in verdict["anomalies"] if a["code"] in SERIOUS_FOR_REPLAN]
    mismatch = [a for a in serious if a["code"] == "REPLAN_AXIS_MISMATCH"]
    others = [a for a in serious if a["code"] != "REPLAN_AXIS_MISMATCH"]
    new_decision, action, reason = decision, "continue", None
    if others:
        new_decision, action = None, "stop_replan"
        reason = f"로깅 Agent 가 이상 징후({', '.join(a['code'] for a in others)})를 감지해 재계획을 멈췄습니다: {others[0]['detail']}"
    elif mismatch and evals is not None and replan_kw is not None:
        banned = set(mismatch[0]["evidence"].get("axes", []))
        new_decision = choose_replan(evals, **replan_kw, banned_axes=frozenset(banned))
        if new_decision:
            action = "replan_other_axis"
            new_decision = {**new_decision, "reason": f"(로깅 Agent 판정 반영: {'·'.join(sorted(banned))} 축 제외) {new_decision['reason']}"}
        else:
            action = "stop_replan"
            reason = f"로깅 Agent 가 재계획 축 불일치를 감지했고 바꿀 다른 축이 없어 멈췄습니다: {mismatch[0]['detail']}"
    emit(state, {"type": "anomaly_feedback", "status": verdict["status"], "codes": [a["code"] for a in verdict["anomalies"]],
                 "action": action, "planned_axis": decision["axis"],
                 "new_axis": new_decision["axis"] if new_decision else None})
    message(state, "logging_agent", "planner", "anomaly_verdict", status=verdict["status"],
            codes=[a["code"] for a in verdict["anomalies"]], action=action)
    return new_decision, reason


# ── respond ───────────────────────────────────────────────
WEEKDAY = "월화수목금토일"


def _md(value: str | None, with_time: bool = True) -> str | None:
    """ISO → '11/22(일) 04:16'. LLM 이 자정 넘는 시각의 날짜를 헷갈리지 않도록 코드로 만든다."""
    if not value:
        return None
    dt = datetime.fromisoformat(value)
    text = f"{dt.month}/{dt.day}({WEEKDAY[dt.weekday()]})"
    return f"{text} {dt:%H:%M}" if with_time else text


def _brief(ev: dict, mode: str) -> dict:
    out = {k: ev[k] for k in ("spot", "date", "verdict", "window", "latest_departure", "issues", "facts")}
    w = ev["window"]
    out["display"] = {
        "plan_date": _md(ev["date"] + "T00:00", with_time=False) + (" 밤" if mode == "milkyway" else ""),
        "shoot_window": f"{_md(w['start'])} ~ {_md(w['end'])} ({w['minutes']}분)" if w else None,
        "depart": (f"늦어도 {_md(ev['latest_departure'])} 출발" if ev.get("latest_departure")
                   else f"{_md(ev['facts']['travel']['depart_at'])} 출발 → {_md(ev['facts']['travel']['arrive_at'])} 도착"
                   if ev["facts"].get("travel") and w else None),
        "verdict": {"ok": "추천", "tentative": "잠정 추천", "fail": "부적합"}[ev["verdict"]],
    }
    return out


def guide_payload(state: AgentState) -> dict | None:
    res = (state.get("results") or {}).get("guide")
    if res is None:
        return None
    if not res["ok"]:
        return {"question": (state.get("turn") or {}).get("guide_question"), "error": res["error"]["message"]}
    return {"question": res["data"]["query"],
            "chunks": [{k: c[k] for k in ("text", "source", "section", "score")} for c in res["data"]["chunks"]]}


def build_payload(state: AgentState) -> dict:
    if state.get("phase") == "guide":
        return {"now": state["now"], "guide": guide_payload(state)}
    req, evals = state["request"], state.get("evaluations", [])
    mode = req["mode"]
    best = next((e for e in evals if e["verdict"] in ("ok", "tentative")), None)
    requested = set(state["context"].get("dates", [])[:2])
    requested_best = next((e for e in evals if e["date"] in requested), None)
    failures = [{"step": t["step_id"], "tool": t["tool"], "code": t["error_code"]}
                for t in state.get("trace", []) if not t["ok"]]
    return {
        "now": state["now"],
        "request": {**req, "mode_label": MODE_LABEL.get(req["mode"], req["mode"])},
        "origin": state["context"].get("origin"),
        "date_interpretation": state["context"].get("date_interpretation"),
        "assumptions": state["context"].get("assumptions", []),
        "recommendation": _brief(best, mode) if best else None,
        "requested_date_result": (_brief(requested_best, mode)
                                  if requested_best is not None and requested_best is not best else None),
        "alternatives": [_brief(e, mode) for e in evals if e is not best and e is not requested_best][:3],
        "replan_history": state.get("replan_history", []),
        "rules": [rules.RULES_TEXT[req["mode"]], rules.RULES_TEXT["common"]],
        "tool_failures": failures,
        "stop_reason": state.get("stop_reason") or (f"재계획 상한({rules.MAX_REPLANS}회)에 도달해 더 찾지 않고 멈췄습니다."
                        if state.get("replan_count", 0) >= rules.MAX_REPLANS
                        and not any(e["verdict"] == "ok" for e in evals) else None),
        "guide": guide_payload(state),
    }


def _fallback_guide(guide: dict) -> list[str]:
    if guide.get("error"):
        return [f"**촬영 가이드:** {guide['error']}"]
    lines = ["**촬영 가이드에서 찾은 내용**"]
    for c in guide["chunks"][:3]:
        lines.append(f"- {c['text'].split(chr(10), 1)[-1][:300]} (참고: {c['source']} > {c['section']})")
    return lines


def fallback_answer(payload: dict) -> str:
    """LLM 이 실패했을 때 쓰는 규칙 기반 응답 (NF3003)."""
    if "request" not in payload:  # 가이드 질문만
        return "\n".join(_fallback_guide(payload["guide"]))
    lines = []
    rec = payload["recommendation"]
    if rec:
        w = rec["window"]
        label = "잠정 추천" if rec["verdict"] == "tentative" else "추천"
        lines.append(f"**{label}: {rec['spot']['name']} · {rec['date']} {w['start'][11:16]}~{w['end'][11:16]} ({w['minutes']}분)**")
        if rec.get("latest_departure"):
            lines.append(f"- 늦어도 {rec['latest_departure'][11:16]}에 출발")
        travel = rec["facts"].get("travel")
        if travel:
            lines.append(f"- 이동 {travel['distance_km']}km, {travel['duration_min']}분")
        for issue in rec["issues"]:
            lines.append(f"- 참고: {issue['detail']}")
    else:
        lines.append("**조건을 만족하는 일정을 찾지 못했습니다.**")
        for alt in payload["alternatives"][:2]:
            lines.append(f"- {alt['spot']['name']} {alt['date']}: " + "; ".join(i["detail"] for i in alt["issues"]))
    for r in payload["replan_history"]:
        lines.append(f"- 재계획 {r['round']} ({r['axis']}): {r['reason']}")
    if payload.get("stop_reason"):
        lines.append(f"- {payload['stop_reason']}")
    lines.append(f"- 기준: {' / '.join(payload['rules'])}")
    if payload.get("guide"):
        lines += [""] + _fallback_guide(payload["guide"])
    return "\n".join(lines)


def _write(state: AgentState, purpose: str, writer: Writer, payload: dict) -> str:
    """writer 가 stream 을 지원하면 토큰을 answer_delta 이벤트로 흘려보낸다 (SSE → 화면에 바로 표시)."""
    stream = getattr(writer, "stream", None)
    if stream is None:
        return _llm_call(state, purpose, lambda: writer(payload))
    started = time.perf_counter()
    extra: dict = {"streamed": True}

    def on_delta(text: str) -> None:
        extra.setdefault("first_token_ms", round((time.perf_counter() - started) * 1000))
        emit(state, {"type": "answer_delta", "text": text})

    return _llm_call(state, purpose, lambda: stream(payload, on_delta=on_delta), extra)


def make_respond(writer: Writer):
    @_node("respond")
    def respond(state: AgentState) -> dict:
        kind = state.get("final_kind") or "answer"
        if kind != "answer" or state.get("final_payload", {}).get("message"):
            answer = state["final_payload"]["message"]
            return {"answer": answer, "final_kind": kind, "history": [{"role": "assistant", "content": answer}],
                    "_summary": kind}
        payload = build_payload(state)
        # 일정 + 가이드 질문이 섞이면 두 답을 따로 쓴다. 한 프롬프트에 넣으면 LLM 이 가이드 부분을 자주 빠뜨렸다
        guide = payload.get("guide") if "request" in payload else None
        main = {k: v for k, v in payload.items() if k != "guide"} if guide else payload
        try:
            answer = _write(state, "respond", writer, main)
            source = "llm"
        except Exception:
            answer, source = fallback_answer(main), "fallback"
            emit(state, {"type": "answer_reset", "text": answer})  # 흘려보내던 중 실패하면 화면 내용을 바꾼다
        if guide:
            sep = "\n\n---\n**촬영 팁**\n\n"
            emit(state, {"type": "answer_delta", "text": sep})
            try:
                tip = _write(state, "respond_guide", writer, {"now": payload["now"], "guide": guide})
            except Exception:
                tip = "\n".join(_fallback_guide(guide))
                emit(state, {"type": "answer_reset", "text": f"{answer}{sep}{tip}"})
            answer = f"{answer}{sep}{tip}"
        return {"answer": answer, "final_kind": "answer", "final_payload": payload,
                "history": [{"role": "assistant", "content": answer}], "_summary": source}

    return respond


# ── 그래프 ────────────────────────────────────────────────
_DEFAULT = object()


def build_graph(analyzer: Analyzer | None = None, writer: Writer | None = None, checkpointer=None,
                repairer=_DEFAULT, planner_llm=_DEFAULT):
    """Planner(analyze·plan·judge) / Worker(execute) / respond. repairer·planner_llm 에 None 을 주면 그 LLM 을 끈다."""
    g = StateGraph(AgentState)
    g.add_node("analyze", make_analyze(analyzer or LLMAnalyzer()))
    g.add_node("plan", plan)
    g.add_node("execute", make_execute(LLMRepairer() if repairer is _DEFAULT else repairer))
    g.add_node("judge", make_judge(LLMPlanner() if planner_llm is _DEFAULT else planner_llm))
    g.add_node("respond", make_respond(writer or LLMWriter()))

    g.add_edge(START, "analyze")
    g.add_conditional_edges("analyze", lambda s: "respond" if s.get("final_kind") else "plan", ["plan", "respond"])
    g.add_conditional_edges("plan", lambda s: "respond" if s.get("final_kind") else "execute", ["execute", "respond"])
    g.add_conditional_edges("execute", lambda s: {"context": "plan", "guide": "respond"}.get(s["phase"], "judge"),
                            ["plan", "judge", "respond"])
    g.add_conditional_edges("judge", lambda s: "plan" if s.get("next_axis") else "respond", ["plan", "respond"])
    g.add_edge("respond", END)
    return g.compile(checkpointer=checkpointer if checkpointer is not None else MemorySaver())


def run_turn(graph, session_id: str, message: str, now: datetime | None = None, run_id: str | None = None) -> dict:
    """한 턴 실행. 같은 session_id 면 이전 요청·대화를 기억한다 (F3010 대화 맥락 유지).

    run_started / run_finished 이벤트로 실행 단위를 알린다 (로깅 Agent 가 이 단위로 저장).
    """
    now = (now or datetime.now(KST)).astimezone(KST)
    run_id = run_id or f"run_{uuid.uuid4().hex[:12]}"
    meta = {"session_id": session_id, "run_id": run_id}
    started = time.perf_counter()
    bus.publish({"type": "run_started", **meta, "user_message": message, "now": now.isoformat()})
    try:
        state = graph.invoke({"session_id": session_id, "run_id": run_id, "user_message": message,
                              "now": now.isoformat()},
                             config={"configurable": {"thread_id": session_id}, "recursion_limit": 40})
    except Exception as e:
        bus.publish({"type": "run_finished", **meta, "status": "failed", "final_kind": "error",
                     "error": type(e).__name__, "elapsed_ms": round((time.perf_counter() - started) * 1000)})
        raise
    bus.publish({"type": "run_finished", **meta, "status": "completed", "final_kind": state.get("final_kind"),
                 "has_recommendation": bool((state.get("final_payload") or {}).get("recommendation")),
                 "answer": state.get("answer", ""), "replan_count": state.get("replan_count", 0),
                 "elapsed_ms": round((time.perf_counter() - started) * 1000)})
    return state
