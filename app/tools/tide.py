"""T9 get_tide_extremes — 가장 가까운 조석 예보지점의 만조·간조 (국립해양조사원, 바다갈라짐 모드).

- 예보지점 표: data/tide_stations.json (코드·이름은 활용가이드, 좌표는 API 응답. scripts/build_tide_stations.py)
- extrSe: 1 오전고조, 2 오전저조, 3 오후고조, 4 오후저조 (활용가이드 1.1.3)
- 조석 주기가 약 24시간 50분이라 하루에 만조·간조가 3번만 오는 날이 있다 → 전날·당일·다음 날을 함께 조회
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from functools import lru_cache

from app.clients.datagokr import fetch_items
from app.config import KST, ROOT_DIR
from app.core import ErrorCode, ToolError, cached
from app.domain.timeutil import iso
from app.tools.base import tool
from app.tools.schemas import PointDateArgs
from app.tools.spots import haversine_km

URL = "https://apis.data.go.kr/1192136/tideFcstHghLw/GetTideFcstHghLwApiService"
STATIONS_FILE = ROOT_DIR / "data" / "tide_stations.json"
MAX_STATION_KM = 15  # 이보다 멀면 다른 바다의 물때일 수 있어 쓰지 않는다
EXTR_SE = {"1": ("high", "오전 고조"), "2": ("low", "오전 저조"), "3": ("high", "오후 고조"), "4": ("low", "오후 저조")}


@lru_cache(maxsize=1)
def load_stations() -> tuple[dict, ...]:
    return tuple(json.loads(STATIONS_FILE.read_text(encoding="utf-8"))["stations"])


def nearest_station(lat: float, lon: float) -> tuple[dict, float]:
    station = min(load_stations(), key=lambda s: haversine_km(lat, lon, s["lat"], s["lon"]))
    return station, haversine_km(lat, lon, station["lat"], station["lon"])


def _fetch(code: str, day) -> list[dict]:
    def fetch():
        try:
            return fetch_items(URL, {"obsCode": code, "reqDate": day.strftime("%Y%m%d"), "type": "json", "numOfRows": 20},
                               source="국립해양조사원 조석예보")
        except ToolError as e:
            if e.code == ErrorCode.INVALID_ARGUMENT:  # 실측: 없는 지점 코드 → resultCode 10
                raise ToolError(ErrorCode.INVALID_STATION, f"조석 예보지점 코드 {code} 가 올바르지 않습니다.", detail=e.detail)
            raise

    return cached(("tide", code, day.isoformat()), fetch)


@tool(
    "get_tide_extremes",
    description=("촬영지에서 가장 가까운 조석 예보지점의 만조·간조 시각과 조위(cm)를 조회합니다. 바다갈라짐은 간조 무렵에만 "
                 "볼 수 있습니다. 전날·다음 날 값도 함께 반환합니다. 15km 안에 예보지점이 없으면 실패합니다."),
    args_model=PointDateArgs,
    source="국립해양조사원 조석예보(고·저조)",
)
def get_tide_extremes(args: PointDateArgs):
    station, km = nearest_station(args.lat, args.lon)
    if km > MAX_STATION_KM:
        raise ToolError(ErrorCode.NO_STATION, f"{MAX_STATION_KM}km 안에 조석 예보지점이 없습니다 "
                                              f"(가장 가까운 곳: {station['name']} {km:.0f}km).")
    days = [args.date - timedelta(days=1), args.date, args.date + timedelta(days=1)]
    warnings, extremes = [], []
    for day in days:
        try:
            items = _fetch(station["code"], day)
        except ToolError as e:
            if day == args.date:
                raise
            warnings.append(f"{day} 조석 조회 실패({e.code.value}) — 날짜 경계 부근 간조는 빠질 수 있습니다.")
            continue
        if not items and day != args.date:  # 결과 없음(resultCode 03)도 경계 부근 간조가 빠진다는 뜻
            warnings.append(f"{day} 조석 예보가 없습니다 — 날짜 경계 부근 간조는 빠질 수 있습니다.")
        for it in items:
            kind, label = EXTR_SE.get(str(it.get("extrSe")), (None, None))
            extremes.append({"time": iso(datetime.strptime(it["predcDt"], "%Y-%m-%d %H:%M").replace(tzinfo=KST)),
                             "level_cm": float(it["predcTdlvVl"]), "type": kind, "label": label,
                             "extr_se": str(it.get("extrSe"))})
    extremes.sort(key=lambda x: x["time"])
    if not any(e["time"].startswith(args.date.isoformat()) for e in extremes):
        raise ToolError(ErrorCode.NO_RESULT, f"{args.date} 조석 예보가 없습니다.")

    # extrSe 로 정한 만조·간조가 이웃 값과의 비교(극대·극소)와 맞는지 교차 확인
    for prev, cur, nxt in zip(extremes, extremes[1:], extremes[2:]):
        local = "high" if cur["level_cm"] > max(prev["level_cm"], nxt["level_cm"]) else \
                "low" if cur["level_cm"] < min(prev["level_cm"], nxt["level_cm"]) else None
        if local and cur["type"] and local != cur["type"]:
            warnings.append(f"{cur['time']} 극치 구분({cur['label']})이 앞뒤 조위와 맞지 않습니다.")
    return {
        "station": {"code": station["code"], "name": station["name"], "lat": station["lat"], "lon": station["lon"],
                    "distance_km": round(km, 1)},
        "date": args.date.isoformat(),
        "extremes": extremes,
        "low_tides": [e for e in extremes if e["type"] == "low"],
        "range": [days[0].isoformat(), days[-1].isoformat()],
    }, warnings
