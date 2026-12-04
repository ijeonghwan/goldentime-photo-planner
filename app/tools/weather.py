"""T7 get_sky_forecast (기상청 초단기·단기·중기예보 + 기상특보).

예보 선택은 날짜로 자르지 않고 '필요한 시각이 실제로 들어 있는 예보'를 고른다.
실측(11시 발표 단기)에서 3일 뒤는 00~07시만 있었고 중기는 4일 뒤부터라, 3일 뒤 저녁이 비는 구간이 생긴다.
"""
from __future__ import annotations

import datetime as dt
from datetime import date, datetime, time, timedelta

from pydantic import Field, model_validator

from app.clients.datagokr import fetch_items
from app.clients.kakao import coord_to_region
from app.config import KST
from app.domain.grid import latlon_to_grid
from app.domain.regions import match_warnings, mid_land_reg_id, parse_warnings
from app.domain.timeutil import floor_hour, hourly_range, iso, parse_ymd_hm
from app.tools.base import ErrorCode, ToolError, cached, current_context, tool
from app.tools.schemas import PointDateArgs

KMA = "http://apis.data.go.kr/1360000"
SHORT_URL = f"{KMA}/VilageFcstInfoService_2.0/getVilageFcst"
ULTRA_URL = f"{KMA}/VilageFcstInfoService_2.0/getUltraSrtFcst"
MID_URL = f"{KMA}/MidFcstInfoService/getMidLandFcst"
WARNING_URL = f"{KMA}/WthrWrnInfoService/getPwnStatus"

MAX_DAYS_AHEAD = 10
MAX_SPAN_HOURS = 36

SKY = {"1": "맑음", "3": "구름많음", "4": "흐림"}
PTY = {"0": "없음", "1": "비", "2": "비/눈", "3": "눈", "4": "소나기",
       "5": "빗방울", "6": "빗방울/눈날림", "7": "눈날림"}  # 4: 단기, 5~7: 초단기


class SkyForecastArgs(PointDateArgs):
    start: dt.datetime | None = Field(None, description="관심 구간 시작 (ISO, 선택). 예: get_sun_moon_times 의 dark_night.start")
    end: dt.datetime | None = Field(None, description="관심 구간 끝 (ISO, 선택). 생략하면 date 하루 전체")

    @model_validator(mode="after")
    def _check_window(self):
        if (self.start is None) != (self.end is None):
            raise ValueError("start 와 end 는 함께 지정해야 합니다")
        if self.start and self.end:
            if self.start.tzinfo is None or self.end.tzinfo is None:
                self.start = self.start.replace(tzinfo=self.start.tzinfo or KST)
                self.end = self.end.replace(tzinfo=self.end.tzinfo or KST)
            if self.end <= self.start:
                raise ValueError("end 는 start 보다 늦어야 합니다")
            if self.end - self.start > timedelta(hours=MAX_SPAN_HOURS):
                raise ValueError(f"구간은 {MAX_SPAN_HOURS}시간 이하여야 합니다")
        return self


# ── 발표 시각 ─────────────────────────────────────────────
def short_base(now: datetime) -> tuple[str, str]:
    """단기예보: 02,05,…,23시 발표, 약 10분 뒤 제공 → 여유를 두고 15분 뒤부터 사용."""
    t = now - timedelta(minutes=15)
    for hour in (23, 20, 17, 14, 11, 8, 5, 2):
        if t.hour >= hour:
            return t.strftime("%Y%m%d"), f"{hour:02d}00"
    return (t - timedelta(days=1)).strftime("%Y%m%d"), "2300"


def ultra_base(now: datetime) -> tuple[str, str]:
    """초단기예보: 매시 30분 발표, 45분 이후 제공."""
    t = now - timedelta(minutes=45)
    return t.strftime("%Y%m%d"), t.strftime("%H") + "30"


def mid_tmfc(now: datetime) -> datetime:
    """중기예보: 06시·18시 발표."""
    if now.hour >= 18:
        return datetime.combine(now.date(), time(18), KST)
    if now.hour >= 6:
        return datetime.combine(now.date(), time(6), KST)
    return datetime.combine(now.date() - timedelta(days=1), time(18), KST)


# ── 원본 호출 (세션 캐시) ──────────────────────────────────
def _num(value):
    try:
        f = float(value)
        return int(f) if f.is_integer() else f
    except (TypeError, ValueError):
        return None


def _hourly_rows(items: list[dict], source: str) -> dict[datetime, dict]:
    raw: dict[datetime, dict] = {}
    for it in items:
        raw.setdefault(parse_ymd_hm(it["fcstDate"], it["fcstTime"]), {})[it["category"]] = it["fcstValue"]
    rows = {}
    for dt, c in raw.items():
        if "SKY" not in c and "PTY" not in c:
            continue
        rows[dt] = {
            "time": iso(dt),
            "sky": SKY.get(str(c.get("SKY"))), "sky_code": _num(c.get("SKY")),
            "precip_type": PTY.get(str(c.get("PTY"))), "pop": _num(c.get("POP")),
            "temp_c": _num(c.get("TMP", c.get("T1H"))), "wind_ms": _num(c.get("WSD")),
            "humidity": _num(c.get("REH")), "source": source,
        }
    return rows


def _fetch_forecast(url: str, nx: int, ny: int, base: tuple[str, str], source: str, label: str):
    def fetch():
        items = fetch_items(url, {"pageNo": 1, "numOfRows": 1000, "dataType": "JSON", "base_date": base[0],
                                  "base_time": base[1], "nx": nx, "ny": ny}, source=source)
        return _hourly_rows(items, label)

    return cached((label, nx, ny, base), fetch)


def _fetch_mid(reg_id: str, tmfc: datetime) -> dict:
    def fetch():
        items = fetch_items(MID_URL, {"pageNo": 1, "numOfRows": 10, "dataType": "JSON", "regId": reg_id,
                                      "tmFc": tmfc.strftime("%Y%m%d%H%M")}, source="기상청 중기예보")
        return items[0] if items else {}

    return cached(("mid", reg_id, tmfc.isoformat()), fetch)


def _mid_rows(item: dict, tmfc: datetime, day: date) -> list[dict]:
    n = (day - tmfc.date()).days
    rows = []
    for period, suffix in (("am", "Am"), ("pm", "Pm"), ("day", "")):
        wf = item.get(f"wf{n}{suffix}")
        if wf:
            rows.append({"date": day.isoformat(), "period": period, "sky_text": wf,
                         "pop": _num(item.get(f"rnSt{n}{suffix}")), "source": "mid"})
    return rows


def _weather_warnings(lat: float, lon: float) -> tuple[list[dict], str, str | None]:
    """(촬영지에 해당하는 특보, 상태 ok|none|unavailable, 실패 시 경고 문장)"""
    try:
        region = coord_to_region(lat, lon)
        items = cached(("kma_pwn",), lambda: fetch_items(
            WARNING_URL, {"pageNo": 1, "numOfRows": 10, "dataType": "JSON"}, source="기상청 기상특보"))
    except ToolError as e:
        return [], "unavailable", f"기상특보 확인 실패({e.code.value}) — 특보 여부를 알 수 없습니다."
    if not items:  # resultCode 03 = 발효 중인 특보 없음 (오류 아님)
        return [], "none", None
    parsed = parse_warnings(items[0].get("t6"), items[0].get("t7"))
    matched = match_warnings(parsed, region["sido"], region["sigungu"])
    return matched, ("ok" if matched else "none"), None


@tool(
    "get_sky_forecast",
    description=("촬영지의 하늘 상태(맑음·구름많음·흐림), 강수, 기온, 풍속과 촬영지에 해당하는 기상특보를 조회합니다. "
                 "날짜에 따라 초단기·단기·중기예보를 알아서 고릅니다. 밤 촬영이면 get_sun_moon_times 의 "
                 "dark_night 구간을 start/end 로 넘기세요. 중기예보 구간은 오전/오후 단위라 밤하늘을 판단할 수 없습니다. "
                 "기상청은 구름 비율(%)을 제공하지 않습니다."),
    args_model=SkyForecastArgs,
    source="기상청 단기·초단기·중기예보, 기상특보",
)
def get_sky_forecast(args: SkyForecastArgs):
    now = current_context().now.astimezone(KST)
    today = now.date()
    if args.date < today:
        raise ToolError(ErrorCode.OUT_OF_RANGE, "지난 날짜는 예보를 조회할 수 없습니다.")
    if (args.date - today).days > MAX_DAYS_AHEAD:
        raise ToolError(ErrorCode.OUT_OF_RANGE,
                        f"기상청 예보는 {MAX_DAYS_AHEAD}일 뒤({today + timedelta(days=MAX_DAYS_AHEAD)})까지만 있습니다.")

    start = args.start or datetime.combine(args.date, time(0), KST)
    end = args.end or datetime.combine(args.date, time(23), KST)
    hours = [h for h in hourly_range(start, end) if h >= floor_hour(now)]
    if not hours:
        raise ToolError(ErrorCode.OUT_OF_RANGE, "요청한 시간대가 이미 지났습니다.")

    nx, ny = latlon_to_grid(args.lat, args.lon)
    filled: dict[datetime, dict] = {}
    warnings: list[str] = []
    errors: list[ToolError] = []
    base_times: dict[str, str] = {}

    # 1) 초단기: 6시간 이내 시각이 있을 때만
    if any(h <= now + timedelta(hours=6) for h in hours):
        base = ultra_base(now)
        try:
            rows = _fetch_forecast(ULTRA_URL, nx, ny, base, "기상청 초단기예보", "ultra")
            filled.update({h: rows[h] for h in hours if h in rows})
            base_times["ultra"] = iso(parse_ymd_hm(*base))
        except ToolError as e:
            errors.append(e)

    # 2) 단기: 비어 있는 시각이 오늘~4일 뒤 안에 있을 때
    if any(h not in filled and (h.date() - today).days <= 4 for h in hours):
        base = short_base(now)
        try:
            rows = _fetch_forecast(SHORT_URL, nx, ny, base, "기상청 단기예보", "short")
            filled.update({h: rows[h] for h in hours if h not in filled and h in rows})
            base_times["short"] = iso(parse_ymd_hm(*base))
        except ToolError as e:
            errors.append(e)

    # 3) 중기: 아직 빈 시각이 3일 뒤 이후에 있을 때 (오전/오후 단위)
    missing = [h for h in hours if h not in filled]
    am_pm: list[dict] = []
    mid_days = sorted({h.date() for h in missing if (h.date() - today).days >= 3})
    if mid_days:
        try:
            region = coord_to_region(args.lat, args.lon)
            reg_id = mid_land_reg_id(region["sido"], region["sigungu"])
            if not reg_id:
                raise ToolError(ErrorCode.NO_RESULT, f"'{region['sido']}' 의 중기예보 구역을 찾지 못했습니다.")
            tmfc = mid_tmfc(now)
            item = _fetch_mid(reg_id, tmfc)
            for d in mid_days:
                am_pm.extend(_mid_rows(item, tmfc, d))
            base_times["mid"] = iso(tmfc)
        except ToolError as e:
            errors.append(e)

    if not filled and not am_pm:
        if errors:
            raise errors[0]
        raise ToolError(ErrorCode.OUT_OF_RANGE, "요청한 시간대의 예보가 아직 발표되지 않았습니다.")
    for e in errors:
        warnings.append(f"일부 예보 조회 실패({e.code.value}): {e.message}")

    covered_days = {r["date"] for r in am_pm}
    if not missing:
        precision = "hourly"
    elif all(h.date().isoformat() in covered_days for h in missing):
        precision = "am_pm"
        warnings.append("일부 시간대는 중기예보(오전/오후 단위)뿐이라 밤하늘 상태를 판단할 수 없습니다.")
    else:
        precision = "partial"
        warnings.append(f"{len(missing)}개 시간대는 아직 예보가 없습니다 (발표 시각에 따른 공백). 잠정 판단만 가능합니다.")

    weather_warnings, warnings_status, warn_msg = _weather_warnings(args.lat, args.lon)
    if warn_msg:
        warnings.append(warn_msg)

    sources = sorted({r["source"] for r in filled.values()} | ({"mid"} if am_pm else set()))
    return {
        "date": args.date.isoformat(),
        "sources": sources,
        "precision": precision,
        "grid": {"nx": nx, "ny": ny},
        "base_times": base_times,
        "hourly": [filled[h] for h in sorted(filled)],
        "am_pm": am_pm,
        "coverage": {"requested_start": iso(hours[0]), "requested_end": iso(hours[-1]),
                     "requested_hours": len(hours), "hourly_filled": len(filled),
                     "missing_hours": [iso(h) for h in missing]},
        "night_sky_assessable": not missing,
        "weather_warnings": weather_warnings,
        "warnings_status": warnings_status,
    }, warnings
