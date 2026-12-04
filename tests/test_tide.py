"""T9 get_tide_extremes 와 바다갈라짐 판정. 실제 응답 파일: 안산(DT_0008) 2026-11-17~19."""
from __future__ import annotations

import os
import unittest
from datetime import date
from unittest import mock

from app.agent.evaluate import choose_replan, sea_window
from app.tools import ToolContext, get_tide_extremes, tide, use_context
from tests.fakes import FAKE_KEYS, NOW, FakeHttp, FakeResponse, load

JEBUDO = {"lat": 37.1637, "lon": 126.6227}


class TideToolTest(unittest.TestCase):
    def setUp(self):
        p = mock.patch.dict(os.environ, FAKE_KEYS)
        p.start()
        self.addCleanup(p.stop)
        self.http = FakeHttp()

    def call(self, **kw):
        with self.http.patch(), use_context(ToolContext(session_id="tide", now=NOW)):
            return get_tide_extremes(**{**JEBUDO, "date": "2026-11-18", **kw})

    def test_station_table_from_guide(self):
        stations = tide.load_stations()
        self.assertEqual(len(stations), 163)
        self.assertTrue(all(s["name"] == s["api_name"] for s in stations))  # 가이드 이름 = API 응답 이름
        self.assertFalse(any(s["code"].startswith("IE_") for s in stations))  # 먼바다 해양과학기지 제외

    def test_nearest_station_and_three_days(self):
        res = self.call()
        d = res["data"]
        self.assertEqual((d["station"]["code"], d["station"]["name"]), ("DT_0008", "안산"))
        self.assertLess(d["station"]["distance_km"], 5)
        self.assertEqual(d["range"], ["2026-11-17", "2026-11-19"])
        today = [(e["time"][11:16], e["type"], e["label"]) for e in d["extremes"] if e["time"].startswith("2026-11-18")]
        self.assertEqual(today, [("04:10", "low", "오전 저조"), ("10:08", "high", "오전 고조"),
                                 ("16:16", "low", "오후 저조"), ("22:42", "high", "오후 고조")])
        self.assertNotIn("warnings", res)  # extrSe 와 앞뒤 조위 비교가 모두 일치

    def test_inland_spot_has_no_station(self):
        res = self.call(lat=37.6262, lon=128.7393)  # 안반데기
        self.assertEqual(res["error"]["code"], "NO_STATION")
        self.assertIn("강릉항", res["error"]["message"])
        self.assertEqual(self.http.calls, [])

    def test_neighbor_day_missing_is_warning(self):
        res = self.call(date="2026-11-19")  # 11/20 응답 파일 없음 → 다음 날만 빠짐
        self.assertTrue(res["ok"])
        self.assertTrue(any("2026-11-20" in w for w in res["warnings"]))

    def test_invalid_station_code(self):
        self.http.overrides["tideFcstHghLw"] = FakeResponse(load("khoa_tide_bad_station"))  # 실측 resultCode 10
        self.assertEqual(self.call()["error"]["code"], "INVALID_STATION")


class SeaWindowTest(unittest.TestCase):
    SUN = {"sun": {"rise": "2026-11-18T07:08+09:00", "set": "2026-11-18T17:12+09:00"}}

    def tide_data(self, lows):
        return {"station": {"name": "안산", "distance_km": 3.0}, "date": "2026-11-18",
                "extremes": [{"time": t, "type": "low", "level_cm": 180.0} for t in lows],
                "low_tides": [{"time": t, "type": "low", "level_cm": 180.0} for t in lows]}

    def test_low_tide_window_clipped_to_daylight(self):
        window, diag, issues = sea_window(self.SUN, self.tide_data(["2026-11-18T04:10+09:00", "2026-11-18T16:16+09:00"]))
        self.assertEqual(diag["low_tide_windows"], [{"start": "2026-11-18T15:16+09:00", "end": "2026-11-18T17:12+09:00"}])
        self.assertEqual(issues, [])  # 04:10 간조는 밤이라 제외

    def test_no_daylight_low_tide_is_tide_issue_and_date_replan(self):
        _, _, issues = sea_window(self.SUN, self.tide_data(["2026-11-18T03:00+09:00", "2026-11-18T19:30+09:00"]))
        self.assertEqual(issues[0]["code"], "TIDE")
        d = choose_replan([{"verdict": "fail", "issues": issues}], mode="sea_parting", tried={"dates": ["2026-11-18"], "axes": []},
                          replan_count=0, today=date(2026, 11, 18), spot_fixed=True, has_preferred=False)
        self.assertEqual(d["axis"], "date")
        self.assertIn("간조", d["reason"])


if __name__ == "__main__":
    unittest.main()
