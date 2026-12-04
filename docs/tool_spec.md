# Tool 정의서 — 골든타임 (자연현상 촬영 플래너)

> 기준일 2026-11-18. 모든 응답 예시는 `scripts/check_apis.py` 로 **실제 호출한 응답**(`scripts/out/*.json`)을 근거로 작성했습니다.
> 추정이거나 아직 검증하지 않은 내용은 `⚠️ 미검증` 으로 표시합니다.
>
> **구현 현황:** ✅ 공통 규약(`app/core.py`, `app/tools/base.py`) · ✅ T1~T9 (T3 은 검증된 명소 목록 + 카카오 키워드 검색 보충) · ✅ T10 RAG (`app/rag`, 하이브리드 재정렬) · ✅ T12 Google Calendar (`app/tools/calendar.py`) · ✅ 메인 Agent (`docs/agent_design.md`) — `python -m unittest discover -s tests -t .` (192개 테스트) / T11(Agent Tool) 미구현 — 계획 저장은 사용자가 확인 후 API 로 한다

## 0. 요구사항 매핑

| 요구사항 | 담당 Tool |
|---|---|
| F3002 후보 목록 | T3 `search_spots` |
| F3003 상세 속성 (촬영 조건) | T5 `get_sun_moon_times`, T6 `get_moon_phase`, T7 `get_sky_forecast`, T8 `get_air_quality`, T9 `get_tide_extremes` |
| F3004 위치·일정 보조 정보 | T2 `geocode_place`, T4 `get_travel_time`, T1 `resolve_date` |
| F3015·F3016 계획 저장·수정 (같은 날짜 겹침 경고) | Tool 아님 — `/api/plans` (정의서 2.3: 사용자가 이미 정한 값을 다루는 작업은 Tool 로 두지 않는다) |
| F3022 RAG | T10 `search_photo_guide` |
| F3023 Google Calendar (계획 id만 받음) | T12 `add_to_calendar` |
| F3008 값 지어내지 않기 | 모든 Tool: 값이 없으면 `null` 과 실패 코드를 반환하고, 추정값으로 채우지 않음 |
| F3009 재계획 시 결과 재사용 | §1.4 캐시 |
| NF3001·NF3002 키 보호 | §1.5 |
| NF3003 Tool 실패 내성 | §1.1 — Tool 은 예외를 던지지 않음 |
| NF3007 출처·이용조건 | §5 |

---

## 1. 공통 규약

### 1.1 응답 형식 (모든 Tool 공통)

Tool 은 **절대 예외를 던지지 않고** 항상 아래 두 형태 중 하나를 반환합니다.

```jsonc
// 성공
{
  "ok": true,
  "data": { /* Tool 별 출력 */ },
  "warnings": ["중기예보 구간이라 밤하늘은 판단할 수 없습니다."],   // 선택
  "meta": {
    "tool": "get_sky_forecast",
    "source": "기상청 단기예보",
    "fetched_at": "2026-11-18T13:33:10+09:00",
    "elapsed_ms": 1049,
    "cache_hit": false
  }
}

// 실패
{
  "ok": false,
  "error": {
    "code": "TIMEOUT",
    "message": "기상청 응답이 10초 안에 오지 않았습니다.",   // 사용자에게 보여줘도 안전한 문장
    "retryable": true
  },
  "meta": { "tool": "get_sky_forecast", "source": "기상청 단기예보", "elapsed_ms": 10002, "cache_hit": false }
}
```

- `message` 에는 키, URL, 원본 스택트레이스를 넣지 않습니다(NF3002). 원본 응답은 마스킹한 뒤 로깅 Agent 에만 넘깁니다.
- `retryable` 은 판단 노드가 **같은 호출을 다시 할지, 재계획할지** 고르는 근거입니다.

### 1.2 실패 코드

| 코드 | retryable | 발생 조건 (실제 관측 근거) |
|---|---|---|
| `INVALID_ARGUMENT` | ✗ | 외부 호출 **전** 입력 검증 실패 (위경도 범위 밖, 날짜 형식 오류 등) |
| `NOT_CONFIGURED` | ✗ | `.env` 에 해당 키가 비어 있음 |
| `AUTH_FAILED` | ✗ | HTTP 401/403, 공공데이터포털 `SERVICE_KEY_IS_NOT_REGISTERED_ERROR`(code 30) |
| `SERVICE_NOT_FOUND` | ✗ | 공공데이터포털 `NO_OPENAPI_SERVICE_ERROR`(code 12) — 활용신청 누락 또는 오퍼레이션 이름 오류 |
| `RATE_LIMITED` | ✓ (지연 후) | HTTP 429, 공공데이터포털 `LIMITED_NUMBER_OF_SERVICE_REQUESTS_EXCEEDS_ERROR`(code 22) |
| `TIMEOUT` | ✓ | 10초 안에 응답 없음 |
| `UPSTREAM_ERROR` | ✓ | HTTP 5xx, 응답 파싱 실패, 알 수 없는 resultCode |
| `NO_RESULT` | ✗ | 검색 결과 0건 (카카오 `documents: []`), 예보 조회 시 기상청 resultCode `03` |
| `OUT_OF_RANGE` | ✗ | 예보 가능 기간 밖 (오늘 +10일 초과 등) |
| `NO_VALUE` | ✗ | 측정값이 `-` (에어코리아 강원 40곳 중 13곳에서 관측) |
| `INVALID_STATION` | ✗ | 조석 지점 코드 오류 — 실제 응답 `resultCode 10 INVALID_REQUEST_PARAMETER_ERROR` |
| `NO_STATION` | ✗ | 촬영지 근처에 조석 예보지점이 없음 |
| `NOT_FOUND` | ✗ | 존재하지 않는 계획 id |
| `AUTH_REQUIRED` | ✗ | Google OAuth 를 아직 하지 않음 |

> **"없음"은 오류가 아닙니다.** 기상특보 조회에서 resultCode `03 NO_DATA` 는 "발효 중인 특보 없음"이라는 정상 결과이므로 `ok: true, data.warnings: []` 로 반환합니다.

### 1.3 시간 표기

- 모든 시각은 **KST 오프셋을 붙인 ISO 8601**(`2026-11-18T18:43+09:00`)로 반환합니다.
- 원본 API 의 `HHMM`(천문연), `yyyyMMddHHmm`(기상청)은 Tool 안에서 변환합니다. 밤 촬영은 자정을 넘기 때문에 시각만 쓰면 날짜가 헷갈리기 때문입니다.

### 1.4 캐시와 재사용 (F3009)

- 캐시 키: `tool 이름 + 정규화한 인자`
  - 위경도는 소수 4자리(약 11m)로 반올림합니다.
  - 기상청 Tool 은 위경도 대신 **격자 `(nx, ny)` + 발표시각**을 키로 씁니다. 가까운 두 후보지가 같은 격자면 한 번만 호출합니다.
- 세션 단위로 보관합니다. 재계획 때 날짜만 바꾸면 이동시간(T4)은 다시 호출하지 않고, 장소만 바꾸면 월령(T6)은 다시 호출하지 않습니다.
- 캐시를 쓴 결과는 `meta.cache_hit: true` 로 표시되고, 로깅 Agent 가 재사용 횟수를 셉니다.

### 1.5 키·보안 (NF3001, NF3002)

- 키는 `.env` 에서만 읽습니다(`DATA_GO_KR_KEY`, `KAKAO_REST_KEY`, `OPENAI_API_KEY`).
- 로그와 원본 응답을 저장할 때는 키 원문과 URL 인코딩한 키를 모두 `***` 로 바꿉니다(`check_apis.py` 의 `mask()` 재사용).
- 프론트엔드는 키를 받지 않습니다. 모든 외부 호출은 FastAPI 서버에서만 합니다.

### 1.6 이벤트 (실행 시각화 · 로깅용)

Tool 호출마다 아래 두 이벤트를 발행합니다.

```jsonc
{ "type": "tool_started",  "session_id": "...", "step_id": "s3", "tool": "get_sky_forecast", "args": {"lat": 37.6262, "lon": 128.7393, "date": "2026-11-21"} }
{ "type": "tool_finished", "session_id": "...", "step_id": "s3", "tool": "get_sky_forecast", "ok": true, "error_code": null, "elapsed_ms": 1049, "cache_hit": false }
```

---

## 2. Tool 목록

| # | Tool | 외부 API | 분류 |
|---|---|---|---|
| T1 | `resolve_date` | 없음 (규칙 기반 코드) | F3004 |
| T2 | `geocode_place` | 카카오 로컬 키워드 검색 | F3004 |
| T3 | `search_spots` | 카카오 로컬 + 내부 명소 목록 | F3002 |
| T4 | `get_travel_time` | 카카오모빌리티 길찾기 | F3004 |
| T5 | `get_sun_moon_times` | 천문연 출몰시각 | F3003 |
| T6 | `get_moon_phase` | 천문연 월령 | F3003 |
| T7 | `get_sky_forecast` | 기상청 초단기·단기·중기예보 + 기상특보, 카카오 좌표→행정구역 | F3003 |
| T8 | `get_air_quality` | 에어코리아 시도별 실시간 측정 | F3003 |
| T9 | `get_tide_extremes` | 국립해양조사원 조석예보(고·저조) | F3003 |
| T10 | `search_photo_guide` | ChromaDB (로컬) | F3022 |
| T11 | ~~`save_plan`~~ | — | Tool 로 두지 않음 (위 참고) |
| T12 | `add_to_calendar` | Google Calendar | F3023 |

---

## 3. Tool 상세

### T1. `resolve_date`

**LLM 설명:** "오늘", "이번 주 토요일", "다음 주말", "11/21" 같은 날짜 표현을 실제 날짜로 바꿉니다. 날짜가 필요한 다른 Tool 을 부르기 전에 반드시 먼저 호출하세요.

**왜 필요한가:** API 점검에서 gpt-4o-mini 가 날짜를 `2023-10-04` 로 지어냈습니다. 모델은 오늘 날짜를 모르므로 날짜 계산은 코드가 합니다(F3008).

| 입력 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `expression` | string | ✓ | 사용자가 쓴 날짜 표현 |

기준 시각(`now`)은 LLM 이 넘기지 않고 서버가 주입합니다.

**지원 표현:** 오늘·내일·모레·내일모레·글피 / N일 뒤 / (이번·다음·다다음) 주말 / (이번·다음·다다음 주) X요일 / `11/21`, `11월 21일`, `2026-12-25`, `2026.12.25` / `25일`
- 연도 없이 이미 지난 월일은 내년으로 봅니다 (`1월 3일` → 2027-01-03).
- 이번 달에서 이미 지난 일만 말하면 다음 달로 봅니다 (`5일` → 2026-12-05).
- 요일만 말하면 다가오는 요일입니다. 오늘이 그 요일이면 오늘입니다.
- `새벽`·`자정`이 들어 있으면 `time_hint` 와 함께 "밤 촬영 Tool 에는 전날 날짜를 넘기라"는 경고를 붙입니다.

```jsonc
// 입력 {"expression": "이번 주말"}  (now = 2026-11-18 수요일)
{ "ok": true, "data": {
    "dates": ["2026-11-21", "2026-11-22"],
    "interpretation": "이번 주 토요일·일요일",
    "now": "2026-11-18T13:33+09:00"
} }
```

| 실패 코드 | 조건 |
|---|---|
| `INVALID_ARGUMENT` | 해석할 수 없는 표현. 판단 노드는 사용자에게 날짜를 되묻습니다. |
| `OUT_OF_RANGE` | 과거 날짜 |

---

### T2. `geocode_place`

**LLM 설명:** 사용자가 말한 출발지나 장소 이름("서울역", "안반데기")을 좌표로 바꿉니다.

| 입력 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `query` | string | ✓ | 장소 이름 |
| `limit` | int | | 기본 5, 최대 15 |

- 내부 호출: `GET https://dapi.kakao.com/v2/local/search/keyword.json`

```jsonc
{ "ok": true, "data": { "places": [
    { "name": "안반데기", "address": "강원 강릉시 왕산면 대기리", "lat": 37.6262, "lon": 128.7393,
      "category": "여행 > 관광,명소", "kakao_id": "..." }
] } }
```

| 실패 코드 | 조건 |
|---|---|
| `NO_RESULT` | `documents: []` — 실제 관측 (`kakao_local_empty.json`) |
| `AUTH_FAILED` | 잘못된 키, 또는 카카오맵 서비스를 활성화하지 않음 (401/403) |

- 검색어가 이름에 들어간 결과들이 **서로 다른 시군구**에 있으면 `ambiguous: true` 와 `regions` 목록을 반환합니다. 판단 노드는 사용자에게 어느 곳인지 되묻고, Tool 이 임의로 첫 번째를 고르지 않습니다.
  - 실측: `안반데기` 는 15건 모두 강릉시라서 모호하지 않습니다. `중앙시장` 은 1,968건이 순천·동두천·용인·청주 등에 흩어져 있어 모호합니다.
- 키워드 검색이 0건이면 **주소 검색**(`/v2/local/search/address.json`)으로 한 번 더 찾습니다(`match: "address"`).
- 실측 주소에 `전남광주통합특별시` 같은 새 행정구역 이름이 나옵니다. 시도 정규화는 앞부분으로 처리하므로 영향이 없습니다.

---

### T3. `search_spots` (F3002)

**LLM 설명:** 촬영 모드와 출발지, 최대 이동시간으로 촬영 후보지 목록을 찾습니다. 이동시간은 직선거리로 1차로 걸러낸 값일 뿐이므로, 최종 판단 전에 `get_travel_time` 으로 확인하세요.

| 입력 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `mode` | enum | ✓ | `milkyway`(은하수·별) · `golden`(일출·일몰) · `sea_parting`(바다갈라짐) |
| `origin` | {lat, lon} | ✓ | 출발지 |
| `max_travel_min` | int | ✓ | 최대 이동시간(분), 30~360 |
| `exclude_ids` | string[] | | 재계획 때 이미 탈락한 후보 제외 |
| `limit` | int | | 기본 8 |

**내부 동작**
1. **내부 명소 목록** `data/spots.json` 에서 `mode` 태그가 맞는 곳을 고릅니다. 이름, 좌표, 모드, 출처 URL 을 담고, 사람이 출처를 확인해 작성합니다.
2. **카카오 키워드 검색**을 보조로 씁니다.
   - 모드별 키워드: 은하수 `천문대`·`전망대`·`캠핑장`·`휴양림` / 골든 `전망대`·`해돋이`·`일몰` / 바다갈라짐 `바닷길`
   - 카테고리 필터: `AT4`(관광명소), `AD5`(숙박)
3. **직선거리 1차 필터:** `직선거리 ≤ max_travel_min / 60 × 110km`. 도로 거리는 직선거리보다 길고 평균 시속은 110km 를 넘기 어려우므로, 이 조건으로는 실제 갈 수 있는 곳이 빠지지 않습니다.
4. 같은 장소(150m 이내, 이름 유사)는 하나로 합치고, 직선거리 순으로 `limit` 개를 반환합니다.

**실측으로 바꾼 설계**
- 안반데기 반경 20km 에서 `천문대` 하나로 검색하면 **0건**이었습니다(`kakao_local.json`). 그래서 키워드 하나에 기대지 않고, 여러 키워드와 내부 명소 목록을 함께 씁니다.
- 카카오 키워드 검색은 반경이 **최대 20km**, 결과가 **최대 45건**(15건 × 3페이지)입니다. "2시간 이내" 같은 넓은 범위는 반경 검색만으로 덮을 수 없으므로 `rect` 파라미터와 내부 명소 목록이 주력입니다.

```jsonc
{ "ok": true, "data": {
  "candidates": [
    { "spot_id": "seed:anbandegi", "name": "안반데기", "lat": 37.6262, "lon": 128.7393,
      "source": "seed", "straight_km": 155.4, "tags": ["milkyway", "golden"] },
    { "spot_id": "kakao:12345678", "name": "○○천문대", "lat": 0, "lon": 0,
      "source": "kakao", "straight_km": 0, "tags": ["milkyway"] }
  ],
  "filter": { "max_straight_km": 220, "excluded": 2 }
} }
```

| 실패 코드 | 조건 |
|---|---|
| `NO_RESULT` | 조건에 맞는 후보 0곳. 판단 노드는 `max_travel_min` 을 늘리자고 제안합니다(장소 축 재계획). |
| `INVALID_ARGUMENT` | 모르는 `mode`, 범위를 벗어난 이동시간 |

- 카카오 호출이 실패해도 내부 명소 목록 결과가 있으면 `ok: true` 로 반환하고, `warnings` 에 "카카오 검색 실패 — 내부 명소만 사용"을 남깁니다(NF3003).

---

### T4. `get_travel_time`

**LLM 설명:** 출발지에서 후보지까지 자동차 이동거리와 시간을 조회합니다.

| 입력 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `origin` | {lat, lon} | ✓ | |
| `destination` | {lat, lon} | ✓ | |
| `depart_at` | ISO datetime | | 출발 시각. 없으면 현재 교통 기준 |

- 내부 호출: `GET https://apis-navi.kakaomobility.com/v1/directions`, `origin`·`destination` 은 `"경도,위도"` 순서
- `depart_at` 이 있으면 미래 길찾기 `/v1/future/directions?departure_time=yyyyMMddHHmm` 을 씁니다. ✅ 실측: 11/21 14시 출발 176분 (현재 출발 179분).
- `depart_at` 이 지금부터 10분 이내이거나 이미 지났으면 현재 교통으로 계산합니다. 이미 지난 경우에는 경고를 남깁니다.
- 실측: **서울 → 제주시도 `result_code 0`(성공)**, 538km 421분이 나옵니다. 배편이 포함된 경로이므로 제주를 오가면 "배 시간표 미반영" 경고를 붙입니다.
- 입력은 LLM 이 다루기 쉽도록 중첩 객체 대신 `origin_lat`, `origin_lon`, `dest_lat`, `dest_lon` 으로 평평하게 받습니다.

```jsonc
// 서울시청 → 안반데기 (실측: distance 210477m, duration 10732s)
{ "ok": true, "data": {
    "distance_km": 210.5,
    "duration_min": 179,
    "toll_won": 9800,
    "depart_at": "2026-11-21T14:00+09:00",
    "arrive_at": "2026-11-21T16:59+09:00",
    "traffic_basis": "realtime"     // realtime | predicted
} }
```

| 실패 코드 | 조건 |
|---|---|
| `NO_RESULT` | `routes[0].result_code != 0` — 실측: `104` "출발지와 도착지가 5 m 이내로 설정된 경우 경로를 탐색할 수 없음" |
| `AUTH_FAILED` | 401/403 |

---

### T5. `get_sun_moon_times`

**LLM 설명:** 촬영지의 일출·일몰, 박명(시민·항해·천문), 월출·월몰 시각을 조회합니다. 밤 촬영은 자정을 넘기므로 다음 날 새벽 값도 함께 반환합니다.

| 입력 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `lat`, `lon` | float | ✓ | |
| `date` | YYYY-MM-DD | ✓ | 촬영 시작일 (밤이면 저녁 날짜) |

- 내부 호출: `getLCRiseSetInfo` (`locdate`, `longitude`, `latitude`, `dnYn=Y`). `date` 와 `date+1` 을 **2회** 호출합니다.

**원본 → 출력 변환 (실측 `kasi_riseset.json`, 11/18)**

| 원본 필드 | 값 | 출력 |
|---|---|---|
| `sunrise` / `sunset` | 0708 / 1712 | `sun.rise` / `sun.set` |
| `civilm` / `civile` | 0640 / 1740 | `twilight.civil.dawn` / `.dusk` (블루아워 경계) |
| `nautm` / `naute` | 0608 / 1812 | `twilight.nautical.*` |
| `astm` / `aste` | 0537 / 1843 | `twilight.astronomical.*` (은하수 촬영 가능 시간 경계) |
| `moonrise` / `moontransit` / `moonset` | 1327 / 1907 / `----` | `moon.rise` / `.transit` / `.set` |
| `location` | 강릉 | `kasi_location` (천문연이 기준으로 쓴 지점) |

```jsonc
{ "ok": true, "data": {
  "date": "2026-11-18",
  "sun": { "rise": "2026-11-18T07:08+09:00", "set": "2026-11-18T17:12+09:00" },
  "twilight": {
    "civil":        { "dusk": "2026-11-18T17:40+09:00", "dawn_next": "2026-11-19T06:41+09:00" },
    "nautical":     { "dusk": "2026-11-18T18:12+09:00", "dawn_next": "2026-11-19T06:09+09:00" },
    "astronomical": { "dusk": "2026-11-18T18:43+09:00", "dawn_next": "2026-11-19T05:38+09:00" }
  },
  "dark_night": { "start": "2026-11-18T18:43+09:00", "end": "2026-11-19T05:38+09:00" },
  "moon": { "rise": "2026-11-18T13:27+09:00", "transit": "2026-11-18T19:07+09:00",
            "set": "2026-11-19T00:xx+09:00", "set_from": "next_day" },
  "kasi_location": "강릉"
} }
```
(구현 후 실측: 11/19 월몰 00:55. 출력에는 위 필드 외에 `moon.events`(이틀 치 월출·월몰), `moon.up_during_dark_night`(천문박명 사이에 달이 떠 있는 구간), `moon.up_minutes_during_dark_night` 도 들어 있습니다. 11/18 안반데기는 18:43~00:55, 372분 동안 달이 떠 있습니다. `kasi_location` 은 `대관령` 으로 옵니다.)

**실측으로 정한 규칙**
- `moonset: "----"` 은 **그날 월몰이 없다**는 뜻입니다. 오류가 아니므로 `date+1` 응답의 월몰을 쓰고 `set_from: "next_day"` 로 표시합니다.
- `date+1` 호출이 실패하면 `dark_night.end`, `moon.set` 을 `null` 로 두고 `warnings` 에 남깁니다. 값을 추정하지 않습니다(F3008).

| 실패 코드 | 조건 |
|---|---|
| `NO_RESULT` | 응답 item 없음 |
| `AUTH_FAILED` · `SERVICE_NOT_FOUND` | 공공데이터포털 인증 오류 |

---

### T6. `get_moon_phase`

**LLM 설명:** 날짜의 월령(음력 날짜 기준 달 나이, 0~29.5)을 조회합니다. 보름달에 가까울수록 밤하늘이 밝아 은하수가 잘 보이지 않습니다.

| 입력 | 타입 | 필수 |
|---|---|---|
| `date` | YYYY-MM-DD | ✓ |

- 내부 호출: `getLunPhInfo` (`solYear`, `solMonth`, `solDay`)

```jsonc
// 실측 kasi_moonphase.json: lunAge "9.2"
{ "ok": true, "data": {
    "date": "2026-11-18",
    "lunar_age": 9.2,
    "illumination_pct": 69,        // 월령으로 계산한 값 (아래 식)
    "phase_label": "상현~보름 사이"
} }
```

- `illumination_pct = round((1 - cos(2π × lunar_age / 29.53)) / 2 × 100)` — 천문 공식으로 계산한 값이며 API 가 준 값이 아님을 `data.derived_fields: ["illumination_pct", "phase_label"]` 로 표시합니다.
- 위치와 무관하므로 캐시 키는 날짜뿐입니다. 장소를 바꾸는 재계획에서는 다시 호출하지 않습니다.

---

### T7. `get_sky_forecast`

**LLM 설명:** 촬영지의 날짜별 하늘 상태(맑음·구름많음·흐림), 강수, 기온, 풍속과 발효 중인 기상특보를 조회합니다. 날짜에 따라 초단기·단기·중기예보를 알아서 고릅니다.

| 입력 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `lat`, `lon` | float | ✓ | |
| `date` | YYYY-MM-DD | ✓ | |
| `start`, `end` | ISO datetime | | 관심 구간 (둘 다 주거나 둘 다 생략, 최대 36시간). T5 의 `dark_night` 를 넘기면 그 시간만 추려서 반환. 생략하면 `date` 하루 전체 |

**예보 선택 (응답 데이터 기준)**

날짜만으로 잘라 정하지 않고, **필요한 시각이 실제로 들어 있는 예보**를 고릅니다.

| 순서 | 예보 | 조건 | 정밀도 |
|---|---|---|---|
| 1 | 초단기 `getUltraSrtFcst` | 관심 시각이 지금부터 6시간 이내 | `hourly` |
| 2 | 단기 `getVilageFcst` | 응답에 관심 시각이 들어 있음 | `hourly` |
| 3 | 중기 `getMidLandFcst` | 단기에 없고 오늘 +4~10일 | `am_pm` (밤하늘 판단 불가) |
| — | — | 위 어디에도 없음 | `OUT_OF_RANGE` |

- 실측(11시 발표 단기예보): 11/18~11/20 은 24시간 모두 있고, **11/21 은 00~07시 8개만** 있었습니다. 중기예보는 `wf4Am`(4일 뒤)부터 시작합니다. 그래서 **3일 뒤 저녁은 발표 시각에 따라 비는 구간**이 생길 수 있고, 날짜로 자르면 이 구멍을 놓칩니다.
- 비는 시간이 있으면 `coverage.missing_hours` 에 적고, 판단 노드는 "아직 예보가 나오지 않음 — 잠정 추천"으로 처리합니다.

**보조 처리 (Tool 내부, LLM 에 노출하지 않음)**
- 위경도 → 격자 `(nx, ny)`: 기상청 LCC 변환 (서울시청 → (60,127) 검증 완료, 안반데기 → (90,129))
- 중기 `regId`: 카카오 `coord2regioncode` → 시도·시군구 → 내부 매핑 표. 강원은 영동 7개 시군(강릉·동해·삼척·속초·고성·양양·태백)이면 `11D20000`, 나머지는 `11D10000`

**코드값 변환**

| 원본 | 의미 | 출력 |
|---|---|---|
| `SKY` 1 / 3 / 4 | 맑음 / 구름많음 / 흐림 | `sky` |
| `PTY` 0~4 (단기) | 없음 / 비 / 비·눈 / 눈 / 소나기 | `precip_type` |
| `POP` | 강수확률 % | `pop` |
| `TMP` (단기) · `T1H` (초단기) | 기온 ℃ | `temp_c` |
| `WSD` | 풍속 m/s | `wind_ms` |
| `REH` | 습도 % | `humidity` |
| `wf{n}Am/Pm`, `rnSt{n}Am/Pm` (중기) | 날씨 문장, 강수확률 | `am_pm[]` |

> ⚠️ 기상청은 운량을 **3단계 코드(SKY)로만** 제공하고 구름 비율(%)은 주지 않습니다. 그래서 "구름 30% 이하" 같은 조건은 만들 수 없고, `SKY == 1(맑음)` 으로 판단합니다.

**기상특보 (`getPwnStatus`)**
- `t6` 은 **발효 중**인 특보, `t7` 은 **예비특보**입니다. 실측 응답에는 "강풍주의보 : … 강원도(…)", "강풍 예비특보 … 강릉산지 …" 같은 문장이 들어 있었습니다.
- 문장을 `종류 + 등급 + 구역 목록`으로 분해합니다. 촬영지 시군구 이름(예: `강릉`)이 구역 이름에 들어 있으면 해당 특보로 봅니다.
- 시도 이름만으로 매칭하면 강원 전체를 잡아 버리므로 쓰지 않습니다.
- `…앞바다`, `…먼바다` 같은 해상 구역은 육상 촬영지와 매칭하지 않습니다. `제주도남쪽바깥먼바다`가 '제주'로 시작해 제주 육상 특보로 잘못 잡히는 문제를 테스트에서 발견해 반영했습니다. 바다갈라짐 모드에 필요한 해상 특보 매칭은 별도 과제입니다. 점검 스크립트의 "강원 관련 특보 있음" 판정이 너무 넓었던 문제를 반영했습니다.
- `강릉산지`처럼 산지·평지가 나뉜 구역은 어느 쪽인지 확정할 수 없으므로 둘 다 포함하고 `match_basis: "sigungu"` 로 표시합니다(보수적 판단).
- resultCode `03` 은 "특보 없음"입니다.
- 특보 조회만 실패하면 예보는 그대로 반환하고, `warnings_status: "unavailable"` 과 함께 `warnings` 에 "특보 확인 실패"를 남깁니다.

```jsonc
{ "ok": true, "data": {
  "date": "2026-11-21",
  "source": "short",                   // ultra | short | mid
  "precision": "hourly",               // hourly | am_pm
  "grid": { "nx": 90, "ny": 129 },
  "base_time": "2026-11-18T11:00+09:00",
  "hourly": [
    { "time": "2026-11-21T19:00+09:00", "sky": "맑음", "sky_code": 1, "precip_type": "없음",
      "pop": 10, "temp_c": -3, "wind_ms": 4.2, "humidity": 55 }
  ],
  "am_pm": [],
  "coverage": { "requested": ["...T18:00", "...T05:00"], "missing_hours": ["2026-11-21T08:00+09:00"] },
  "night_sky_assessable": true,
  "weather_warnings": [
    { "kind": "강풍", "level": "예비특보", "zones": ["강릉산지"], "status": "preliminary",
      "match_basis": "sigungu", "raw": "o 11월 18일 오후(12시~18시) : …" }
  ],
  "warnings_status": "ok"              // ok | none | unavailable
} }
```

| 실패 코드 | 조건 |
|---|---|
| `OUT_OF_RANGE` | 오늘 +10일 초과, 또는 어느 예보에도 해당 날짜가 없음 |
| `NO_RESULT` | 단기·초단기 resultCode `03` |
| `UPSTREAM_ERROR` | 응답 파싱 실패 |

---

### T8. `get_air_quality`

**LLM 설명:** 촬영지 근처의 실시간 미세먼지(PM2.5·PM10)를 조회합니다. 미세먼지가 많으면 하늘이 뿌옇게 보여 은하수와 원경 촬영에 불리합니다.

| 입력 | 타입 | 필수 |
|---|---|---|
| `lat`, `lon` | float | ✓ |

- 내부 호출: `getCtprvnRltmMesureDnsty` (`sidoName`, `ver=1.0`). `sidoName` 은 카카오 `coord2regioncode` 로 얻습니다(T7 과 캐시 공유).
- **실시간 값만** 있고 예보가 아닙니다. 며칠 뒤 촬영이면 판단에 쓰지 않고 참고로만 표시합니다(`applicable: false`).

**측정소 고르기**
1. 측정소 이름이 시군구 이름과 일치하면 그 측정소를 씁니다(예: 평창군 → `평창읍`). 실측 목록에 `평창읍`, `정선읍`, `양양읍` 등이 있었습니다.
2. 일치하는 곳이 없으면 같은 시도의 **유효값 중앙값**을 쓰고 `match: "sido_median"` 으로 표시합니다. 강릉 측정소는 `옥천동`, `주문진읍` 같은 동 이름이라 1번으로 찾을 수 없습니다.
3. 값이 `-` 인 측정소는 제외합니다(실측: 강원 40곳 중 13곳).

> 개선: 에어코리아 **측정소정보**(`getMsrstnList`, 측정소 좌표) 로 촬영지에서 가장 가까운 측정소(20km 이내)를 먼저 고릅니다 (`match=nearest`, `station_km`). 서비스를 쓸 수 없거나 20km 안에 측정소가 없으면 위 방식으로 돌아갑니다. 실측(2026-11-19): 전국 673곳, `dmX`=경도·`dmY`=위도. 하늘공원 → 마포구 2.3km, 제부도 → 서신면 7.6km, 안반데기 → 가장 가까운 옥천동(강릉 시내)이 20.7km 라 시도 중앙값 (해발 1100m 고원이라 시내 값은 대표성이 낮음).

```jsonc
{ "ok": true, "data": {
    "station": "평창읍", "match": "sigungu",       // sigungu | sido_median
    "pm25": 26, "pm10": 44, "pm25_grade": "보통", "pm10_grade": "보통",
    "data_time": "2026-11-18T13:00+09:00",
    "applicable": true                             // 촬영일이 오늘이 아니면 false
} }
```

| 실패 코드 | 조건 |
|---|---|
| `NO_VALUE` | 시도 전체에 유효한 측정값이 없음 |

---

### T9. `get_tide_extremes` (바다갈라짐 모드)

**LLM 설명:** 촬영지에서 가장 가까운 조석 예보지점의 만조·간조 시각과 조위를 조회합니다. 바다갈라짐은 간조 무렵에만 볼 수 있습니다.

| 입력 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `lat`, `lon` | float | ✓ | 촬영지 |
| `date` | YYYY-MM-DD | ✓ | |

- 내부 호출: `https://apis.data.go.kr/1192136/tideFcstHghLw/GetTideFcstHghLwApiService` (`obsCode`, `reqDate`, `type=json`). 공공데이터포털 명세에 오퍼레이션 이름이 빠져 있어서, 후보를 직접 호출해 확인했습니다.
- **`date-1`, `date`, `date+1` 3회** 호출합니다. 실측(군산 11/21)에서 하루에 만조·간조가 3번만 나왔습니다. 조석 주기가 약 24시간 50분이라 하루 경계에서 하나가 다음 날로 넘어가기 때문입니다.

**예보지점 고르기**
- 내부 표 `data/tide_stations.json`(코드, 이름, 위경도)에서 가장 가까운 지점을 고릅니다.
- 최대 거리를 넘으면 `NO_STATION` 을 반환합니다. 다른 바다의 조석으로 판단하면 틀리기 때문입니다.
- 표는 **공식 지점 목록(활용가이드)** 의 코드·이름에 API 응답 좌표를 붙여 만들었습니다 (163곳, `scripts/build_tide_stations.py`).

**만조·간조 구분**
- `extrSe` 는 1 오전고조 · 2 오전저조 · 3 오후고조 · 4 오후저조입니다 (활용가이드 1.1.3 으로 확인. 실측 2(163cm)·3(549cm)·4(179cm)와 일치).
- 이웃한 값과 비교한 극대·극소로 한 번 더 교차 확인하고, 둘이 다르면 `warnings` 에 남깁니다.

```jsonc
{ "ok": true, "data": {
  "station": { "code": "DT_0018", "name": "군산", "lat": 35.97555, "lon": 126.56305, "distance_km": 3.1 },
  "extremes": [
    { "time": "2026-11-21T06:30+09:00", "level_cm": 163, "type": "low",  "extr_se": "2" },
    { "time": "2026-11-21T12:28+09:00", "level_cm": 549, "type": "high", "extr_se": "3" },
    { "time": "2026-11-21T19:03+09:00", "level_cm": 179, "type": "low",  "extr_se": "4" }
  ],
  "range": ["2026-11-20", "2026-11-22"]
} }
```

| 실패 코드 | 조건 |
|---|---|
| `NO_STATION` | 최대 거리 안에 예보지점 없음 |
| `INVALID_STATION` | `resultCode 10` — 실측 (`khoa_tide_bad_station.json`) |
| `NO_RESULT` | item 0건 |

> 참고: 국립해양조사원은 **바다갈라짐 정보**를 별도 서비스로도 제공합니다. 명소별 갈라짐 시각을 직접 준다면 이 Tool 보다 정확하므로 활용신청 여부를 검토합니다.

---

### T10. `search_photo_guide` (F3022)

**LLM 설명:** 촬영 설정(셔터·ISO·조리개), 장비, 명소 정보, 안전수칙에 대한 질문에 답할 때 가이드 문서를 검색합니다. 날씨나 시각 같은 실시간 값을 찾는 데는 쓰지 마세요.

| 입력 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `query` | string | ✓ | |
| `mode` | enum | | 모드 메타데이터로 필터 |
| `k` | int | | 기본 4 |

- 저장소: ChromaDB (`chroma_db/`, git 제외), 임베딩은 GMS 경유 OpenAI 임베딩
- 문서: 직접 작성했거나 출처를 밝힌 가이드(`docs/guides/*.md`). 각 청크에 `source`, `section`, `mode` 메타데이터를 붙입니다.

```jsonc
{ "ok": true, "data": { "chunks": [
    { "text": "은하수는 500 법칙(500 ÷ 초점거리)으로 별이 흐르지 않는 최대 노출 시간을 정합니다…",
      "source": "docs/guides/milkyway.md", "section": "노출 설정", "score": 0.82 }
] } }
```

| 실패 코드 | 조건 |
|---|---|
| `NO_RESULT` | 유사도가 기준(0.5) 미만인 것만 있음. 답변에 "가이드에 없는 내용"이라고 밝힙니다. |
| `UPSTREAM_ERROR` | 인덱스가 아직 생성되지 않음 |

---

### T11. `save_plan` — Tool 로 두지 않음 (F3015 는 `/api/plans` 로 구현)

**LLM 설명:** 사용자가 저장을 요청한 촬영 계획을 저장합니다. 같은 날짜에 시간이 겹치는 계획이 있으면 저장은 하되 경고를 함께 반환합니다. 사용자가 명시적으로 요청했을 때만 호출하세요.

| 입력 | 타입 | 필수 |
|---|---|---|
| `title` | string | ✓ |
| `date` | YYYY-MM-DD | ✓ |
| `start`, `end` | ISO datetime | ✓ |
| `spot` | {name, lat, lon} | ✓ |
| `mode` | enum | ✓ |
| `summary` | string | ✓ |
| `reasons` | string[] | | 추천 근거 (최종 응답에서 보여준 것) |
| `session_id` | string | | 서버가 주입 |

```jsonc
{ "ok": true, "data": {
    "plan_id": "pln_01J…",
    "overlaps": [ { "plan_id": "pln_01H…", "title": "안반데기 일출", "start": "…", "end": "…" } ]
}, "warnings": ["같은 날짜(2026-11-21)에 시간이 겹치는 계획이 1건 있습니다."] }
```

| 실패 코드 | 조건 |
|---|---|
| `INVALID_ARGUMENT` | `end ≤ start`, 날짜 형식 오류 |

- 조회·수정·삭제는 FastAPI REST(`/plans`)로 제공하고 Agent Tool 로는 만들지 않습니다. Agent 가 사용자 몰래 계획을 지우는 일을 막기 위해서입니다.

---

### T12. `add_to_calendar` (F3023)

**LLM 설명:** 저장된 촬영 계획을 Google Calendar 에 등록합니다. 계획 id 만 넘기세요.

| 입력 | 타입 | 필수 |
|---|---|---|
| `plan_id` | string | ✓ |

- 요구사항에 따라 **계획 id 만 받습니다.** 제목·시각·장소는 DB 에서 읽으므로, LLM 이 시각을 잘못 옮겨 적을 여지가 없습니다.

```jsonc
{ "ok": true, "data": { "plan_id": "pln_01J…", "event_id": "…", "html_link": "https://www.google.com/calendar/event?eid=…" } }
```

| 실패 코드 | 조건 |
|---|---|
| `NOT_FOUND` | 없는 `plan_id` |
| `AUTH_REQUIRED` | OAuth 토큰 없음. 응답에 "설정 화면에서 Google 연결"을 안내합니다. |
| `UPSTREAM_ERROR` | Calendar API 오류 |

---

## 4. Tool 이 아닌 내부 모듈

LLM 이 고를 필요가 없는 **결정적 계산**은 Tool 로 노출하지 않고 판단 노드에서 코드로 실행합니다. Tool 수를 늘리면 LLM 의 선택 실수만 늘어나기 때문입니다.

| 모듈 | 역할 | 근거 |
|---|---|---|
| `domain/grid.py` | 위경도 → 기상청 격자 | 기상청 LCC 공식, 서울시청 (60,127) 검증 |
| `domain/regions.py` | 시도·시군구 → 중기 regId, 특보 구역 매칭 | 기상청 예보구역 표 |
| `domain/solar.py` | 태양고도 계산 → 골든아워(태양고도 -4°~6°) | NOAA 태양 위치 공식. 계산한 일몰 시각을 천문연 `sunset` 과 비교해 검증 (목표 오차 ±2분) |
| `domain/windows.py` | 시간 구간 교집합 | 아래 판단 기준 |

**모드별 판단 기준 (판단 노드, F3008)**

| 모드 | 촬영 가능 구간 = 아래의 교집합 | 사용하는 Tool 출력 |
|---|---|---|
| 은하수 | 천문박명 사이(`dark_night`) − 달이 떠 있는 구간 (월령 3 이하나 26 이상이면 달 무시) ∩ `SKY=맑음` & `PTY=없음` 인 시간 | T5, T6, T7 |
| 골든아워 | 태양고도 -4°~6° 구간 ∩ 맑음 또는 구름많음 & 강수 없음 | T5 (검증용), T7 |
| 블루아워 | 시민박명 (`sun.set` ~ `civil.dusk`) ∩ 강수 없음 | T5, T7 |
| 바다갈라짐 | 간조 ± 1시간 ∩ 낮 (일출~일몰) ∩ 강수 없음 ∩ 해당 구역 특보 없음 | T9, T5, T7 |
| 공통 | 도착 시각 ≤ 구간 시작 (T4 `arrive_at`) | T4 |

- 위 숫자(월령 3/26, 간조 ±1시간, 태양고도 -4°~6°)는 **API 값이 아니라 우리가 정한 판단 기준**입니다. `config/rules.yaml` 에 두고 최종 응답에 "기준: …"으로 밝힙니다.
- 명소별 갈라짐 개시 조위처럼 공식 근거가 없는 값은 만들지 않습니다.

---

## 5. 외부 API 출처·이용조건 (NF3007)

| API | 제공기관 | 엔드포인트 | 사용 Tool | 일일 호출 한도 | 이용조건 |
|---|---|---|---|---|---|
| 출몰시각 정보 | 한국천문연구원 | `B090041/openapi/service/RiseSetInfoService` | T5 | 10,000 | 공공데이터포털 이용허락범위 |
| 월령 정보 | 한국천문연구원 | `B090041/openapi/service/LunPhInfoService` | T6 | 10,000 | 〃 |
| 단기예보 조회서비스 | 기상청 | `1360000/VilageFcstInfoService_2.0` | T7 | 10,000 | 〃 |
| 중기예보 조회서비스 | 기상청 | `1360000/MidFcstInfoService` | T7 | 10,000 | 〃 |
| 기상특보 조회서비스 | 기상청 | `1360000/WthrWrnInfoService` | T7 | 10,000 | 〃 |
| 에어코리아 대기오염정보 | 한국환경공단 | `B552584/ArpltnInforInqireSvc` | T8 | **500** | 〃 |
| 에어코리아 측정소정보 | 한국환경공단 | `B552584/MsrstnInfoInqireSvc` | T8 | **500** | 〃 |
| 조석예보(고·저조) | 국립해양조사원 | `1192136/tideFcstHghLw` | T9 | 10,000 | 〃 |
| 로컬 (키워드, 좌표→행정구역) | 카카오 | `dapi.kakao.com/v2/local` | T2, T3, T7, T8 | 100,000 | 카카오 개발자 이용약관 |
| 길찾기 | 카카오모빌리티 | `apis-navi.kakaomobility.com/v1/directions` | T4 | **1,000** | 카카오모빌리티 이용약관 |
| Calendar API | Google | `googleapis.com/calendar/v3` | T12 | Google 프로젝트 쿼터 | Google API 서비스 약관 |
| LLM·임베딩 | SSAFY GMS (OpenAI 호환) | `gms.ssafy.io/gmsapi/api.openai.com/v1` | Agent, T10 | 크레딧 30,000 | **2026-11-20 18:00 만료** |

### 한도 대비 사용량 (2026-11-18 대표 시나리오 9개 실측, `docs/logs/`)

| API | 실행 1회당 Tool 호출 (캐시 제외) | Tool 1회당 HTTP | 최악 기준 하루 가능 실행 수 | 줄이는 장치 |
|---|---|---|---|---|
| 기상청 (단기·초단기·중기·특보) | 최대 10, 평균 1.7 | 최대 4 | 약 250회 (10,000 ÷ 40) | 같은 격자·발표시각은 세션 캐시, 초단기는 6시간 안일 때만, 중기는 단기에 없을 때만 |
| 천문연 출몰시각 | 최대 10, 평균 1.7 | 2 (당일·다음 날) | 약 500회 | 좌표·날짜별 세션 캐시 |
| 에어코리아 | 최대 1, 평균 0.3 | 1 | **약 500회** (한도 500) | **오늘 촬영일 때만** 조회, 시도 단위 세션 캐시 |
| 에어코리아 측정소정보 | 최대 1 (대부분 0) | 1 | 사실상 제한 없음 (한도 500) | 전국 목록을 서버 프로세스에서 하루 1번만 조회, 실패는 세션 안에서만 기억 |
| 카카오 길찾기 | 최대 3, 평균 0.8 | 1 | **약 330회** (한도 1,000) | 출발 시각을 말하지 않으면 후보지당 1회, 재계획 때 캐시 재사용 |
| 조석 | 최대 2, 평균 0.2 | 3 (전날·당일·다음 날) | 약 1,600회 | 바다갈라짐일 때만 |
| 카카오 로컬 (장소·후보지·행정구역) | 최대 3, 평균 1.4 | 최대 3 (후보지 검색은 모드별 키워드 1~2회) | 약 11,000회 | 좌표·키워드·범위별 세션 캐시 |

- 가장 먼저 닿는 한도는 **에어코리아(500)** 와 **카카오 길찾기(1,000)** 다. 시연·검증 규모(하루 수십 회)에서는 충분하다.
- 한도를 넘으면 공공데이터포털은 `LIMITED_NUMBER_OF_SERVICE_REQUESTS_EXCEEDS_ERROR`(code 22), 카카오는 HTTP 429 → Tool 이 `RATE_LIMITED`(재시도 가능)로 실패를 돌려준다. 서비스는 멈추지 않는다 (NF3003): 날씨·이동시간이 빠지면 판정을 '잠정'으로 낮추고, 미세먼지는 참고 정보라 판정을 바꾸지 않고 빠진 채 진행한다.
- 일괄 호출 스크립트 사용량: `scripts/build_tide_stations.py` 조석 163회(1회성), `scripts/run_scenarios.py` 1회 실행에 시나리오 10개.

---

## 6. 남은 확인 항목

| 항목 | 해결 방법 |
|---|---|
| 조석 예보지점 목록, `extrSe` 의미 | 조석예보(고·저조) 활용가이드 |
| 카카오 미래 길찾기(`depart_at`) | 점검 스크립트에 호출 추가 |
| ~~에어코리아 측정소 좌표~~ | ✅ 2026-11-19 측정소정보 활용신청·적용 (T8 개선 참고) |
| 바다갈라짐 정보 서비스 | 활용신청 후 응답 형식 확인 |
| 해상 특보 매칭 (바다갈라짐) | 촬영지 → 해상 예보구역 매핑 표 필요 |
| 각 공공 API 트래픽 한도 | 상세 페이지 확인 |

> **T8 구현 메모 (2026-11-18 실측)**
> - 에어코리아는 2026 통합시를 `전남광주` 로 조회해야 광주 측정소까지 나온다 (64곳 = 전남 51 + 광주 13). 예전 이름 `전남`·`광주` 도 동작한다.
> - 기본 조회 건수가 작아 `numOfRows=200` 으로 요청한다 (경기 126곳).
> - 측정소 고르기: 평창→`평창읍`, 마포→`마포구`, 구례→`구례읍` 은 시군구로 찾고, 강릉·서귀포처럼 동 이름 측정소만 있으면 시도 중앙값.
> - 판단에는 오늘 촬영일 때만, PM2.5 36㎍/㎥(환경부 '나쁨') 이상이면 참고 이슈 `HAZE` 로 반영한다. 추천을 막지 않는다.

> **T9 구현 메모 (2026-11-18, 활용가이드 확인)**
> - `extrSe` 확정: 1 오전고조, 2 오전저조, 3 오후고조, 4 오후저조 (활용가이드 1.1.3). 앞서 응답 값으로 추정한 것과 같았다.
> - 예보지점 표 `data/tide_stations.json`: 코드·이름 163개는 활용가이드 1.1.2, 좌표는 코드마다 API 를 1회 호출해 응답의 `lat`·`lot` 사용 (가이드에 좌표 없음). 163곳 모두 가이드 이름 = API 이름. `IE_`(해양과학기지) 제외.
> - 명소별 가장 가까운 지점: 제부도 → 안산 `DT_0008` 3.0km, 무창포 → 무창포항 `SO_1261` 0.5km, 진도 신비의바닷길 → 진도 `DT_0028` 7.6km. 15km 밖이면 `NO_STATION` (안반데기 → 강릉항 25km 로 거절).
> - 바다갈라짐 판정: 간조 ±60분(플래너 기준) ∩ 일출~일몰 ∩ 강수 없음, 연속 30분 이상. 낮 간조가 없으면 `TIDE` 이슈 → 날짜 축 재계획.
> - 조석 API 는 2026-11-18 오후에 타임아웃·5xx 가 간헐적으로 있었다. Tool 은 `TIMEOUT`(재시도 가능)으로 실패를 돌려준다.
