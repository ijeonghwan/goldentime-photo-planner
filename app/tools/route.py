"""T4 get_travel_time — 자동차 이동거리·시간 (카카오모빌리티 길찾기).

실측 (2026-11-18, 서울시청 → 안반데기):
  현재 출발      /v1/directions                   212.7km 179분
  11/21 14시 출발 /v1/future/directions?departure_time  207.1km 176분
  5m 이내        result_code 104 "출발지와 도착지가 5 m 이내로 설정된 경우 경로를 탐색할 수 없음"
  서울 → 제주시   result_code 0, 538km 421분 — 배편 구간이 포함된 경로를 성공으로 돌려준다
"""
from __future__ import annotations

import datetime as dt
from datetime import datetime, timedelta

from pydantic import Field, field_validator

from app.clients.kakao import kakao_get
from app.config import KST
from app.core import ErrorCode, ToolError, current_context
from app.domain.timeutil import iso
from app.tools.base import tool
from app.tools.schemas import Lat, Lon, ToolArgs

NOW_URL = "https://apis-navi.kakaomobility.com/v1/directions"
FUTURE_URL = "https://apis-navi.kakaomobility.com/v1/future/directions"


class TravelArgs(ToolArgs):
    origin_lat: Lat
    origin_lon: Lon
    dest_lat: Lat
    dest_lon: Lon
    depart_at: dt.datetime | None = Field(None, description="출발 시각 (ISO, 선택). 주면 그 시각의 예상 교통으로, 없으면 현재 교통으로 계산")

    @field_validator("depart_at")
    @classmethod
    def _tz(cls, v):
        return v.replace(tzinfo=KST) if v is not None and v.tzinfo is None else v


def _on_jeju(lat: float, lon: float) -> bool:
    return 33.0 <= lat <= 33.7 and 126.0 <= lon <= 127.1


@tool(
    "get_travel_time",
    description=("출발지에서 목적지까지 자동차 이동거리(km)와 시간(분), 통행료, 도착 예정 시각을 조회합니다. "
                 "depart_at 을 주면 그 시각의 예상 교통을 반영합니다. 촬영 시작 전에 도착할 수 있는지 판단할 때 쓰세요."),
    args_model=TravelArgs,
    source="카카오모빌리티 길찾기",
)
def get_travel_time(args: TravelArgs):
    now = current_context().now.astimezone(KST)
    warnings: list[str] = []
    params = {"origin": f"{args.origin_lon},{args.origin_lat}",
              "destination": f"{args.dest_lon},{args.dest_lat}", "summary": "true"}

    depart = args.depart_at
    if depart is not None and depart <= now + timedelta(minutes=10):
        if depart < now - timedelta(minutes=10):
            warnings.append("출발 시각이 이미 지나서 현재 교통 기준으로 계산했습니다.")
        depart = None
    if depart is not None:
        body = kakao_get(FUTURE_URL, {**params, "departure_time": depart.strftime("%Y%m%d%H%M")},
                         source="카카오 미래 길찾기")
        basis = "predicted"
    else:
        body = kakao_get(NOW_URL, params, source="카카오 길찾기")
        basis = "realtime"

    routes = body.get("routes") or []
    if not routes:
        raise ToolError(ErrorCode.UPSTREAM_ERROR, "길찾기 응답에 경로가 없습니다.", detail=str(body)[:300])
    route = routes[0]
    if route.get("result_code") != 0:
        raise ToolError(ErrorCode.NO_RESULT, f"경로를 찾지 못했습니다: {route.get('result_msg')}",
                        detail=f"result_code={route.get('result_code')}")

    summary = route["summary"]
    duration_min = round(summary["duration"] / 60)
    start = depart or now
    if _on_jeju(args.origin_lat, args.origin_lon) != _on_jeju(args.dest_lat, args.dest_lon):
        warnings.append("제주도를 오가는 경로라 배편 구간이 포함되어 있습니다. 배 시간표는 반영되지 않았습니다.")
    return {
        "distance_km": round(summary["distance"] / 1000, 1),
        "duration_min": duration_min,
        "toll_won": (summary.get("fare") or {}).get("toll"),
        "depart_at": iso(start),
        "arrive_at": iso(start + timedelta(minutes=duration_min)),
        "traffic_basis": basis,
    }, warnings
