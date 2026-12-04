"""T5 get_sun_moon_times, T6 get_moon_phase (한국천문연구원)."""
from __future__ import annotations

import math
from datetime import date, datetime, timedelta

from app.clients.datagokr import fetch_items
from app.domain.timeutil import iso, parse_hhmm
from app.tools.base import ErrorCode, ToolError, cached, tool
from app.tools.schemas import DateArgs, PointDateArgs

RISESET_URL = "http://apis.data.go.kr/B090041/openapi/service/RiseSetInfoService/getLCRiseSetInfo"
LUNPHASE_URL = "http://apis.data.go.kr/B090041/openapi/service/LunPhInfoService/getLunPhInfo"
SYNODIC_MONTH = 29.530588


def _riseset(lat: float, lon: float, day: date) -> dict:
    def fetch() -> dict:
        items = fetch_items(RISESET_URL, {"locdate": day.strftime("%Y%m%d"), "longitude": lon,
                                          "latitude": lat, "dnYn": "Y"}, source="천문연 출몰시각")
        if not items:
            raise ToolError(ErrorCode.NO_RESULT, f"{day} 출몰시각 정보가 없습니다.")
        return items[0]

    return cached(("kasi_riseset", round(lat, 4), round(lon, 4), day.isoformat()), fetch)


def _moon_events(days: list[tuple[date, dict]]) -> list[tuple[datetime, str]]:
    events = []
    for day, item in days:
        for field, kind in (("moonrise", "rise"), ("moonset", "set")):
            dt = parse_hhmm(day, item.get(field))
            if dt:
                events.append((dt, kind))
    return sorted(events)


def moon_up_intervals(events: list[tuple[datetime, str]], start: datetime, end: datetime) -> list[tuple]:
    """월출·월몰 목록으로 [start, end] 안에서 달이 떠 있는 구간을 구한다."""
    if not events:
        return []
    up = events[0][1] == "set"  # 첫 사건이 월몰이면 그 전에는 떠 있었다
    for dt, kind in events:
        if dt > start:
            break
        up = kind == "rise"
    intervals, since = [], (start if up else None)
    for dt, kind in events:
        if not (start < dt < end):
            continue
        if kind == "rise" and since is None:
            since = dt
        elif kind == "set" and since is not None:
            intervals.append((since, dt))
            since = None
    if since is not None:
        intervals.append((since, end))
    return intervals


@tool(
    "get_sun_moon_times",
    description=("촬영지의 일출·일몰, 박명(시민·항해·천문), 월출·월몰 시각을 조회합니다. "
                 "밤 촬영은 자정을 넘기므로 다음 날 새벽 값과 '천문박명 사이(완전히 어두운 밤)' 구간, "
                 "그 안에서 달이 떠 있는 구간도 함께 반환합니다. date 는 촬영 시작일(밤이면 저녁 날짜)."),
    args_model=PointDateArgs,
    source="한국천문연구원 출몰시각 정보",
)
def get_sun_moon_times(args: PointDateArgs):
    day, nxt = args.date, args.date + timedelta(days=1)
    today = _riseset(args.lat, args.lon, day)
    warnings: list[str] = []
    try:
        tomorrow = _riseset(args.lat, args.lon, nxt)
    except ToolError as e:
        tomorrow = None
        warnings.append(f"다음 날({nxt}) 출몰시각 조회 실패({e.code.value}) — 새벽 박명·월몰은 확인하지 못했습니다.")

    t = lambda field: parse_hhmm(day, today.get(field))
    n = lambda field: parse_hhmm(nxt, tomorrow.get(field)) if tomorrow else None

    dark_start, dark_end = t("aste"), n("astm")
    events = _moon_events([(day, today)] + ([(nxt, tomorrow)] if tomorrow else []))

    rise = t("moonrise")
    if rise:
        later_sets = [dt for dt, kind in events if kind == "set" and dt > rise]
        moon_set = later_sets[0] if later_sets else None
        set_from = None if moon_set is None else ("same_day" if moon_set.date() == day else "next_day")
    else:  # 그날 월출이 없으면 전날 떠오른 달이 그날 진다
        moon_set, set_from = t("moonset"), ("same_day" if t("moonset") else None)
    if rise and moon_set is None and tomorrow is None:
        warnings.append("그날 월몰이 없어('----') 다음 날 값을 조회해야 하지만 실패했습니다.")

    up = moon_up_intervals(events, dark_start, dark_end) if (dark_start and dark_end and tomorrow) else None
    data = {
        "date": day.isoformat(),
        "sun": {"rise": iso(t("sunrise")), "set": iso(t("sunset"))},
        "twilight": {
            "civil": {"dusk": iso(t("civile")), "dawn_next": iso(n("civilm"))},
            "nautical": {"dusk": iso(t("naute")), "dawn_next": iso(n("nautm"))},
            "astronomical": {"dusk": iso(dark_start), "dawn_next": iso(dark_end)},
        },
        "dark_night": {"start": iso(dark_start), "end": iso(dark_end)},
        "moon": {
            "rise": iso(rise), "transit": iso(t("moontransit")),
            "set": iso(moon_set), "set_from": set_from,
            "events": [{"time": iso(dt), "type": kind} for dt, kind in events],
            "up_during_dark_night": None if up is None else [{"start": iso(a), "end": iso(b)} for a, b in up],
            "up_minutes_during_dark_night": None if up is None else round(sum((b - a).total_seconds() for a, b in up) / 60),
        },
        "kasi_location": today.get("location"),
    }
    return data, warnings


def _phase_label(age: float) -> str:
    for limit, label in ((1.5, "삭 무렵"), (6.5, "초승달"), (8.5, "상현달 무렵"), (13.8, "상현~보름 사이"),
                         (16.0, "보름 무렵"), (21.5, "보름~하현 사이"), (23.5, "하현달 무렵"), (28.0, "그믐달")):
        if age < limit:
            return label
    return "삭 무렵"


@tool(
    "get_moon_phase",
    description=("날짜의 월령(달 나이, 0~29.5)과 밝기(%)를 조회합니다. 보름(15 무렵)에 가까울수록 밤하늘이 밝아 "
                 "은하수가 잘 보이지 않습니다. 위치와 무관합니다."),
    args_model=DateArgs,
    source="한국천문연구원 월령 정보",
)
def get_moon_phase(args: DateArgs):
    d = args.date
    items = fetch_items(LUNPHASE_URL, {"solYear": f"{d.year}", "solMonth": f"{d.month:02d}",
                                       "solDay": f"{d.day:02d}"}, source="천문연 월령")
    if not items or str(items[0].get("lunAge", "")).strip() in ("", "-"):
        raise ToolError(ErrorCode.NO_RESULT, f"{d} 월령 정보가 없습니다.")
    try:
        age = float(items[0]["lunAge"])
    except ValueError:
        raise ToolError(ErrorCode.UPSTREAM_ERROR, "월령 값을 해석하지 못했습니다.",
                        detail=f"lunAge={items[0].get('lunAge')!r}")
    illumination = round((1 - math.cos(2 * math.pi * age / SYNODIC_MONTH)) / 2 * 100)
    return {
        "date": d.isoformat(),
        "lunar_age": age,
        "illumination_pct": illumination,
        "phase_label": _phase_label(age),
        "derived_fields": ["illumination_pct", "phase_label"],  # API 값이 아니라 월령으로 계산한 값
    }
