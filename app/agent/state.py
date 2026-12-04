"""Agent 상태와 요청 스키마."""
from __future__ import annotations

import operator
from typing import Annotated, Any, Literal, TypedDict

from pydantic import BaseModel, Field

Mode = Literal["milkyway", "sunset", "sunrise", "sea_parting"]
MODE_LABEL = {"milkyway": "은하수·별", "sunset": "일몰 골든아워", "sunrise": "일출 골든아워", "sea_parting": "바다갈라짐"}


class ShootRequest(BaseModel):
    """분석 노드(LLM)가 사용자 문장에서 뽑아내는 촬영 요청. 값을 추측하지 말고 말한 것만 채운다."""

    intent: Literal["plan", "guide", "smalltalk"] = Field(
        "plan", description="plan: 촬영 일정(언제·어디) 요청 / guide: 촬영 방법·설정·장비·안전 질문만 / "
                            "smalltalk: 인사·감사·이 서비스 사용법 등 Tool 이 필요 없는 대화")
    reason: str | None = Field(None, description="이 문장을 그 intent 로 분류하고 항목을 그렇게 뽑은 이유 한 문장")

    mode: Mode | None = Field(None, description="촬영 종류. 은하수·별=milkyway, 일몰·노을=sunset, 일출·해돋이=sunrise, 바다갈라짐=sea_parting")
    origin: str | None = Field(None, description="출발지 이름 그대로 (예: '서울시청', '강남역'). 말하지 않았으면 null")
    spot: str | None = Field(None, description="사용자가 직접 지정한 촬영지 이름. 추천을 원하면 null")
    date_expression: str | None = Field(None, description="날짜 표현을 사용자가 말한 그대로 (예: '이번 주말', '내일', '11/21'). 날짜로 계산하지 말 것")
    depart_time: str | None = Field(None, description="출발 시각 HH:MM (24시간). 말하지 않았으면 null")
    max_travel_min: int | None = Field(None, description="최대 이동시간(분). '2시간 이내' → 120. 말하지 않았으면 null")
    preferred_start: str | None = Field(None, description="원하는 촬영 시간대 시작 HH:MM (예: '밤 10시부터' → 22:00)")
    preferred_end: str | None = Field(None, description="원하는 촬영 시간대 끝 HH:MM")
    wants_plan: bool = Field(True, description="이번 문장이 촬영 일정(언제·어디) 추천을 원하면 true. "
                                               "촬영 방법·설정·장비·안전만 묻는다면 false")
    guide_question: str | None = Field(None, description="촬영 방법·설정(셔터·ISO·초점 등)·장비·안전·플래너 기준에 대한 "
                                                         "질문이 있으면 그 질문 그대로. 없으면 null")


class AgentState(TypedDict, total=False):
    # 대화 단위로 유지 (체크포인터에 저장되는 메모리)
    session_id: str
    history: Annotated[list[dict], operator.add]   # [{"role": "user"|"assistant", "content": str}]
    request: dict | None                           # 직전까지 누적된 ShootRequest (턴 전용 항목 제외)
    turn: dict                                     # 이번 턴의 ShootRequest 전체 (guide_question, wants_plan 포함)

    # 턴 단위 (analyze 노드에서 초기화)
    run_id: str
    user_message: str
    now: str
    phase: Literal["context", "evaluate", "guide"] | None
    context: dict                                  # dates, origin, spots, assumptions
    round: dict                                    # 이번 평가 라운드의 dates, spots, use_preferred
    plan: list[dict]                               # 이번 라운드의 실행 계획
    results: dict[str, Any]                        # step_id → Tool 결과 (라운드를 넘어 누적)
    trace: list[dict]                              # 실행된 step 기록 (시각화용)
    evaluations: list[dict]
    tried: dict                                    # spot_ids, dates, axes
    replan_count: int
    replan_history: list[dict]
    next_axis: str | None
    stop_reason: str | None                        # 재계획을 멈춘 이유 (상한·로깅 Agent 이상 판정)
    change_requests: list[dict]                    # Worker → Planner 변경 요청 (F3021)
    final_kind: Literal["answer", "clarify", "unsupported", "error"] | None
    final_payload: dict
    answer: str
