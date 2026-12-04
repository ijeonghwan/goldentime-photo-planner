"""Tool 입력 스키마 공통 필드. LLM 에 그대로 노출되므로 description 을 구체적으로 쓴다."""
from __future__ import annotations

import datetime as dt
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

# 대한민국 영역 (여유 포함). 범위 밖이면 외부 호출 전에 INVALID_ARGUMENT.
Lat = Annotated[float, Field(ge=33.0, le=39.0, description="위도 (WGS84, 예: 37.6262)")]
Lon = Annotated[float, Field(ge=124.0, le=132.0, description="경도 (WGS84, 예: 128.7393)")]
Day = Annotated[dt.date, Field(description="날짜 YYYY-MM-DD. 상대 표현('이번 주말')은 resolve_date 로 먼저 바꿀 것")]


class ToolArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PointDateArgs(ToolArgs):
    lat: Lat
    lon: Lon
    date: Day


class DateArgs(ToolArgs):
    date: Day
