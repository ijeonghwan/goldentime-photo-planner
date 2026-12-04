"""로깅 Agent (F3012 이벤트 구독, F3013 저장). LLM 을 쓰지 않는다.

이벤트 버스를 구독해 실행(run) 단위로 이벤트를 모으고, run_finished 를 받으면 규칙으로 요약해 한 번에 저장한다.
- 메인 Agent 를 느리게 하지 않도록 실행 중에는 메모리에만 쌓는다.
- 저장이 실패해도 메인 Agent 에 예외를 전파하지 않는다 (NF3003).
- 저장 전에 모든 이벤트에서 키를 가린다 (NF3002).
"""
from __future__ import annotations

import json
import sys
import threading
from collections import Counter
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime

from app.config import KST, mask
from app.events import EventBus, bus as default_bus
from app.logging_agent import monitor
from app.logging_agent.anomaly import Diagnoser, assess
from app.logging_agent.store import LogStore

MAX_EVENTS_PER_RUN = 3000
# 응답 토큰 조각은 화면 표시용이다. 최종 답은 run_finished 에 있으므로 저장하지 않는다
SKIP_EVENT_TYPES = {"answer_delta"}


def _masked(event: dict) -> dict:
    return json.loads(mask(json.dumps(event, ensure_ascii=False, default=str)))


def summarize(events: list[dict]) -> dict:
    """이벤트 목록 → 실행 요약 (규칙 기반)."""
    started = next((e for e in events if e["type"] == "run_started"), {})
    finished = next((e for e in events if e["type"] == "run_finished"), {})
    tools = [e for e in events if e["type"] == "tool_finished"]
    llm = [e for e in events if e["type"] == "llm_call"]
    replans = [e for e in events if e["type"] == "replan"]
    failures = [{"tool": e["tool"], "step_id": e.get("step_id"), "code": e.get("error_code")} for e in tools if not e["ok"]]

    final_kind = finished.get("final_kind")
    if not finished:
        status = "incomplete"
    elif finished.get("status") == "failed":
        status = "failed"
    elif final_kind == "clarify":
        status = "needs_input"
    elif final_kind in ("error", "unsupported"):
        status = final_kind
    else:
        status = "completed_with_failures" if failures else "completed"

    per_tool: dict[str, dict] = {}
    for e in tools:
        t = per_tool.setdefault(e["tool"], {"calls": 0, "failures": 0, "cache_hits": 0, "elapsed_ms": 0})
        t["calls"] += 1
        t["failures"] += 0 if e["ok"] else 1
        t["cache_hits"] += 1 if e.get("cache_hit") else 0
        t["elapsed_ms"] += e.get("elapsed_ms") or 0

    node_times: dict[str, int] = Counter()
    for e in events:
        if e["type"] == "node_finished":
            node_times[e["node"]] += e.get("elapsed_ms") or 0

    return {
        "run_id": started.get("run_id") or finished.get("run_id"),
        "session_id": started.get("session_id") or finished.get("session_id"),
        "started_at": started.get("ts"),
        "finished_at": finished.get("ts"),
        "elapsed_ms": finished.get("elapsed_ms"),
        "status": status,
        "final_kind": final_kind,
        "user_message": started.get("user_message"),
        "answer_preview": (finished.get("answer") or "")[:300],
        "tool_calls": len(tools),
        "tool_failures": len(failures),
        "cache_hits": sum(1 for e in tools if e.get("cache_hit")),
        "llm_calls": len(llm),
        "replans": len(replans),
        "summary": {
            "architecture": started.get("architecture", "planner_worker"),  # F3021 비교용
            "iterations": finished.get("iterations"),
            "node_sequence": [e["node"] for e in events if e["type"] == "node_started"],
            "node_elapsed_ms": dict(node_times),
            "per_tool": per_tool,
            "failures": failures,
            "error_codes": dict(Counter(f["code"] for f in failures)),
            "llm": {"calls": len(llm), "failures": sum(1 for e in llm if not e["ok"]),
                    "by_purpose": dict(Counter(e["purpose"] for e in llm)),
                    "elapsed_ms": sum(e.get("elapsed_ms") or 0 for e in llm)},
            "replans": [{"round": e["round"], "axis": e["axis"], "reason": e["reason"]} for e in replans],
            "llm_decisions": [{"node": e.get("node"), "intent": e.get("intent"), "reason": e.get("reason"),
                               "overridden_by_rule": e.get("overridden_by_rule")}
                              for e in events if e["type"] == "llm_decision"],
            "replan_limit_reached": any(e["type"] == "replan_limit" for e in events),
            "event_count": len(events),
        },
    }


class LoggingAgent:
    def __init__(self, store: LogStore, event_bus: EventBus = default_bus, diagnoser: Diagnoser | None = None):
        """diagnoser: 이상 징후가 있는 실행만 진단하는 LLM (없으면 규칙 탐지만 한다)."""
        self.store = store
        self.bus = event_bus
        self.diagnoser = diagnoser
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="diagnoser")
        self._pending: list[Future] = []
        self._buffers: dict[str, list[dict]] = {}
        self._lock = threading.Lock()
        self._unsubscribe = None
        self.last_error: str | None = None

    def start(self) -> "LoggingAgent":
        if self._unsubscribe is None:
            self._unsubscribe = self.bus.subscribe(self.on_event)
            monitor.set_monitor(self)  # 메인 Agent 가 실행 중 판정을 참조할 수 있게 등록 (F3020)
        return self

    def assess_live(self, run_id: str) -> dict:
        """실행 중인 run 의 지금까지 이벤트로 규칙 판정 (LLM 없음). 메인 Agent 가 재계획 전에 참조한다."""
        with self._lock:
            events = list(self._buffers.get(run_id, []))
        if not events:
            return {"status": "undetermined", "anomalies": [], "unchecked": [{"rule": "ALL", "missing": "이벤트 없음"}]}
        return assess(summarize(events), events, partial=True)

    def stop(self) -> None:
        if self._unsubscribe:
            self._unsubscribe()
            self._unsubscribe = None
        monitor.clear_monitor(self)
        self._executor.shutdown(wait=True, cancel_futures=True)  # 진행 중인 진단은 마치고, 대기 중인 것은 취소

    def on_event(self, event: dict) -> None:
        run_id = event.get("run_id")
        if not run_id or event.get("type") in SKIP_EVENT_TYPES:  # 실행 밖에서 직접 호출한 Tool 이벤트 등은 저장하지 않는다
            return
        with self._lock:
            buf = self._buffers.setdefault(run_id, [])
            buf.append(_masked(event))
            done = event.get("type") == "run_finished" or len(buf) >= MAX_EVENTS_PER_RUN
            events = self._buffers.pop(run_id) if done else None
        if events is not None:
            self._flush(events)

    def _flush(self, events: list[dict]) -> None:
        try:
            run = summarize(events)
            if not run["run_id"]:
                run["run_id"] = events[0].get("run_id")
                run["session_id"] = events[0].get("session_id")
            verdict = assess(run, events)  # 규칙 기반 (LLM 없음)
            run["anomalies"], run["anomaly_status"] = verdict["anomalies"], verdict["status"]
            run["summary"]["anomaly_unchecked"] = verdict["unchecked"]
            self.store.save_run(run, events)
            self.last_error = None
        except Exception as e:  # 로그 저장 실패가 메인 Agent 를 멈추면 안 된다
            self.last_error = f"{type(e).__name__}: {e}"
            print(f"[logging-agent] 저장 실패: {mask(self.last_error)}", file=sys.stderr)
            return
        if run["anomalies"] and self.diagnoser:  # 이상 건만, 응답을 늦추지 않도록 백그라운드에서 진단
            self._pending.append(self._executor.submit(self._diagnose, run, events))

    def _diagnose(self, run: dict, events: list[dict]) -> None:
        now = datetime.now(KST).isoformat(timespec="seconds")
        try:
            diagnosis = self.diagnoser(run, run["anomalies"], events)
            self.store.save_diagnosis(run["run_id"], "ok", json.loads(mask(diagnosis.model_dump_json())), now)
        except Exception as e:
            self.store.save_diagnosis(run["run_id"], "failed", {"error": type(e).__name__}, now)

    def wait_for_diagnoses(self, timeout: float = 60) -> None:
        """테스트·종료 시 진행 중인 진단을 기다린다."""
        for f in list(self._pending):
            f.result(timeout=timeout)
        self._pending.clear()
