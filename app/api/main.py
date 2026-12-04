"""FastAPI 앱. 실행: uvicorn app.api.main:app --reload"""
from __future__ import annotations

import mimetypes
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.config import ROOT_DIR
from app.logging_agent import LoggingAgent, LogStore
from app.plans import PlanStore

FRONTEND_DIR = ROOT_DIR / "frontend"
# Windows 레지스트리 설정에 따라 .js 가 text/plain 으로 나가는 문제 방지
mimetypes.add_type("application/javascript", ".js")
mimetypes.add_type("text/css", ".css")
_HTTP_CODES = {400: "BAD_REQUEST", 404: "NOT_FOUND", 405: "METHOD_NOT_ALLOWED", 409: "CONFLICT"}


def create_app(*, graph=None, log_store: LogStore | None = None, plan_store: PlanStore | None = None,
               diagnoser=None) -> FastAPI:
    """graph·store 를 넣으면 그것을 쓰고(테스트), 없으면 실제 LLM 그래프와 data/app.db 를 쓴다."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        from app.agent.graph import build_graph

        app.state.log_store = log_store or LogStore()
        app.state.plan_store = plan_store or PlanStore()
        from app.tools import calendar as calendar_tool

        calendar_tool.set_plan_store(app.state.plan_store)  # 캘린더 Tool 이 같은 계획 저장소를 쓰도록
        app.state.graph = graph or build_graph()
        from app.logging_agent.anomaly import LLMDiagnoser

        app.state.logging_agent = LoggingAgent(app.state.log_store,
                                               diagnoser=diagnoser if diagnoser is not None else LLMDiagnoser()).start()
        yield
        app.state.logging_agent.stop()

    app = FastAPI(title="골든타임 — 자연현상 촬영 플래너", version="0.1.0", lifespan=lifespan)

    # 오류 응답 형식 통일. 내부 예외 내용은 내보내지 않는다 (NF3002)
    @app.exception_handler(RequestValidationError)
    async def _validation(request: Request, exc: RequestValidationError):
        fields = sorted({".".join(str(p) for p in e["loc"] if p != "body") or "body" for e in exc.errors()})
        msgs = [str(e.get("ctx", {}).get("error") or "") for e in exc.errors() if e.get("type") == "value_error"]
        message = f"입력값이 올바르지 않습니다: {', '.join(fields)}" + (f" ({'; '.join(m for m in msgs if m)})" if any(msgs) else "")
        return JSONResponse(status_code=422, content={"error": {"code": "INVALID_ARGUMENT", "message": message}})

    @app.exception_handler(StarletteHTTPException)
    async def _http(request: Request, exc: StarletteHTTPException):
        return JSONResponse(status_code=exc.status_code,
                            content={"error": {"code": _HTTP_CODES.get(exc.status_code, "HTTP_ERROR"),
                                               "message": str(exc.detail)}})

    @app.exception_handler(Exception)
    async def _internal(request: Request, exc: Exception):
        return JSONResponse(status_code=500, content={"error": {"code": "INTERNAL_ERROR", "message": "서버 오류가 발생했습니다."}})

    from app.api.routes import router

    app.include_router(router)

    @app.get("/api/health")
    def health():
        return {"status": "ok"}

    if FRONTEND_DIR.exists():
        app.mount("/", StaticFiles(directory=FRONTEND_DIR, html=True), name="frontend")
    return app


app = create_app()
