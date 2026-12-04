"""촬영 가이드 RAG 인덱스를 (다시) 만든다: docs/guides/*.md → chroma_db/

사용법: python scripts/build_rag_index.py ["확인용 질문"]
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.stdout.reconfigure(encoding="utf-8")

from app.rag.store import CHROMA_DIR, build_index, load_chunks, search  # noqa: E402


def main(argv: list[str]) -> None:
    chunks = load_chunks()
    print(f"청크 {len(chunks)}개 ({len({c['metadata']['source'] for c in chunks})}개 문서)")
    n = build_index()
    print(f"색인 완료: {n}개 → {CHROMA_DIR}")
    for q in argv or ["은하수 찍을 때 셔터 속도는 몇 초?", "겨울에 렌즈에 이슬이 맺혀요", "잠정 추천이 뭐야?"]:
        print(f"\nQ. {q}")
        for h in search(q, k=3):
            print(f"  {h['score']:.3f}  {h['source']} > {h['section']}")


if __name__ == "__main__":
    main(sys.argv[1:])
