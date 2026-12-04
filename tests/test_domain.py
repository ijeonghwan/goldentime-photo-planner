"""도메인 계산(격자·구역·특보 해석·달 구간) 테스트."""
from __future__ import annotations

import unittest
from datetime import datetime

from app.config import KST
from app.domain.grid import latlon_to_grid
from app.domain.regions import match_warnings, mid_land_reg_id, normalize_sido, parse_warnings, sigungu_short
from app.tools.astro import moon_up_intervals
from tests.fakes import load


def kst(*args) -> datetime:
    return datetime(*args, tzinfo=KST)


class GridTest(unittest.TestCase):
    def test_known_points(self):
        self.assertEqual(latlon_to_grid(37.5665, 126.9780), (60, 127))  # 서울시청 (기상청 표와 일치)
        self.assertEqual(latlon_to_grid(37.6262, 128.7393), (90, 129))  # 안반데기 (실제 응답 nx, ny)


class RegionTest(unittest.TestCase):
    def test_normalize(self):
        self.assertEqual(normalize_sido("강원특별자치도"), "강원")
        self.assertEqual(normalize_sido("전북자치도"), "전북")
        self.assertEqual(normalize_sido("경상북도"), "경북")
        self.assertIsNone(normalize_sido("서해5도"))
        self.assertEqual(sigungu_short("강릉시"), "강릉")
        self.assertEqual(sigungu_short("창원시 의창구"), "창원")
        self.assertEqual(sigungu_short("중구"), "중구")  # 두 글자는 자르지 않는다

    def test_mid_land_region(self):
        self.assertEqual(mid_land_reg_id("강원특별자치도", "강릉시"), "11D20000")  # 영동
        self.assertEqual(mid_land_reg_id("강원특별자치도", "평창군"), "11D10000")  # 영서
        self.assertEqual(mid_land_reg_id("전북특별자치도", "군산시"), "11F10000")
        self.assertEqual(mid_land_reg_id("제주특별자치도", "서귀포시"), "11G00000")


class WarningParseTest(unittest.TestCase):
    """2026-11-18 12시 발표 실제 특보 문장."""

    @classmethod
    def setUpClass(cls):
        item = load("kma_warning")["response"]["body"]["items"]["item"][0]
        cls.parsed = parse_warnings(item["t6"], item["t7"])

    def test_structure(self):
        active = [(w["kind"], w["level"]) for w in self.parsed if w["status"] == "active"]
        self.assertEqual(active, [("강풍", "주의보"), ("풍랑", "주의보"), ("한파", "주의보")])
        pre = [w for w in self.parsed if w["status"] == "preliminary"]
        self.assertEqual([w["kind"] for w in pre], ["강풍", "풍랑", "풍랑", "풍랑"])
        self.assertEqual(pre[0]["period"], "11월 18일 오후(12시~18시)")

    def test_nested_parentheses_split(self):
        chungnam = next(a for a in self.parsed[3]["areas"] if a["region"] == "충청남도")
        self.assertIn("보령(도서제외)", chungnam["zones"])

    def test_match_gangneung(self):
        got = match_warnings(self.parsed, "강원특별자치도", "강릉시")
        self.assertEqual([(w["kind"], w["level"], w["zones"]) for w in got], [("강풍", "예비특보", ["강릉산지"])])

    def test_match_taebaek_gets_cold_wave_too(self):
        got = {(w["kind"], w["level"]) for w in match_warnings(self.parsed, "강원특별자치도", "태백시")}
        self.assertEqual(got, {("한파", "주의보"), ("강풍", "예비특보")})

    def test_province_wide_with_exclusion_is_included(self):
        got = match_warnings(self.parsed, "제주특별자치도", "서귀포시")
        self.assertEqual(got[0]["zones"], ["제주도 전역(서귀포시남부 제외)"])

    def test_same_sigungu_name_other_province_not_matched(self):
        """'고성'은 강원·경남 모두 있다. 경남 고성은 강원 '고성산지'에 걸리면 안 된다."""
        self.assertEqual(match_warnings(self.parsed, "경상남도", "고성군"), [])

    def test_seoul_no_match(self):
        self.assertEqual(match_warnings(self.parsed, "서울특별시", "종로구"), [])


class MoonIntervalTest(unittest.TestCase):
    def test_moon_sets_during_night(self):
        events = [(kst(2026, 11, 18, 13, 27), "rise"), (kst(2026, 11, 19, 0, 55), "set"),
                  (kst(2026, 11, 19, 13, 51), "rise")]
        got = moon_up_intervals(events, kst(2026, 11, 18, 18, 43), kst(2026, 11, 19, 5, 38))
        self.assertEqual(got, [(kst(2026, 11, 18, 18, 43), kst(2026, 11, 19, 0, 55))])

    def test_moon_rises_before_dawn(self):
        events = [(kst(2026, 12, 1, 14, 0), "set"), (kst(2026, 12, 2, 2, 30), "rise")]
        got = moon_up_intervals(events, kst(2026, 12, 1, 18, 40), kst(2026, 12, 2, 5, 40))
        self.assertEqual(got, [(kst(2026, 12, 2, 2, 30), kst(2026, 12, 2, 5, 40))])

    def test_moon_down_all_night(self):
        events = [(kst(2026, 12, 9, 16, 0), "set"), (kst(2026, 12, 10, 7, 0), "rise")]
        self.assertEqual(moon_up_intervals(events, kst(2026, 12, 9, 18, 40), kst(2026, 12, 10, 5, 40)), [])


if __name__ == "__main__":
    unittest.main()
