"""T12 캘린더 Tool (F3023): 일정 등록·조회. 구현체(로컬 SQLite / Google Calendar)를 바꿔도 Tool 입출력은 같다.

- 등록 Tool 은 계획 id 하나만 받는다. 제목·시각·장소는 저장된 계획에서 읽으므로 모델이 값을 지어낼 수 없다.
- 같은 계획을 두 번 등록하지 않는다 (이미 등록됐으면 기존 일정을 돌려준다).
- 구현체 선택: CALENDAR_BACKEND = local | google | auto(기본: Google 연결 토큰이 있으면 google, 없으면 local)
- Google 권한은 calendar.events 만 (일정 조회·생성). OAuth 클라이언트·토큰은 secrets/ (git 제외), 최초 연결 scripts/google_auth.py
"""
from __future__ import annotations

import datetime as dt
import os
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Protocol

from pydantic import Field

from app.config import KST, ROOT_DIR
from app.core import ErrorCode, ToolError
from app.plans.store import PlanStore
from app.tools.base import tool
from app.tools.schemas import ToolArgs

SCOPES = ["https://www.googleapis.com/auth/calendar.events"]
TIMEZONE = "Asia/Seoul"
MODE_LABEL = {"milkyway": "은하수", "sunset": "일몰", "sunrise": "일출", "sea_parting": "바다갈라짐"}


def client_file() -> Path:
    return Path(os.getenv("GOOGLE_CLIENT_FILE") or ROOT_DIR / "secrets" / "google_client.json")


def token_file() -> Path:
    return Path(os.getenv("GOOGLE_TOKEN_FILE") or ROOT_DIR / "secrets" / "google_token.json")


# ── 계획 저장소 (API 서버가 시작할 때 같은 인스턴스를 넣는다) ─────────
_plan_store: PlanStore | None = None


def set_plan_store(store: PlanStore | None) -> None:
    global _plan_store
    _plan_store = store


def get_plan_store() -> PlanStore:
    global _plan_store
    if _plan_store is None:
        _plan_store = PlanStore()
    return _plan_store


def rfc3339(value: str) -> str:
    """'2026-11-19T00:55+09:00' → '2026-11-19T00:55:00+09:00'.
    Google Calendar 는 초까지 있는 RFC3339 만 받는다 (초가 없으면 400 Bad Request — 실제 호출에서 확인)."""
    return datetime.fromisoformat(value).isoformat(timespec="seconds")


def _iso(value: datetime) -> str:
    return value.astimezone(KST).isoformat(timespec="minutes")


# ── 구현체 ────────────────────────────────────────────────
class CalendarBackend(Protocol):
    name: str

    def create_event(self, plan: dict) -> dict: ...                           # {"event_id", "html_link"}

    def list_events(self, start: datetime, end: datetime) -> list[dict]: ...  # [{"event_id","title","start","end","all_day","plan_id"}]


class LocalCalendar:
    """로컬 SQLite 캘린더. Google 연결 없이도 등록·조회가 동작한다."""

    name = "local"
    SCHEMA = """CREATE TABLE IF NOT EXISTS calendar_events (
        event_id TEXT PRIMARY KEY, plan_id TEXT UNIQUE, title TEXT, start_at TEXT, end_at TEXT, created_at TEXT)"""

    def __init__(self, path: Path):
        self.path = path
        with self._conn() as conn:
            conn.execute(self.SCHEMA)

    @contextmanager
    def _conn(self):
        # sqlite3 의 `with connect()` 는 커밋만 하고 연결을 닫지 않는다 → 파일 핸들이 남아 Windows 에서 잠김 (테스트에서 발견)
        conn = sqlite3.connect(self.path, timeout=5)
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def create_event(self, plan: dict) -> dict:
        event_id = f"local_{uuid.uuid4().hex[:12]}"
        with self._conn() as conn:
            conn.execute("INSERT INTO calendar_events VALUES (?, ?, ?, ?, ?, ?)",
                         (event_id, plan["plan_id"], f"📷 {plan['title']}", plan["start"], plan["end"],
                          datetime.now(KST).isoformat(timespec="seconds")))
        return {"event_id": event_id, "html_link": None}

    def list_events(self, start: datetime, end: datetime) -> list[dict]:
        with self._conn() as conn:
            rows = conn.execute("SELECT event_id, title, start_at, end_at, plan_id FROM calendar_events").fetchall()
        out = []
        for event_id, title, s, e, plan_id in rows:
            if datetime.fromisoformat(s) < end and start < datetime.fromisoformat(e):
                out.append({"event_id": event_id, "title": title, "start": s, "end": e, "all_day": False, "plan_id": plan_id})
        return sorted(out, key=lambda x: x["start"])


class GoogleCalendar:
    name = "google"

    def __init__(self, creds=None):
        self.service = build_service(creds or load_credentials())

    def create_event(self, plan: dict) -> dict:
        event = _google_call(lambda: self.service.events().insert(calendarId="primary", body=event_body(plan)).execute())
        return {"event_id": event["id"], "html_link": event.get("htmlLink")}

    def list_events(self, start: datetime, end: datetime) -> list[dict]:
        res = _google_call(lambda: self.service.events().list(
            calendarId="primary", timeMin=start.isoformat(timespec="seconds"), timeMax=end.isoformat(timespec="seconds"),
            singleEvents=True, orderBy="startTime", maxResults=50).execute())
        out = []
        for item in res.get("items", []):
            s, e = item.get("start", {}), item.get("end", {})
            all_day = "dateTime" not in s
            out.append({"event_id": item["id"], "title": item.get("summary") or "(제목 없음)",
                        "start": _iso(datetime.fromisoformat(s["dateTime"])) if not all_day else s.get("date"),
                        "end": _iso(datetime.fromisoformat(e["dateTime"])) if not all_day else e.get("date"),
                        "all_day": all_day,
                        "plan_id": ((item.get("extendedProperties") or {}).get("private") or {}).get("golden_time_plan_id")})
        return out


def _google_call(fn):
    from googleapiclient.errors import HttpError

    try:
        return fn()
    except HttpError as e:
        status = getattr(e.resp, "status", 0)
        if status == 401:
            raise ToolError(ErrorCode.AUTH_REQUIRED, "Google 연결이 만료되었습니다. 다시 연결해 주세요.", detail=str(e))
        if status == 403:
            raise ToolError(ErrorCode.AUTH_FAILED, "Google Calendar 접근 권한이 없습니다. (Calendar API 사용 설정·권한 확인)",
                            detail=str(e))
        if status == 429:
            raise ToolError(ErrorCode.RATE_LIMITED, "Google Calendar 호출 한도를 넘었습니다.", detail=str(e))
        raise ToolError(ErrorCode.UPSTREAM_ERROR, "Google Calendar 호출에 실패했습니다.", detail=str(e))
    except OSError as e:
        raise ToolError(ErrorCode.UPSTREAM_ERROR, "Google Calendar 에 연결하지 못했습니다.", detail=f"{type(e).__name__}: {e}")


def backend_name() -> str:
    choice = (os.getenv("CALENDAR_BACKEND") or "auto").strip().lower()
    if choice == "auto":
        return "google" if client_file().exists() and token_file().exists() else "local"
    return choice


def get_backend() -> CalendarBackend:
    name = backend_name()
    if name == "google":
        return GoogleCalendar()
    if name == "local":
        return LocalCalendar(Path(os.getenv("LOCAL_CALENDAR_DB") or get_plan_store().path))
    raise ToolError(ErrorCode.NOT_CONFIGURED, f"알 수 없는 CALENDAR_BACKEND: {name} (local | google | auto)")


# ── Google 인증 ────────────────────────────────────────────
def connection_status() -> dict:
    """화면 안내용."""
    name = backend_name()
    status = {"backend": name, "client_configured": client_file().exists(), "connected": False}
    if name == "local":
        return {**status, "connected": True, "message": "로컬 캘린더를 사용 중입니다. (Google 연결: scripts/google_auth.py)"}
    try:
        load_credentials()
        status["connected"] = True
    except ToolError as e:
        status["message"] = e.message
    return status


def load_credentials():
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    if not client_file().exists():
        raise ToolError(ErrorCode.NOT_CONFIGURED, "Google OAuth 클라이언트 파일이 없습니다. (secrets/google_client.json)")
    path = token_file()
    if not path.exists():
        raise ToolError(ErrorCode.AUTH_REQUIRED, "Google 계정이 아직 연결되지 않았습니다. 서버에서 scripts/google_auth.py 를 실행해 주세요.")
    creds = Credentials.from_authorized_user_file(str(path), SCOPES)
    if creds.valid:
        return creds
    if creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
        except RefreshError:
            raise ToolError(ErrorCode.AUTH_REQUIRED, "Google 연결이 만료되었습니다. scripts/google_auth.py 로 다시 연결해 주세요.")
        path.write_text(creds.to_json(), encoding="utf-8")
        return creds
    raise ToolError(ErrorCode.AUTH_REQUIRED, "Google 연결 정보가 올바르지 않습니다. scripts/google_auth.py 로 다시 연결해 주세요.")


def build_service(creds):
    from googleapiclient.discovery import build

    return build("calendar", "v3", credentials=creds, cache_discovery=False)


def event_body(plan: dict) -> dict:
    lines = []
    if plan.get("summary"):
        lines.append(plan["summary"][:1500])
    if plan.get("reasons"):
        lines += ["", "근거:"] + [f"- {r}" for r in plan["reasons"][:10]]
    spot = plan.get("spot") or {}
    if spot:
        lines += ["", f"좌표: {spot['lat']:.5f}, {spot['lon']:.5f}"]
    lines += ["", f"골든타임 플래너 · 계획 {plan['plan_id']}"]
    return {
        "summary": f"📷 {plan['title']}",
        "location": spot.get("name") or "",
        "description": "\n".join(lines),
        "start": {"dateTime": rfc3339(plan["start"]), "timeZone": TIMEZONE},
        "end": {"dateTime": rfc3339(plan["end"]), "timeZone": TIMEZONE},
        "reminders": {"useDefault": False, "overrides": [{"method": "popup", "minutes": 180},
                                                         {"method": "popup", "minutes": 60}]},
        "extendedProperties": {"private": {"golden_time_plan_id": plan["plan_id"],
                                           "mode": MODE_LABEL.get(plan.get("mode"), "")}},
    }


# ── Tool ──────────────────────────────────────────────────
class CalendarArgs(ToolArgs):
    plan_id: str = Field(..., min_length=1, max_length=64, pattern=r"^pln_[0-9a-f]+$",
                         description="저장된 촬영 계획의 id (예: pln_1a2b3c4d5e6f). 다른 값은 넘기지 말 것")


@tool(
    "add_to_calendar",
    description=("저장된 촬영 계획을 사용자의 캘린더에 일정으로 등록합니다. 계획 id 만 넘기세요. "
                 "제목·시각·장소는 저장된 계획에서 읽습니다. 이미 등록된 계획이면 기존 일정을 돌려줍니다."),
    args_model=CalendarArgs,
    source="캘린더 (로컬 저장소 또는 Google Calendar API)",
    kind="local",
)
def add_to_calendar(args: CalendarArgs):
    store = get_plan_store()
    plan = store.get(args.plan_id)
    if plan is None:
        raise ToolError(ErrorCode.NOT_FOUND, f"계획 {args.plan_id} 을(를) 찾을 수 없습니다.")
    if plan.get("calendar_event_id"):
        return {"plan_id": plan["plan_id"], "event_id": plan["calendar_event_id"], "html_link": None,
                "already_registered": True, "backend": backend_name()}
    backend = get_backend()
    created = backend.create_event(plan)
    store.set_calendar_event(plan["plan_id"], created["event_id"])
    return {"plan_id": plan["plan_id"], "event_id": created["event_id"], "html_link": created.get("html_link"),
            "already_registered": False, "backend": backend.name}


class ListEventsArgs(ToolArgs):
    date: dt.date = Field(..., description="일정을 확인할 날짜 YYYY-MM-DD. 그날 0시부터 다음 날 정오까지(밤 촬영 포함)를 본다")


@tool(
    "list_calendar_events",
    description=("사용자 캘린더에서 그날(다음 날 정오까지 포함) 이미 잡힌 일정을 조회합니다. "
                 "촬영 시간이 기존 일정과 겹치는지 판단할 때 쓰세요."),
    args_model=ListEventsArgs,
    source="캘린더 (로컬 저장소 또는 Google Calendar API)",
    kind="local",
)
def list_calendar_events(args: ListEventsArgs):
    start = datetime.combine(args.date, time(0), KST)
    end = datetime.combine(args.date + timedelta(days=1), time(12), KST)
    backend = get_backend()
    events = backend.list_events(start, end)
    return {"date": args.date.isoformat(), "range": [_iso(start), _iso(end)], "backend": backend.name,
            "events": events, "busy": [e for e in events if not e["all_day"]]}
