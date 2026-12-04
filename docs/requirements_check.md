# 요구사항 점검표 — 정의서 4장 검증 항목 대조

> 2026-11-18 기준. ✅ 충족(근거 있음) · ⚠️ 일부 충족 · ❌ 미충족. 근거의 테스트는 `python -m unittest discover -s tests -t .`

## 필수 (F3001 ~ F3019)

| 항목 | 상태 | 근거 / 빈틈 |
|---|---|---|
| F3001 Tool 명세 정의·등록, 외부/로컬 구분 | ✅ | `scripts/list_tools.py` — 외부 API 툴 7, 로컬 서버 API 툴 4 |
| F3002 후보 조회 Tool (외부 API 래핑, 부족하면 다른 API 로 보충) | ✅ | `search_spots` = 검증된 명소 + 카카오 키워드 검색(사각형 범위, 관광지 분류) 보충, 제외한 명소가 카카오 id 로 다시 들어오지 않음 (`test_spots`) |
| F3003 상세정보 Tool | ✅ | 해·달, 월령, 날씨, 미세먼지, 조석 |
| F3004 보조 정보 Tool | ✅ | 좌표, 이동시간. 결과 없음 → `NO_RESULT` (`test_tools_trip`) |
| 4.1 정상·실패 호출이 예외 없이 실패 형식 | ✅ | `test_tools.CommonContractTest` (잘못된 입력, 키 없음, 인증 오류, 타임아웃) |
| 4.1 비어 있는 속성을 임의 값으로 채우지 않음 | ✅ | 다음 날 출몰 실패 → `null` + 경고 (`test_next_day_failure_keeps_today_and_never_guesses`) |
| F3005 요청 분석, 없던 조건을 채우지 않음 | ✅ | 분석 프롬프트 + 기본값은 `assumptions` 로 명시 |
| 4.2 그래프 분석→계획→실행→판단→응답 | ✅ | `app/agent/graph.py`, `test_node_order_and_events` |
| 4.2 Tool 이 필요 없는 요청(인사·사용법)의 계획이 다른가 | ✅ | `intent=smalltalk` → analyze → respond, Tool·응답 LLM 호출 0 (`test_smalltalk_needs_no_tools`). 실측: '안녕', '어떻게 써?', '고마워' 모두 smalltalk |
| F3006·F3007 계획·실행·결과 통합, 한 Tool 실패해도 진행 | ✅ | `$ref` 연결, `DEPENDENCY_FAILED`, `test_weather_api_down_still_answers_without_inventing` |
| F3008 제약 판단, 지어내지 않고 역산 기준 제시 | ✅ | 판단은 코드, '늦어도 HH:MM 출발' 역산, 기준은 `rules.py` |
| F3009 재계획, 확보한 결과 재호출 없음 | ✅ | `test_replan_reuses_tool_results` (캐시 재사용) |
| 4.2 상한 도달 시 멈추고 **사유와 함께** 응답 | ✅ | `stop_reason` + `replan_limit` 이벤트. 날씨를 모두 흐림으로 만들어 날짜 재계획 3회 후 멈춤 재현 (`test_replan_limit_stops_with_reason`) |
| F3010 대화 맥락, 바뀐 조건만 갱신 | ✅ | `test_missing_origin_is_asked_then_remembered` |
| F3011 근거와 함께 응답, 제외 후보 사유 | ✅ | 요청 날짜 결과·대안의 이슈 표시 |
| F3012 이벤트 발행 (단계, Tool, **LLM 판단과 이유**) | ✅ | `llm_decision` 이벤트: intent·reason·추출 항목·규칙으로 뒤집혔는지 (`test_llm_decision_and_reason_are_logged`), 로그 상세 화면에 표시 |
| F3013 로깅 Agent 저장 (LLM 없음, 세션 구분) | ✅ | `test_logging_agent`, 로깅 Agent 없이도 메인 Agent 동작 (대부분의 테스트가 구독자 없이 실행) |
| F3014 로그 목록·상세·삭제, 수정 API 없음 | ✅ | `test_list_delete_and_no_update` (PUT/PATCH 405) |
| F3015 계획 저장·조회, 겹침 경고 | ✅ | 저장·겹침 경고, 화면 목록에 저장·수정 일시 표시 |
| F3016 계획 수정·삭제, 목록 즉시 반영 | ✅ | 계획 탭 |
| F3017 FastAPI | ✅ | `/docs` |
| F3018·F3019 화면, 실행 과정·오류 안내 | ✅ | 실시간 노드·Tool·재계획 표시, 키 누락 시 안내 문구 |

## 심화 (F3020 ~ F3023)

| 항목 | 상태 | 근거 / 빈틈 |
|---|---|---|
| F3020 반복 호출·과다 재계획·계획 불일치 탐지 (규칙) | ✅ | `test_anomaly` |
| F3020 이상 건만 LLM 진단 | ✅ | `test_normal_run_is_not_diagnosed`, 실제 재현 진단 |
| F3020 근거 이벤트가 없으면 **'판정 불가'** | ✅ | `assess()` → normal / anomalous / **undetermined** + 확인하지 못한 규칙과 빠진 이벤트 기록. 단일 Agent 실행은 계획 이벤트가 없어 판정 불가 (`UndeterminedTest`) |
| F3020 판단 결과를 **메인 Agent 가 참조** | ✅ | 로깅 Agent `assess_live()` (실행 중 규칙 판정, LLM 없음) → 판단 노드가 재계획 전에 참조, `anomaly_feedback` 이벤트. 심각한 이상이면 재계획을 멈추고 이유를 응답 (`test_serious_live_anomaly_stops_replanning`) |
| F3021 Planner·Worker 분리 | ✅ | `docs/agent_design.md` §11. 정상 경로 Worker LLM 0회 / 치명적 실패·인자 누락 LLM 없음 / 결과 없음 → Worker LLM 인자 수리(고정 인자 불변) / 약한 일치 → 확인 / Worker 변경 요청 → Planner 재계획 / 로깅 Agent 축 불일치 → Planner 재구성 / 메시지 로그 (`test_planner_worker` 13개). 전후 비교 `docs/f3021_report.md` |
| F3022 RAG Tool, 근거·출처 | ✅ | `test_rag`, 실측 |
| F3022 색인 없을 때 정의한 응답(`NO_INDEX` 등) | ✅ | `NO_INDEX` (`test_missing_index`) |
| F3023 등록 Tool 은 계획 id 만 | ✅ | `test_tool_takes_only_plan_id`, 실제 등록 |
| F3023 **일정 조회** Tool | ✅ | `list_calendar_events(date)` — 그날 0시~다음 날 정오, 종일 일정은 시간을 막지 않음. 실제 Google 조회 확인 |
| F3023 로컬 저장소 구현체 → Google 로 바꿔도 입출력 동일 | ✅ | `LocalCalendar`(SQLite) / `GoogleCalendar`, `CALENDAR_BACKEND=local\|google\|auto`. 출력 키 동일 (`test_same_output_shape_for_local_and_google`) |
| F3023 조회한 일정이 제약 판단에 반영 | ✅ | 날짜마다 일정 조회 → 겹치는 시간을 촬영 구간에서 빼고 `BUSY` 이슈 (`test_existing_event_is_removed_from_window`) |

## 4.7 대표 시나리오 검증 · 4.9 제출 전 점검

| 항목 | 상태 |
|---|---|
| 대표 요청 5개 이상 (한 번에 충족 / 재계획 / 상한 도달 / Tool 실패 / Tool 불필요) 의 결과·로그·기대 차이 | ✅ `docs/scenario_verification.md` — 10개, 1차 실행 차이 3건의 원인·수정·회귀 테스트 포함 |
| 대표 요청 1건 전체 실행 로그, 재계획 사례 로그 샘플 | ✅ `docs/logs/S1.json` (전체), 재계획 `S2`·`S3`·`S4` |
| 4장 항목별 화면 캡처 | ✅ `docs/screenshots/` — 실행 과정·재계획, 로그 이상 징후·진단, 계획, FastAPI 문서, 지도·출발 체크리스트 |
| 비기능 NF3001~NF3007 | ✅ NF3005 응답 스트리밍(첫 글자 4.1초 → 1.0초, `agent_design.md` §7) · NF3007 호출 한도 기입 완료 (`tool_spec.md` §5, 한도 대비 사용량 포함) |
| 셀프 체크리스트 | 3일차 제공 예정 |

## 남은 확인 (제출 전)

| 항목 | 메모 |
|---|---|
| 이상 징후 진단 모델 | ✅ `.env` 에 `OPENAI_DIAGNOSE_MODEL=gpt-4.1` 설정 완료 (캡처 02 의 진단은 설정 전 gpt-4o-mini 결과) |
| 셀프 체크리스트 | 3일차 제공 |
