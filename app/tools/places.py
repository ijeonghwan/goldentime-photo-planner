"""T2 geocode_place — 장소 이름·주소 → 좌표 (카카오 로컬)."""
from __future__ import annotations

from pydantic import Field

from app.clients.kakao import kakao_get
from app.tools.spots import haversine_km
from app.core import ErrorCode, ToolError
from app.tools.base import tool
from app.tools.schemas import ToolArgs

KEYWORD_URL = "https://dapi.kakao.com/v2/local/search/keyword.json"
AMBIGUOUS_KM = 5.0  # 같은 이름의 결과가 이보다 멀리 떨어져 있으면 서로 다른 곳으로 본다
ADDRESS_URL = "https://dapi.kakao.com/v2/local/search/address.json"


class GeocodeArgs(ToolArgs):
    query: str = Field(..., min_length=1, max_length=50, description="장소 이름 또는 주소. 예: '서울역', '안반데기', '강릉시 왕산면'")
    limit: int = Field(5, ge=1, le=15, description="최대 결과 수")


def _sigungu(address: str) -> str:
    """'강원특별자치도 강릉시 왕산면 …' → '강원특별자치도 강릉시'"""
    return " ".join(address.split()[:2])


@tool(
    "geocode_place",
    description=("사용자가 말한 출발지나 장소 이름(예: '서울역', '안반데기')을 좌표로 바꿉니다. 결과의 ambiguous 가 true 면 "
                 "같은 이름이 여러 지역에 있다는 뜻이므로, 임의로 고르지 말고 사용자에게 어느 곳인지 물어보세요."),
    args_model=GeocodeArgs,
    source="카카오 로컬 (키워드·주소 검색)",
)
def geocode_place(args: GeocodeArgs):
    body = kakao_get(KEYWORD_URL, {"query": args.query, "size": args.limit}, source="카카오 장소 검색")
    places = [{
        "name": d["place_name"],
        "address": d.get("road_address_name") or d["address_name"],
        "lat": float(d["y"]), "lon": float(d["x"]),
        "category": d.get("category_name") or None,
        "kakao_id": d.get("id"),
        "match": "keyword",
    } for d in body.get("documents") or []]

    if not places:  # 지명·주소는 키워드 검색에 안 잡히는 경우가 있어 주소 검색으로 한 번 더
        body = kakao_get(ADDRESS_URL, {"query": args.query, "size": args.limit}, source="카카오 주소 검색")
        places = [{
            "name": d["address_name"], "address": d["address_name"],
            "lat": float(d["y"]), "lon": float(d["x"]),
            "category": None, "kakao_id": None, "match": "address",
        } for d in body.get("documents") or []]

    if not places:
        raise ToolError(ErrorCode.NO_RESULT, f"'{args.query}' 에 해당하는 장소를 찾지 못했습니다.")

    # 이름에 검색어가 들어간 결과들이 서로 멀리 떨어져 있으면 모호하다 ('중앙시장' → 순천·동두천·청주…)
    # 행정구역만 다른 건 모호하지 않다: '서울역' 은 용산구·중구에 걸쳐 있지만 같은 곳이다 (F3021 비교 실행에서 발견)
    key = args.query.replace(" ", "")
    named = [p for p in places if key in p["name"].replace(" ", "")] or places
    regions = sorted({_sigungu(p["address"]) for p in named})
    spread = max((haversine_km(a["lat"], a["lon"], b["lat"], b["lon"]) for a in named for b in named), default=0)
    return {
        "places": places,
        "ambiguous": spread > AMBIGUOUS_KM,
        "spread_km": round(spread, 1),
        "regions": regions,
        "total_count": (body.get("meta") or {}).get("total_count"),
    }
