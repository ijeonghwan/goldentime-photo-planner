# 메인 Agent 설계 — 골든타임

> 코드: `app/agent/` · 실행: `python scripts/chat.py "이번 주말 서울시청에서 은하수"` · 테스트: `tests/test_agent.py`

## 1. 흐름 (LangGraph)

```mermaid
flowchart LR
  S((START)) --> A[analyze<br/>LLM 구조화]
  A -->|되물음·미지원·오류| R
  A --> P[plan<br/>코드]
  P -->|되물음| R
  P --> E[execute<br/>Tool 병렬 실행]
  E -->|context 단계| P
  E -->|evaluate 단계| J[judge<br/>코드]
  J -->|재계획 ≤3| P
  J --> R[respond<br/>LLM 작성]
  R --> X((END))
```

| 노드 | 하는 일 | LLM |
|---|---|---|
| analyze | 사용자 문장 + 이전 요청 → `ShootRequest`(모드, 출발지, 촬영지, 날짜 표현, 출발 시각, 이동 제한, 원하는 시간대). 모드·출발지가 없으면 되묻는다. | ✅ 구조화 출력 |
| plan | ① context 단계: 날짜 변환, 출발지·촬영지 좌표, 후보지 검색 ② evaluate 단계: (후보지 × 날짜)마다 해·달 시각, 월령, 날씨, 이동시간 step 생성. 뒤 step 이 앞 step 결과를 쓰면 `$ref` 로 연결한다. | ✗ |
| execute | 선행 결과가 준비된 step 끼리 병렬 실행(최대 6). 선행 실패 시 `DEPENDENCY_FAILED` 로 건너뛴다. | ✗ |
| judge | (후보지 × 날짜)마다 촬영 가능 구간을 계산·판정하고, 실패하면 재계획 축을 고른다. | ✗ |
| respond | 판정 결과 JSON 만 근거로 답변 작성. 실패하면 규칙 기반 템플릿으로 대신한다. | ✅ |

**계획·판단을 코드로 한 이유:** F3008(값을 지어내지 않기)을 구조적으로 보장하고 테스트할 수 있게 하려는 것입니다. LLM 은 문장 이해와 문장 작성에만 씁니다. 심화 F3021(Planner·Worker 분리)에서 LLM Planner 로 바꿔 비교합니다.

## 2. 판정 (`app/agent/evaluate.py`)

촬영 가능 구간 = 천문 구간 − 달 ∩ 원하는 시간대 ∩ 맑은 시간 − 지난 시간 − 도착 전 시간

| 판정 | 조건 |
|---|---|
| `ok` 추천 | 시간별 예보로 확인된 맑은 구간이 연속 기준(은하수 60분, 골든아워 20분) 이상 |
| `tentative` 잠정 | 확인된 구간은 부족하지만, 예보가 아직 없는 시간을 더하면 기준 이상 (예보 미발표·예보 기간 밖·예보 조회 실패) |
| `fail` 부적합 | 그 외. 이유를 이슈 코드로 남긴다 |

이슈 코드: `MOON`, `CLOUDY`, `NO_FORECAST`, `TOO_FAR`, `TOO_LATE`, `WARNING`, `PREFERRED_TIME`, `DATA_MISSING`, `NO_WINDOW`

- 골든아워는 API 가 주지 않으므로 태양고도를 직접 계산합니다(`domain/solar.py`, NOAA 공식). 천문연 일출·일몰·천문박명 8개 시각과 분 단위까지 일치함을 테스트로 확인했습니다.
- 판단 기준 숫자는 `domain/rules.py` 한곳에 모으고, 최종 응답에 그대로 밝힙니다.

## 3. 재계획 (`choose_replan`, 최대 3회)

| 순서 | 상황 | 축 | 예 |
|---|---|---|---|
| 1 | 원하는 시간대에만 막혀 있음 (`PREFERRED_TIME`) | **시간대** | "밤 9~11시" → 달이 떠 있음 → 달 진 뒤 00:55~05:38 |
| 2 | 이동시간 초과, 또는 날씨가 달보다 주된 원인이고 촬영지를 지정하지 않음 | **장소** | 후보 풀(최대 15곳)에서 아직 안 본 곳 |
| 3 | 달·날씨 때문에 그날 안 됨 | **날짜** | 은하수는 30일 안에서 달이 어두운 날 우선, 일출·일몰은 10일 안에서 가까운 날 우선 |
| + | 은하수 '잠정'인데 달 때문에 120분 미만 | **날짜** (1회) | 이번 주말 89분 → 12/7·12/8 도 찾아 비교 |

- 재계획 때 이미 호출한 Tool 은 세션 캐시로 재사용합니다(F3009). `trace[].cache_hit` 과 `tool_finished` 이벤트로 확인할 수 있습니다.
- 응답에는 사용자가 요청한 날짜의 결과(`requested_date_result`)와 재계획 과정(`replan_history`)을 함께 보여줍니다.

## 4. 메모리 (F3010)

- LangGraph `MemorySaver` 체크포인터, `thread_id = session_id`
- 대화 기록(`history`)과 직전 요청(`request`)이 턴을 넘어 유지됩니다. 분석 노드가 이전 요청을 받아 후속 질문("그럼 다음 주는?", "서울시청에서")을 반영합니다.
- Tool 캐시는 세션별로 30분 동안 유지합니다(예보가 오래되지 않도록).

## 5. 이벤트

`app/events.py` 의 버스로 발행하고, 로깅 Agent·실행 시각화가 구독합니다.

| type | 필드 |
|---|---|
| `node_started` / `node_finished` | session_id, node, elapsed_ms, summary |
| `tool_started` / `tool_finished` | session_id, step_id, tool, args / ok, error_code, error_detail(마스킹), elapsed_ms, cache_hit |
| `replan` | session_id, round, axis, reason, before, after |

## 6. 실측 시나리오 (2026-11-18, 실제 GMS LLM + 실제 API)

"이번 주말에 서울시청에서 출발해서 은하수 찍고 싶어. 3시간 이내로 갈 수 있는 곳"

1. 이번 주말(11/21~22) × 가까운 후보 3곳 평가 → 최선은 중미산천문대 11/22 04:16~05:45 **89분**(달 월령 12.2, 밝기 93%) — 시간별 예보 공백으로 잠정
2. 재계획 1 [날짜]: "달 때문에 89분뿐이라 달이 어두운 12/7, 12/8 도 찾아봅니다"
3. 최종: **조경철천문대 12/8(화) 18:45 ~ 12/9(수) 06:01 (676분)**, 월령 29.2, 늦어도 16:06 출발 — 예보 기간 밖이라 잠정
4. 소요 약 13초, Tool 32회, 재계획 1회

## 7. 로깅 Agent (F3012~F3014) — `app/logging_agent/`

LLM 을 쓰지 않는 하위 Agent 입니다. 이벤트 버스를 구독해 **실행(run) 단위**로 이벤트를 모으고, `run_finished` 를 받으면 규칙으로 요약해 SQLite(`data/app.db`)에 한 번에 저장합니다.

| 항목 | 내용 |
|---|---|
| 저장 단위 | run = 사용자 메시지 1회 처리. `session_id` 로 묶어 세션별 조회 |
| 저장 내용 | run 요약(상태, 소요시간, Tool 호출·실패·캐시 재사용 수, LLM 호출 수, 재계획 수) + 전체 이벤트(순서 보존) |
| 상태 | `completed`, `completed_with_failures`, `needs_input`(되물음), `unsupported`, `error`, `failed`, `incomplete` |
| 요약 | 노드 순서, 노드별 소요시간, Tool 별 호출·실패·캐시·소요시간, 실패 코드 집계, LLM 목적별 호출 수, 재계획 축·이유 |
| 조회 | `list_runs`(세션·상태 필터, 페이지), `list_sessions`, `get_run`(이벤트 포함) |
| 삭제 | `delete_run`(이벤트까지 cascade), `delete_session` |
| 수정 | **없음.** 로그는 사실 기록이므로 고칠 수 있으면 신뢰할 수 없습니다. 같은 run_id 로 다시 저장해도 덮어쓰지 않습니다(테스트로 확인). |

- 실행 중에는 메모리에만 쌓아 메인 Agent 를 느리게 하지 않습니다.
- 저장 실패는 메인 Agent 로 전파하지 않습니다(NF3003).
- 저장 전에 모든 이벤트에서 키를 가립니다(NF3002).

실측 로그 예 (일몰, 서울시청 → 하늘공원): 총 9.4초 중 analyze 3.2초 · respond 3.9초 · execute 2.2초 → **LLM 이 응답 시간의 약 75%** (NF3005 개선 근거).

**개선 — 응답 스트리밍 (NF3005).** respond 노드의 LLM 출력을 토큰 단위로 `answer_delta` 이벤트로 발행하고, 기존 SSE(`/api/chat/stream`)가 그대로 화면에 흘려보냅니다.
- 실측 (2026-11-19, 내일 저녁 서울시청 → 일몰): respond LLM 4.1초 중 **첫 글자 1.0초** → 답이 보이기 시작하는 시점이 약 3초 앞당겨짐. 로그의 `llm_call` 이벤트에 `first_token_ms` 로 남습니다.
- 스트리밍 중 LLM 이 실패하면 `answer_reset` 이벤트로 화면을 템플릿 답(fallback)으로 바꿉니다. 마지막 `result` 의 답이 항상 최종본입니다.
- 토큰 조각(`answer_delta`)은 로깅 Agent 가 저장하지 않습니다 (최종 답은 `run_finished` 에 있음).
- `stream` 이 없는 Writer(테스트의 가짜 등)는 예전처럼 한 번에 받습니다 (`StreamingTest`).

## 8. 이상 징후 판단 (F3020) — `app/logging_agent/anomaly.py`

**1단계: 규칙 탐지 (LLM 없음, 모든 실행)** — 로그를 저장할 때 판정해 `runs.anomalies` 에 함께 기록합니다.

| 코드 | 심각도 | 규칙 |
|---|---|---|
| `REPEATED_CALL` | 주의 | 같은 Tool·같은 인자를 캐시 없이 다시 호출 (캐시 재사용은 정상) |
| `UNPLANNED_CALL` | 심각 | `plan_created` 이벤트에 없던 step 호출 |
| `REPLAN_LIMIT` | 주의 | 재계획 상한(3회) 도달 |
| `INEFFECTIVE_REPLAN` | 심각 | 재계획을 했지만 결국 추천 없음 |
| `REPLAN_AXIS_MISMATCH` | 심각 | 모든 라운드에 남은 실패 원인을, 선택한 축이 해결할 수 없음 (예: `TOO_FAR` 인데 날짜만 바꿈) |
| `HIGH_FAILURE_RATE` | 주의 | Tool 실패율 30% 이상, 실패 2건 이상 |
| `LLM_FAILURE` | 주의 | LLM 호출 실패 |
| `SLOW_RUN` | 참고 | 30초 초과 |
| `RUN_NOT_COMPLETED` | 심각 | 비정상 종료 |

**2단계: LLM 진단 (이상 건만)** — 원인·근거·개선안·확신도를 구조화 출력으로 받습니다.
- 사용자 응답을 늦추지 않도록 백그라운드 스레드에서 실행합니다.
- 실행 로그를 고치지 않도록 `run_diagnoses` 테이블에 **한 번만 추가**합니다(덮어쓰기 불가, 테스트로 확인).
- 이상 건에만 호출되므로 더 정확한 모델을 따로 지정할 수 있습니다(`OPENAI_DIAGNOSE_MODEL`, 예: gpt-4.1).
- 판정 근거를 남기도록 판단 노드가 `evaluated` 이벤트(후보별 판정·이슈 코드)를 발행합니다.

**검증 과정 (실측)** — 브라우저 확인 때 찾은 버그(거리 초과인데 날짜만 3번 바꿈)를 이전 커밋(`bae35a5`)의 판단 로직으로 실제 API·LLM 에서 재현해 확인했습니다.

| 단계 | 탐지 | 진단 |
|---|---|---|
| ① 판정 이벤트 없음 + gpt-4o-mini | `REPLAN_LIMIT`, `INEFFECTIVE_REPLAN` | ✗ "예보 범위 문제" — 근거(TOO_FAR)가 로그에 없었음 |
| ② `evaluated` 이벤트 추가 | 같음 | ✗ TOO_FAR 를 인용했지만 "날짜 대안을 더 찾으라"는 반대 방향 개선안 |
| ③ `REPLAN_AXIS_MISMATCH` 규칙 + 축-이슈 대응표 + gpt-4.1 | + `REPLAN_AXIS_MISMATCH` | ✓ "TOO_FAR 가 지속되는데 date 축으로만 재계획 → judge 의 축 결정 로직 수정" (실제 수정 방향과 일치) |

교훈: **코드로 확정할 수 있는 판단(축과 이슈의 불일치)은 규칙으로 탐지하고, LLM 에는 근거를 충분히 준 뒤 원인 설명과 개선안만 맡긴다.**

## 9. 촬영 가이드 RAG (F3022) — `app/rag/store.py`, `app/tools/guide.py`

| 단계 | 내용 |
|---|---|
| 문서 | `docs/guides/*.md` 5편 (은하수, 골든·블루아워, 겨울 야간 장비, 안전수칙, 플래너 FAQ). 일반 촬영 지식만 쓰고, 출처가 불분명한 장소별 사실은 쓰지 않았다 |
| 청크 | 제목(`#`, `##`) 단위 → 700자, 겹침 100자 → 28개. 제목을 본문 앞에 붙여 함께 임베딩. 첫 줄 `<!-- modes: … -->` 로 모드 메타데이터 |
| 임베딩 | GMS `text-embedding-3-small` (1536차원). ChromaDB 기본 모델을 내려받지 않는다 |
| 저장 | ChromaDB `chroma_db/` (git 제외), 코사인 거리, 사용 통계 전송 끔. `scripts/build_rag_index.py` 로 재생성 |
| 검색 | 벡터 검색으로 k×3 후보 → **하이브리드 재정렬** (0.7 × 벡터 유사도 + 0.3 × 핵심 단어 일치율) → 0.3 미만 버림 |
| Agent | 분석 노드가 `guide_question`, `wants_plan` 을 뽑는다. 가이드만 물으면 analyze → plan → execute → respond (판단 노드·외부 API 없음). 일정과 섞이면 일정 계획에 가이드 검색 step 을 더한다 |

실측으로 고친 것
- 모드 표시 주석이 그 자체로 청크가 되어 쓸모없는 청크 5개가 색인돼 있었다 → 주석 제거 후 색인 (33 → 28개)
- "일몰 … 화이트밸런스는?" 에서 임베딩만으로는 정답 섹션이 상위 3개 밖 → 하이브리드 재정렬로 1위 (0.556)
- LLM 이 일정이 있는데 `wants_plan=false`, 날짜 누락 → 이번 턴에 출발지·촬영지·날짜가 새로 나오면 코드가 일정 요청으로 확정
- 가이드 질문이 "화이트밸런스는?" 처럼 잘려 맥락이 사라짐 → 검색어에 촬영 종류를 붙임
- 일정·가이드를 한 프롬프트로 쓰면 가이드 답을 빠뜨림 → 두 답을 따로 쓰고 이어 붙임 (`respond_guide` LLM 호출로 집계)
- 가이드에 없는 질문(카메라 기종 추천)은 "가이드에 없는 내용"이라고 밝힌다

## 10. Google Calendar (F3023) — `app/tools/calendar.py`

| 항목 | 내용 |
|---|---|
| 입력 | **계획 id 하나** (`pln_[0-9a-f]+` 형식 검증). 제목·시각·장소·근거는 저장된 계획에서 읽는다. 스키마에 다른 필드가 없음을 테스트로 고정 |
| 중복 방지 | 이미 `calendar_event_id` 가 있으면 새로 만들지 않고 기존 일정을 돌려준다 |
| 일정 내용 | 제목 `📷 {계획 제목}`, 장소명, 근거·좌표·계획 id, Asia/Seoul 시간대, 3시간·1시간 전 알림, 비공개 속성에 계획 id |
| 권한 | `calendar.events` 만 (일정 생성·수정). 캘린더 설정·공유에는 접근하지 않음 |
| 인증 | OAuth 데스크톱 앱. `secrets/google_client.json` + 최초 1회 `scripts/google_auth.py` → `secrets/google_token.json` (git 제외). 만료 시 refresh token 으로 자동 갱신 |
| 실패 코드 | `NOT_FOUND`(404), `INVALID_ARGUMENT`(422), `NOT_CONFIGURED`·`AUTH_REQUIRED`(409, 연결 방법 안내), `AUTH_FAILED`(403), `RATE_LIMITED`(429), `UPSTREAM_ERROR`(502). 실패하면 계획에 일정 id 를 기록하지 않는다 |
| 화면 | 계획 카드의 '📅 캘린더' 버튼 → `POST /api/plans/{id}/calendar`. 연결 전이면 버튼을 막고 안내 문구 표시 |

## 11. Planner·Worker 구조 (F3021)

| 역할 | 노드·모듈 | 규칙으로 처리 (LLM 0회) | LLM 을 부르는 경우 — 규칙으로 판단할 수 없을 때만 |
|---|---|---|---|
| **Planner** | `analyze`·`plan`·`judge` (`graph.py`) | 작업 목록 생성(`$ref` 의존성), 판정, 재계획 축 선택(`choose_replan`), Worker 변경 요청 반영 | ① 자연어 요청 이해(분석) ② 실패 원인이 규칙표에 없어(자료 조회 실패뿐) 축을 정할 수 없을 때 `LLMPlanner` → place / date / stop |
| **Worker** | `execute` (`worker.py`) | 병렬 실행, 치명적 실패·필수 인자 누락은 그대로 보고, 고칠 수 없는 실패는 변경 요청 | ① Tool 이 **결과 없음**이면 고칠 수 있는 인자만 고쳐 1회 재호출 ② 성공했지만 **약한 일치**(검색어와 같은 이름 없음 + 결과 2건 이하)면 오타 여부를 확인해 제안만 올림 |
| **로깅 Agent** (검증) | `logging_agent/` | 이상 징후 규칙 판정, 실행 중 판정(`assess_live`) | 이상 건의 원인 진단 |

**주고받는 메시지** (`agent_message` 이벤트, 실행 로그에 남음)

| from → to | kind | 내용 |
|---|---|---|
| planner → worker | `task_list` | 작업 id·Tool·목적·**고정 인자** 목록 |
| worker → planner | `task_results` | 성공·실패·수리한 작업 id |
| worker → planner | `repaired` / `suggestion` | 고친 인자 / 확인이 필요한 다른 후보 |
| worker → planner | `change_request` | `drop_spot` (예: 경로 없음, 15km 안 조석 지점 없음) |
| planner → worker | `accepted_change_request`, `replan` | 반영한 요청, 새 재계획 |
| logging_agent → planner | `anomaly_verdict` | 실행 중 판정과 조치 (`continue` / `replan_other_axis` / `stop_replan`) |

**규칙**
- 고정 인자는 `apply_repair` 가 원래 값으로 되돌린다 (LLM 이 `limit` 을 99 로 바꿔도 반영되지 않음 — 테스트).
- 로깅 Agent 가 `REPLAN_AXIS_MISMATCH` 를 판정하면 Planner 가 그 축을 금지하고(`banned_axes`) 작업 목록을 다시 구성한다. 다른 축이 없으면 멈춘다.
- Worker 의 `drop_spot` 요청이 오면 Planner 는 그 후보를 빼고 아직 안 본 후보지가 있으면 장소 축으로 재계획한다.

**만들면서 찾은 것**
- 길찾기가 경로를 못 찾아도 판정이 '추천'을 냈다 → 경로 없음은 `NO_ROUTE` 로 탈락, 일시적 실패는 '잠정'으로
- 변경 요청 데이터의 `kind` 키가 메시지 함수 인자와 충돌해 Worker 가 예외로 멈출 수 있었다 → `action` 으로 변경
- 실측: '안반대기' 는 카카오가 원주시 계곡 '안반대기골' 1건을 돌려줘 **엉뚱한 곳을 조용히 추천**했다 → 약한 일치 확인 + 사용자 확인
- 테스트 클래스에 `run` 이라는 메서드를 만들어 `TestCase.run` 을 덮어쓰는 바람에 테스트 8개가 **조용히 실행되지 않았다** → 이름 변경

**구조 변경 전후 비교:** `docs/f3021_report.md` (단일 Agent 대비 응답 -40%, LLM 호출 -65%, 판단 오류 3/4 → 0)
