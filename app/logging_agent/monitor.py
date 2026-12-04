"""메인 Agent 가 로깅 Agent 의 이상 판정을 참조하는 연결점 (F3020, F3021).

로깅 Agent 가 start() 할 때 자신을 등록한다. 등록된 것이 없으면 메인 Agent 는 참조 없이 그대로 동작한다
(로깅 Agent 없이도 메인 Agent 가 정상 동작해야 한다 — 정의서 4.3).
"""
from __future__ import annotations

from typing import Protocol


class Monitor(Protocol):
    def assess_live(self, run_id: str) -> dict: ...


_monitor: Monitor | None = None


def set_monitor(m: Monitor) -> None:
    global _monitor
    _monitor = m


def clear_monitor(m: Monitor) -> None:
    global _monitor
    if _monitor is m:
        _monitor = None


def get_monitor() -> Monitor | None:
    return _monitor
