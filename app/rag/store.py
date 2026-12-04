"""촬영 가이드 RAG 저장소 (F3022): docs/guides/*.md → 청크 → GMS 임베딩 → ChromaDB.

- 임베딩은 GMS(OpenAI 호환) text-embedding-3-small 을 직접 호출해 넘긴다 (ChromaDB 기본 모델을 내려받지 않음).
- 문서 첫 줄의 `<!-- modes: milkyway,common -->` 로 모드 메타데이터를 붙여 검색을 좁힌다.
"""
from __future__ import annotations

import hashlib
import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Callable

from app.config import ROOT_DIR, get_secret
from app.core import ErrorCode, ToolError

GUIDE_DIR = ROOT_DIR / "docs" / "guides"
CHROMA_DIR = ROOT_DIR / "chroma_db"
COLLECTION = "photo_guides"
MODES = ("milkyway", "sunset", "sunrise", "sea_parting")
CHUNK_CHARS, CHUNK_OVERLAP = 700, 100

Embedder = Callable[[list[str]], list[list[float]]]


# ── 청크 ──────────────────────────────────────────────────
def load_chunks(guide_dir: Path = GUIDE_DIR) -> list[dict]:
    from langchain_text_splitters import MarkdownHeaderTextSplitter, RecursiveCharacterTextSplitter

    headers = MarkdownHeaderTextSplitter([("#", "title"), ("##", "section")], strip_headers=True)
    splitter = RecursiveCharacterTextSplitter(chunk_size=CHUNK_CHARS, chunk_overlap=CHUNK_OVERLAP)
    chunks = []
    for path in sorted(guide_dir.glob("*.md")):
        text = path.read_text(encoding="utf-8")
        m = re.match(r"\s*<!--\s*modes:\s*([\w,\s]+)-->", text)
        modes = {x.strip() for x in m.group(1).split(",")} if m else {"common"}
        text = text[m.end():] if m else text  # 모드 주석이 따로 청크가 되지 않도록 제거
        for doc in headers.split_text(text):
            for i, piece in enumerate(splitter.split_text(doc.page_content)):
                title, section = doc.metadata.get("title", path.stem), doc.metadata.get("section", "")
                body = f"[{title} > {section}]\n{piece}" if section else f"[{title}]\n{piece}"  # 제목도 임베딩에 넣는다
                cid = hashlib.sha1(f"{path.name}|{section}|{i}".encode()).hexdigest()[:16]
                meta = {"source": f"docs/guides/{path.name}", "title": title, "section": section}
                meta.update({f"mode_{mode}": ("common" in modes or mode in modes) for mode in MODES})
                chunks.append({"id": cid, "text": body, "metadata": meta})
    return chunks


# ── 임베딩 ────────────────────────────────────────────────
def openai_embedder(texts: list[str]) -> list[list[float]]:
    from openai import OpenAI, OpenAIError

    key = get_secret("OPENAI_API_KEY")
    if not key:
        raise ToolError(ErrorCode.NOT_CONFIGURED, "임베딩용 LLM 키(GMS)가 서버에 설정되어 있지 않습니다.")
    client = OpenAI(api_key=key, base_url=os.getenv("OPENAI_BASE_URL") or None, timeout=20, max_retries=1)
    try:
        resp = client.embeddings.create(model=os.getenv("OPENAI_EMBED_MODEL", "text-embedding-3-small"), input=texts)
    except OpenAIError as e:
        raise ToolError(ErrorCode.UPSTREAM_ERROR, "임베딩 API 호출에 실패했습니다.", detail=f"{type(e).__name__}: {e}")
    return [d.embedding for d in resp.data]


# ── ChromaDB ──────────────────────────────────────────────
@lru_cache(maxsize=1)
def default_client():
    import chromadb
    from chromadb.config import Settings

    return chromadb.PersistentClient(path=str(CHROMA_DIR), settings=Settings(anonymized_telemetry=False))


def build_index(client=None, embedder: Embedder | None = None, guide_dir: Path = GUIDE_DIR) -> int:
    """가이드 전체를 다시 색인한다. 반환: 청크 수."""
    client = client or default_client()
    embedder = embedder or openai_embedder
    chunks = load_chunks(guide_dir)
    try:
        client.delete_collection(COLLECTION)
    except Exception:
        pass
    col = client.create_collection(COLLECTION, embedding_function=None, metadata={"hnsw:space": "cosine"})
    vectors = embedder([c["text"] for c in chunks])
    col.add(ids=[c["id"] for c in chunks], documents=[c["text"] for c in chunks],
            embeddings=vectors, metadatas=[c["metadata"] for c in chunks])
    return len(chunks)


def search(query: str, *, mode: str | None = None, k: int = 4, client=None,
           embedder: Embedder | None = None) -> list[dict]:
    client = client or default_client()
    embedder = embedder or openai_embedder  # 호출 시점에 정한다 (테스트에서 바꿔 끼울 수 있게)
    try:
        col = client.get_collection(COLLECTION, embedding_function=None)
        if col.count() == 0:
            raise ValueError("empty")
    except Exception:
        raise ToolError(ErrorCode.NO_INDEX, "가이드 검색 인덱스가 아직 없습니다. (scripts/build_rag_index.py 실행 필요)")
    # 1) 벡터 검색으로 후보를 넉넉히 가져오고 2) 핵심 단어 일치율을 더해 다시 정렬한다 (하이브리드 재정렬)
    # 짧은 질문('화이트밸런스는?')은 임베딩만으로 핵심 단어를 놓치는 경우가 있었다
    res = col.query(query_embeddings=embedder([query]), n_results=min(k * 3, col.count()),
                    where={f"mode_{mode}": True} if mode else None,
                    include=["documents", "metadatas", "distances"])
    terms = query_terms(query)
    hits = []
    for doc, meta, dist in zip(res["documents"][0], res["metadatas"][0], res["distances"][0]):
        vector = 1 - dist
        lexical = sum(t in doc for t in terms) / len(terms) if terms else 0.0
        hits.append({"text": doc, "source": meta["source"], "title": meta["title"], "section": meta["section"],
                     "score": round(VECTOR_WEIGHT * vector + (1 - VECTOR_WEIGHT) * lexical, 3),
                     "vector_score": round(vector, 3), "lexical_score": round(lexical, 3)})
    return sorted(hits, key=lambda h: -h["score"])[:k]


VECTOR_WEIGHT = 0.7
_PARTICLES = ("으로", "에서", "까지", "부터", "은", "는", "이", "가", "을", "를", "에", "의", "로", "도", "만", "요")
_STOPWORDS = {"어떻게", "뭐야", "뭐", "어떤", "무엇", "해야", "하나요", "맞춰", "알려줘", "찍을", "때", "몇", "있어", "할까"}


def query_terms(query: str) -> list[str]:
    """질문의 핵심 단어 (2글자 이상, 조사·불용어 제거)."""
    terms = []
    for raw in re.findall(r"[0-9A-Za-z가-힣]+", query):
        word = raw
        for p in _PARTICLES:
            if word.endswith(p) and len(word) - len(p) >= 2:
                word = word[: -len(p)]
                break
        if len(word) >= 2 and word not in _STOPWORDS and word not in terms:
            terms.append(word)
    return terms
