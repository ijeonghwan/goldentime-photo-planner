"""촬영 계획 저장소 (F3015 저장·조회, F3016 수정·삭제). 날짜를 가진 계획의 CRUD, 같은 날짜에 시간이 겹치면 경고(저장은 함).

겹침 기준: 같은 date 이면서 [start, end) 구간이 겹침. 은하수처럼 자정을 넘는 계획도 date 는 시작일이다.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from app.config import KST
from app.logging_agent.store import DEFAULT_DB

SCHEMA = """
CREATE TABLE IF NOT EXISTS plans (
    plan_id    TEXT PRIMARY KEY,
    title      TEXT NOT NULL,
    date       TEXT NOT NULL,
    start_at   TEXT NOT NULL,
    end_at     TEXT NOT NULL,
    mode       TEXT,
    spot       TEXT,
    summary    TEXT,
    reasons    TEXT,
    session_id TEXT,
    run_id     TEXT,
    calendar_event_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_plans_date ON plans(date, start_at);
"""

FIELDS = ("title", "date", "start_at", "end_at", "mode", "spot", "summary", "reasons", "session_id", "run_id")


class PlanStore:
    def __init__(self, path: Path | str = DEFAULT_DB):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._conn() as conn:
            conn.executescript(SCHEMA)

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.path, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _row(row: sqlite3.Row) -> dict:
        d = dict(row)
        d["spot"] = json.loads(d["spot"]) if d["spot"] else None
        d["reasons"] = json.loads(d["reasons"]) if d["reasons"] else []
        d["start"], d["end"] = d.pop("start_at"), d.pop("end_at")
        return d

    @staticmethod
    def _values(plan: dict) -> list:
        return [plan["title"], plan["date"], plan["start"], plan["end"], plan.get("mode"),
                json.dumps(plan.get("spot"), ensure_ascii=False) if plan.get("spot") else None,
                plan.get("summary"), json.dumps(plan.get("reasons") or [], ensure_ascii=False),
                plan.get("session_id"), plan.get("run_id")]

    def find_overlaps(self, date: str, start: str, end: str, exclude_id: str | None = None) -> list[dict]:
        s, e = datetime.fromisoformat(start), datetime.fromisoformat(end)
        with self._conn() as conn:
            rows = conn.execute("SELECT * FROM plans WHERE date = ? AND plan_id IS NOT ?", (date, exclude_id)).fetchall()
        out = []
        for r in rows:
            rs, re_ = datetime.fromisoformat(r["start_at"]), datetime.fromisoformat(r["end_at"])
            if rs < e and s < re_:
                out.append({"plan_id": r["plan_id"], "title": r["title"], "start": r["start_at"], "end": r["end_at"]})
        return out

    def create(self, plan: dict) -> tuple[dict, list[dict]]:
        now = datetime.now(KST).isoformat(timespec="seconds")
        plan_id = f"pln_{uuid.uuid4().hex[:12]}"
        with self._lock:
            overlaps = self.find_overlaps(plan["date"], plan["start"], plan["end"])
            with self._conn() as conn:
                conn.execute(f"INSERT INTO plans (plan_id, {', '.join(FIELDS)}, created_at, updated_at) "
                             f"VALUES ({', '.join('?' * (len(FIELDS) + 3))})", [plan_id, *self._values(plan), now, now])
        return self.get(plan_id), overlaps

    def list(self, *, date: str | None = None, date_from: str | None = None, date_to: str | None = None) -> list[dict]:
        where, params = [], []
        if date:
            where.append("date = ?")
            params.append(date)
        if date_from:
            where.append("date >= ?")
            params.append(date_from)
        if date_to:
            where.append("date <= ?")
            params.append(date_to)
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        with self._conn() as conn:
            rows = conn.execute(f"SELECT * FROM plans {clause} ORDER BY date, start_at", params).fetchall()
        return [self._row(r) for r in rows]

    def get(self, plan_id: str) -> dict | None:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM plans WHERE plan_id = ?", (plan_id,)).fetchone()
        return self._row(row) if row else None

    def update(self, plan_id: str, plan: dict) -> tuple[dict | None, list[dict]]:
        now = datetime.now(KST).isoformat(timespec="seconds")
        with self._lock:
            if self.get(plan_id) is None:
                return None, []
            overlaps = self.find_overlaps(plan["date"], plan["start"], plan["end"], exclude_id=plan_id)
            with self._conn() as conn:
                conn.execute(f"UPDATE plans SET {', '.join(f'{f} = ?' for f in FIELDS)}, updated_at = ? WHERE plan_id = ?",
                             [*self._values(plan), now, plan_id])
        return self.get(plan_id), overlaps

    def set_calendar_event(self, plan_id: str, event_id: str) -> None:
        with self._lock, self._conn() as conn:
            conn.execute("UPDATE plans SET calendar_event_id = ? WHERE plan_id = ?", (event_id, plan_id))

    def delete(self, plan_id: str) -> bool:
        with self._lock, self._conn() as conn:
            return conn.execute("DELETE FROM plans WHERE plan_id = ?", (plan_id,)).rowcount > 0
