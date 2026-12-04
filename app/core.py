"""Tool·클라이언트가 함께 쓰는 핵심 타입: 실패 코드, ToolError, 실행 컨텍스트, 세션 캐시.

app.tools 패키지와 분리해 두어야 app.clients 가 순환 import 없이 쓸 수 있다.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Callable

from app.config import KST, mask


class ErrorCode(str, Enum):
    INVALID_ARGUMENT = "INVALID_ARGUMENT"
    NOT_CONFIGURED = "NOT_CONFIGURED"
    AUTH_FAILED = "AUTH_FAILED"
    SERVICE_NOT_FOUND = "SERVICE_NOT_FOUND"
    RATE_LIMITED = "RATE_LIMITED"
    TIMEOUT = "TIMEOUT"
    UPSTREAM_ERROR = "UPSTREAM_ERROR"
    NO_RESULT = "NO_RESULT"
    OUT_OF_RANGE = "OUT_OF_RANGE"
    NO_VALUE = "NO_VALUE"
    INVALID_STATION = "INVALID_STATION"
    NO_STATION = "NO_STATION"
    NOT_FOUND = "NOT_FOUND"
    AUTH_REQUIRED = "AUTH_REQUIRED"
    NO_INDEX = "NO_INDEX"


RETRYABLE = {ErrorCode.RATE_LIMITED, ErrorCode.TIMEOUT, ErrorCode.UPSTREAM_ERROR}

# 다시 불러도 결과가 같은 실패는 캐시해서 재계획 때 같은 호출을 반복하지 않는다.
# 설정·인증 문제는 사용자가 고친 뒤 바로 다시 시도할 수 있도록 캐시하지 않는다.
_CACHEABLE_FAILURES = {ErrorCode.NO_RESULT, ErrorCode.OUT_OF_RANGE, ErrorCode.NO_VALUE,
                       ErrorCode.INVALID_STATION, ErrorCode.NO_STATION, ErrorCode.INVALID_ARGUMENT}

DEFAULT_MESSAGES = {
    ErrorCode.INVALID_ARGUMENT: "입력값이 올바르지 않습니다.",
    ErrorCode.NOT_CONFIGURED: "서버에 API 키가 설정되어 있지 않습니다.",
    ErrorCode.AUTH_FAILED: "외부 API 인증에 실패했습니다.",
    ErrorCode.SERVICE_NOT_FOUND: "외부 API 서비스를 찾을 수 없습니다. 활용신청 여부를 확인하세요.",
    ErrorCode.RATE_LIMITED: "외부 API 호출 한도를 넘었습니다. 잠시 후 다시 시도하세요.",
    ErrorCode.TIMEOUT: "외부 API 응답이 너무 늦습니다.",
    ErrorCode.UPSTREAM_ERROR: "외부 API 에서 오류가 발생했습니다.",
    ErrorCode.NO_RESULT: "조회 결과가 없습니다.",
    ErrorCode.OUT_OF_RANGE: "조회 가능한 범위를 벗어났습니다.",
    ErrorCode.NO_VALUE: "측정값이 없습니다.",
    ErrorCode.INVALID_STATION: "지점 코드가 올바르지 않습니다.",
    ErrorCode.NO_STATION: "근처에 관측 지점이 없습니다.",
    ErrorCode.NOT_FOUND: "대상을 찾을 수 없습니다.",
    ErrorCode.AUTH_REQUIRED: "외부 서비스 연결(로그인)이 필요합니다.",
    ErrorCode.NO_INDEX: "검색 색인이 아직 없습니다.",
}


class ToolError(Exception):
    """Tool 내부에서만 쓰는 예외. 래퍼가 실패 응답으로 바꾼다.

    message: 사용자에게 보여줘도 안전한 문장 / detail: 로깅 Agent 에만 가는 (마스킹된) 원인
    """

    def __init__(self, code: ErrorCode, message: str | None = None, *, detail: str | None = None):
        self.code = ErrorCode(code)
        self.message = message or DEFAULT_MESSAGES[self.code]
        self.detail = mask(detail) if detail else None
        super().__init__(f"{self.code.value}: {self.message}")


# ── 실행 컨텍스트 ──────────────────────────────────────────
@dataclass
class ToolContext:
    session_id: str = "local"
    now: datetime = field(default_factory=lambda: datetime.now(KST))
    cache: dict = field(default_factory=dict)
    emit: Callable[[dict], None] = lambda event: None
    step_id: str | None = None


_current: ContextVar[ToolContext | None] = ContextVar("tool_context", default=None)
_default_context = ToolContext()


def current_context() -> ToolContext:
    return _current.get() or _default_context


@contextmanager
def use_context(ctx: ToolContext):
    token = _current.set(ctx)
    try:
        yield ctx
    finally:
        _current.reset(token)


def cached(key: tuple, fn: Callable[[], Any]) -> Any:
    """Tool 안의 하위 호출(예: 좌표→행정구역)을 세션 캐시에 저장한다. 실패(예외)는 저장하지 않는다."""
    cache = current_context().cache
    if key not in cache:
        cache[key] = fn()
    return cache[key]
