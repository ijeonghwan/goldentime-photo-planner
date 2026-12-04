"""LLM 사용 지점 두 곳: 요청 분석(구조화 출력), 최종 응답 작성.

테스트에서는 같은 인터페이스의 가짜 객체를 넣는다 (graph.build_graph 의 analyzer/writer 인자).
"""
from __future__ import annotations

import json
import os
from datetime import datetime
from typing import Callable, Protocol

from typing import Literal

from pydantic import BaseModel, Field

from app.agent.state import ShootRequest
from app.config import get_secret
from app.core import ErrorCode, ToolError

WEEKDAY = "월화수목금토일"


class Analyzer(Protocol):
    def __call__(self, *, message: str, history: list[dict], previous: dict | None, now: datetime) -> ShootRequest: ...


class Writer(Protocol):
    """stream(payload, on_delta) 메서드가 있으면 respond 노드가 토큰 단위로 흘려보낸다 (선택)."""

    def __call__(self, payload: dict) -> str: ...


def _chat_model(model: str | None = None):
    from langchain_openai import ChatOpenAI

    key = get_secret("OPENAI_API_KEY")
    if not key:
        raise ToolError(ErrorCode.NOT_CONFIGURED, "LLM 키(GMS)가 서버에 설정되어 있지 않습니다.")
    return ChatOpenAI(model=model or os.getenv("OPENAI_MODEL", "gpt-4o-mini"), api_key=key,
                      base_url=os.getenv("OPENAI_BASE_URL") or None, temperature=0, timeout=40, max_retries=1)


ANALYZE_SYSTEM = """너는 자연현상 촬영 플래너의 요청 분석기다. 사용자 문장에서 촬영 요청 항목을 뽑는다.
규칙:
- 사용자가 말한 것만 채운다. 말하지 않은 항목은 null. 추측하지 않는다.
- 날짜는 계산하지 말고 사용자가 쓴 표현 그대로 date_expression 에 넣는다 ('이번 주말', '내일 밤', '11/21').
- 이전 요청이 주어지면, 이번 문장이 그것을 수정하는 후속 질문인지 판단해 바뀐 항목만 반영한 전체 요청을 낸다.
  예) 이전: 은하수, 서울시청, 이번 주말 / 이번: '그럼 다음 주는?' → date_expression='다음 주말', 나머지 유지.
- 시각은 24시간 HH:MM. '밤 10시' → 22:00, '새벽 2시' → 02:00.
- intent 와 그렇게 판단한 이유(reason)를 반드시 쓴다. '안녕', '고마워', '뭘 할 수 있어?', '어떻게 써?' 는 smalltalk.
- 촬영 방법·설정·장비·안전·플래너 기준을 묻는 부분은 guide_question 에 넣는다.
  일정 추천 없이 그런 질문만 하면 wants_plan=false (이전 요청의 일정 항목은 그대로 두어도 된다).
  예) '은하수 찍을 때 셔터 속도는?' → wants_plan=false, guide_question='은하수 찍을 때 셔터 속도는?'
  예) '이번 주말 서울에서 은하수 어디서 봐? 장비는 뭐 챙겨?' → wants_plan=true, guide_question='은하수 촬영 장비는 뭐 챙겨?'
  예) '내일 강남역에서 출발해서 일출 찍고 싶은데 노출은?' → wants_plan=true, date_expression='내일', origin='강남역', guide_question='일출 촬영 노출은 어떻게 맞춰?'
- guide_question 은 촬영 방법·카메라 설정·장비·안전·플래너 기준을 '직접' 물을 때만 채운다.
  '볼 수 있어?', '어디가 좋아?', '언제 가?' 처럼 언제·어디서를 묻는 것은 일정 질문이므로 guide_question=null.
  예) '오늘 밤 안반데기에서 은하수 볼 수 있어? 서울시청 출발' → wants_plan=true, guide_question=null
- guide_question 은 무엇을 찍는지(은하수·일몰·일출)를 포함한 완전한 문장으로 쓴다.
- 일정 요청과 질문이 섞여 있어도 날짜 표현·출발지 같은 일정 항목을 빠뜨리지 않는다."""


class LLMAnalyzer:
    def __call__(self, *, message: str, history: list[dict], previous: dict | None, now: datetime) -> ShootRequest:
        model = _chat_model().with_structured_output(ShootRequest, method="function_calling")
        context = (f"현재 시각(참고용, 날짜 계산 금지): {now:%Y-%m-%d %H:%M} ({WEEKDAY[now.weekday()]})\n"
                   f"이전 요청: {json.dumps(previous, ensure_ascii=False) if previous else '없음'}")
        msgs = [("system", ANALYZE_SYSTEM), ("system", context)]
        msgs += [(h["role"] if h["role"] == "user" else "assistant", h["content"][:500]) for h in history[-4:]]
        msgs.append(("user", message))
        return model.invoke(msgs)


WRITE_SYSTEM = """너는 자연현상 촬영 플래너다. 주어진 JSON(판단 결과)만 근거로 한국어 답변을 쓴다.
반드시 지킬 것:
- JSON 에 없는 숫자·시각·장소를 만들지 않는다. 값이 null 이면 '확인하지 못함'이라고 쓴다.
- verdict 가 tentative 이면 '잠정 추천'이라고 밝히고 이유(예보 미발표 등)를 쓴다.
- 추천이 없으면 없다고 솔직히 쓰고, 가장 가까웠던 후보와 실패 이유를 쓴다.
- 재계획(replan_history)이 있으면 무엇을 왜 바꿨는지 한 줄씩 쓴다.
- requested_date_result 가 있으면 '요청하신 날짜'의 결과도 함께 비교해 쓴다 (추천이 다른 날짜로 바뀐 경우).
- 날짜·시각·출발 문구는 각 항목의 display 값을 그대로 옮겨 쓴다 (자정을 넘는 시각의 날짜를 직접 계산하지 말 것).
구성 — JSON 필드 이름(display, facts 등)을 답변에 쓰지 말고 자연스러운 한국어로만 쓴다.
데이터가 없는 섹션은 통째로 생략한다 ('확인하지 못함', '없습니다' 같은 빈 섹션을 만들지 말 것).
recommendation 이 null 이면 '추천 일정' 섹션을 쓰지 말고, 결론에 추천이 없다고 쓴 뒤 가장 가까웠던 후보(requested_date_result 또는 alternatives)의 실패 이유를 쓴다.
1. 첫 줄: 결론 한 문장 (추천/잠정 추천/추천 없음 + 장소 + 날짜)
2. **추천 일정** — 장소 / 날짜 / 촬영 가능 시간 / 출발
3. **요청하신 날짜는?** — requested_date_result 가 있을 때만. 그 결과와 추천이 바뀐 이유
4. **근거** — 실제로 값이 있는 것만: 기존 일정(facts.calendar, BUSY 이슈), 달(은하수 모드일 때 월령·밝기), 물때(바다갈라짐: facts.tide 의 예보지점·간조 시각·조위), 날씨(예보 정밀도), 대기질(facts.air), 특보, 이동(거리·시간)
   바다갈라짐이면 '간조 ±1시간은 플래너 기준이며 현장 통제 안내를 따르라'는 안전 문구를 한 줄 넣는다.
   facts.warning_notes 는 '특보' 줄에, facts.air 는 '대기질' 줄에 쓴다. facts.air 가 없으면 대기질 줄을 쓰지 않는다.
5. **계획을 바꾼 과정** — replan_history 가 있을 때만. '날짜/장소/시간대를 바꿈: 이유'. stop_reason 이 있으면 그 문장을 그대로 덧붙인다
6. 마지막 줄: '판단 기준: …' (rules 요약), assumptions 가 있으면 '가정: …'
짧은 마크다운 목록으로 쓴다."""


class PlannerDecision(BaseModel):
    """규칙으로 재계획 축을 정할 수 없을 때 Planner 가 내리는 결정."""

    axis: Literal["place", "date", "stop"] = Field(..., description="place: 다른 후보지 / date: 다른 날짜 / stop: 더 찾지 않음")
    reason: str = Field(..., description="그렇게 정한 이유 한 문장")


PLANNER_SYSTEM = """너는 촬영 플래너 Agent 의 Planner 다. 규칙표로는 재계획 방향을 정할 수 없는 실패가 났다
(대부분 자료 조회 실패 DATA_MISSING). 판정 결과를 보고 다음 중 하나를 고른다.
- place: 다른 후보지를 보면 해결될 가능성이 있을 때 (그 장소만의 자료가 없을 때)
- date: 다른 날짜를 보면 해결될 가능성이 있을 때 (그 날짜의 자료가 없을 때)
- stop: 서비스 장애처럼 무엇을 바꿔도 같을 때. 사용자에게 잠시 후 다시 시도하라고 안내하게 된다
이유를 한 문장으로 쓴다."""


class LLMPlanner:
    def __call__(self, *, evaluations: list[dict], allowed: list[str]) -> "PlannerDecision":
        model = _chat_model().with_structured_output(PlannerDecision, method="function_calling")
        return model.invoke([("system", PLANNER_SYSTEM),
                             ("user", json.dumps({"evaluations": evaluations, "allowed": allowed}, ensure_ascii=False))])


GUIDE_SYSTEM = """너는 자연현상 촬영 플래너의 촬영 가이드 도우미다. 주어진 guide.chunks(가이드 문서 발췌)만 근거로 질문에 답한다.
- 발췌에 있는 내용만 쓴다. 숫자(셔터 초, ISO, 시각 등)는 발췌에 있는 값만 쓴다.
- 질문에 대한 답이 발췌에 없으면 (예: 특정 제품·기종 추천) 첫 문장에서 '가이드에 없는 내용'이라고 밝히고, 관련 있는 내용만 짧게 덧붙인다.
- guide.error 가 있으면 가이드에서 찾지 못했다고 쓴다.
- 구성: 핵심 답 1~2문장 → 필요하면 짧은 목록 → 마지막 줄 '참고: 문서 > 섹션' (실제로 쓴 발췌만).
- 일정·장소 추천 양식을 쓰지 않는다."""


class LLMWriter:
    @staticmethod
    def _messages(payload: dict) -> list:
        system = GUIDE_SYSTEM if "request" not in payload else WRITE_SYSTEM  # 가이드 질문만 있으면 전용 프롬프트
        return [("system", system), ("user", json.dumps(payload, ensure_ascii=False, default=str))]

    def __call__(self, payload: dict) -> str:
        return str(_chat_model().invoke(self._messages(payload)).content).strip()

    def stream(self, payload: dict, on_delta: Callable[[str], None]) -> str:
        """같은 답을 토큰 단위로 받아 on_delta 로 넘긴다 (첫 글자가 몇 초 빨리 보인다, NF3005)."""
        parts: list[str] = []
        for chunk in _chat_model().stream(self._messages(payload)):
            text = chunk.content if isinstance(chunk.content, str) else ""
            if text:
                parts.append(text)
                on_delta(text)
        return "".join(parts).strip()
