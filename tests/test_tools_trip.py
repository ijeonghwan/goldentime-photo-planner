"""T1 resolve_date, T2 geocode_place, T4 get_travel_time 테스트 (기준 시각 2026-11-18 수 13:33 KST)."""
from __future__ import annotations

import unittest
from datetime import date

from app.tools import geocode_place, get_travel_time, resolve_date
from app.tools.dates import resolve
from tests.fakes import FakeHttp, FakeResponse, TIMEOUT_ERROR, load
from tests.test_tools import ToolTestCase

TODAY = date(2026, 11, 18)
SEOUL = {"origin_lat": 37.5665, "origin_lon": 126.9780}
ANBANDEGI = {"dest_lat": 37.6262, "dest_lon": 128.7393}


class ResolveRulesTest(unittest.TestCase):
    CASES = {
        "오늘": ["2026-11-18"], "내일 밤": ["2026-11-19"], "모레": ["2026-11-20"], "내일모레": ["2026-11-20"],
        "글피": ["2026-11-21"], "이번 주말": ["2026-11-21", "2026-11-22"], "다음 주말": ["2026-11-28", "2026-11-29"],
        "토요일": ["2026-11-21"], "다음주 토요일": ["2026-11-28"], "다다음 주 일요일": ["2026-12-06"],
        "11/21": ["2026-11-21"], "11월 21일": ["2026-11-21"], "2026.12.25": ["2026-12-25"],
        "1월 3일": ["2027-01-03"],   # 연도 없이 지난 월일 → 내년
        "25일": ["2026-11-25"], "5일": ["2026-12-05"],  # 이번 달에서 지난 일 → 다음 달
        "3일 뒤": ["2026-11-21"],
    }

    def test_expressions(self):
        for expr, expected in self.CASES.items():
            with self.subTest(expr=expr):
                self.assertEqual([d.isoformat() for d in resolve(expr, TODAY)[0]], expected)

    def test_weekend_on_sunday_keeps_only_today(self):
        self.assertEqual(resolve("이번 주말", date(2026, 11, 22))[0], [date(2026, 11, 22)])


class ResolveDateToolTest(ToolTestCase):
    def test_uses_server_clock_not_llm(self):
        res = resolve_date(expression="이번 주말")
        self.assertEqual(res["data"]["dates"], ["2026-11-21", "2026-11-22"])
        self.assertEqual(res["data"]["weekdays"], ["토", "일"])
        self.assertEqual(res["data"]["days_ahead"], [3, 4])
        self.assertEqual(res["data"]["now"], "2026-11-18T13:33+09:00")

    def test_past_and_invalid(self):
        self.assertEqual(resolve_date(expression="이번 주 월요일")["error"]["code"], "OUT_OF_RANGE")
        self.assertEqual(resolve_date(expression="2월 30일")["error"]["code"], "INVALID_ARGUMENT")
        self.assertEqual(resolve_date(expression="언젠가")["error"]["code"], "INVALID_ARGUMENT")

    def test_dawn_hint_warns_about_previous_night(self):
        res = resolve_date(expression="토요일 새벽")
        self.assertEqual(res["data"]["time_hint"], "새벽")
        self.assertTrue(any("전날" in w for w in res["warnings"]))


class GeocodeTest(ToolTestCase):
    def test_single_region_is_not_ambiguous(self):
        res, http = self.run_with(geocode_place, query="안반데기")
        d = res["data"]
        self.assertFalse(d["ambiguous"])
        self.assertEqual(d["regions"], ["강원특별자치도 강릉시"])
        self.assertEqual(d["places"][0]["name"], "안반데기마을")
        self.assertAlmostEqual(d["places"][0]["lat"], 37.6, places=0)
        self.assertEqual(http.count("search/address"), 0)

    def test_same_name_in_many_regions_is_ambiguous(self):
        d = self.run_with(geocode_place, query="중앙시장")[0]["data"]
        self.assertTrue(d["ambiguous"])
        self.assertGreater(len(d["regions"]), 1)

    def test_same_place_across_districts_is_not_ambiguous(self):
        """'서울역' 결과는 중구·용산구에 걸쳐 있지만 모두 1km 안 → 되묻지 않는다 (F3021 비교 실행에서 발견)."""
        d = self.run_with(geocode_place, query="서울역")[0]["data"]
        self.assertEqual(d["regions"], ["서울 용산구", "서울 중구"])
        self.assertFalse(d["ambiguous"])
        self.assertLess(d["spread_km"], 1.5)

    def test_falls_back_to_address_search(self):
        res, http = self.run_with(geocode_place, query="강원 강릉시 왕산면 대기리")
        self.assertEqual(res["data"]["places"][0]["match"], "address")
        self.assertEqual(http.count("search/address"), 1)

    def test_nothing_found(self):
        res, _ = self.run_with(geocode_place, query="존재하지않는장소qzx987")
        self.assertEqual(res["error"]["code"], "NO_RESULT")

    def test_kakao_auth_error(self):
        res, _ = self.run_with(geocode_place, FakeHttp({"search/keyword": FakeResponse(
            {"errorType": "AccessDeniedError", "message": "App(...) disabled OPEN_MAP_AND_LOCAL service."}, status=403)}),
            query="안반데기")
        self.assertEqual(res["error"]["code"], "AUTH_FAILED")


class TravelTimeTest(ToolTestCase):
    def test_realtime_route(self):
        res, http = self.run_with(get_travel_time, **SEOUL, **ANBANDEGI)
        d = res["data"]
        self.assertEqual((d["traffic_basis"], d["distance_km"], d["duration_min"]), ("realtime", 212.7, 179))  # 실측 응답 파일 값
        self.assertEqual(d["depart_at"], "2026-11-18T13:33+09:00")
        self.assertEqual(d["arrive_at"], "2026-11-18T16:32+09:00")
        self.assertEqual(http.count("future/directions"), 0)

    def test_future_departure_uses_prediction(self):
        res, http = self.run_with(get_travel_time, **SEOUL, **ANBANDEGI, depart_at="2026-11-21T14:00+09:00")
        d = res["data"]
        self.assertEqual((d["traffic_basis"], d["duration_min"]), ("predicted", 176))
        self.assertEqual(d["arrive_at"], "2026-11-21T16:56+09:00")
        self.assertEqual(http.calls[0][1]["departure_time"], "202611211400")

    def test_past_departure_falls_back_to_now_with_warning(self):
        res, _ = self.run_with(get_travel_time, **SEOUL, **ANBANDEGI, depart_at="2026-11-17T10:00+09:00")
        self.assertEqual(res["data"]["traffic_basis"], "realtime")
        self.assertTrue(res["warnings"])

    def test_too_close_is_no_result(self):
        res, _ = self.run_with(get_travel_time, FakeHttp({"v1/directions": FakeResponse(load("kakao_directions_too_close"))}),
                               **SEOUL, dest_lat=37.5665, dest_lon=126.9781)
        self.assertEqual(res["error"]["code"], "NO_RESULT")
        self.assertIn("5 m", res["error"]["message"])

    def test_jeju_route_warns_about_ferry(self):
        res, _ = self.run_with(get_travel_time, **SEOUL, dest_lat=33.4996, dest_lon=126.5312)
        self.assertTrue(any("배편" in w for w in res["warnings"]))

    def test_timeout(self):
        res, _ = self.run_with(get_travel_time, FakeHttp({"directions": TIMEOUT_ERROR}), **SEOUL, **ANBANDEGI)
        self.assertEqual((res["error"]["code"], res["error"]["retryable"]), ("TIMEOUT", True))


if __name__ == "__main__":
    unittest.main()
