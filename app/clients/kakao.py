"""카카오 API 공통 처리."""
from __future__ import annotations

from app.clients.http import get_json
from app.config import get_secret
from app.core import ErrorCode, ToolError, cached

REGION_URL = "https://dapi.kakao.com/v2/local/geo/coord2regioncode.json"


def kakao_get(url: str, params: dict, *, source: str) -> dict:
    key = get_secret("KAKAO_REST_KEY")
    if not key:
        raise ToolError(ErrorCode.NOT_CONFIGURED, "카카오 키가 서버에 설정되어 있지 않습니다.")
    return get_json(url, source=source, params=params, headers={"Authorization": f"KakaoAK {key}"})


def coord_to_region(lat: float, lon: float) -> dict:
    """좌표 → {sido, sigungu, address}. 세션 캐시를 써서 같은 좌표는 한 번만 호출한다."""

    def fetch() -> dict:
        body = kakao_get(REGION_URL, {"x": lon, "y": lat}, source="카카오 좌표→행정구역")
        docs = body.get("documents") or []
        if not docs:
            raise ToolError(ErrorCode.NO_RESULT, "좌표에 해당하는 행정구역이 없습니다. (국내 좌표인지 확인)")
        d = docs[0]
        return {"sido": d["region_1depth_name"], "sigungu": d["region_2depth_name"],
                "address": d["address_name"]}

    return cached(("kakao_region", round(lat, 4), round(lon, 4)), fetch)
