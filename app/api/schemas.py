"""API 입출력 스키마."""
from __future__ import annotations

import datetime as dt
from datetime import timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.config import KST


class ChatIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: str = Field(..., min_length=1, max_length=500)
    session_id: str | None = Field(None, max_length=64, pattern=r"^[A-Za-z0-9_\-]+$")


class SpotIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    lat: float = Field(..., ge=33.0, le=39.0)
    lon: float = Field(..., ge=124.0, le=132.0)


class PlanIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(..., min_length=1, max_length=100)
    date: dt.date = Field(..., description="계획 기준일. 밤 촬영은 시작하는 저녁의 날짜")
    start: dt.datetime
    end: dt.datetime
    mode: Literal["milkyway", "sunset", "sunrise", "sea_parting"] | None = None
    spot: SpotIn | None = None
    summary: str | None = Field(None, max_length=2000)
    reasons: list[str] = Field(default_factory=list, max_length=20)
    session_id: str | None = Field(None, max_length=64)
    run_id: str | None = Field(None, max_length=64)

    @model_validator(mode="after")
    def _check(self):
        self.start = self.start if self.start.tzinfo else self.start.replace(tzinfo=KST)
        self.end = self.end if self.end.tzinfo else self.end.replace(tzinfo=KST)
        if self.end <= self.start:
            raise ValueError("end 는 start 보다 늦어야 합니다")
        if self.end - self.start > timedelta(hours=24):
            raise ValueError("계획 시간은 24시간 이하여야 합니다")
        start_day = self.start.astimezone(KST).date()
        if start_day not in (self.date, self.date + timedelta(days=1)):  # 밤 계획은 다음 날 새벽에 시작할 수 있다
            raise ValueError("start 는 date 당일 또는 다음 날이어야 합니다")
        return self

    def to_store(self) -> dict:
        d = self.model_dump(mode="json")
        d["start"] = self.start.astimezone(KST).isoformat(timespec="minutes")
        d["end"] = self.end.astimezone(KST).isoformat(timespec="minutes")
        return d
