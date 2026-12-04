"""REST·SSE 라우터: 대화, 실행 로그, 촬영 계획."""
from __future__ import annotations

import asyncio
import json
import threading
import time
import uuid
from collections import defaultdict

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response, StreamingResponse

from app.agent.checklist import build_checklist
from app.agent.graph import run_turn
from app.api.schemas import ChatIn, PlanIn
from app.events import bus

router = APIRouter(prefix="/api")

# 같은 세션의 턴은 순서대로 (대화 메모리가 꼬이지 않도록)
_session_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)

# 프론트엔드에 보내지 않는 내부 필드 (NF3002: 오류 상세 비노출)
_PRIVATE_EVENT_FIELDS = {"error_detail"}


def public_event(event: dict) -> dict:
    return {k: v for k, v in event.items() if k not in _PRIVATE_EVENT_FIELDS}


def plan_suggestion(state: dict) -> dict | None:
    """추천 결과로 '계획 저장' 버튼에 채울 값을 만든다 (사용자가 확인 후 POST /api/plans)."""
    payload = state.get("final_payload") or {}
    rec = payload.get("recommendation")
    if not rec or not rec.get("window"):
        return None
    req = payload["request"]
    facts = rec.get("facts", {})
    reasons = [i["detail"] for i in rec.get("issues", [])]
    reasons += facts.get("weather_in_window", [])[:4]
    if facts.get("travel"):
        reasons.append(f"이동 {facts['travel']['distance_km']}km · {facts['travel']['duration_min']}분")
    return {
        "title": f"{rec['spot']['name']} {req['mode_label']}",
        "date": rec["date"], "start": rec["window"]["start"], "end": rec["window"]["end"], "mode": req["mode"],
        "spot": {"name": rec["spot"]["name"], "lat": rec["spot"]["lat"], "lon": rec["spot"]["lon"]},
        "summary": (state.get("answer") or "")[:2000], "reasons": reasons[:20],
        "session_id": state.get("session_id"), "run_id": state.get("run_id"),
    }


def chat_response(state: dict, elapsed_ms: int) -> dict:
    payload = state.get("final_payload") or {}
    return {
        "session_id": state["session_id"], "run_id": state.get("run_id"),
        "final_kind": state.get("final_kind"), "answer": state.get("answer", ""),
        "recommendation": payload.get("recommendation"),
        "requested_date_result": payload.get("requested_date_result"),
        "alternatives": payload.get("alternatives", []),
        "replan_history": state.get("replan_history", []),
        "assumptions": payload.get("assumptions", []),
        "trace": state.get("trace", []),
        "plan_suggestion": plan_suggestion(state),
        "origin": payload.get("origin"),  # 지도 표시용 (출발지 좌표)
        "checklist": build_checklist(payload.get("recommendation"), (payload.get("request") or {}).get("mode")),
        "elapsed_ms": elapsed_ms,
    }


def _run(graph, session_id: str, message: str, run_id: str) -> dict:
    started = time.perf_counter()
    with _session_locks[session_id]:
        state = run_turn(graph, session_id, message, run_id=run_id)
    return chat_response(state, round((time.perf_counter() - started) * 1000))


# ── 대화 ──────────────────────────────────────────────────
@router.post("/chat")
async def chat(body: ChatIn, request: Request):
    session_id = body.session_id or f"ses_{uuid.uuid4().hex[:12]}"
    run_id = f"run_{uuid.uuid4().hex[:12]}"
    return await run_in_threadpool(_run, request.app.state.graph, session_id, body.message, run_id)


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"


@router.post("/chat/stream")
async def chat_stream(body: ChatIn, request: Request):
    """실행 과정을 SSE 로 보낸다: node_*, tool_*, replan, llm_call 이벤트 → 마지막에 result."""
    session_id = body.session_id or f"ses_{uuid.uuid4().hex[:12]}"
    run_id = f"run_{uuid.uuid4().hex[:12]}"
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue()

    def on_event(event: dict) -> None:
        if event.get("run_id") == run_id:
            loop.call_soon_threadsafe(queue.put_nowait, ("event", event))

    unsubscribe = bus.subscribe(on_event)

    async def worker():
        try:
            result = await run_in_threadpool(_run, request.app.state.graph, session_id, body.message, run_id)
            await queue.put(("result", result))
        except Exception:
            await queue.put(("error", {"code": "INTERNAL_ERROR", "message": "처리 중 오류가 발생했습니다."}))
        finally:
            await queue.put(("end", None))

    task = asyncio.create_task(worker())

    async def stream():
        try:
            yield _sse("session", {"session_id": session_id, "run_id": run_id})
            while True:
                kind, data = await queue.get()
                if kind == "end":
                    break
                yield _sse(data["type"], public_event(data)) if kind == "event" else _sse(kind, data)
        finally:
            unsubscribe()
            if not task.done():
                task.cancel()

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# ── 실행 로그 (조회·삭제만, 수정 없음) ───────────────────────
@router.get("/logs")
def list_logs(request: Request, session_id: str | None = None, status: str | None = None, anomalous: bool = False,
              limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0)):
    return request.app.state.log_store.list_runs(session_id=session_id, status=status, anomalous=anomalous,
                                                 limit=limit, offset=offset)


@router.get("/logs/sessions")
def list_log_sessions(request: Request, limit: int = Query(50, ge=1, le=200)):
    return {"items": request.app.state.log_store.list_sessions(limit=limit)}


@router.get("/logs/{run_id}")
def get_log(run_id: str, request: Request):
    run = request.app.state.log_store.get_run(run_id)
    if run is None:
        raise HTTPException(404, "실행 로그를 찾을 수 없습니다.")
    run["events"] = [public_event(e) for e in run["events"]]
    return run


@router.delete("/logs/{run_id}")
def delete_log(run_id: str, request: Request):
    if not request.app.state.log_store.delete_run(run_id):
        raise HTTPException(404, "실행 로그를 찾을 수 없습니다.")
    return {"deleted": run_id}


@router.delete("/logs/sessions/{session_id}")
def delete_log_session(session_id: str, request: Request):
    return {"deleted_runs": request.app.state.log_store.delete_session(session_id)}


# ── 촬영 계획 CRUD (같은 날짜 시간 겹침은 경고) ─────────────────
def _plan_result(plan: dict, overlaps: list[dict]) -> dict:
    warnings = [f"같은 날짜({plan['date']})에 시간이 겹치는 계획이 {len(overlaps)}건 있습니다: "
                + ", ".join(f"{o['title']}({o['start'][11:16]}~{o['end'][11:16]})" for o in overlaps)] if overlaps else []
    return {"plan": plan, "overlaps": overlaps, "warnings": warnings}


@router.get("/plans")
def list_plans(request: Request, date: str | None = None, date_from: str | None = None, date_to: str | None = None):
    return {"items": request.app.state.plan_store.list(date=date, date_from=date_from, date_to=date_to)}


@router.post("/plans", status_code=201)
def create_plan(body: PlanIn, request: Request):
    plan, overlaps = request.app.state.plan_store.create(body.to_store())
    return _plan_result(plan, overlaps)


@router.get("/plans/{plan_id}.ics")
def plan_ics(plan_id: str, request: Request):
    """계획을 iCalendar 파일로 내려준다 — 어느 캘린더 앱에든 가져올 수 있다."""
    from app.plans.ics import plan_to_ics

    plan = request.app.state.plan_store.get(plan_id)
    if plan is None:
        raise HTTPException(404, "계획을 찾을 수 없습니다.")
    return Response(plan_to_ics(plan), media_type="text/calendar; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{plan_id}.ics"'})


@router.get("/plans/{plan_id}")
def get_plan(plan_id: str, request: Request):
    plan = request.app.state.plan_store.get(plan_id)
    if plan is None:
        raise HTTPException(404, "계획을 찾을 수 없습니다.")
    return plan


@router.put("/plans/{plan_id}")
def update_plan(plan_id: str, body: PlanIn, request: Request):
    plan, overlaps = request.app.state.plan_store.update(plan_id, body.to_store())
    if plan is None:
        raise HTTPException(404, "계획을 찾을 수 없습니다.")
    return _plan_result(plan, overlaps)


# ── Google Calendar (F3023) ───────────────────────────────
_CAL_STATUS = {"NOT_FOUND": 404, "INVALID_ARGUMENT": 422, "AUTH_REQUIRED": 409, "NOT_CONFIGURED": 409,
               "AUTH_FAILED": 403, "RATE_LIMITED": 429}


@router.get("/calendar/status")
def calendar_status():
    from app.tools.calendar import connection_status

    return connection_status()


@router.post("/plans/{plan_id}/calendar")
def add_plan_to_calendar(plan_id: str):
    """계획 id 만 Tool 에 넘긴다. Tool 이 저장된 계획을 읽어 일정을 만든다."""
    from app.core import ToolContext, use_context
    from app.events import bus as event_bus
    from app.tools import REGISTRY

    with use_context(ToolContext(session_id="calendar", emit=event_bus.publish)):
        res = REGISTRY["add_to_calendar"].run(plan_id=plan_id)
    if not res["ok"]:
        raise HTTPException(_CAL_STATUS.get(res["error"]["code"], 502), res["error"]["message"])
    return res["data"]


@router.delete("/plans/{plan_id}")
def delete_plan(plan_id: str, request: Request):
    if not request.app.state.plan_store.delete(plan_id):
        raise HTTPException(404, "계획을 찾을 수 없습니다.")
    return {"deleted": plan_id}
