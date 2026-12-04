"""F3022 RAG: 청크·색인·검색·Tool·Agent 연결. 실제 임베딩 대신 글자 3-gram 해시 임베더, 메모리 ChromaDB 를 쓴다."""
from __future__ import annotations

import hashlib
import math
import os
import unittest
import uuid
from unittest import mock

import chromadb
from chromadb.config import Settings

from app.agent import graph as graph_mod
from app.agent.graph import run_turn
from tests.fakes import offline_graph
from app.events import bus
from app.rag import store
from app.tools import ToolContext, search_photo_guide, use_context
from tests.fakes import FAKE_KEYS, NOW, FakeHttp
from tests.test_agent import BASE, FakeAnalyzer, FakeWriter

DIM = 512


def fake_embed(texts: list[str]) -> list[list[float]]:
    out = []
    for t in texts:
        v = [0.0] * DIM
        s = "".join(t.split())
        for i in range(len(s) - 1):  # 글자 2-gram (짧은 한국어 단어도 잡히도록)
            v[int(hashlib.md5(s[i:i + 2].encode()).hexdigest(), 16) % DIM] += 1
        n = math.sqrt(sum(x * x for x in v)) or 1
        out.append([x / n for x in v])
    return out


class RagTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # 테스트마다 이름이 다른 메모리 DB (EphemeralClient 는 프로세스 안에서 공유되므로 컬렉션 이름으로 격리)
        cls.client = chromadb.EphemeralClient(settings=Settings(anonymized_telemetry=False))
        cls.collection = f"guides_{uuid.uuid4().hex[:8]}"
        with mock.patch.object(store, "COLLECTION", cls.collection):
            cls.n = store.build_index(client=cls.client, embedder=fake_embed)

    def setUp(self):
        for p in (mock.patch.object(store, "COLLECTION", self.collection),
                  mock.patch.object(store, "default_client", lambda: self.client),
                  mock.patch.object(store, "openai_embedder", fake_embed),
                  mock.patch("app.tools.guide.MIN_SCORE", 0.15)):  # 가짜 임베더는 점수 분포가 실제와 다르다
            p.start()
            self.addCleanup(p.stop)


class ChunkTest(unittest.TestCase):
    def test_chunks_have_titles_and_mode_tags(self):
        chunks = store.load_chunks()
        self.assertEqual({c["metadata"]["source"] for c in chunks},
                         {f"docs/guides/{n}.md" for n in ("milkyway", "golden_blue_hour", "gear_winter_night", "safety", "planner_faq")})
        mw = next(c for c in chunks if c["metadata"]["source"].endswith("milkyway.md"))
        self.assertTrue(mw["metadata"]["mode_milkyway"])
        self.assertFalse(mw["metadata"]["mode_sunset"])
        common = next(c for c in chunks if c["metadata"]["source"].endswith("gear_winter_night.md"))
        self.assertTrue(all(common["metadata"][f"mode_{m}"] for m in store.MODES))
        self.assertTrue(all(c["text"].startswith("[") and "<!--" not in c["text"] for c in chunks))  # 모드 주석은 청크가 아님
        self.assertTrue(mw["text"].startswith("[은하수 촬영 가이드 > "))  # 제목을 함께 임베딩
        self.assertTrue(all(len(c["text"]) <= store.CHUNK_CHARS + 60 for c in chunks))


class SearchTest(RagTestCase):
    def test_finds_relevant_section(self):
        hits = store.search("은하수 셔터 속도 500 법칙 초점거리")
        self.assertEqual((hits[0]["source"], hits[0]["section"]), ("docs/guides/milkyway.md", "500 법칙과 NPF 법칙 (별이 흐르지 않는 셔터 속도)"))

    def test_mode_filter(self):
        hits = store.search("화이트밸런스", mode="sunset", k=8)
        self.assertTrue(hits)
        self.assertNotIn("docs/guides/milkyway.md", {h["source"] for h in hits})


class HybridRerankTest(RagTestCase):
    def test_query_terms_strip_particles_and_stopwords(self):
        self.assertEqual(store.query_terms("일몰 촬영 화이트밸런스는 어떻게 맞춰?"), ["일몰", "촬영", "화이트밸런스"])
        self.assertEqual(store.query_terms("렌즈에 이슬이"), ["렌즈", "이슬"])

    def test_keyword_match_lifts_section(self):
        """실측 사례: 임베딩만으로는 '노출과 화이트밸런스'가 상위 3개 밖이었다."""
        hits = store.search("일몰 화이트밸런스", mode="sunset", k=1)
        self.assertEqual(hits[0]["section"], "노출과 화이트밸런스")
        self.assertEqual(hits[0]["lexical_score"], 1.0)


class GuideToolTest(RagTestCase):
    def test_tool_returns_relevant_chunks_only(self):
        with use_context(ToolContext(session_id="rag")):
            res = search_photo_guide(query="렌즈에 이슬 결로가 맺혀요 렌즈 히터")
        self.assertTrue(res["ok"])
        self.assertEqual(res["data"]["chunks"][0]["source"], "docs/guides/gear_winter_night.md")
        self.assertTrue(all(c["score"] >= 0.15 for c in res["data"]["chunks"]))

    def test_unrelated_question_is_no_result(self):
        with use_context(ToolContext(session_id="rag")):
            res = search_photo_guide(query="qqqq zzzz xxxx")
        self.assertEqual(res["error"]["code"], "NO_RESULT")

    def test_missing_index(self):
        with mock.patch.object(store, "COLLECTION", "does_not_exist"), use_context(ToolContext(session_id="rag")):
            res = search_photo_guide(query="셔터 속도")
        self.assertEqual(res["error"]["code"], "NO_INDEX")  # 정의서 4.6: 색인이 없을 때 정의한 응답
        self.assertIn("인덱스", res["error"]["message"])


class AgentGuideTest(RagTestCase):
    def setUp(self):
        super().setUp()
        for p in (mock.patch.dict(os.environ, FAKE_KEYS),):
            p.start()
            self.addCleanup(p.stop)
        graph_mod._SESSIONS.clear()
        self.events = []
        self.addCleanup(bus.subscribe(self.events.append))
        self.http = FakeHttp()
        p = self.http.patch()
        p.start()
        self.addCleanup(p.stop)

    def test_guide_only_question_skips_planning(self):
        writer = FakeWriter()
        q = "은하수 셔터 속도 500 법칙은?"
        state = run_turn(offline_graph(FakeAnalyzer({"wants_plan": False, "guide_question": q}), writer), "g1", q, now=NOW)
        nodes = [e["node"] for e in self.events if e["type"] == "node_started"]
        self.assertEqual(nodes, ["analyze", "plan", "execute", "respond"])  # 판단 노드 없음
        self.assertEqual(self.http.calls, [])  # 외부 API 를 부르지 않는다
        payload = writer.payloads[0]
        self.assertEqual(set(payload), {"now", "guide"})
        self.assertEqual(payload["guide"]["chunks"][0]["source"], "docs/guides/milkyway.md")
        self.assertEqual(state["final_kind"], "answer")

    def test_plan_with_guide_question(self):
        writer = FakeWriter()
        run_turn(offline_graph(FakeAnalyzer({**BASE, "guide_question": "겨울 렌즈 결로 이슬 막는 법"}), writer), "g2", "x", now=NOW)
        plan_payload, guide_payload = writer.payloads  # 일정 답과 가이드 답을 따로 쓴다
        self.assertEqual(plan_payload["recommendation"]["verdict"], "ok")
        self.assertNotIn("guide", plan_payload)
        self.assertEqual(guide_payload["guide"]["chunks"][0]["source"], "docs/guides/gear_winter_night.md")
        llm = [e["purpose"] for e in self.events if e["type"] == "llm_call"]
        self.assertEqual(llm, ["analyze", "respond", "respond_guide"])

    def test_guide_question_does_not_stick_to_next_turn(self):
        analyzer = FakeAnalyzer({"wants_plan": False, "guide_question": "은하수 초점 맞추기"}, {**BASE})
        g = offline_graph(analyzer, FakeWriter())
        run_turn(g, "g3", "a", now=NOW)
        run_turn(g, "g3", "b", now=NOW)
        self.assertNotIn("guide_question", analyzer.calls[1]["previous"])

    def test_writer_failure_falls_back_to_guide_excerpt(self):
        q = "은하수 초점 맞추기 라이브뷰"
        state = run_turn(offline_graph(FakeAnalyzer({"wants_plan": False, "guide_question": q}), FakeWriter(fail=True)),
                         "g4", q, now=NOW)
        self.assertIn("촬영 가이드에서 찾은 내용", state["answer"])
        self.assertIn("docs/guides/milkyway.md", state["answer"])


if __name__ == "__main__":
    unittest.main()
