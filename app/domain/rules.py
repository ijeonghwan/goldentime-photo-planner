"""판단 기준. API 값이 아니라 우리가 정한 기준이므로 한곳에 모으고 최종 응답에 그대로 밝힌다 (F3008)."""
from __future__ import annotations

MAX_REPLANS = 3                    # 재계획 상한
MAX_CANDIDATES_PER_ROUND = 3       # 한 번에 평가할 후보지 수 (API 호출량 제한)
DEFAULT_MAX_TRAVEL_MIN = 180       # 이동시간 제한을 말하지 않았을 때
SETUP_BUFFER_MIN = 30              # 도착 후 장비 설치에 필요한 시간

# 은하수
MILKYWAY_MIN_WINDOW_MIN = 60       # 이보다 짧으면 촬영 가능 시간으로 보지 않는다
MOON_IGNORE_MAX_AGE = 3.0          # 월령이 이 이하이거나
MOON_IGNORE_MIN_AGE = 26.5         # 이 이상이면 달빛이 약해 달이 떠 있어도 무시한다 (밝기 약 9% 이하)
MILKYWAY_SKY_CODES = {1}           # 맑음만 허용
MOON_SHORT_WINDOW_MIN = 120        # 달 때문에 이보다 짧으면 달 없는 날짜도 찾아 비교한다

# 골든아워
GOLDEN_LOW_ALT, GOLDEN_HIGH_ALT = -4.0, 6.0
GOLDEN_MIN_WINDOW_MIN = 20
GOLDEN_SKY_CODES = {1, 3}          # 맑음·구름많음 (구름이 노을을 살리기도 한다)

NO_PRECIP = {"없음"}

# 바다갈라짐 — 간조 ±1시간은 공식 개방 시각이 아니라 우리가 정한 판단 기준이다 (명소별 개방 조위는 근거가 없어 쓰지 않음)
SEA_LOW_TIDE_MARGIN_MIN = 60
SEA_MIN_WINDOW_MIN = 30
SEA_SKY_CODES = {1, 3, 4}          # 흐려도 바닷길은 보인다. 강수만 제외

# 대기질 (참고 이슈, 추천을 막지 않음). 환경부 PM2.5 '나쁨' 기준
HAZE_PM25 = 36

RULES_TEXT = {
    "milkyway": (f"천문박명 사이에서 달이 떠 있는 시간을 뺌 (월령 {MOON_IGNORE_MAX_AGE:g} 이하·{MOON_IGNORE_MIN_AGE:g} 이상은 달 무시), "
                 f"하늘 '맑음'·강수 없음인 시간만, 연속 {MILKYWAY_MIN_WINDOW_MIN}분 이상"),
    "sunset": f"저녁 태양고도 {GOLDEN_HIGH_ALT:g}°~{GOLDEN_LOW_ALT:g}° 구간, 하늘 '맑음' 또는 '구름많음'·강수 없음",
    "sunrise": f"아침 태양고도 {GOLDEN_LOW_ALT:g}°~{GOLDEN_HIGH_ALT:g}° 구간, 하늘 '맑음' 또는 '구름많음'·강수 없음",
    "sea_parting": (f"간조 전후 {SEA_LOW_TIDE_MARGIN_MIN}분 (플래너 기준, 공식 개방 시각 아님) ∩ 낮(일출~일몰) ∩ 강수 없음, "
                    f"연속 {SEA_MIN_WINDOW_MIN}분 이상. 현장 통제 안내를 우선할 것"),
    "common": f"촬영 시작 {SETUP_BUFFER_MIN}분 전 도착, 발효 중인 경보가 있으면 제외 "
              f"(오늘 촬영은 PM2.5 {HAZE_PM25}㎍/㎥ 이상이면 참고로 알림)",
}
