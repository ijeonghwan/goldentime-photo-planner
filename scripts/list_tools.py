"""등록된 Tool 의 이름·구분·설명·입력 스키마를 출력한다 (정의서 4.1 Tool 확인, F3001).

사용법: python scripts/list_tools.py [--json]
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.stdout.reconfigure(encoding="utf-8")

from app.tools import REGISTRY  # noqa: E402

KIND = {"external": "외부 API 툴", "local": "로컬 서버 API 툴"}


def main(argv: list[str]) -> None:
    specs = sorted(REGISTRY.values(), key=lambda s: (s.kind, s.name))
    if "--json" in argv:
        print(json.dumps([{"name": s.name, "kind": s.kind, "source": s.source, "description": s.description,
                           "input_schema": s.args_model.model_json_schema()} for s in specs], ensure_ascii=False, indent=1))
        return
    print(f"등록된 Tool {len(specs)}개\n")
    for s in specs:
        schema = s.args_model.model_json_schema()
        required = set(schema.get("required", []))
        params = ", ".join(f"{k}{'*' if k in required else ''}" for k in schema.get("properties", {}))
        print(f"[{KIND[s.kind]}] {s.name}({params})")
        print(f"   출처: {s.source}")
        print(f"   설명: {s.description}\n")
    print("* 필수 입력")


if __name__ == "__main__":
    main(sys.argv[1:])
