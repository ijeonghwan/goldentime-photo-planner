"""출발 체크리스트 — 추천 결과(Tool 값)와 촬영 가이드 문서만으로 만든다. LLM 을 쓰지 않는다.

- 시간표: 출발 → 도착 → (모드별 기준 시각) → 촬영 가능 구간. 시각은 모두 추천의 facts·window 값 그대로
- 장비: docs/guides/gear_winter_night.md '기본 장비 체크리스트' 목록 + 모드별 추가 항목
- 주의: 특보·대기질·안전수칙 (값이 있을 때만)
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from functools import lru_cache

from app.config import ROOT_DIR

GUIDES = ROOT_DIR / "docs" / "guides"
GEAR_SOURCE = "야간·겨울 촬영 장비와 준비 > 기본 장비 체크리스트"

MODE_GEAR = {
    "milkyway": (["초점링 고정용 테이프 (밝은 별로 수동초점을 맞춘 뒤 고정)"], "은하수 촬영 가이드 > 초점 맞추기"),
    "sunset": (["하프 ND(GND) 필터 (하늘과 땅의 밝기 차이)", "화이트밸런스 주광(5200~5600K) 고정"],
               "일출·일몰 촬영 가이드 > 필터 · 노출과 화이트밸런스"),
    "sunrise": (["하프 ND(GND) 필터 (하늘과 땅의 밝기 차이)", "화이트밸런스 주광(5200~5600K) 고정"],
                "일출·일몰 촬영 가이드 > 필터 · 노출과 화이트밸런스"),
    "sea_parting": (["물때표 (간조 시각 확인)", "미끄럼 방지 신발"], "안전수칙 > 바다갈라짐과 갯벌"),
}

SAFETY = {
    "milkyway": "산간 도로는 밤에 블랙아이스가 생기기 쉽습니다. 출발 전 가족·지인에게 장소와 귀가 예정 시각을 알려 두세요.",
    "sunrise": "어두운 길을 걸어야 하니 이동 시간을 넉넉히 잡으세요 (해 뜨기 40~60분 전 도착 권장).",
    "sunset": "해가 진 뒤 20~30분 동안 하늘색이 크게 변하니 바로 철수하지 마세요.",
    "sea_parting": "물이 들어오기 시작하면 빠르게 잠깁니다. 만조로 바뀌기 훨씬 전에 육지로 돌아오고 현장 통제 안내를 따르세요.",
}


@lru_cache(maxsize=1)
def base_gear() -> tuple[str, ...]:
    """가이드 문서의 '기본 장비 체크리스트' 목록을 그대로 읽는다 (문서를 고치면 체크리스트도 바뀐다)."""
    text = (GUIDES / "gear_winter_night.md").read_text(encoding="utf-8")
    m = re.search(r"## 기본 장비 체크리스트\n(.*?)(?:\n## |\Z)", text, re.S)
    return tuple(line[2:].strip() for line in (m.group(1) if m else "").splitlines() if line.startswith("- "))


def _shift(iso: str, minutes: int) -> str:
    return (datetime.fromisoformat(iso) + timedelta(minutes=minutes)).isoformat(timespec="minutes")


def build_checklist(rec: dict | None, mode: str) -> dict | None:
    if not rec or not rec.get("window"):
        return None
    facts, window = rec.get("facts") or {}, rec["window"]
    timeline: list[dict] = []

    def add(time: str | None, label: str, kind: str) -> None:
        if time:
            timeline.append({"time": time, "label": label, "kind": kind})

    travel = facts.get("travel")
    if rec.get("latest_departure"):
        add(rec["latest_departure"], "늦어도 출발", "travel")
        if travel:
            add(_shift(rec["latest_departure"], travel["duration_min"]), f"도착 (이동 {travel['duration_min']}분)", "travel")
    elif travel:
        add(travel.get("depart_at"), "출발", "travel")
        add(travel.get("arrive_at"), f"도착 (이동 {travel['duration_min']}분)", "travel")

    if mode == "milkyway":
        add((facts.get("dark_night") or {}).get("start"), "천문박명 끝 (하늘이 완전히 어두워짐)", "sky")
        for m in facts.get("moon_up") or []:
            if window["start"] <= m["end"] <= window["end"]:  # 촬영 구간 안에서 지는 달만
                add(m["end"], "달 짐", "sky")
    elif mode in ("sunset", "sunrise"):
        gh = facts.get("golden_hour") or {}
        add(gh.get("start"), "골든아워 시작", "sky")
        add(gh.get("end"), "골든아워 끝", "sky")
    elif mode == "sea_parting":
        for low in (facts.get("tide") or {}).get("low_tides") or []:
            add(low["time"], f"간조 ({round(low['level_cm'])}cm)", "sky")

    add(window["start"], "촬영 시작", "shoot")
    add(window["end"], "촬영 끝", "shoot")
    timeline.sort(key=lambda t: datetime.fromisoformat(t["time"]))
    # 출발 전에 지나가는 하늘 시각(예: 은하수 모드의 천문박명 끝 18:43, 출발 21:26)은 할 일이 아니므로 시간표에서 뺀다
    depart = next((t["time"] for t in timeline if t["kind"] == "travel"), None)
    before = [t for t in timeline if depart and t["kind"] == "sky"
              and datetime.fromisoformat(t["time"]) < datetime.fromisoformat(depart)]
    timeline = [t for t in timeline if t not in before]

    extra, extra_source = MODE_GEAR.get(mode, ([], None))
    notes = [f"참고: {t['label']} {t['time'][11:16]} (출발 전)" for t in before]
    notes += list(facts.get("warning_notes") or [])
    air = facts.get("air")
    if air and air.get("pm25_grade") in ("나쁨", "매우나쁨"):
        notes.append(f"초미세먼지 {air['pm25_grade']} ({air['pm25']}㎍/㎥) — 마스크를 챙기고 먼 풍경은 뿌옇게 나올 수 있습니다.")
    if mode in SAFETY:
        notes.append(SAFETY[mode])
    return {
        "timeline": timeline,
        "gear": list(base_gear()) + extra,
        "notes": notes,
        "sources": [GEAR_SOURCE] + ([extra_source] if extra_source else []) + ["안전수칙"],
    }
