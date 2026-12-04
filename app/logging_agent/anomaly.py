"""이상 징후 판단 (F3020).

1단계 detect_anomalies: 규칙으로만 판정한다 (LLM 없음, 모든 실행에 적용).
2단계 LLMDiagnoser: 이상으로 판정된 실행만 LLM 이 원인을 진단한다 (비용·지연을 이상 건으로 한정).
"""
from __future__ import annotations

import json
import os
from collections import Counter
from typing import Literal, Protocol

from pydantic import BaseModel, Field

MAX_REPLANS = 3
FAILURE_RATE = 0.3
MIN_FAILURES = 2
SLOW_RUN_MS = 30_000

RULES = {
    "REPEATED_CALL": "같은 Tool 을 같은 인자로 캐시 없이 다시 호출",
    "UNPLANNED_CALL": "계획(plan_created)에 없던 Tool 호출",
    "REPLAN_LIMIT": f"재계획 상한({MAX_REPLANS}회) 도달",
    "INEFFECTIVE_REPLAN": "재계획을 했지만 결국 추천을 만들지 못함",
    "HIGH_FAILURE_RATE": f"Tool 실패율 {int(FAILURE_RATE * 100)}% 이상 (실패 {MIN_FAILURES}건 이상)",
    "LLM_FAILURE": "LLM 호출 실패",
    "SLOW_RUN": f"전체 처리 {SLOW_RUN_MS // 1000}초 초과",
    "RUN_NOT_COMPLETED": "실행이 정상 종료되지 않음",
    "REPLAN_AXIS_MISMATCH": "모든 라운드에 남은 실패 원인을 해결할 수 없는 축으로만 재계획",
}

# 재계획 축이 해결할 수 있는 판정 이슈 (app/agent/evaluate.py 의 choose_replan 과 같은 의미)
AXIS_FIXES = {
    "date": {"MOON", "CLOUDY", "NO_FORECAST", "WARNING", "TOO_LATE", "NO_WINDOW", "HAZE", "TIDE", "BUSY"},
    "place": {"TOO_FAR", "CLOUDY", "WARNING", "NO_WINDOW", "HAZE", "NO_ROUTE"},
    "time": {"PREFERRED_TIME", "BUSY"},
}
# 다른 원인의 결과일 뿐이라 축 판단에서 제외하는 이슈
_DERIVED_ISSUES = {"NO_FORECAST", "DATA_MISSING"}


def persistent_issues(events: list[dict]) -> set[str]:
    """모든 라운드의 '실패한' 판정 결과에 남아 있는 이슈 코드. (추천된 결과의 참고 이슈는 실패 원인이 아니다)"""
    results = [r for e in events if e["type"] == "evaluated" for r in e.get("results", []) if r["verdict"] == "fail"]
    if not results:
        return set()
    common = set(results[0]["issues"])
    for r in results[1:]:
        common &= set(r["issues"])
    return common


def _anomaly(code: str, severity: str, detail: str, evidence: dict | None = None) -> dict:
    return {"code": code, "severity": severity, "rule": RULES[code], "detail": detail, "evidence": evidence or {}}


SERIOUS_FOR_REPLAN = {"REPEATED_CALL", "UNPLANNED_CALL", "REPLAN_AXIS_MISMATCH"}  # 메인 Agent 가 재계획을 멈추는 이상


def assess(run: dict, events: list[dict], *, partial: bool = False) -> dict:
    """규칙 판정 결과와 판정 상태.

    status: anomalous(이상 있음) / normal(이상 없음) / undetermined(판정 불가 — 근거 이벤트가 없어 확인하지 못한 규칙이 있음)
    partial: 실행 중 판정 (메인 Agent 가 참조). 끝나야 알 수 있는 규칙(지연·미완료·추천 여부)은 보지 않는다.
    """
    anomalies = detect_anomalies(run, events, partial=partial)
    unchecked = []
    has_activity = any(e["type"] in ("node_finished", "tool_finished", "llm_call") for e in events)
    if not has_activity:
        unchecked.append({"rule": "ALL", "missing": "단계·Tool·LLM 이벤트가 하나도 없음"})
    if not partial and not any(e["type"] == "run_finished" for e in events):
        unchecked.append({"rule": "RUN_NOT_COMPLETED", "missing": "run_finished 이벤트 없음"})
    tool_calls = any(e["type"] == "tool_started" for e in events)
    if tool_calls and not any(e["type"] == "plan_created" for e in events):
        unchecked.append({"rule": "UNPLANNED_CALL", "missing": "plan_created 이벤트 없음 (계획을 남기지 않는 구조)"})
    if run.get("replans") and not any(e["type"] == "evaluated" for e in events):
        unchecked.append({"rule": "REPLAN_AXIS_MISMATCH", "missing": "evaluated 이벤트 없음 (판정 근거를 남기지 않음)"})
    finished = next((e for e in events if e["type"] == "run_finished"), {})
    if not partial and run.get("replans") and finished.get("has_recommendation") is None:
        unchecked.append({"rule": "INEFFECTIVE_REPLAN", "missing": "run_finished.has_recommendation 없음"})
    status = "anomalous" if anomalies else ("undetermined" if unchecked else "normal")
    return {"status": status, "anomalies": anomalies, "unchecked": unchecked}


def detect_anomalies(run: dict, events: list[dict], *, partial: bool = False) -> list[dict]:
    """run: summarize() 결과, events: 그 실행의 전체 이벤트."""
    out: list[dict] = []

    # 반복 호출: 캐시를 거치지 않은 실제 호출만 센다 (캐시 재사용은 정상)
    args_by_step: dict[str, str] = {}
    real_calls: Counter = Counter()
    for e in events:
        if e["type"] == "tool_started":
            args_by_step[e.get("step_id") or ""] = json.dumps(e.get("args", {}), sort_keys=True, ensure_ascii=False)
        elif e["type"] == "tool_finished" and not e.get("cache_hit"):
            real_calls[(e["tool"], args_by_step.get(e.get("step_id") or "", ""))] += 1
    repeated = [(tool, n) for (tool, _), n in real_calls.items() if n > 1]
    if repeated:
        out.append(_anomaly("REPEATED_CALL", "warning",
                            ", ".join(f"{tool} {n}회" for tool, n in repeated),
                            {"calls": [{"tool": t, "count": n} for t, n in repeated]}))

    # 계획에 없던 호출
    planned = {s["id"] for e in events if e["type"] == "plan_created" for s in e.get("steps", [])}
    if planned:
        unplanned = [e for e in events if e["type"] == "tool_started" and e.get("step_id") not in planned]
        if unplanned:
            out.append(_anomaly("UNPLANNED_CALL", "critical", f"{len(unplanned)}건: "
                                + ", ".join(f"{e['tool']}({e.get('step_id')})" for e in unplanned[:5]),
                                {"step_ids": [e.get("step_id") for e in unplanned]}))

    # 재계획
    finished = next((e for e in events if e["type"] == "run_finished"), {})
    replans = run.get("replans") or 0
    if replans >= MAX_REPLANS:
        out.append(_anomaly("REPLAN_LIMIT", "warning", f"재계획 {replans}회",
                            {"axes": [r["axis"] for r in run["summary"].get("replans", [])]}))
    if replans and finished and finished.get("has_recommendation") is False:
        axes = [r["axis"] for r in run["summary"].get("replans", [])]
        out.append(_anomaly("INEFFECTIVE_REPLAN", "critical",
                            f"재계획 {replans}회({', '.join(axes)}) 후에도 추천 없음", {"axes": axes}))

    # 실패율
    calls, failures = run.get("tool_calls") or 0, run.get("tool_failures") or 0
    if failures >= MIN_FAILURES and calls and failures / calls >= FAILURE_RATE:
        out.append(_anomaly("HIGH_FAILURE_RATE", "warning", f"{failures}/{calls} 실패 ({failures / calls:.0%})",
                            {"error_codes": run["summary"].get("error_codes", {})}))

    llm_failures = run["summary"].get("llm", {}).get("failures", 0)
    if llm_failures:
        out.append(_anomaly("LLM_FAILURE", "warning", f"LLM 호출 실패 {llm_failures}건",
                            {"by_purpose": run["summary"]["llm"].get("by_purpose", {})}))

    if not partial and (run.get("elapsed_ms") or 0) > SLOW_RUN_MS:
        out.append(_anomaly("SLOW_RUN", "info", f"{run['elapsed_ms'] / 1000:.1f}초",
                            {"node_elapsed_ms": run["summary"].get("node_elapsed_ms", {})}))

    # 재계획 축이 실패 원인과 맞지 않음 (예: 거리 초과인데 날짜만 바꿈)
    axes = {r["axis"] for r in run["summary"].get("replans", [])}
    if axes and finished.get("has_recommendation") is not True:  # 결국 추천했다면 재계획이 통한 것
        unfixable = sorted(code for code in persistent_issues(events) - _DERIVED_ISSUES
                           if not any(code in AXIS_FIXES.get(a, set()) for a in axes))
        if unfixable:
            out.append(_anomaly("REPLAN_AXIS_MISMATCH", "critical",
                                f"{', '.join(unfixable)} 이(가) 모든 라운드에 남아 있는데 {', '.join(sorted(axes))} 축으로만 "
                                f"재계획 ({', '.join(sorted(axes))} 축은 {', '.join(unfixable)} 을(를) 해결할 수 없음)",
                                {"persistent_issues": unfixable, "axes": sorted(axes)}))

    if not partial and run.get("status") == "failed":
        out.append(_anomaly("RUN_NOT_COMPLETED", "critical", f"상태 {run['status']}"))
    return out


# ── LLM 진단 (이상 건만) ───────────────────────────────────
class Diagnosis(BaseModel):
    """이상 징후의 원인 진단. 주어진 로그에 근거한 내용만 쓴다."""

    cause: str = Field(..., description="가장 가능성 높은 원인 한두 문장")
    evidence: list[str] = Field(..., description="원인을 뒷받침하는 로그 근거 (이벤트·수치 인용)")
    suggestion: str = Field(..., description="재발을 막기 위한 구체적인 개선안 (코드·규칙·설정 수준)")
    confidence: Literal["low", "medium", "high"] = Field(..., description="로그만으로 확신할 수 있는 정도")


class Diagnoser(Protocol):
    def __call__(self, run: dict, anomalies: list[dict], events: list[dict]) -> Diagnosis: ...


def event_digest(events: list[dict], limit: int = 120) -> list[str]:
    """LLM 에 넘길 이벤트 요약 (한 줄씩, 긴 실행은 앞뒤 위주로 자른다)."""
    lines = []
    for e in events:
        t = e["type"]
        if t in ("node_started",):
            continue
        parts = [t]
        for k in ("node", "tool", "step_id", "error_code", "axis", "reason", "purpose", "status", "has_recommendation"):
            if e.get(k) not in (None, ""):
                parts.append(f"{k}={e[k]}")
        if t == "tool_finished":
            parts.append(f"ok={e.get('ok')} cache={e.get('cache_hit')} {e.get('elapsed_ms')}ms")
        if t == "evaluated":
            parts.append("results=" + "; ".join(f"{r['spot']} {r['date']} {r['verdict']} {'/'.join(r['issues']) or '-'}"
                                                for r in e.get("results", [])))
        if t == "plan_created":
            parts.append(f"steps={len(e.get('steps', []))}")
        lines.append(" ".join(str(p) for p in parts))
    if len(lines) > limit:
        lines = lines[: limit // 2] + [f"... ({len(lines) - limit}줄 생략) ..."] + lines[-limit // 2:]
    return lines


DIAGNOSE_SYSTEM = """너는 Agent 실행 로그를 분석하는 진단가다. 규칙 기반 탐지기가 이 실행을 '이상'으로 판정했다.
재계획 축이 해결할 수 있는 이슈: date → MOON·CLOUDY·NO_FORECAST·WARNING·TOO_LATE / place → TOO_FAR·CLOUDY·WARNING / time → PREFERRED_TIME.
evaluated 이벤트에서 모든 라운드에 계속 남는 이슈(persistent_issues)가 있으면, 그 이슈와 선택된 축이 맞는지부터 검토한다.
주어진 요약·이상 목록·이벤트만 근거로 원인을 진단한다. 로그에 없는 사실을 지어내지 않는다.
Agent 구조: analyze(LLM) → plan(코드) → execute(Tool) → judge(코드, 재계획 축 time/place/date 결정, 최대 3회) → respond(LLM).
판정 이슈 코드: MOON(달빛), CLOUDY(날씨), NO_FORECAST(예보 없음), TOO_FAR(이동시간 초과), TOO_LATE, WARNING(특보), DATA_MISSING.
개선안은 '어느 노드/규칙을 어떻게 바꿀지' 수준으로 구체적으로 쓴다. 한국어로 쓴다."""


class LLMDiagnoser:
    def __call__(self, run: dict, anomalies: list[dict], events: list[dict]) -> Diagnosis:
        from app.agent.llm import _chat_model

        # 이상 건에만 쓰므로 더 정확한 모델을 쓸 수 있다 (OPENAI_DIAGNOSE_MODEL, 기본은 OPENAI_MODEL)
        model = _chat_model(os.getenv("OPENAI_DIAGNOSE_MODEL") or None).with_structured_output(
            Diagnosis, method="function_calling")
        brief = {k: run.get(k) for k in ("status", "final_kind", "user_message", "elapsed_ms", "tool_calls",
                                          "tool_failures", "cache_hits", "llm_calls", "replans")}
        brief["summary"] = {k: run["summary"].get(k) for k in ("node_sequence", "per_tool", "error_codes", "replans")}
        payload = {"run": brief, "anomalies": anomalies, "persistent_issues": sorted(persistent_issues(events)),
                   "events": event_digest(events)}
        return model.invoke([("system", DIAGNOSE_SYSTEM), ("user", json.dumps(payload, ensure_ascii=False, default=str))])
