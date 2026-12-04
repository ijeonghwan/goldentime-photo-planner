"""F3021: 단일 Agent(ReAct) vs Planner·Worker 비교 리포트.

같은 요청을 두 구조로 실제 API·LLM 에 실행하고, 로깅 Agent 가 집계한 지표로 docs/f3021_report.md 를 만든다.

사용법: python scripts/compare_architectures.py
"""
from __future__ import annotations

import re
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.stdout.reconfigure(encoding="utf-8")

from app.agent.graph import build_graph, run_turn  # noqa: E402
from app.agent.single_agent import run_single_agent  # noqa: E402
from app.config import KST  # noqa: E402
from app.logging_agent import LoggingAgent, LogStore  # noqa: E402

SCENARIOS = [
    ("촬영지 지정 · 달 진 뒤", "오늘 밤 안반데기에서 은하수 볼 수 있어? 서울시청 출발"),
    ("후보지 검색 · 일몰", "내일 저녁 서울역에서 일몰 보러 갈만한 곳"),
    ("보름 주말 · 날짜 재계획", "이번 주말에 서울시청에서 출발해서 은하수 찍고 싶어. 3시간 이내로"),
    ("원하는 시간대 · 시간 재계획", "오늘 밤 9시에서 11시 사이에 안반데기에서 은하수 찍고 싶어. 서울시청 출발"),
]


def metrics(store: LogStore, run_id: str) -> dict:
    r = store.get_run(run_id)
    s = r["summary"]
    return {"elapsed_ms": r["elapsed_ms"], "llm_calls": r["llm_calls"], "llm_ms": s["llm"]["elapsed_ms"],
            "tool_calls": r["tool_calls"], "tool_failures": r["tool_failures"], "cache_hits": r["cache_hits"],
            "replans": r["replans"], "anomalies": [a["code"] for a in r["anomalies"]]}


def mentions(answer: str, iso_time: str | None) -> bool | None:
    """기준 답(Planner·Worker 판정)의 촬영 시작 시각을 단일 Agent 답변이 언급하는지 (정확도 근사)."""
    if not iso_time:
        return None
    hh, mm = iso_time[11:13], iso_time[14:16]
    return bool(re.search(rf"(?<!\d){int(hh)}\s*(:|시)\s*{mm}|{hh}:{mm}", answer))


def main() -> None:
    store = LogStore(Path(tempfile.mkdtemp()) / "compare.db")
    agent = LoggingAgent(store).start()
    graph = build_graph()
    stamp = datetime.now(KST).strftime("%H%M%S")
    rows = []
    for i, (label, message) in enumerate(SCENARIOS):
        print(f"\n▶ [{label}] {message}")
        t = time.perf_counter()
        pw = run_turn(graph, f"cmp-pw-{stamp}-{i}", message)
        print(f"   Planner·Worker {time.perf_counter() - t:.1f}s")
        t = time.perf_counter()
        sg = run_single_agent(f"cmp-single-{stamp}-{i}", message)
        print(f"   단일 Agent      {time.perf_counter() - t:.1f}s")
        rec = (pw.get("final_payload") or {}).get("recommendation")
        rows.append({"label": label, "message": message,
                     "pw": metrics(store, pw["run_id"]), "sg": metrics(store, sg["run_id"]),
                     "sg_iterations": sg["iterations"], "sg_status": sg["status"],
                     "pw_answer": pw["answer"], "sg_answer": sg["answer"],
                     "pw_rec": rec, "agree": mentions(sg["answer"], rec and rec["window"]["start"])})
    agent.stop()
    write_report(rows)


def _avg(rows, arch, key):
    return sum(r[arch][key] for r in rows) / len(rows)


def write_report(rows: list[dict]) -> None:
    now = datetime.now(KST)
    lines = [
        "# F3021 Planner·Worker 분리 — 구조 변경 전후 비교",
        "",
        f"> 실행: {now:%Y-%m-%d %H:%M} KST · 실제 API + GMS LLM(`gpt-4o-mini`) · `python scripts/compare_architectures.py` 로 재현",
        "> 두 구조 모두 같은 Tool 7종, 같은 판단 기준(`app/domain/rules.py`), 같은 로깅 Agent 집계를 쓴다.",
        "",
        "| | 변경 전: 단일 Agent (ReAct) | 변경 후: Planner·Worker |",
        "|---|---|---|",
        "| 구조 | LLM 하나가 Tool 선택 → 결과 읽기 → 다시 선택을 반복하며 판단까지 함 | analyze(LLM) → plan(코드) → execute(병렬) → judge(코드) → respond(LLM) |",
        "| 코드 | `app/agent/single_agent.py` | `app/agent/graph.py` |",
        "",
        "## 1. 평균 지표",
        "",
        "| 지표 | 단일 Agent | Planner·Worker | 변화 |",
        "|---|---|---|---|",
    ]
    for key, name, unit in (("elapsed_ms", "응답 시간", "s"), ("llm_calls", "LLM 호출 수", "회"),
                            ("llm_ms", "LLM 소요 시간", "s"), ("tool_calls", "Tool 호출 수", "회"),
                            ("replans", "재계획(재탐색) 수", "회")):
        a, b = _avg(rows, "sg", key), _avg(rows, "pw", key)
        fmt = (lambda v: f"{v / 1000:.1f}s") if unit == "s" else (lambda v: f"{v:.1f}회")
        change = f"{(b - a) / a * 100:+.0f}%" if a else "-"
        lines.append(f"| {name} | {fmt(a)} | {fmt(b)} | {change} |")
    agree = [r["agree"] for r in rows if r["agree"] is not None]
    lines += ["", f"**판단 일치:** Planner·Worker 가 코드로 계산한 촬영 시작 시각을 단일 Agent 답변이 언급한 경우 "
                  f"{sum(agree)}/{len(agree)}건 (추천이 있는 시나리오 기준, 근사 지표)", "",
              "## 2. 시나리오별", "",
              "| 시나리오 | 구조 | 응답 | LLM | Tool | 재계획 | 이상 징후 |", "|---|---|---|---|---|---|---|"]
    for r in rows:
        for arch, name in (("sg", "단일"), ("pw", "P·W")):
            m = r[arch]
            lines.append(f"| {r['label'] if arch == 'sg' else ''} | {name} | {m['elapsed_ms'] / 1000:.1f}s | {m['llm_calls']} | "
                         f"{m['tool_calls']} | {m['replans']} | {', '.join(m['anomalies']) or '-'} |")
    lines += ["", "## 3. 답변 비교", ""]
    for r in rows:
        rec = r["pw_rec"]
        ref = (f"{rec['spot']['name']} {rec['display']['shoot_window']} ({rec['display']['verdict']})" if rec else "추천 없음")
        verdict = {True: "✓ 일치", False: "✗ 불일치", None: "- (기준 추천 없음)"}[r["agree"]]
        lines += [f"### {r['label']} — \"{r['message']}\"", "",
                  f"- **Planner·Worker 판정:** {ref}",
                  f"- **단일 Agent 판단 일치:** {verdict} (반복 {r['sg_iterations']}회, {r['sg_status']})", "",
                  "<details><summary>단일 Agent 답변</summary>", "", r["sg_answer"], "", "</details>", "",
                  "<details><summary>Planner·Worker 답변</summary>", "", r["pw_answer"], "", "</details>", ""]
    lines += ["## 4. 해석", "",
              "- **LLM 호출:** 단일 Agent 는 Tool 을 한 번 돌 때마다 LLM 을 부른다. Planner·Worker 는 분석·응답 2회로 고정이고, "
              "계획·판단은 코드가 한다.",
              "- **응답 시간:** 단일 Agent 는 'LLM → Tool → LLM' 이 순서대로 이어진다. Planner·Worker 는 계획을 한 번에 만들어 "
              "Tool 을 병렬로 실행한다.",
              "- **정확도:** 시간 구간 교집합(천문박명 − 달 ∩ 맑은 시간)을 LLM 이 문장으로 계산하면 틀리기 쉽다. "
              "Planner·Worker 는 이 계산을 코드(`app/agent/evaluate.py`)로 하고 LLM 은 결과를 옮겨 쓰기만 한다 (F3008).",
              "- **재계획:** 단일 Agent 의 재탐색은 LLM 판단에 맡겨져 횟수·방향이 일정하지 않다. Planner·Worker 는 실패 이슈에 맞는 축을 "
              "규칙으로 고르고 상한 3회를 코드로 보장한다.",
              "- **한계:** 한 번씩 실행한 결과이며 LLM 응답·교통·예보에 따라 수치가 달라진다. 판단 일치는 시작 시각 언급 여부로 본 근사 지표다.",
              ""]
    out = ROOT / "docs" / "f3021_report.md"
    out.write_text("\n".join(lines), encoding="utf-8")
    print(f"\n리포트: {out}")
    for line in lines[13:22]:
        print(line)


if __name__ == "__main__":
    main()
