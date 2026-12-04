"""T3 search_spots (F3002): 명소 목록 + 카카오 키워드 검색 보충. 카카오 응답은 실제 '천문대' 사각형 검색 결과."""
from __future__ import annotations

import os
import unittest
from unittest import mock

from app.tools import REGISTRY, ToolContext, search_spots, use_context
from tests.fakes import FAKE_KEYS, NOW, TIMEOUT_ERROR, FakeHttp, FakeResponse, load

SEOUL = {"origin_lat": 37.5665, "origin_lon": 126.9780}


class SpotSearchTest(unittest.TestCase):
    def setUp(self):
        p = mock.patch.dict(os.environ, FAKE_KEYS)
        p.start()
        self.addCleanup(p.stop)
        self.http = FakeHttp({"search/keyword": lambda params: FakeResponse(load("kakao_keyword_observatory_rect"))
                              if params.get("query") == "천문대" else FakeResponse({"documents": [], "meta": {}})})

    def call(self, **kw):
        with self.http.patch(), use_context(ToolContext(session_id="spots", now=NOW)):
            return search_spots(**{**SEOUL, "mode": "milkyway", "max_travel_min": 180, "limit": 15, **kw})

    def test_is_external_api_tool(self):
        self.assertEqual(REGISTRY["search_spots"].kind, "external")

    def test_seeds_first_then_kakao_supplements(self):
        d = self.call()["data"]
        sources = [c["source"] for c in d["candidates"]]
        self.assertEqual(sources, sorted(sources, key=lambda s: s != "seed"))  # 명소가 모두 앞
        self.assertGreater(d["sources"]["kakao"], 0)
        kakao = [c for c in d["candidates"] if c["source"] == "kakao"]
        self.assertTrue(all(c["category"].endswith("천문대") for c in kakao))
        self.assertEqual(self.http.calls[0][1]["query"], "천문대")
        self.assertIn("rect", self.http.calls[0][1])  # 반경(최대 20km) 대신 사각형 범위

    def test_duplicates_with_seed_list_are_merged(self):
        names = [c["name"] for c in self.call()["data"]["candidates"]]
        self.assertEqual(sum("별마로" in n for n in names), 1)  # 명소 '별마로천문대' 와 카카오 결과가 1km 안 → 하나만

    def test_kakao_failure_falls_back_to_seeds(self):
        self.http.overrides = {"search/keyword": TIMEOUT_ERROR}
        res = self.call()
        self.assertTrue(res["ok"])
        self.assertEqual(res["data"]["sources"]["kakao"], 0)
        self.assertTrue(any("카카오 장소 검색 실패" in w for w in res["warnings"]))

    def test_exclude_and_distance_filter(self):
        d = self.call(max_travel_min=30, exclude_ids=["jungmisan"])["data"]  # 55km 안
        self.assertNotIn("중미산천문대", [c["name"] for c in d["candidates"]])
        self.assertTrue(all(c["straight_km"] <= 55 for c in d["candidates"]))


if __name__ == "__main__":
    unittest.main()
