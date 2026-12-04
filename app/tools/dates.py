"""T1 resolve_date — 날짜 표현을 실제 날짜로 바꾼다. LLM 이 아니라 규칙 기반 코드로 계산한다.

배경: API 점검에서 gpt-4o-mini 가 '오늘' 날짜를 2023-10-04 로 지어냈다 (F3008).
기준 시각은 LLM 이 넘기지 않고 실행 컨텍스트(서버 시각)에서 가져온다.
"""
from __future__ import annotations

import re
from datetime import date, timedelta

from pydantic import Field

from app.config import KST
from app.core import ErrorCode, ToolError, current_context
from app.tools.base import tool
from app.tools.schemas import ToolArgs

MAX_DAYS_AHEAD = 365
WEEKDAYS = {"월": 0, "화": 1, "수": 2, "목": 3, "금": 4, "토": 5, "일": 6}
RELATIVE_DAYS = {"오늘": 0, "금일": 0, "당일": 0, "내일": 1, "명일": 1, "모레": 2, "내일모레": 2, "글피": 3}
TIME_HINTS = ("새벽", "아침", "오전", "낮", "오후", "저녁", "밤", "자정")


class ResolveDateArgs(ToolArgs):
    expression: str = Field(..., min_length=1, max_length=40,
                            description="사용자가 말한 날짜 표현 그대로. 예: '이번 주말', '내일 밤', '토요일', '11/21', '3일 뒤'")


def _week_start(d: date, weeks: int = 0) -> date:
    return d - timedelta(days=d.weekday()) + timedelta(weeks=weeks)


def _week_offset(text: str) -> int | None:
    if re.search(r"다다음\s*주", text):
        return 2
    if re.search(r"(다음|담)\s*주", text):
        return 1
    if re.search(r"(이번|금)\s*주", text):
        return 0
    return None


def _explicit_date(text: str, today: date) -> date | None:
    m = re.search(r"(\d{4})\s*[-./년]\s*(\d{1,2})\s*[-./월]\s*(\d{1,2})", text)
    if m:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    m = re.search(r"(\d{1,2})\s*(?:[/.]|월\s*)\s*(\d{1,2})\s*일?", text)
    if m:
        d = date(today.year, int(m.group(1)), int(m.group(2)))
        return d if d >= today else date(today.year + 1, d.month, d.day)  # 연도 없이 지난 날짜 → 내년
    m = re.search(r"(?<!\d)(\d{1,2})\s*일(?!\s*(?:뒤|후))", text)
    if m:
        day = int(m.group(1))
        d = date(today.year, today.month, day) if day >= today.day else None
        if d is None:  # 이번 달에서 지났으면 다음 달
            y, mth = (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)
            d = date(y, mth, day)
        return d
    return None


def resolve(expression: str, today: date) -> tuple[list[date], str]:
    """(날짜 목록, 해석 설명). 해석 불가는 INVALID_ARGUMENT."""
    text = expression.strip()
    compact = text.replace(" ", "")

    m = re.search(r"(\d+)\s*일\s*(뒤|후)", text)
    if m:
        n = int(m.group(1))
        return [today + timedelta(days=n)], f"오늘부터 {n}일 뒤"

    for word in sorted(RELATIVE_DAYS, key=len, reverse=True):  # '내일모레'를 '내일'보다 먼저
        if word in compact:
            n = RELATIVE_DAYS[word]
            return [today + timedelta(days=n)], word

    try:
        explicit = _explicit_date(text, today)
    except ValueError:
        raise ToolError(ErrorCode.INVALID_ARGUMENT, f"'{expression}' 은(는) 존재하지 않는 날짜입니다.")
    if explicit:
        return [explicit], "날짜 직접 지정"

    week = _week_offset(text)
    if "주말" in compact:
        start = _week_start(today, week or 0)
        days = [start + timedelta(days=5), start + timedelta(days=6)]
        label = {0: "이번", 1: "다음", 2: "다다음"}[week or 0]
        return [d for d in days if d >= today] or days, f"{label} 주 토요일·일요일"

    m = re.search(r"([월화수목금토일])\s*요일", text)
    if m:
        wd = WEEKDAYS[m.group(1)]
        if week is None:  # '토요일'만 말하면 다가오는 토요일 (오늘이 토요일이면 오늘)
            d = today + timedelta(days=(wd - today.weekday()) % 7)
            return [d], f"다가오는 {m.group(1)}요일"
        d = _week_start(today, week) + timedelta(days=wd)
        label = {0: "이번", 1: "다음", 2: "다다음"}[week]
        return [d], f"{label} 주 {m.group(1)}요일"

    raise ToolError(ErrorCode.INVALID_ARGUMENT,
                    f"'{expression}' 을(를) 날짜로 해석하지 못했습니다. 예: '이번 주 토요일', '11월 21일'")


@tool(
    "resolve_date",
    description=("'오늘', '내일 밤', '이번 주말', '다음 주 토요일', '11/21', '3일 뒤' 같은 날짜 표현을 실제 날짜(YYYY-MM-DD)로 "
                 "바꿉니다. 날짜가 필요한 다른 Tool 을 부르기 전에 반드시 먼저 호출하세요. 날짜를 직접 계산하지 마세요."),
    args_model=ResolveDateArgs,
    source="내부 규칙 (서버 시각 기준)",
    kind="local",
)
def resolve_date(args: ResolveDateArgs):
    now = current_context().now.astimezone(KST)
    today = now.date()
    dates, interpretation = resolve(args.expression, today)
    if all(d < today for d in dates):
        raise ToolError(ErrorCode.OUT_OF_RANGE, f"{dates[0]} 은(는) 이미 지난 날짜입니다.")
    if any((d - today).days > MAX_DAYS_AHEAD for d in dates):
        raise ToolError(ErrorCode.OUT_OF_RANGE, "1년 이후 날짜는 계획할 수 없습니다.")
    weekday = "월화수목금토일"
    hint = next((h for h in TIME_HINTS if h in args.expression), None)
    warnings = []
    if hint in ("새벽", "자정"):
        warnings.append(f"'{hint}' 촬영은 전날 밤부터 이어지는 경우가 많습니다. 밤 촬영 Tool 에는 전날 날짜를 넘기세요.")
    return {
        "dates": [d.isoformat() for d in dates],
        "weekdays": [weekday[d.weekday()] for d in dates],
        "days_ahead": [(d - today).days for d in dates],
        "interpretation": interpretation,
        "time_hint": hint,
        "now": now.isoformat(timespec="minutes"),
    }, warnings
