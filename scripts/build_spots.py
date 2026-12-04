"""촬영 명소 목록(data/spots.json)을 만든다.

좌표를 손으로 적지 않고 카카오 장소 검색 결과를 쓴다. 검색 1순위 결과의 주소가
예상 시군구와 다르면 목록에 넣지 않는다 (엉뚱한 동명 장소 방지).

사용법: python scripts/build_spots.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.stdout.reconfigure(encoding="utf-8")

from app.clients.kakao import kakao_get  # noqa: E402
from app.core import ToolError  # noqa: E402

KEYWORD_URL = "https://dapi.kakao.com/v2/local/search/keyword.json"

# (spot_id, 검색어, 예상 시군구, 모드) — 촬영 명소로 널리 알려진 곳을 직접 선정
SEEDS = [
    # 은하수·별
    ("anbandegi", "안반데기마을", "강릉시", ["milkyway", "sunrise"]),
    ("yukbaekmajigi", "육백마지기", "평창군", ["milkyway", "sunset"]),
    ("byeolmaro", "별마로천문대", "영월군", ["milkyway", "sunset"]),
    ("jogyeongcheol", "조경철천문대", "화천군", ["milkyway"]),
    ("yeongyang_firefly", "영양반딧불이천문대", "영양군", ["milkyway"]),
    ("manhangjae", "만항재", "정선군", ["milkyway", "sunrise"]),
    ("maebongsan", "매봉산 바람의언덕", "태백시", ["milkyway", "sunrise"]),
    ("bohyeonsan", "보현산천문대", "영천시", ["milkyway"]),
    ("jungmisan", "중미산천문대", "양평군", ["milkyway"]),
    ("muju_bandi", "무주반디랜드", "무주군", ["milkyway"]),
    ("seongsamjae", "성삼재", "구례군", ["milkyway", "sunrise"]),
    # 일출
    ("jeongdongjin", "정동진해변", "강릉시", ["sunrise"]),
    ("homigot", "호미곶해맞이광장", "포항시", ["sunrise"]),
    ("ganjeolgot", "간절곶", "울주군", ["sunrise"]),
    ("seongsan", "성산일출봉", "서귀포시", ["sunrise"]),
    ("naksansa", "낙산사 의상대", "양양군", ["sunrise"]),
    ("dumulmeori", "두물머리", "양평군", ["sunrise"]),
    # 일몰
    ("kkotji", "꽃지해수욕장", "태안군", ["sunset"]),
    ("waemok", "왜목마을", "당진시", ["sunrise", "sunset"]),
    ("gungpyeong", "궁평항", "화성시", ["sunset"]),
    ("eurwangni", "을왕리해수욕장", "영종구", ["sunset"]),  # 2026 인천 행정구역 개편
    ("tando", "탄도항", "안산시", ["sunset"]),
    ("haneul_park", "하늘공원", "마포구", ["sunset"]),
    ("naksan_park", "낙산공원", "종로구", ["sunset"]),
    # 바다갈라짐 (조석 Tool 구현 후 사용)
    ("jebudo", "제부도", "화성시", ["sea_parting", "sunset"]),
    ("muchangpo", "무창포해수욕장", "보령시", ["sea_parting", "sunset"]),
    ("jindo_sea_road", "진도 신비의바닷길", "진도군", ["sea_parting"]),
]


def main() -> None:
    spots, skipped = [], []
    for spot_id, query, sigungu, modes in SEEDS:
        try:
            docs = kakao_get(KEYWORD_URL, {"query": query, "size": 5}, source="카카오 장소 검색").get("documents", [])
        except ToolError as e:
            skipped.append((query, f"호출 실패 {e.code.value}"))
            continue
        doc = next((d for d in docs if sigungu in d["address_name"].split()[1:3]), None)
        if doc is None:
            got = docs[0]["address_name"] if docs else "결과 없음"
            skipped.append((query, f"예상 {sigungu} / 실제 {got}"))
            continue
        spots.append({
            "spot_id": spot_id, "name": query, "lat": round(float(doc["y"]), 6), "lon": round(float(doc["x"]), 6),
            "address": doc["address_name"], "modes": modes,
            "source": {"kakao_place_id": doc["id"], "kakao_place_name": doc["place_name"]},
        })
        print(f"✓ {query:<14} → {doc['place_name']} | {doc['address_name']}")

    out = ROOT / "data" / "spots.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps({"_note": "scripts/build_spots.py 로 생성. 좌표 출처: 카카오 장소 검색.",
                               "spots": spots}, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n저장: {out} ({len(spots)}곳)")
    for query, reason in skipped:
        print(f"✗ {query}: {reason}")


if __name__ == "__main__":
    main()
