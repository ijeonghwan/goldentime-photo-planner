"""출발 체크리스트와 .ics 변환 (LLM·외부 호출 없음)."""
from __future__ import annotations

import unittest
from datetime import datetime, timezone

from app.agent.checklist import base_gear, build_checklist
from app.plans.ics import plan_to_ics

SUNSET = {"spot": {"name": "하늘공원"}, "window": {"start": "2026-11-20T16:39+09:00", "end": "2026-11-20T17:35+09:00", "minutes": 56},
          "latest_departure": None, "facts": {
              "golden_hour": {"start": "2026-11-20T16:39+09:00", "end": "2026-11-20T17:20+09:00"},
              "travel": {"duration_min": 48, "depart_at": "2026-11-20T15:51+09:00", "arrive_at": "2026-11-20T16:39+09:00"},
              "air": {"pm25": 40, "pm25_grade": "나쁨"}, "warning_notes": ["서울 건조주의보"]}}


class ChecklistTest(unittest.TestCase):
    def test_base_gear_comes_from_guide_document(self):
        gear = base_gear()
        self.assertEqual(len(gear), 6)
        self.assertTrue(gear[0].startswith("카메라, 광각 렌즈"))

    def test_sunset_timeline_and_notes(self):
        cl = build_checklist(SUNSET, "sunset")
        self.assertEqual([(t["time"][11:16], t["label"]) for t in cl["timeline"]],
                         [("15:51", "출발"), ("16:39", "도착 (이동 48분)"), ("16:39", "골든아워 시작"),
                          ("16:39", "촬영 시작"), ("17:20", "골든아워 끝"), ("17:35", "촬영 끝")])
        self.assertEqual(cl["notes"][0], "서울 건조주의보")
        self.assertIn("초미세먼지 나쁨", cl["notes"][1])
        self.assertIn("하프 ND(GND) 필터 (하늘과 땅의 밝기 차이)", cl["gear"])

    def test_sea_parting_lists_low_tides(self):
        rec = {"window": {"start": "2026-11-21T10:00+09:00", "end": "2026-11-21T12:00+09:00", "minutes": 120},
               "facts": {"tide": {"low_tides": [{"time": "2026-11-21T11:00+09:00", "level_cm": 42.4}]}}}
        cl = build_checklist(rec, "sea_parting")
        self.assertIn({"time": "2026-11-21T11:00+09:00", "label": "간조 (42cm)", "kind": "sky"}, cl["timeline"])
        self.assertIn("만조", cl["notes"][-1])

    def test_no_window_no_checklist(self):
        self.assertIsNone(build_checklist(None, "sunset"))
        self.assertIsNone(build_checklist({"window": None, "facts": {}}, "sunset"))


class IcsTest(unittest.TestCase):
    PLAN = {"plan_id": "pln_1", "title": "안반데기 은하수, 1차", "start": "2026-11-21T22:00+09:00",
            "end": "2026-11-22T04:00+09:00", "mode": "milkyway", "summary": "달이 진 뒤;맑음\n" + "가" * 60,
            "reasons": ["달 없음"], "spot": {"name": "안반데기", "lat": 37.6262, "lon": 128.7393}}

    def test_escapes_and_folds(self):
        text = plan_to_ics(self.PLAN, now=datetime(2026, 11, 19, tzinfo=timezone.utc))
        self.assertTrue(text.endswith("\r\n"))
        self.assertIn("SUMMARY:📷 안반데기 은하수\\, 1차", text)
        for line in text.split("\r\n"):
            self.assertLessEqual(len(line.encode("utf-8")), 75)
        unfolded = text.replace("\r\n ", "")
        self.assertIn("달이 진 뒤\\;맑음\\n" + "가" * 60, unfolded)
        self.assertIn("CATEGORIES:은하수·별", unfolded)


if __name__ == "__main__":
    unittest.main()
