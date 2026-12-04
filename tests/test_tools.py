"""T5·T6·T7 와 공통 규약 테스트. 외부 호출 없이 실제 응답 파일로 검증한다.

실행: python -m unittest discover -s tests -v
"""
from __future__ import annotations

import os
import unittest
from unittest import mock

from app.tools import ToolContext, get_moon_phase, get_sky_forecast, get_sun_moon_times, use_context
from tests.fakes import AUTH_ERROR_XML, FAKE_KEYS, NOW, SPOT, TIMEOUT_ERROR, FakeHttp, FakeResponse


class ToolTestCase(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, FAKE_KEYS)
        env.start()
        self.addCleanup(env.stop)
        self.events: list[dict] = []
        self.ctx = ToolContext(session_id="test", now=NOW, emit=self.events.append)
        ctx = use_context(self.ctx)
        ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)

    def run_with(self, fn, http: FakeHttp | None = None, **kwargs):
        http = http or FakeHttp()
        with http.patch():
            return fn(**kwargs), http


class SunMoonTimesTest(ToolTestCase):
    def test_parses_real_response_into_iso_times(self):
        res, http = self.run_with(get_sun_moon_times, date="2026-11-18", **SPOT)
        self.assertTrue(res["ok"])
        d = res["data"]
        self.assertEqual(d["sun"]["set"], "2026-11-18T17:12+09:00")
        self.assertEqual(d["dark_night"], {"start": "2026-11-18T18:43+09:00", "end": "2026-11-19T05:38+09:00"})
        self.assertEqual(d["kasi_location"], "대관령")
        self.assertEqual(http.count("getLCRiseSetInfo"), 2)  # 당일 + 다음 날

    def test_moonset_dashes_means_next_day(self):
        """11/18 moonset '----' → 다음 날 00:55 월몰을 쓴다."""
        d = self.run_with(get_sun_moon_times, date="2026-11-18", **SPOT)[0]["data"]["moon"]
        self.assertEqual(d["set"], "2026-11-19T00:55+09:00")
        self.assertEqual(d["set_from"], "next_day")
        self.assertEqual(d["up_during_dark_night"],
                         [{"start": "2026-11-18T18:43+09:00", "end": "2026-11-19T00:55+09:00"}])
        self.assertEqual(d["up_minutes_during_dark_night"], 372)

    def test_next_day_failure_keeps_today_and_never_guesses(self):
        def route(params):
            if params["locdate"] == "20261119":
                raise TIMEOUT_ERROR
            from tests.fakes import default_route
            return default_route("getLCRiseSetInfo", params)

        res, _ = self.run_with(get_sun_moon_times, FakeHttp({"getLCRiseSetInfo": route}), date="2026-11-18", **SPOT)
        self.assertTrue(res["ok"])
        self.assertIsNone(res["data"]["dark_night"]["end"])
        self.assertIsNone(res["data"]["moon"]["set"])
        self.assertIsNone(res["data"]["moon"]["up_during_dark_night"])
        self.assertTrue(any("다음 날" in w for w in res["warnings"]))


class MoonPhaseTest(ToolTestCase):
    def test_lunar_age_and_derived_illumination(self):
        res, _ = self.run_with(get_moon_phase, date="2026-11-18")
        self.assertEqual(res["data"]["lunar_age"], 9.2)
        self.assertEqual(res["data"]["illumination_pct"], 69)
        self.assertIn("illumination_pct", res["data"]["derived_fields"])

    def test_second_call_uses_session_cache(self):
        http = FakeHttp()
        with http.patch():
            first, second = get_moon_phase(date="2026-11-18"), get_moon_phase(date="2026-11-18")
        self.assertFalse(first["meta"]["cache_hit"])
        self.assertTrue(second["meta"]["cache_hit"])
        self.assertEqual(http.count("getLunPhInfo"), 1)


class SkyForecastTest(ToolTestCase):
    def test_tomorrow_is_hourly_from_short_forecast(self):
        res, http = self.run_with(get_sky_forecast, date="2026-11-19", **SPOT)
        d = res["data"]
        self.assertEqual((d["precision"], d["sources"], d["coverage"]["hourly_filled"]), ("hourly", ["short"], 24))
        self.assertTrue(d["night_sky_assessable"])
        self.assertEqual(d["grid"], {"nx": 90, "ny": 129})
        self.assertEqual(http.count("getUltraSrtFcst"), 0)  # 6시간 이내 시각이 없으면 초단기를 부르지 않는다
        row = d["hourly"][19]
        self.assertEqual(row["time"], "2026-11-19T19:00+09:00")
        self.assertIn(row["sky"], ("맑음", "구름많음", "흐림"))

    def test_warning_matches_sigungu_zone_only(self):
        """강릉시 → '강릉산지' 강풍 예비특보만. 강원 '한파주의보'(태백·평창산지 등)는 강릉이 없으므로 제외."""
        d = self.run_with(get_sky_forecast, date="2026-11-19", **SPOT)[0]["data"]
        self.assertEqual(d["warnings_status"], "ok")
        self.assertEqual([(w["kind"], w["level"], w["zones"]) for w in d["weather_warnings"]],
                         [("강풍", "예비특보", ["강릉산지"])])

    def test_three_days_ahead_evening_gap_is_reported_not_filled(self):
        """실측 공백: 11시 발표 단기는 11/21 00~07시뿐, 중기는 4일 뒤(11/22)부터."""
        res, _ = self.run_with(get_sky_forecast, date="2026-11-21", start="2026-11-21T18:43+09:00",
                               end="2026-11-22T05:38+09:00", **SPOT)
        d = res["data"]
        self.assertEqual(d["precision"], "partial")
        self.assertFalse(d["night_sky_assessable"])
        self.assertIn("2026-11-21T19:00+09:00", d["coverage"]["missing_hours"])
        self.assertEqual({r["date"] for r in d["am_pm"]}, {"2026-11-22"})
        self.assertTrue(any("잠정" in w for w in res["warnings"]))

    def test_mid_range_returns_am_pm_only(self):
        d = self.run_with(get_sky_forecast, date="2026-11-25", **SPOT)[0]["data"]
        self.assertEqual((d["precision"], d["sources"], d["hourly"]), ("am_pm", ["mid"], []))
        self.assertEqual([(r["period"], r["pop"]) for r in d["am_pm"]], [("am", 10), ("pm", 10)])

    def test_beyond_ten_days_fails_without_calling_api(self):
        res, http = self.run_with(get_sky_forecast, date="2026-11-30", **SPOT)
        self.assertEqual(res["error"]["code"], "OUT_OF_RANGE")
        self.assertFalse(res["error"]["retryable"])
        self.assertEqual(http.calls, [])

    def test_past_date_is_out_of_range(self):
        res, _ = self.run_with(get_sky_forecast, date="2026-11-17", **SPOT)
        self.assertEqual(res["error"]["code"], "OUT_OF_RANGE")

    def test_warning_service_failure_keeps_forecast(self):
        res, _ = self.run_with(get_sky_forecast, FakeHttp({"getPwnStatus": TIMEOUT_ERROR}), date="2026-11-19", **SPOT)
        self.assertTrue(res["ok"])
        self.assertEqual(res["data"]["warnings_status"], "unavailable")
        self.assertTrue(any("기상특보 확인 실패" in w for w in res["warnings"]))

    def test_no_active_warning_is_not_an_error(self):
        no_data = FakeResponse({"response": {"header": {"resultCode": "03", "resultMsg": "NO_DATA"}}})
        res, _ = self.run_with(get_sky_forecast, FakeHttp({"getPwnStatus": no_data}), date="2026-11-19", **SPOT)
        self.assertTrue(res["ok"])
        self.assertEqual((res["data"]["warnings_status"], res["data"]["weather_warnings"]), ("none", []))
        self.assertNotIn("warnings", res)

    def test_timeout_on_only_source_is_retryable_failure(self):
        res, _ = self.run_with(get_sky_forecast, FakeHttp({"getVilageFcst": TIMEOUT_ERROR}), date="2026-11-19", **SPOT)
        self.assertEqual(res["error"]["code"], "TIMEOUT")
        self.assertTrue(res["error"]["retryable"])

    def test_start_without_end_is_invalid(self):
        res, http = self.run_with(get_sky_forecast, date="2026-11-19", start="2026-11-19T18:00+09:00", **SPOT)
        self.assertEqual(res["error"]["code"], "INVALID_ARGUMENT")
        self.assertEqual(http.calls, [])


class CommonContractTest(ToolTestCase):
    def test_invalid_coordinate_rejected_before_http(self):
        res, http = self.run_with(get_sun_moon_times, lat=99, lon=128.7, date="2026-11-18")
        self.assertEqual(res["error"], {"code": "INVALID_ARGUMENT", "message": "입력값이 올바르지 않습니다: lat",
                                        "retryable": False})
        self.assertEqual(http.calls, [])

    def test_auth_error_xml_maps_to_auth_failed_and_masks_key(self):
        xml = FakeResponse(None, text=AUTH_ERROR_XML)
        res, _ = self.run_with(get_moon_phase, FakeHttp({"getLunPhInfo": xml}), date="2026-11-18")
        self.assertEqual(res["error"]["code"], "AUTH_FAILED")
        self.assertNotIn(FAKE_KEYS["DATA_GO_KR_KEY"], str(res))
        finished = self.events[-1]
        self.assertIn("resultCode=30", finished["error_detail"])

    def test_http_401_detail_is_masked(self):
        leak = FakeResponse({"msg": f"bad key {FAKE_KEYS['DATA_GO_KR_KEY']}"}, status=401)
        res, _ = self.run_with(get_moon_phase, FakeHttp({"getLunPhInfo": leak}), date="2026-11-18")
        self.assertEqual(res["error"]["code"], "AUTH_FAILED")
        self.assertNotIn(FAKE_KEYS["DATA_GO_KR_KEY"], str(self.events))
        self.assertIn("***", self.events[-1]["error_detail"])

    def test_missing_key_is_not_configured_and_not_cached(self):
        with mock.patch.dict(os.environ, {"DATA_GO_KR_KEY": ""}):
            res, http = self.run_with(get_moon_phase, date="2026-11-18")
        self.assertEqual(res["error"]["code"], "NOT_CONFIGURED")
        self.assertEqual(http.calls, [])
        again, _ = self.run_with(get_moon_phase, date="2026-11-18")  # 키를 넣은 뒤엔 바로 성공해야 한다
        self.assertTrue(again["ok"])

    def test_unexpected_exception_becomes_failure_not_crash(self):
        broken = FakeResponse({"response": {"header": {"resultCode": "00"},
                                            "body": {"items": {"item": [{"lunAge": "abc"}]}}}})
        res, _ = self.run_with(get_moon_phase, FakeHttp({"getLunPhInfo": broken}), date="2026-11-18")
        self.assertEqual(res["error"]["code"], "UPSTREAM_ERROR")

    def test_events_wrap_every_call(self):
        self.run_with(get_moon_phase, date="2026-11-18")
        self.assertEqual([e["type"] for e in self.events], ["tool_started", "tool_finished"])
        self.assertEqual(self.events[1]["session_id"], "test")
        self.assertIn("elapsed_ms", self.events[1])

    def test_meta_present_on_success_and_failure(self):
        ok, _ = self.run_with(get_moon_phase, date="2026-11-18")
        bad, _ = self.run_with(get_moon_phase, date="not-a-date")
        for res in (ok, bad):
            self.assertEqual(set(res["meta"]), {"tool", "source", "fetched_at", "elapsed_ms", "cache_hit"})


if __name__ == "__main__":
    unittest.main()
