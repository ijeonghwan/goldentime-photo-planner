"""T8 get_air_quality — 촬영지 근처 실시간 미세먼지 (한국환경공단 에어코리아).

- 시도별 실시간 측정값 중 촬영지에서 가장 가까운 측정소(측정소정보 서비스의 좌표, 20km 이내)를 고른다.
  측정소정보를 쓸 수 없거나 가까운 곳이 없으면 시군구 이름과 맞는 측정소, 그것도 없으면 시도 유효값의 중앙값을 쓴다.
- 실시간 값이라 '오늘' 촬영에만 판단 근거가 된다 (applicable). 며칠 뒤 촬영이면 참고용이다.
- 등급은 환경부 기준으로 값에서 직접 계산한다 (중앙값에는 API 등급이 없으므로 같은 기준을 쓴다).
"""
from __future__ import annotations

import statistics
import time
from datetime import datetime

from app.clients.datagokr import fetch_items
from app.clients.kakao import coord_to_region
from app.config import KST
from app.core import ErrorCode, ToolError, cached, current_context
from app.domain.regions import normalize_sido, sigungu_short
from app.tools.base import tool
from app.tools.schemas import PointDateArgs
from app.tools.spots import haversine_km

URL = "http://apis.data.go.kr/B552584/ArpltnInforInqireSvc/getCtprvnRltmMesureDnsty"
STATION_URL = "http://apis.data.go.kr/B552584/MsrstnInfoInqireSvc/getMsrstnList"
STATION_TTL_S = 24 * 3600
_STATION_CACHE: dict = {}  # 프로세스 단위 측정소 좌표 캐시 {data, at}
MAX_STATION_KM = 20  # 이보다 먼 측정소는 촬영지 대기를 대표하지 못한다고 보고 이름·중앙값 방식으로 간다

# 환경부 대기질 등급 (㎍/㎥): 좋음 / 보통 / 나쁨 / 매우나쁨 의 상한
PM25_GRADES = ((15, "좋음"), (35, "보통"), (75, "나쁨"))
PM10_GRADES = ((30, "좋음"), (80, "보통"), (150, "나쁨"))


def grade(value: float | None, table) -> str | None:
    if value is None:
        return None
    for limit, label in table:
        if value <= limit:
            return label
    return "매우나쁨"


def airkorea_sido(sido: str) -> str | None:
    """카카오 시도명 → 에어코리아 sidoName. 2026 통합시는 '전남광주' 로 조회해야 광주 측정소까지 포함된다 (실측)."""
    if sido.startswith("전남광주"):
        return "전남광주"
    return normalize_sido(sido)


def _num(v) -> float | int | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None  # '-' = 측정값 없음 (점검·통신장애)
    return int(f) if f.is_integer() else f


def _station_coords() -> dict[str, tuple[float, float]]:
    """전국 측정소 이름 → (위도, 경도). 측정소정보 서비스를 쓸 수 없으면 빈 dict (이름·중앙값 방식으로 돌아감)."""
    def fetch() -> dict[str, tuple[float, float]]:
        items = fetch_items(STATION_URL, {"returnType": "json", "numOfRows": 1000, "pageNo": 1, "ver": "1.1"},
                            source="에어코리아 측정소정보")
        out = {}
        for i in items:
            vals = [v for v in (_num(i.get("dmX")), _num(i.get("dmY"))) if v is not None]
            lat = next((v for v in vals if 33 <= v <= 39), None)  # dmX·dmY 중 어느 쪽이 위도인지 값 범위로 판정
            lon = next((v for v in vals if 124 <= v <= 132), None)
            if i.get("stationName") and lat is not None and lon is not None:
                out[i["stationName"]] = (float(lat), float(lon))
        return out

    def fetch_or_empty() -> dict[str, tuple[float, float]]:
        # 실패도 빈 dict 로 세션 캐시에 남긴다: 한도 500 인 서비스를 실패할 때마다 다시 부르지 않도록
        try:
            return fetch()
        except ToolError:
            return {}

    # 측정소 좌표는 거의 바뀌지 않으므로 성공한 목록은 서버 프로세스에서 하루 동안 재사용한다 (세션마다 부르지 않음)
    now = time.monotonic()
    if _STATION_CACHE.get("data") and now - _STATION_CACHE["at"] < STATION_TTL_S:
        return _STATION_CACHE["data"]
    data = cached(("airkorea_stations",), fetch_or_empty)
    if data:
        _STATION_CACHE.update(data=data, at=now)
    return data


def _nearest(valid: list[dict], lat: float, lon: float) -> tuple[dict, float] | None:
    coords = _station_coords()
    near = [(i, haversine_km(lat, lon, *coords[i["stationName"]])) for i in valid if i.get("stationName") in coords]
    best = min(near, key=lambda x: x[1], default=None)
    return best if best and best[1] <= MAX_STATION_KM else None


def _items(sido_name: str) -> list[dict]:
    return cached(("airkorea", sido_name), lambda: fetch_items(
        URL, {"sidoName": sido_name, "returnType": "json", "numOfRows": 200, "pageNo": 1, "ver": "1.0"},
        source="에어코리아 대기오염정보"))


@tool(
    "get_air_quality",
    description=("촬영지 근처의 실시간 미세먼지(PM2.5·PM10)를 조회합니다. 미세먼지가 많으면 하늘이 뿌옇게 보여 은하수·원경 촬영에 "
                 "불리합니다. 실시간 값이므로 오늘 촬영일 때만 판단에 쓰고, 다른 날짜는 참고로만 쓰세요."),
    args_model=PointDateArgs,
    source="한국환경공단 에어코리아 시도별 실시간 측정정보",
)
def get_air_quality(args: PointDateArgs):
    region = coord_to_region(args.lat, args.lon)
    sido_name = airkorea_sido(region["sido"])
    if not sido_name:
        raise ToolError(ErrorCode.NO_RESULT, f"'{region['sido']}' 의 측정소 정보를 찾지 못했습니다.")
    items = _items(sido_name)
    valid = [i for i in items if _num(i.get("pm25Value")) is not None or _num(i.get("pm10Value")) is not None]
    if not valid:
        raise ToolError(ErrorCode.NO_VALUE, f"{sido_name} 전체에 유효한 측정값이 없습니다.")

    short = sigungu_short(region["sigungu"])
    nearest = _nearest(valid, args.lat, args.lon)
    station = nearest[0] if nearest else \
        next((i for i in valid if short and i.get("stationName", "").startswith(short)), None)
    station_km = round(nearest[1], 1) if nearest else None
    if station:
        pm25, pm10 = _num(station.get("pm25Value")), _num(station.get("pm10Value"))
        match = "nearest" if nearest else "sigungu"
        name, data_time = station["stationName"], station.get("dataTime")
    else:  # 시군구 이름과 맞는 측정소가 없으면 (예: 강릉은 '옥천동'·'주문진읍' 처럼 동 이름) 시도 중앙값
        p25 = [v for i in valid if (v := _num(i.get("pm25Value"))) is not None]
        p10 = [v for i in valid if (v := _num(i.get("pm10Value"))) is not None]
        pm25 = round(statistics.median(p25)) if p25 else None
        pm10 = round(statistics.median(p10)) if p10 else None
        match, name = "sido_median", f"{sido_name} 측정소 {len(valid)}곳 중앙값"
        data_time = max((i.get("dataTime") or "" for i in valid), default=None)

    today = current_context().now.astimezone(KST).date()
    warnings = [] if args.date == today else [f"실시간 측정값이라 {args.date} 촬영에는 참고만 하세요."]
    return {
        "station": name, "match": match, "station_km": station_km, "sido": sido_name,
        "pm25": pm25, "pm10": pm10,
        "pm25_grade": grade(pm25, PM25_GRADES), "pm10_grade": grade(pm10, PM10_GRADES),
        "data_time": datetime.strptime(data_time, "%Y-%m-%d %H:%M").replace(tzinfo=KST).isoformat(timespec="minutes")
        if data_time else None,
        "applicable": args.date == today,
        "invalid_stations": len(items) - len(valid),
    }, warnings
