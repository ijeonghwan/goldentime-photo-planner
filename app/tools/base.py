"""Tool 공통 규약 (docs/tool_spec.md §1).

- Tool 은 예외를 던지지 않고 항상 {"ok": ..., "data"|"error": ..., "meta": ...} 를 반환한다. (NF3003)
- 같은 세션에서 같은 인자로 다시 부르면 캐시를 쓴다. (F3009)
- 호출마다 tool_started / tool_finished 이벤트를 발행한다. (실행 시각화·로깅 Agent)
"""
from __future__ import annotations

import copy
import json
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable

from pydantic import BaseModel, ValidationError

from app.config import KST, mask
from app.core import (  # noqa: F401  (Tool 모듈이 base 에서 함께 import 하도록 다시 내보낸다)
    _CACHEABLE_FAILURES, DEFAULT_MESSAGES, RETRYABLE, ErrorCode, ToolContext, ToolError,
    cached, current_context, use_context,
)


# ── Tool 등록 ─────────────────────────────────────────────
@dataclass
class ToolSpec:
    name: str
    description: str
    args_model: type[BaseModel]
    source: str
    run: Callable[..., dict]
    kind: str = "external"  # external: 외부 API 를 감싼 툴 / local: 이 서버가 가진 기능을 감싼 툴 (F3001)


REGISTRY: dict[str, ToolSpec] = {}


def _validation_message(err: ValidationError) -> str:
    fields = sorted({".".join(str(p) for p in e["loc"]) or "입력" for e in err.errors()})
    return f"입력값이 올바르지 않습니다: {', '.join(fields)}"


def tool(name: str, *, description: str, args_model: type[BaseModel], source: str, kind: str = "external"):
    """함수를 공통 규약을 따르는 Tool 로 감싼다.

    감싸는 함수는 검증된 args 를 받아 data(dict) 또는 (data, warnings) 를 반환하고,
    실패는 ToolError 로 알린다.
    """

    def decorator(fn: Callable[[Any], Any]) -> Callable[..., dict]:
        def run(**kwargs) -> dict:
            ctx = current_context()
            started = time.perf_counter()
            cache_hit = False
            detail = None
            ctx.emit({"type": "tool_started", "session_id": ctx.session_id, "step_id": ctx.step_id,
                      "tool": name, "args": kwargs})
            try:
                args = args_model(**kwargs)
            except ValidationError as e:
                result = _failure(ErrorCode.INVALID_ARGUMENT, _validation_message(e))
            else:
                key = ("tool", name, json.dumps(args.model_dump(mode="json"), sort_keys=True, ensure_ascii=False))
                if key in ctx.cache:
                    result, cache_hit = copy.deepcopy(ctx.cache[key]), True
                else:
                    try:
                        out = fn(args)
                        data, warnings = out if isinstance(out, tuple) else (out, [])
                        result = {"ok": True, "data": data}
                        if warnings:
                            result["warnings"] = warnings
                    except ToolError as e:
                        result, detail = _failure(e.code, e.message), e.detail
                    except Exception as e:  # 예상 못 한 버그도 Agent 를 멈추지 않게 한다 (NF3003)
                        result = _failure(ErrorCode.UPSTREAM_ERROR, "Tool 실행 중 예상하지 못한 오류가 발생했습니다.")
                        detail = mask(f"{type(e).__name__}: {e}")
                    if result["ok"] or ErrorCode(result["error"]["code"]) in _CACHEABLE_FAILURES:
                        ctx.cache[key] = copy.deepcopy(result)

            elapsed_ms = round((time.perf_counter() - started) * 1000)
            result["meta"] = {"tool": name, "source": source,
                              "fetched_at": datetime.now(KST).isoformat(timespec="seconds"),
                              "elapsed_ms": elapsed_ms, "cache_hit": cache_hit}
            ctx.emit({"type": "tool_finished", "session_id": ctx.session_id, "step_id": ctx.step_id,
                      "tool": name, "ok": result["ok"],
                      "error_code": None if result["ok"] else result["error"]["code"],
                      "error_detail": detail, "elapsed_ms": elapsed_ms, "cache_hit": cache_hit})
            return result

        run.__name__ = name
        run.__doc__ = description
        assert kind in ("external", "local"), kind
        REGISTRY[name] = ToolSpec(name, description, args_model, source, run, kind)
        return run

    return decorator


def _failure(code: ErrorCode, message: str) -> dict:
    return {"ok": False, "error": {"code": code.value, "message": message, "retryable": code in RETRYABLE}}
