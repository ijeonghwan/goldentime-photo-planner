"""T3 search_spots — 촬영 모드·출발지·최대 이동시간으로 후보지를 찾는다 (F3002).

1) 내부 명소 목록(data/spots.json, 좌표는 카카오 장소 검색으로 검증)에서 모드에 맞는 곳
2) 카카오 키워드 검색(외부 API)으로 보충 — 출발지 주변 사각형 범위, 모드별 키워드, 관광지 분류만
   명소 목록과 1km 안으로 겹치면 같은 곳으로 보고 합친다.
검증된 명소를 앞에, 카카오 결과를 뒤에 둔다 (도심 천문대처럼 광공해가 심한 곳이 명소를 밀어내지 않도록).
직선거리 필터는 1차 거르기일 뿐이며, 실제 이동시간은 get_travel_time 으로 확인한다.
"""
from __future__ import annotations

import json
import math
from functools import lru_cache
from typing import Literal

from pydantic import Field

from app.clients.kakao import kakao_get
from app.config import ROOT_DIR
from app.core import ErrorCode, ToolError, cached
from app.tools.base import tool
from app.tools.schemas import Lat, Lon, ToolArgs

SPOTS_FILE = ROOT_DIR / "data" / "spots.json"
KEYWORD_URL = "https://dapi.kakao.com/v2/local/search/keyword.json"
MAX_SPEED_KMH = 110      # 도로 거리 ≥ 직선거리, 평균 시속 ≤ 110km → 갈 수 있는 곳은 빠지지 않는다
MAX_RECT_KM = 200        # 카카오 사각형 검색 범위 상한
DUPLICATE_KM = 1.0

# 모드별 검색어 (2026-11-18 실측: '천문대' 는 천문대만, '일몰 명소'·'해돋이 명소' 는 해변·전망대 위주,
# '바닷길' 은 식당·펜션뿐이라 쓰지 않는다)
KAKAO_KEYWORDS = {
    "milkyway": ["천문대"],
    "sunset": ["일몰 명소"],
    "sunrise": ["해돋이 명소"],
    "sea_parting": ["바다갈라짐", "신비의 바닷길"],
}

Mode = Literal["milkyway", "sunset", "sunrise", "sea_parting"]


class SearchSpotsArgs(ToolArgs):
    mode: Mode = Field(..., description="milkyway(은하수·별) | sunset(일몰) | sunrise(일출) | sea_parting(바다갈라짐)")
    origin_lat: Lat
    origin_lon: Lon
    max_travel_min: int = Field(..., ge=30, le=600, description="최대 이동시간(분)")
    exclude_ids: list[str] = Field(default_factory=list, description="재계획 때 이미 평가한 후보 spot_id")
    limit: int = Field(5, ge=1, le=15)


@lru_cache(maxsize=1)
def load_spots() -> tuple[dict, ...]:
    return tuple(json.loads(SPOTS_FILE.read_text(encoding="utf-8"))["spots"])


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _rect(lat: float, lon: float, km: float) -> str:
    km = min(km, MAX_RECT_KM)
    dlat, dlon = km / 111.0, km / (111.0 * math.cos(math.radians(lat)))
    return f"{lon - dlon:.5f},{lat - dlat:.5f},{lon + dlon:.5f},{lat + dlat:.5f}"


def _is_attraction(doc: dict, mode: str) -> bool:
    category = doc.get("category_name") or ""
    if mode == "milkyway":
        return category.endswith("천문대")
    return category.startswith("여행") and "숙박" not in category


def kakao_candidates(mode: str, lat: float, lon: float, max_km: float) -> list[dict]:
    rect = _rect(lat, lon, max_km)
    out = []
    for keyword in KAKAO_KEYWORDS[mode]:
        body = cached(("kakao_spots", keyword, rect),
                      lambda kw=keyword: kakao_get(KEYWORD_URL, {"query": kw, "rect": rect, "size": 15},
                                                   source="카카오 장소 검색"))
        for d in body.get("documents") or []:
            if _is_attraction(d, mode):
                out.append({"spot_id": f"kakao-{d['id']}", "name": d["place_name"], "lat": float(d["y"]), "lon": float(d["x"]),
                            "address": d.get("road_address_name") or d["address_name"], "modes": [mode],
                            "category": d.get("category_name"), "source": "kakao"})
    return out


@tool(
    "search_spots",
    description=("촬영 모드와 출발지, 최대 이동시간으로 촬영 후보지 목록을 찾습니다. 검증된 명소 목록에 카카오 장소 검색 결과를 보충합니다. "
                 "직선거리로 1차로 걸러낸 목록이므로, 실제로 갈 수 있는지는 get_travel_time 으로 확인하세요. "
                 "재계획 때는 이미 본 후보를 exclude_ids 로 넘기세요."),
    args_model=SearchSpotsArgs,
    source="내부 촬영 명소 목록 + 카카오 로컬 키워드 검색",
)
def search_spots(args: SearchSpotsArgs):
    max_km = args.max_travel_min / 60 * MAX_SPEED_KMH
    warnings: list[str] = []
    excluded = 0

    def within(spot: dict) -> dict | None:
        nonlocal excluded
        if spot["spot_id"] in args.exclude_ids:
            excluded += 1
            return None
        km = haversine_km(args.origin_lat, args.origin_lon, spot["lat"], spot["lon"])
        return {**spot, "straight_km": round(km, 1)} if km <= max_km else None

    seeds = [s for spot in load_spots() if args.mode in spot["modes"]
             and (s := within({k: spot[k] for k in ("spot_id", "name", "lat", "lon", "address", "modes")} | {"source": "seed"}))]
    try:
        found = kakao_candidates(args.mode, args.origin_lat, args.origin_lon, max_km)
    except ToolError as e:  # 카카오가 실패해도 명소 목록으로 답한다 (NF3003)
        found = []
        warnings.append(f"카카오 장소 검색 실패({e.code.value}) — 내부 명소 목록만 사용했습니다.")

    # 제외했거나 범위 밖인 명소까지 비교한다: 같은 곳이 카카오 id 로 다시 들어오면 재계획 때 이미 본 곳을 또 보게 된다
    extra, seen = [], {(s["lat"], s["lon"]) for s in load_spots() if args.mode in s["modes"]}
    for spot in found:
        if any(haversine_km(spot["lat"], spot["lon"], a, b) <= DUPLICATE_KM for a, b in seen):
            continue  # 명소 목록이나 앞선 결과와 같은 곳
        if (s := within(spot)):
            extra.append(s)
            seen.add((s["lat"], s["lon"]))

    seeds.sort(key=lambda s: s["straight_km"])
    extra.sort(key=lambda s: s["straight_km"])
    candidates = seeds + extra
    if not candidates:
        raise ToolError(ErrorCode.NO_RESULT,
                        f"최대 이동시간 {args.max_travel_min}분 안에 있는 후보지가 없습니다. 이동시간을 늘려 보세요.")
    return {"candidates": candidates[: args.limit], "total_matched": len(candidates),
            "sources": {"seed": len(seeds), "kakao": len(extra)},
            "filter": {"max_straight_km": round(max_km), "excluded": excluded}}, warnings
