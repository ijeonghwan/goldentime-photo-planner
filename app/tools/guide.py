"""T10 search_photo_guide — 촬영 가이드 문서 검색 (F3022 RAG)."""
from __future__ import annotations

from typing import Literal

from pydantic import Field

from app.core import ErrorCode, ToolError
from app.rag import store
from app.tools.base import tool
from app.tools.schemas import ToolArgs

MIN_SCORE = 0.3  # 코사인 유사도. 이보다 낮은 청크는 근거로 쓰지 않는다


class GuideArgs(ToolArgs):
    query: str = Field(..., min_length=2, max_length=200, description="사용자의 촬영 질문 그대로")
    mode: Literal["milkyway", "sunset", "sunrise", "sea_parting"] | None = Field(
        None, description="질문이 특정 촬영 종류에 관한 것이면 지정")
    k: int = Field(4, ge=1, le=8, description="가져올 문단 수")


@tool(
    "search_photo_guide",
    description=("촬영 설정(셔터·ISO·조리개·초점·화이트밸런스), 장비, 계절, 안전수칙, 플래너 판단 기준에 대한 질문에 답할 때 "
                 "촬영 가이드 문서를 검색합니다. 날씨·시각 같은 실시간 값을 찾는 데는 쓰지 마세요."),
    args_model=GuideArgs,
    source="촬영 가이드 문서 (docs/guides, ChromaDB)",
    kind="local",
)
def search_photo_guide(args: GuideArgs):
    hits = store.search(args.query, mode=args.mode, k=args.k)
    relevant = [h for h in hits if h["score"] >= MIN_SCORE]
    if not relevant:
        best = max((h["score"] for h in hits), default=0)
        raise ToolError(ErrorCode.NO_RESULT, "가이드 문서에서 관련 내용을 찾지 못했습니다.",
                        detail=f"best_score={best}")
    return {"query": args.query, "chunks": relevant, "dropped": len(hits) - len(relevant)}
