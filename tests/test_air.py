"""T8 get_air_quality: 측정소 고르기·중앙값·등급·오늘만 적용, 판단의 참고 이슈(HAZE)."""
from __future__ import annotations

import os
import statistics
import unittest
from datetime import date
from unittest import mock

from app.agent.evaluate import evaluate_candidate
from app.tools import ToolContext, air, get_air_quality, use_context
from tests.fakes import FAKE_KEYS, NOW, SPOT, FakeHttp, FakeResponse, load

GANGWON = load("airkorea_gangwon")["response"]["body"]["items"]


class AirTestCase(unittest.TestCase):
    def setUp(self):
        p = mock.patch.dict(os.environ, FAKE_KEYS)
        p.start()
        self.addCleanup(p.stop)
        self.http = FakeHttp()
        air._STATION_CACHE.clear()  # 프로세스 캐시가 테스트끼리 섞이지 않도록
        self.addCleanup(air._STATION_CACHE.clear)

    def call(self, region=None, **kw):
        args = {**SPOT, "date": "2026-11-18", **kw}
        with self.http.patch(), use_context(ToolContext(session_id="air", now=NOW)):
            if region:
                with mock.patch.object(air, "coord_to_region", lambda lat, lon: region):
                    return get_air_quality(**args)
            return get_air_quality(**args)


class StationTest(AirTestCase):
    def test_gangneung_has_no_matching_station_so_uses_sido_median(self):
        """강릉 측정소는 '옥천동'·'주문진읍' 처럼 동 이름이라 시군구로 찾을 수 없다 → 강원 유효값 중앙값."""
        d = self.call()["data"]
        valid = [float(i["pm25Value"]) for i in GANGWON if i["pm25Value"] not in ("-", None)]
        self.assertEqual(d["match"], "sido_median")
        self.assertEqual(d["pm25"], round(statistics.median(valid)))
        self.assertEqual(d["invalid_stations"], sum(1 for i in GANGWON if i["pm25Value"] in ("-", None)
                                                    and i["pm10Value"] in ("-", None)))

    def test_pyeongchang_matches_station(self):
        d = self.call(region={"sido": "강원특별자치도", "sigungu": "평창군", "address": ""})["data"]
        station = next(i for i in GANGWON if i["stationName"] == "평창읍")
        self.assertEqual((d["match"], d["station"]), ("sigungu", "평창읍"))
        self.assertEqual(d["pm25"], int(station["pm25Value"]))
        self.assertTrue(d["applicable"])

    def test_merged_city_uses_new_sido_name(self):
        """2026 통합시는 '전남광주' 로 조회해야 광주 측정소까지 포함된다 (실측 64곳 = 전남 51 + 광주 13)."""
        self.assertEqual(air.airkorea_sido("전남광주통합특별시"), "전남광주")
        self.assertEqual(air.airkorea_sido("강원특별자치도"), "강원")
        self.call(region={"sido": "전남광주통합특별시", "sigungu": "구례군", "address": ""})
        realtime = next(p for u, p in reversed(self.http.calls) if "getCtprvnRltmMesureDnsty" in u)
        self.assertEqual(realtime["sidoName"], "전남광주")
        self.assertEqual(realtime["numOfRows"], 200)  # 경기는 126곳이라 기본 10건으론 부족

    def test_future_date_is_reference_only(self):
        res = self.call(date="2026-11-21")
        self.assertFalse(res["data"]["applicable"])
        self.assertTrue(any("참고" in w for w in res["warnings"]))

    def test_all_missing_is_no_value(self):
        empty = {"response": {"header": {"resultCode": "00"}, "body": {"items": [
            {"stationName": "a", "pm25Value": "-", "pm10Value": "-", "dataTime": "2026-11-18 13:00"}]}}}
        self.http.overrides["getCtprvnRltmMesureDnsty"] = FakeResponse(empty)
        self.assertEqual(self.call()["error"]["code"], "NO_VALUE")

    def test_grades_follow_ministry_thresholds(self):
        self.assertEqual([air.grade(v, air.PM25_GRADES) for v in (15, 16, 35, 36, 75, 76)],
                         ["좋음", "보통", "보통", "나쁨", "나쁨", "매우나쁨"])
        self.assertIsNone(air.grade(None, air.PM25_GRADES))


class HazeIssueTest(unittest.TestCase):
    SUN = {"ok": True, "data": {"dark_night": {"start": "2026-11-18T18:43+09:00", "end": "2026-11-19T05:38+09:00"},
                                "moon": {"up_during_dark_night": []}}}
    SKY = {"ok": True, "data": {"precision": "hourly", "weather_warnings": [], "am_pm": [], "hourly": [
        {"time": f"2026-11-{d}T{h:02d}:00+09:00", "sky": "맑음", "sky_code": 1, "precip_type": "없음", "pop": 0}
        for d, hours in (("18", range(18, 24)), ("19", range(0, 6))) for h in hours]}}

    def evaluate(self, pm25, applicable=True):
        air_r = {"ok": True, "data": {"station": "x", "match": "sigungu", "pm25": pm25, "pm25_grade": air.grade(pm25, air.PM25_GRADES),
                                      "pm10": 40, "pm10_grade": "보통", "data_time": None, "applicable": applicable}}
        return evaluate_candidate(mode="milkyway", spot={"spot_id": "s", "name": "a", **SPOT}, day=date(2026, 11, 18),
                                  sun_r=self.SUN, moon_r=None, sky_r=self.SKY, travel_r=None, request={}, now=NOW,
                                  air_r=air_r)

    def test_bad_air_is_a_note_not_a_failure(self):
        ev = self.evaluate(48)
        self.assertIn("HAZE", [i["code"] for i in ev["issues"]])
        self.assertEqual(ev["facts"]["air"]["pm25_grade"], "나쁨")
        self.assertIsNotNone(ev["window"])  # 구간은 그대로 (추천을 막지 않음)

    def test_good_air_or_other_day_has_no_issue(self):
        self.assertNotIn("HAZE", [i["code"] for i in self.evaluate(12)["issues"]])
        other_day = self.evaluate(80, applicable=False)
        self.assertNotIn("HAZE", [i["code"] for i in other_day["issues"]])
        self.assertNotIn("air", other_day["facts"])


if __name__ == "__main__":
    unittest.main()



STATIONS = load("airkorea_stations_gangwon")["response"]["body"]["items"]
AUTH_FAILED = FakeResponse({"OpenAPI_ServiceResponse": {"cmmMsgHeader": {
    "returnReasonCode": "30", "returnAuthMsg": "SERVICE_KEY_IS_NOT_REGISTERED_ERROR"}}})


class NearestStationTest(AirTestCase):
    """측정소정보 실제 응답(강원) 기준. 실측: dmX=경도, dmY=위도."""

    def test_anbandegi_nearest_is_beyond_limit(self):
        """안반데기(해발 1100m)에서 가장 가까운 옥천동(강릉 시내)이 20.7km → 대표성이 낮아 시도 중앙값."""
        with use_context(ToolContext(session_id="air2", now=NOW)), self.http.patch():
            coords = air._station_coords()
        self.assertEqual(len(coords), len(STATIONS))
        self.assertAlmostEqual(air.haversine_km(SPOT["lat"], SPOT["lon"], *coords["옥천동"]), 20.7, delta=0.1)
        d = self.call()["data"]
        self.assertEqual(d["match"], "sido_median")
        self.assertIsNone(d["station_km"])

    def test_picks_nearest_station_with_valid_value(self):
        valid = {i["stationName"] for i in GANGWON if air._num(i["pm25Value"]) is not None}
        st = next(s for s in STATIONS if s["stationName"] in valid)
        lat, lon = float(st["dmY"]) + 0.02, float(st["dmX"])  # 측정소에서 약 2km
        d = self.call(lat=lat, lon=lon)["data"]
        self.assertEqual((d["match"], d["station"]), ("nearest", st["stationName"]))
        self.assertAlmostEqual(d["station_km"], 2.2, delta=0.1)

    def test_coordinate_order_does_not_matter(self):
        self.http.overrides["getMsrstnList"] = FakeResponse({"response": {"header": {"resultCode": "00"}, "body": {
            "items": [{"stationName": "옥천동", "dmX": "37.7000", "dmY": "128.7400"}]}}})  # 테스트용 값 (순서 뒤집음)
        self.assertEqual(self.call()["data"]["station"], "옥천동")

    def test_station_service_unavailable_falls_back(self):
        self.http.overrides["getMsrstnList"] = AUTH_FAILED
        with self.http.patch(), use_context(ToolContext(session_id="air3", now=NOW)):
            for _ in range(3):  # 같은 세션에서 여러 번 조회해도
                d = get_air_quality(**SPOT, date="2026-11-18")["data"]
        self.assertEqual(d["match"], "sido_median")
        self.assertEqual(self.http.count("getMsrstnList"), 1)  # 실패한 측정소 목록은 한 번만 부른다


class StationProcessCacheTest(AirTestCase):
    def test_station_list_is_reused_across_sessions(self):
        with self.http.patch():
            for sid in ("a", "b", "c"):  # 세션이 달라도
                with use_context(ToolContext(session_id=sid, now=NOW)):
                    get_air_quality(**SPOT, date="2026-11-18")
        self.assertEqual(self.http.count("getMsrstnList"), 1)  # 측정소 목록은 한 번만

    def test_failure_is_not_kept_across_sessions(self):
        self.http.overrides["getMsrstnList"] = AUTH_FAILED
        with self.http.patch():
            for sid in ("a", "b"):
                with use_context(ToolContext(session_id=sid, now=NOW)):
                    get_air_quality(**SPOT, date="2026-11-18")
        self.assertEqual(self.http.count("getMsrstnList"), 2)  # 실패는 세션 안에서만 기억 (승인되면 다음 세션부터 동작)
