"""이벤트 버스. Agent 노드·Tool 실행 이벤트를 발행하고, 로깅 Agent·실행 시각화(SSE)가 구독한다."""
from __future__ import annotations

import threading
from datetime import datetime
from typing import Callable

from app.config import KST

Subscriber = Callable[[dict], None]


class EventBus:
    def __init__(self):
        self._subscribers: list[Subscriber] = []
        self._lock = threading.Lock()

    def subscribe(self, fn: Subscriber) -> Callable[[], None]:
        with self._lock:
            self._subscribers.append(fn)
        return lambda: self.unsubscribe(fn)

    def unsubscribe(self, fn: Subscriber) -> None:
        with self._lock:
            if fn in self._subscribers:
                self._subscribers.remove(fn)

    def publish(self, event: dict) -> None:
        event = {"ts": datetime.now(KST).isoformat(timespec="milliseconds"), **event}
        with self._lock:
            subscribers = list(self._subscribers)
        for fn in subscribers:
            try:
                fn(event)
            except Exception:  # 구독자 오류가 Agent 실행을 멈추면 안 된다
                pass


bus = EventBus()
