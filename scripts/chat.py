"""메인 Agent 를 터미널에서 실제 LLM·API 로 실행한다.

사용법:
  python scripts/chat.py "이번 주말 서울시청에서 은하수 찍고 싶어"   # 한 번 실행
  python scripts/chat.py                                           # 대화 모드 (빈 줄로 종료)
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.stdout.reconfigure(encoding="utf-8")

from app.agent.graph import build_graph, run_turn  # noqa: E402
from app.events import bus  # noqa: E402
from app.logging_agent import LoggingAgent, LogStore  # noqa: E402


def on_event(e: dict) -> None:
    if e["type"] == "node_started":
        print(f"  ▶ {e['node']}", flush=True)
    elif e["type"] == "tool_finished":
        mark = "♻" if e["cache_hit"] else ("✓" if e["ok"] else "✗")
        print(f"     {mark} {e['tool']} ({e['elapsed_ms']}ms){'' if e['ok'] else ' ' + str(e['error_code'])}", flush=True)
    elif e["type"] == "replan":
        print(f"  ↻ 재계획 {e['round']} [{e['axis']}] {e['reason']}", flush=True)


def turn(graph, message: str) -> None:
    started = time.perf_counter()
    state = run_turn(graph, "cli", message)
    print(f"\n{state['answer']}\n\n(소요 {time.perf_counter() - started:.1f}s, Tool {len(state.get('trace', []))}회, "
          f"재계획 {state.get('replan_count', 0)}회)\n")


def main(argv: list[str]) -> None:
    bus.subscribe(on_event)
    LoggingAgent(LogStore()).start()  # data/app.db 에 실행 로그 저장
    graph = build_graph()
    if argv:
        turn(graph, " ".join(argv))
        return
    while True:
        message = input("나> ").strip()
        if not message:
            break
        turn(graph, message)


if __name__ == "__main__":
    main(sys.argv[1:])
