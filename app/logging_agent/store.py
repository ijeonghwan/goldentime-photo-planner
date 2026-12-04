"""실행 로그 저장소 (SQLite). 조회·삭제만 있고 수정은 없다 (F3014).

로그는 사실 기록이므로 나중에 고칠 수 있으면 신뢰할 수 없다. 그래서 update 계열 메서드를 두지 않는다.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

from app.config import ROOT_DIR

DEFAULT_DB = ROOT_DIR / "data" / "app.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id         TEXT PRIMARY KEY,
    session_id     TEXT NOT NULL,
    started_at     TEXT,
    finished_at    TEXT,
    elapsed_ms     INTEGER,
    status         TEXT,
    final_kind     TEXT,
    user_message   TEXT,
    answer_preview TEXT,
    tool_calls     INTEGER,
    tool_failures  INTEGER,
    cache_hits     INTEGER,
    llm_calls      INTEGER,
    replans        INTEGER,
    summary        TEXT,
    anomaly_count  INTEGER DEFAULT 0,
    anomalies      TEXT,
    anomaly_status TEXT
);
CREATE INDEX IF NOT EXISTS idx_runs_session ON runs(session_id, started_at);
CREATE INDEX IF NOT EXISTS idx_runs_started ON runs(started_at);
CREATE TABLE IF NOT EXISTS run_events (
    run_id  TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    seq     INTEGER NOT NULL,
    ts      TEXT,
    type    TEXT,
    node    TEXT,
    tool    TEXT,
    payload TEXT,
    PRIMARY KEY (run_id, seq)
);
-- 이상 징후 LLM 진단 (F3020). 실행 로그를 고치지 않도록 별도 테이블에 추가만 한다.
CREATE TABLE IF NOT EXISTS run_diagnoses (
    run_id     TEXT PRIMARY KEY REFERENCES runs(run_id) ON DELETE CASCADE,
    created_at TEXT,
    status     TEXT,
    diagnosis  TEXT
);
"""

_RUN_COLUMNS = ("run_id", "session_id", "started_at", "finished_at", "elapsed_ms", "status", "final_kind",
                "user_message", "answer_preview", "tool_calls", "tool_failures", "cache_hits", "llm_calls", "replans",
                "anomaly_count", "anomaly_status")
_JSON_COLUMNS = ("summary", "anomalies")


class LogStore:
    def __init__(self, path: Path | str = DEFAULT_DB):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._conn() as conn:
            conn.executescript(SCHEMA)
            cols = {r[1] for r in conn.execute("PRAGMA table_info(runs)")}
            for col, typ in (("anomaly_count", "INTEGER DEFAULT 0"), ("anomalies", "TEXT"), ("anomaly_status", "TEXT")):  # 이전 버전 DB 호환
                if col not in cols:
                    conn.execute(f"ALTER TABLE runs ADD COLUMN {col} {typ}")

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.path, timeout=5)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    # ── 쓰기 (로깅 Agent 전용) ─────────────────────────────
    def save_run(self, run: dict, events: list[dict]) -> None:
        """실행 하나를 한 트랜잭션으로 저장한다. 같은 run_id 가 이미 있으면 덮지 않고 무시한다."""
        run = {**run, "anomaly_count": len(run.get("anomalies") or [])}
        values = [run.get(c) for c in _RUN_COLUMNS] + [json.dumps(run.get(c) or ({} if c == "summary" else []),
                                                                  ensure_ascii=False) for c in _JSON_COLUMNS]
        rows = [(run["run_id"], i, e.get("ts"), e.get("type"), e.get("node"), e.get("tool"),
                 json.dumps(e, ensure_ascii=False, default=str)) for i, e in enumerate(events)]
        with self._lock, self._conn() as conn:
            cols = _RUN_COLUMNS + _JSON_COLUMNS
            cur = conn.execute(f"INSERT OR IGNORE INTO runs ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                               values)
            if cur.rowcount:
                conn.executemany("INSERT INTO run_events VALUES (?, ?, ?, ?, ?, ?, ?)", rows)

    # ── 조회 ──────────────────────────────────────────────
    @staticmethod
    def _run(row: sqlite3.Row) -> dict:
        data = {c: row[c] for c in _RUN_COLUMNS}
        data["anomaly_count"] = data["anomaly_count"] or 0
        data["summary"] = json.loads(row["summary"] or "{}")
        data["anomalies"] = json.loads(row["anomalies"] or "[]")
        return data

    def save_diagnosis(self, run_id: str, status: str, diagnosis: dict | None, created_at: str) -> None:
        """진단은 한 번만 기록한다 (덮어쓰지 않음)."""
        with self._lock, self._conn() as conn:
            if conn.execute("SELECT 1 FROM runs WHERE run_id = ?", (run_id,)).fetchone():
                conn.execute("INSERT OR IGNORE INTO run_diagnoses VALUES (?, ?, ?, ?)",
                             (run_id, created_at, status, json.dumps(diagnosis, ensure_ascii=False) if diagnosis else None))

    def list_runs(self, *, session_id: str | None = None, status: str | None = None, anomalous: bool = False,
                  limit: int = 20, offset: int = 0) -> dict:
        where, params = [], []
        if anomalous:
            where.append("anomaly_count > 0")
        if session_id:
            where.append("session_id = ?")
            params.append(session_id)
        if status:
            where.append("status = ?")
            params.append(status)
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        with self._conn() as conn:
            total = conn.execute(f"SELECT COUNT(*) FROM runs {clause}", params).fetchone()[0]
            rows = conn.execute(f"SELECT * FROM runs {clause} ORDER BY started_at DESC LIMIT ? OFFSET ?",
                                [*params, limit, offset]).fetchall()
        return {"total": total, "items": [self._run(r) for r in rows]}

    def list_sessions(self, *, limit: int = 50) -> list[dict]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT session_id, COUNT(*) AS run_count, MIN(started_at) AS first_at, MAX(started_at) AS last_at, "
                "SUM(tool_calls) AS tool_calls, SUM(replans) AS replans FROM runs "
                "GROUP BY session_id ORDER BY last_at DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def get_run(self, run_id: str) -> dict | None:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if row is None:
                return None
            events = conn.execute("SELECT payload FROM run_events WHERE run_id = ? ORDER BY seq", (run_id,)).fetchall()
            diag = conn.execute("SELECT * FROM run_diagnoses WHERE run_id = ?", (run_id,)).fetchone()
        diagnosis = ({"status": diag["status"], "created_at": diag["created_at"],
                      **(json.loads(diag["diagnosis"]) if diag["diagnosis"] else {})} if diag else None)
        return {**self._run(row), "diagnosis": diagnosis, "events": [json.loads(e["payload"]) for e in events]}

    # ── 삭제 ──────────────────────────────────────────────
    def delete_run(self, run_id: str) -> bool:
        with self._lock, self._conn() as conn:
            return conn.execute("DELETE FROM runs WHERE run_id = ?", (run_id,)).rowcount > 0

    def delete_session(self, session_id: str) -> int:
        with self._lock, self._conn() as conn:
            return conn.execute("DELETE FROM runs WHERE session_id = ?", (session_id,)).rowcount
