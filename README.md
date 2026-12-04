# 골든타임 — 자연현상 촬영 플래너

은하수·일출·일몰·바다갈라짐을 **언제, 어디서** 찍을 수 있는지 계획해 주는 Agent 서비스입니다.
천문박명·달·구름·물때·이동시간·기존 일정을 겹쳐 촬영 가능한 시간을 계산하고, 조건이 안 맞으면 **장소·날짜·시간대** 중 원인에 맞는 축을 바꿔 다시 계획합니다(최대 3회).

> "오늘 밤 안반데기에서 은하수 볼 수 있어? 서울시청 출발"
> → 달이 00:55 에 지므로 **00:55~05:38 (283분)**, 늦어도 21:06 출발. (천문연·기상청·카카오 실측 값만 사용)

![실행 화면](docs/screenshots/01_chat_time_replan.jpg)

## 실행

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt     # macOS/Linux: .venv/bin/python
cp .env.example .env                                        # 아래 'API 키' 를 채운다

.venv/Scripts/python scripts/check_apis.py                  # 외부 API 연결 점검
.venv/Scripts/python scripts/build_rag_index.py             # 촬영 가이드 RAG 색인 (docs/guides → chroma_db/)
.venv/Scripts/python -m uvicorn app.api.main:app --reload   # 화면 http://localhost:8000 · API 문서 /docs

.venv/Scripts/python -m unittest discover -s tests -t .     # 오프라인 테스트 192개 (실제 응답 파일 기반, 외부 호출·LLM 없음)
.venv/Scripts/python scripts/run_scenarios.py               # 대표 시나리오 10개 실제 실행 → docs/scenario_verification.md
.venv/Scripts/python scripts/chat.py "이번 주말 서울시청에서 은하수"   # 터미널에서 바로 실행
```

## API 키 발급·설정 (`.env`)

| 변수 | 발급 | 비고 |
|---|---|---|
| `OPENAI_API_KEY` | SSAFY GMS 웹 → Key 발급 | `OPENAI_BASE_URL=https://gms.ssafy.io/gmsapi/api.openai.com/v1`, 모델 `gpt-4o-mini`. 이상 징후 진단만 `OPENAI_DIAGNOSE_MODEL=gpt-4.1` 권장 |
| `DATA_GO_KR_KEY` | 공공데이터포털 회원가입 → 아래 8개 서비스 각각 **활용신청** → 마이페이지 인증키의 **Decoding** 키 | 키 하나로 승인된 모든 서비스 호출 |
| `KAKAO_REST_KEY` | developers.kakao.com → 앱 생성 → 앱 키의 **REST API 키** → 제품 설정에서 **카카오맵 활성화** | 로컬·모빌리티 공용 |
| (선택) Google Calendar | Cloud 콘솔 → Calendar API 사용 → OAuth 동의 화면(외부, 테스트 사용자에 본인) → OAuth 클라이언트(데스크톱 앱) JSON 을 `secrets/google_client.json` → `scripts/google_auth.py` | 없으면 로컬 캘린더(SQLite) 사용. `CALENDAR_BACKEND=local\|google\|auto` |

키는 `.env`·`secrets/` 에만 두고 git 에 올리지 않습니다. 로그·오류에서는 키를 가립니다.

## 기능

### 필수 (F3001 ~ F3019)

| 영역 | 기능 |
|---|---|
| Tool (F3001~F3004) | Tool 12종 (`scripts/list_tools.py`) — 외부 API 툴 8 (후보지 검색=명소 목록+카카오, 장소 좌표, 해·달 시각, 월령, 날씨+특보, 미세먼지, 조석, 이동시간) · 로컬 서버 API 툴 4 (날짜 해석, 가이드 RAG, 캘린더 등록·조회). 공통 응답 `{ok, data \| error{code, message}}`, 실패 코드 16종, 예외 없음 |
| 메인 Agent (F3005~F3011) | LangGraph: 분석 → 계획 → 실행 → 판단 → 응답. 판단·재계획은 코드(값을 지어내지 않음), 재계획 3축·상한 3회, 재계획 때 결과 재사용, 대화 맥락 유지, 근거와 판단 기준을 함께 응답 |
| 로깅 (F3012~F3014) | 단계·Tool·LLM 판단(의도와 이유) 이벤트 → LLM 없는 로깅 Agent 가 세션별 SQLite 저장 · 목록·상세·삭제 (수정 API 없음) |
| 계획 (F3015·F3016) | 날짜를 가진 촬영 계획 CRUD, 같은 날짜 시간 겹침은 저장하고 경고 |
| 서버·화면 (F3017~F3019) | FastAPI(대화·SSE 스트림·로그·계획·캘린더), Vue 화면: 실시간 실행 과정, 밤 시간 막대, 계획·로그 관리 |

### 심화 (F3020 ~ F3023)

| 기능 | 요약 |
|---|---|
| F3020 이상 징후 | 규칙 9종으로 판정(반복 호출·계획에 없던 호출·과다/효과 없는 재계획·축 불일치 등), 근거가 없으면 '판정 불가', 이상 건만 LLM 진단, 실행 중 판정을 메인 Agent 가 참조 |
| F3021 Planner·Worker | Planner(분석·계획·판단) / Worker(실행) / 로깅 Agent(검증). LLM 은 규칙으로 판단할 수 없을 때만 — Worker 는 '결과 없음'·'약한 일치'에서만 인자 수리·확인, 고정 인자 불변, 변경 요청 → Planner 재계획. **단일 Agent 대비 응답 -40%, LLM 호출 -65%, 시간 판단 오류 3/4 → 0** |
| F3022 RAG | 촬영 가이드 5편 → GMS 임베딩 → ChromaDB, 벡터+핵심 단어 하이브리드 재정렬, 출처 표시, 색인 없으면 `NO_INDEX` |
| F3023 캘린더 | 등록 Tool 은 계획 id 만 입력, 로컬/Google 구현체 교체(입출력 동일), 조회한 일정을 촬영 구간에서 빼고 판단 |

### 추가 개선

| 기능 | 요약 |
|---|---|
| 응답 스트리밍 (NF3005) | 응답 LLM 토큰을 `answer_delta` 로 흘려보냄 — 첫 글자 4.1초 → 1.0초 (실측, `docs/agent_design.md` §7) |
| 추천 지도 | 출발지 → 추천 촬영지와 다른 후보를 지도에 표시 (Leaflet + OpenStreetMap, 키 불필요) |
| 출발 체크리스트 | 출발·도착·천문박명·달 짐·골든아워·간조·촬영 구간 시간표 + 가이드 문서의 장비 목록 + 특보·대기질·안전 주의 (LLM 없음, `app/agent/checklist.py`) |
| 대기질 가까운 측정소 | 에어코리아 측정소정보 좌표로 촬영지에서 가장 가까운 측정소(20km 이내)를 고름. 서비스를 쓸 수 없으면 기존 방식(시군구 이름 → 시도 중앙값) |
| .ics 내보내기 | 저장한 계획을 iCalendar 파일로 받아 어느 캘린더 앱에든 추가 (1시간 전 알림 포함) |

![지도와 출발 체크리스트](docs/screenshots/05_map_checklist.jpg)

## 문서

| 문서 | 내용 |
|---|---|
| [`docs/planning_validation.md`](docs/planning_validation.md) | 기획 검증 (2.7): API 호출 확인, 실제 응답과 Tool 출력 대조, 설계 시험, 검증으로 바꾼 설계 |
| [`docs/tool_spec.md`](docs/tool_spec.md) | Tool 정의서: 입출력·실패 코드·실측 메모, 외부 API 출처·이용조건 (§5) |
| [`docs/agent_design.md`](docs/agent_design.md) | Agent 설계: 실행 흐름, 판정·재계획, 메모리, 이벤트, 로깅 Agent, 심화 기능 |
| [`docs/scenario_verification.md`](docs/scenario_verification.md) | 대표 시나리오 10개 검증 (4.7), 1차 실행 차이와 수정, 실행 로그 `docs/logs/` |
| [`docs/requirements_check.md`](docs/requirements_check.md) | 정의서 4장 항목별 충족 여부와 근거 테스트 |
| [`docs/f3021_report.md`](docs/f3021_report.md) | 구조 변경 전후 비교 리포트 |
| [`docs/demo_script.md`](docs/demo_script.md) | 시연 순서와 설명 포인트 |
| API 명세 | 서버 실행 후 `/docs` (아래 표) |

## API

| 메서드 | 경로 | 설명 |
|---|---|---|
| POST | `/api/chat` · `/api/chat/stream` | 대화 1턴 / 같은 요청을 SSE 로 (`node_*`, `tool_*`, `llm_call`, `llm_decision`, `replan`, `agent_message`, `answer_delta` → `result`). 결과에 `origin`·`checklist` 포함 |
| GET · DELETE | `/api/logs`, `/api/logs/sessions`, `/api/logs/{run_id}`, `/api/logs/sessions/{id}` | 실행 로그 (`anomalous=true` 필터) — **수정 없음** |
| GET · POST · PUT · DELETE | `/api/plans`, `/api/plans/{plan_id}` | 촬영 계획 CRUD, 같은 날짜 겹침 `warnings` |
| GET | `/api/plans/{plan_id}.ics` | 계획을 iCalendar 파일로 내려받기 |
| POST · GET | `/api/plans/{plan_id}/calendar`, `/api/calendar/status` | 캘린더 등록(계획 id 만), 연결 상태 |

오류 응답은 `{"error": {"code", "message"}}` 형식이며 내부 예외 내용은 내보내지 않습니다.

## 외부 API 출처·이용조건

| API | 제공 | 사용 |
|---|---|---|
| 출몰시각·월령 정보 | 한국천문연구원 (공공데이터포털) | 일출·일몰·박명·월출몰, 월령 |
| 단기·초단기·중기예보, 기상특보 | 기상청 (공공데이터포털) | 하늘 상태·강수·특보 |
| 대기오염정보 | 한국환경공단 에어코리아 (공공데이터포털) | 실시간 미세먼지 |
| 조석예보(고·저조) | 국립해양조사원 (공공데이터포털) | 만조·간조 (예보지점 표는 활용가이드 + API 응답 좌표) |
| 로컬·모빌리티 | 카카오 | 장소 좌표·후보지 보충·행정구역, 자동차 길찾기 |
| Calendar API | Google (선택) | 일정 등록·조회 |
| LLM·임베딩 | SSAFY GMS (OpenAI 호환) | 분석·응답·수리·진단, 가이드 임베딩 |

공공데이터포털 자료는 각 서비스의 이용허락범위, 카카오는 카카오 개발자 약관과 앱 쿼터, Google 은 API 서비스 약관을 따릅니다. 서비스별 일일 호출 한도는 각 상세 페이지 기준이며 `docs/tool_spec.md` §5 에 정리합니다.

## 구조

```
app/
  core.py, config.py      실패 코드·ToolError·실행 컨텍스트 / .env·키 가리기
  clients/                공공데이터포털·카카오 호출, 오류 → 실패 코드
  domain/                 격자, 지역·특보 해석, 태양고도, 시간 구간 연산, 판단 기준(rules.py)
  tools/                  Tool 12종 (공통 응답, 세션 캐시, 이벤트, 외부/로컬 구분)
  agent/                  LangGraph — graph.py(Planner·흐름), worker.py, evaluate.py(판정), llm.py, single_agent.py(비교 기준선)
  logging_agent/          로깅 Agent (LLM 없음), 이상 징후(anomaly.py), 실행 중 판정 연결점(monitor.py)
  rag/  plans/  api/      가이드 RAG, 계획 저장소, FastAPI
frontend/                 Vue 3 (빌드 없음)
data/                     촬영 명소 27곳, 조석 예보지점 163곳 (출처 기록)
docs/  tests/  scripts/   문서, 테스트(+실제 응답 fixtures), 점검·시나리오·비교 스크립트
```
