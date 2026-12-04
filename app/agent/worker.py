"""Worker (F3021): Planner 가 준 작업 목록을 실행하고 정해진 형식의 결과를 돌려준다.

규칙으로 처리하는 것 (LLM 0회)
- 선행 결과가 준비된 작업끼리 병렬 실행, `$ref` 로 앞 작업의 출력을 입력에 연결
- 치명적 실패(인증·설정)와 필수 인자 누락(입력 검증 실패)은 그대로 실패로 보고
- 고칠 수 없는 실패(촬영지 근처 조석 예보지점 없음 등)는 Planner 에 '변경 요청'을 올림

LLM 을 부르는 경우 (규칙으로 판단 불가)
- Tool 이 '결과 없음(NO_RESULT)' 으로 실패했고, 그 Tool 에 고칠 수 있는 인자가 있을 때만
  → LLM 이 고칠 수 있는 인자만 새 값으로 제안 (오타·띄어쓰기·공식 명칭·표현 정규화) → 같은 Tool 을 1회 다시 호출
  → 고정 인자는 코드가 원래 값으로 되돌린다 (LLM 이 바꿔도 반영되지 않음)
"""
from __future__ import annotations

import json
from typing import Protocol

from pydantic import BaseModel, Field

FATAL = {"AUTH_FAILED", "NOT_CONFIGURED", "SERVICE_NOT_FOUND", "AUTH_REQUIRED"}
# Tool 별로 Worker 가 고칠 수 있는 인자. 나머지는 모두 고정 인자 (사용자 제약·앞 작업의 결과)
REPAIRABLE = {
    "geocode_place": ["query"],       # '안반대기' → '안반데기'
    "resolve_date": ["expression"],   # '담주 토욜' → '다음 주 토요일'
}
# 고칠 수 없는 실패 → Planner 에 이 후보를 빼 달라고 요청
DROP_SPOT_ON = {("get_tide_extremes", "NO_STATION"), ("get_travel_time", "NO_RESULT")}


class RepairProposal(BaseModel):
    """Tool 이 결과 없음으로 실패했을 때, 고칠 수 있는 인자만 새 값으로 제안한다."""

    can_fix: bool = Field(..., description="오타·띄어쓰기·공식 명칭·표현 정규화로 고칠 수 있으면 true. 사용자의 의도를 바꿔야 하면 false")
    new_values: dict[str, str] = Field(default_factory=dict, description="고칠 인자 이름 → 새 값 (editable 에 있는 인자만)")
    reason: str = Field(..., description="왜 그렇게 고쳤는지(또는 왜 못 고치는지) 한 문장")


class Repairer(Protocol):
    def __call__(self, *, tool: str, description: str, args: dict, error: dict, editable: list[str]) -> RepairProposal: ...


REPAIR_SYSTEM = """너는 Agent 의 Worker 다. Tool 호출이 '결과 없음'으로 실패했다.
editable 에 있는 인자만 고쳐서 다시 시도할 값을 제안한다.
- 고쳐도 되는 것: 오타, 띄어쓰기, 공식 명칭(예: '안반대기' → '안반데기'), 날짜 표현 정규화(예: '담주 토욜' → '다음 주 토요일')
- 하면 안 되는 것: 사용자가 말한 장소·날짜를 다른 것으로 바꾸기, editable 에 없는 인자 바꾸기
- 확신이 없으면 can_fix=false."""


class LLMRepairer:
    def __call__(self, *, tool: str, description: str, args: dict, error: dict, editable: list[str]) -> RepairProposal:
        from app.agent.llm import _chat_model

        model = _chat_model().with_structured_output(RepairProposal, method="function_calling")
        payload = {"tool": tool, "tool_description": description, "args": args, "error": error, "editable": editable}
        return model.invoke([("system", REPAIR_SYSTEM), ("user", json.dumps(payload, ensure_ascii=False, default=str))])


def spot_of(step_id: str) -> str | None:
    """'tide:jebudo@2026-11-21' / 'travel:kakao-123' → spot_id."""
    if ":" not in step_id:
        return None
    rest = step_id.split(":", 1)[1]
    return rest.split("@", 1)[0]


def classify_failure(tool: str, result: dict, repairer_available: bool) -> str:
    """실패를 어떻게 다룰지 규칙으로 정한다: fatal / invalid / repair / drop_spot / report."""
    code = result["error"]["code"]
    if code in FATAL:
        return "fatal"
    if code == "INVALID_ARGUMENT":
        return "invalid"  # 필수 인자 누락·형식 오류 — LLM 으로 고치지 않는다
    if code == "NO_RESULT" and tool in REPAIRABLE and repairer_available:
        return "repair"
    if (tool, code) in DROP_SPOT_ON:
        return "drop_spot"
    return "report"


def weak_match(tool: str, args: dict, result: dict) -> str | None:
    """성공했지만 사용자가 말한 곳이 아닐 수 있는 결과를 규칙으로 찾는다 (LLM 없음).

    실측: '안반대기'(오타) → 카카오가 원주시 계곡 '안반대기골' 1건을 돌려줘 엉뚱한 곳을 추천했다.
    기준: 이름이 검색어와 정확히 같은 결과가 없고, 결과가 2건 이하. ('안반데기' 는 15건이라 해당 없음)
    """
    if tool != "geocode_place" or not result.get("ok"):
        return None
    data = result["data"]
    query = args.get("query", "").replace(" ", "")
    if any(p["name"].replace(" ", "") == query for p in data["places"]):
        return None
    if (data.get("total_count") or len(data["places"])) > 2:
        return None
    top = data["places"][0]
    return f"'{args.get('query')}' 검색 결과가 '{top['name']}'({top['address']}) {data.get('total_count') or 1}건뿐입니다."


def apply_repair(args: dict, proposal: RepairProposal, editable: list[str]) -> dict | None:
    """고칠 수 있는 인자만 반영한다. 고정 인자는 원래 값 그대로. 바뀐 게 없으면 None."""
    new_args = dict(args)
    changed = False
    for key, value in proposal.new_values.items():
        if key in editable and isinstance(value, str) and value.strip() and value != args.get(key):
            new_args[key] = value.strip()
            changed = True
    return new_args if changed else None
