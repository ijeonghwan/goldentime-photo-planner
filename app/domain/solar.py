"""태양고도 계산 (NOAA Solar Calculator 공식).

골든아워처럼 API 가 직접 주지 않는 구간을 계산하는 데 쓴다.
천문연 일몰 시각(고도 -0.833°)과 비교해 정확도를 검증한다 (tests/test_domain.py).
"""
from __future__ import annotations

import math
from datetime import date, datetime, time, timedelta, timezone

from app.config import KST

SUNRISE_SUNSET_ALTITUDE = -0.833  # 대기 굴절 + 태양 반지름


def _julian_day(dt_utc: datetime) -> float:
    return dt_utc.timestamp() / 86400.0 + 2440587.5


def solar_elevation(dt: datetime, lat: float, lon: float) -> float:
    """dt 시각의 태양 고도(도, 굴절 보정 없음)."""
    utc = dt.astimezone(timezone.utc)
    t = (_julian_day(utc) - 2451545.0) / 36525.0
    rad, deg = math.radians, math.degrees

    l0 = (280.46646 + t * (36000.76983 + t * 0.0003032)) % 360
    m = 357.52911 + t * (35999.05029 - 0.0001537 * t)
    e = 0.016708634 - t * (0.000042037 + 0.0000001267 * t)
    c = (math.sin(rad(m)) * (1.914602 - t * (0.004817 + 0.000014 * t))
         + math.sin(rad(2 * m)) * (0.019993 - 0.000101 * t) + math.sin(rad(3 * m)) * 0.000289)
    omega = 125.04 - 1934.136 * t
    app_long = l0 + c - 0.00569 - 0.00478 * math.sin(rad(omega))
    mean_obliq = 23 + (26 + (21.448 - t * (46.815 + t * (0.00059 - t * 0.001813))) / 60) / 60
    obliq = mean_obliq + 0.00256 * math.cos(rad(omega))
    decl = math.asin(math.sin(rad(obliq)) * math.sin(rad(app_long)))

    y = math.tan(rad(obliq / 2)) ** 2
    eq_time = 4 * deg(y * math.sin(2 * rad(l0)) - 2 * e * math.sin(rad(m))
                      + 4 * e * y * math.sin(rad(m)) * math.cos(2 * rad(l0))
                      - 0.5 * y * y * math.sin(4 * rad(l0)) - 1.25 * e * e * math.sin(2 * rad(m)))
    minutes_utc = utc.hour * 60 + utc.minute + utc.second / 60
    true_solar = (minutes_utc + eq_time + 4 * lon) % 1440
    hour_angle = true_solar / 4 - 180
    cos_zenith = (math.sin(rad(lat)) * math.sin(decl)
                  + math.cos(rad(lat)) * math.cos(decl) * math.cos(rad(hour_angle)))
    return 90 - deg(math.acos(max(-1.0, min(1.0, cos_zenith))))


def altitude_crossings(day: date, lat: float, lon: float, altitude: float) -> dict[str, datetime | None]:
    """그날(KST) 태양이 altitude 를 지나는 시각 {'rising': ..., 'setting': ...}. 1분 간격 + 선형 보간."""
    start = datetime.combine(day, time(0), KST)
    result: dict[str, datetime | None] = {"rising": None, "setting": None}
    prev_t, prev_v = start, solar_elevation(start, lat, lon) - altitude
    for minute in range(1, 24 * 60 + 1):
        t = start + timedelta(minutes=minute)
        v = solar_elevation(t, lat, lon) - altitude
        if (prev_v < 0) != (v < 0):
            frac = prev_v / (prev_v - v)
            crossed = prev_t + timedelta(seconds=60 * frac)
            key = "rising" if v > prev_v else "setting"
            if result[key] is None:
                result[key] = crossed.replace(second=0, microsecond=0) + timedelta(minutes=round(crossed.second / 60))
        prev_t, prev_v = t, v
    return result


def golden_hours(day: date, lat: float, lon: float, low: float, high: float) -> dict[str, tuple | None]:
    """아침·저녁 골든아워 (태양고도 low°~high°)."""
    lo, hi = altitude_crossings(day, lat, lon, low), altitude_crossings(day, lat, lon, high)
    morning = (lo["rising"], hi["rising"]) if lo["rising"] and hi["rising"] else None
    evening = (hi["setting"], lo["setting"]) if lo["setting"] and hi["setting"] else None
    return {"morning": morning, "evening": evening}
