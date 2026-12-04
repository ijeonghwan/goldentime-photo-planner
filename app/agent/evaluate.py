"""판단 노드의 순수 함수들 (외부 호출 없음, F3008).

- evaluate_candidate: (후보지, 날짜) 하나에 대해 Tool 결과로 촬영 가능 구간을 계산하고 판정한다.
- choose_replan: 판정 결과를 보고 재계획할 축(time/place/date)을 고른다.
- 숫자는 모두 Tool 결과나 rules.py 의 기준에서만 나온다. 값이 없으면 추정하지 않고 이슈로 남긴다.
"""
from __future__ import annotations

import math
from collections import Counter
from datetime import date, datetime, time, timedelta

from app.config import KST
from app.domain import rules
from app.domain.solar import golden_hours
from app.domain.timeutil import iso
from app.domain.windows import hours_to_intervals, intersect, longest, minutes, normalize, parse, subtract

VERDICT_RANK = {"ok": 2, "tentative": 1, "fail": 0}

ISSUE_TEXT = {
    "MOON": "달빛",
    "CLOUDY": "흐림·강수",
    "NO_FORECAST": "예보 미발표",
    "TOO_FAR": "이동시간 초과",
    "TOO_LATE": "도착 불가",
    "WARNING": "기상특보",
    "PREFERRED_TIME": "원하는 시간대 밖",
    "DATA_MISSING": "자료 조회 실패",
    "NO_WINDOW": "촬영 가능 구간 없음",
    "HAZE": "미세먼지",
    "TIDE": "물때",
    "BUSY": "기존 일정",
    "NO_ROUTE": "경로 없음",
}
NOTE_ISSUES = {"HAZE", "MOON"}  # 판정을 떨어뜨리지 않는 참고 이슈 (MOON 은 구간에서 이미 빠졌을 때 참고로 남는다)


def _ok(result: dict | None) -> dict | None:
    return result["data"] if result and result.get("ok") else None


def _hhmm(day: date, text: str) -> datetime:
    h, m = (int(x) for x in text.split(":"))
    return datetime.combine(day, time(h, m), KST)


def preferred_interval(mode: str, day: date, start: str | None, end: str | None):
    """원하는 시간대 → 구간. 밤 촬영(은하수)은 정오 이전 시각을 다음 날로 본다 ('02:00' → day+1 02:00)."""
    if not start and not end:
        return None
    if start:
        s = _hhmm(day, start)
        if mode == "milkyway" and s.hour < 12:
            s += timedelta(days=1)
    else:
        s = datetime.combine(day, time(12) if mode == "milkyway" else time(0), KST)
    if end:
        e = _hhmm(s.date(), end)
        if e <= s:
            e += timedelta(days=1)
    else:
        e = s + timedelta(hours=12)
    return (s, e)


def sea_window(sun: dict | None, tide: dict | None):
    """간조 ±기준 ∩ 낮 (바다갈라짐)."""
    if not sun or not sun["sun"]["rise"] or not sun["sun"]["set"]:
        return [], {}, [{"code": "DATA_MISSING", "detail": "일출·일몰 시각을 조회하지 못했습니다."}]
    if not tide:
        return [], {}, [{"code": "DATA_MISSING", "detail": "물때(조석 예보)를 조회하지 못했습니다."}]
    day = [(parse(sun["sun"]["rise"]), parse(sun["sun"]["set"]))]
    margin = timedelta(minutes=rules.SEA_LOW_TIDE_MARGIN_MIN)
    lows = [parse(e["time"]) for e in tide["low_tides"]]
    window = intersect(normalize([(t - margin, t + margin) for t in lows]), day)
    diag = {"daylight": {"start": sun["sun"]["rise"], "end": sun["sun"]["set"]},
            "tide": {"station": tide["station"]["name"], "distance_km": tide["station"]["distance_km"],
                     "low_tides": [{"time": e["time"], "level_cm": e["level_cm"]} for e in tide["low_tides"]
                                   if e["time"].startswith(tide["date"])],
                     "high_tides": [{"time": e["time"], "level_cm": e["level_cm"]} for e in tide["extremes"]
                                    if e["type"] == "high" and e["time"].startswith(tide["date"])]},
            "low_tide_windows": [{"start": iso(s), "end": iso(e)} for s, e in window]}
    issues = [] if window else [{"code": "TIDE", "detail": "낮(일출~일몰) 시간에 간조가 없습니다. "
                                 + ", ".join(f"간조 {l['time'][11:16]}" for l in diag["tide"]["low_tides"])}]
    return window, diag, issues


def base_window(mode: str, day: date, lat: float, lon: float, sun: dict | None, moon_phase: dict | None,
                tide: dict | None = None):
    """(천문 조건만 본 구간, 진단 정보, 이슈). 날씨·이동은 아직 반영 전."""
    if mode == "sea_parting":
        return sea_window(sun, tide)
    issues, diag = [], {}
    if mode == "milkyway":
        if not sun or not sun["dark_night"]["start"] or not sun["dark_night"]["end"]:
            return [], diag, [{"code": "DATA_MISSING", "detail": "천문박명 시각을 조회하지 못했습니다."}]
        night = [(parse(sun["dark_night"]["start"]), parse(sun["dark_night"]["end"]))]
        diag["dark_night"] = sun["dark_night"]
        age = moon_phase["lunar_age"] if moon_phase else None
        diag["lunar_age"] = age
        diag["illumination_pct"] = moon_phase["illumination_pct"] if moon_phase else None
        up = sun["moon"]["up_during_dark_night"]
        if age is not None and (age <= rules.MOON_IGNORE_MAX_AGE or age >= rules.MOON_IGNORE_MIN_AGE):
            diag["moon_ignored"] = True
            return night, diag, issues
        if up is None:
            issues.append({"code": "DATA_MISSING", "detail": "달이 떠 있는 시간을 확인하지 못했습니다."})
            return night, diag, issues
        moon_up = [(parse(i["start"]), parse(i["end"])) for i in up]
        window = subtract(night, moon_up)
        blocked = minutes(night) - minutes(window)
        diag["moon_blocked_min"] = blocked
        diag["moon_up"] = up
        if blocked:
            issues.append({"code": "MOON", "detail": f"월령 {age}(밝기 {diag['illumination_pct']}%)의 달이 "
                                                      f"천문박명 사이 {blocked}분 동안 떠 있습니다."})
        return window, diag, issues

    golden = golden_hours(day, lat, lon, rules.GOLDEN_LOW_ALT, rules.GOLDEN_HIGH_ALT)
    key = "evening" if mode == "sunset" else "morning"
    if not golden[key]:
        return [], diag, [{"code": "NO_WINDOW", "detail": "골든아워를 계산할 수 없습니다."}]
    diag["golden_hour"] = {"start": iso(golden[key][0]), "end": iso(golden[key][1]), "basis": "태양고도 계산"}
    if sun and sun["sun"]["set" if mode == "sunset" else "rise"]:
        diag["sun_event"] = sun["sun"]["set" if mode == "sunset" else "rise"]
    return [golden[key]], diag, issues


def evaluate_candidate(*, mode: str, spot: dict, day: date, sun_r: dict | None, moon_r: dict | None,
                       sky_r: dict | None, travel_r: dict | None, request: dict, now: datetime,
                       use_preferred: bool = True, spot_fixed: bool = False, air_r: dict | None = None,
                       tide_r: dict | None = None, cal_r: dict | None = None) -> dict:
    sun, moon_phase, sky, travel, air = _ok(sun_r), _ok(moon_r), _ok(sky_r), _ok(travel_r), _ok(air_r)
    window, diag, issues = base_window(mode, day, spot["lat"], spot["lon"], sun, moon_phase, _ok(tide_r))
    if tide_r is not None and not tide_r.get("ok") and tide_r.get("error", {}).get("code") == "NO_STATION":
        issues = [{"code": "DATA_MISSING", "detail": tide_r["error"]["message"]}]
    min_window = {"milkyway": rules.MILKYWAY_MIN_WINDOW_MIN, "sea_parting": rules.SEA_MIN_WINDOW_MIN}.get(
        mode, rules.GOLDEN_MIN_WINDOW_MIN)
    sky_codes = {"milkyway": rules.MILKYWAY_SKY_CODES, "sea_parting": rules.SEA_SKY_CODES}.get(mode, rules.GOLDEN_SKY_CODES)

    # 원하는 시간대
    pref = preferred_interval(mode, day, request.get("preferred_start"), request.get("preferred_end")) if use_preferred else None
    window_no_pref = window
    if pref:
        window = intersect(window, [pref])
        diag["preferred"] = {"start": iso(pref[0]), "end": iso(pref[1])}

    # 캘린더의 기존 일정과 겹치는 시간 제외 (F3023: 조회한 일정을 판단에 반영)
    calendar = _ok(cal_r)
    if calendar and calendar["busy"]:
        busy = [(parse(e["start"]), parse(e["end"])) for e in calendar["busy"]]
        before = minutes(window)
        window = subtract(window, busy)
        window_no_pref = subtract(window_no_pref, busy)
        if minutes(window) < before:
            names = ", ".join(f"'{e['title']}' {e['start'][11:16]}~{e['end'][11:16]}" for e in calendar["busy"][:3])
            issues.append({"code": "BUSY", "detail": f"기존 일정({names})과 겹치는 {before - minutes(window)}분을 뺐습니다."})
        diag["calendar"] = {"backend": calendar["backend"], "busy": calendar["busy"]}
    if calendar and calendar.get("same_plan"):  # 플래너가 같은 장소로 이미 잡아 둔 촬영 (충돌로 보지 않음)
        diag.setdefault("calendar", {"backend": calendar["backend"], "busy": []})["same_plan"] = [
            {"title": e["title"], "start": e["start"], "end": e["end"]} for e in calendar["same_plan"]]

    # 지나간 시간 제외
    window = subtract(window, [(datetime.min.replace(tzinfo=KST), now)])
    window_no_pref = subtract(window_no_pref, [(datetime.min.replace(tzinfo=KST), now)])

    # 날씨: 맑은 시간 / 나쁜 시간 / 예보 없는 시간
    def weather_split(win):
        if not sky:
            return [], win
        rows = sky["hourly"]
        known = hours_to_intervals([parse(r["time"]) for r in rows])
        good = hours_to_intervals([parse(r["time"]) for r in rows
                                   if r["sky_code"] in sky_codes and r["precip_type"] in rules.NO_PRECIP])
        return intersect(win, good), subtract(win, known)

    confirmed, unknown = weather_split(window)
    if sky is None and sky_r and (sky_r.get("error") or {}).get("code") == "OUT_OF_RANGE":
        issues.append({"code": "NO_FORECAST", "detail": "기상청 예보 기간(10일) 밖이라 날씨는 아직 알 수 없습니다."})
    elif sky is None:
        issues.append({"code": "DATA_MISSING", "detail": "날씨 예보를 조회하지 못해 날씨는 판단하지 않았습니다."})
    else:
        bad = minutes(window) - minutes(confirmed) - minutes(unknown)
        if bad > 0:
            hours_bad = [r for r in sky["hourly"] if (r["sky_code"] not in sky_codes or r["precip_type"] not in rules.NO_PRECIP)
                         and any(s <= parse(r["time"]) < e for s, e in window)]
            sample = ", ".join(f"{r['time'][11:16]} {r['sky']}{'' if r['precip_type'] == '없음' else '/' + str(r['precip_type'])}"
                               for r in hours_bad[:4])
            issues.append({"code": "CLOUDY", "detail": f"촬영 구간 중 {bad}분이 촬영에 맞지 않는 날씨입니다 ({sample})."})
        if minutes(unknown) > 0:
            issues.append({"code": "NO_FORECAST", "detail": f"{minutes(unknown)}분은 시간별 예보가 아직 없습니다."
                           + (" (중기예보: " + ", ".join(f"{r['date'][5:]} {r['period']} {r['sky_text']}" for r in sky['am_pm'][:4]) + ")"
                              if sky.get("am_pm") else "")})
        diag["forecast_precision"] = sky["precision"]

    # 특보
    for w in (sky or {}).get("weather_warnings", []):
        if w["status"] == "active" and w["level"] == "경보":
            issues.append({"code": "WARNING", "detail": f"{'·'.join(w['zones'])} {w['kind']}경보 발효 중"})
            confirmed, unknown = [], []
        else:
            diag.setdefault("warning_notes", []).append(
                f"{'·'.join(w['zones'])} {w['kind']} {w['level']}" + (f" ({w['period']})" if w.get("period") else ""))

    # 대기질 (오늘 촬영일 때만, 참고 이슈)
    if air and air.get("applicable"):
        diag["air"] = {k: air[k] for k in ("station", "match", "pm25", "pm25_grade", "pm10", "pm10_grade", "data_time")}
        if air.get("pm25") is not None and air["pm25"] >= rules.HAZE_PM25:
            issues.append({"code": "HAZE", "detail": f"초미세먼지 {air['pm25']}㎍/㎥({air['pm25_grade']}, {air['station']}) — "
                                                      "하늘이 뿌옇게 보일 수 있습니다."})

    # 이동
    if travel is None and travel_r is not None and (travel_r.get("error") or {}).get("code") == "NO_RESULT":
        # 길찾기가 경로를 못 찾음 = 갈 수 없는 곳 → 탈락 (Worker 변경 요청 테스트에서 발견: 전에는 그대로 추천했다)
        issues.append({"code": "NO_ROUTE", "detail": f"자동차 경로를 찾지 못했습니다 ({travel_r['error']['message']})."})
        confirmed, unknown = [], []
    elif travel is None:
        # 일시적 실패 → 도착 가능 여부를 모르므로 '추천'이 아니라 '잠정'
        issues.append({"code": "DATA_MISSING", "detail": "이동시간을 조회하지 못해 도착 가능 여부는 확인하지 못했습니다."})
        unknown, confirmed = normalize(unknown + confirmed), []
    else:
        diag["travel"] = {k: travel[k] for k in ("distance_km", "duration_min", "traffic_basis", "depart_at", "arrive_at")}
        # 사용자가 촬영지를 직접 고르고 이동 제한은 말하지 않았다면, 우리가 정한 기본 제한으로 탈락시키지 않는다
        max_travel = request.get("max_travel_min") or (None if spot_fixed else rules.DEFAULT_MAX_TRAVEL_MIN)
        if max_travel and travel["duration_min"] > max_travel:
            issues.append({"code": "TOO_FAR", "detail": f"이동 {travel['duration_min']}분 > 제한 {max_travel}분"})
            confirmed, unknown = [], []
        elif request.get("depart_time"):
            ready = parse(travel["arrive_at"]) + timedelta(minutes=rules.SETUP_BUFFER_MIN)
            before = minutes(confirmed) + minutes(unknown)
            confirmed = subtract(confirmed, [(datetime.min.replace(tzinfo=KST), ready)])
            unknown = subtract(unknown, [(datetime.min.replace(tzinfo=KST), ready)])
            if before and not confirmed and not unknown:
                issues.append({"code": "TOO_LATE", "detail": f"{travel['arrive_at'][11:16]} 도착이라 촬영 구간을 놓칩니다."})

    # 판정
    good_windows = [w for w in confirmed if minutes([w]) >= min_window]
    maybe_windows = [w for w in normalize(confirmed + unknown) if minutes([w]) >= min_window]
    if good_windows:
        verdict, chosen = "ok", longest(good_windows)
    elif maybe_windows:
        verdict, chosen = "tentative", longest(maybe_windows)
    else:
        verdict, chosen = "fail", None
        if not any(i["code"] in ("TOO_FAR", "WARNING", "TOO_LATE") for i in issues):
            # 원하는 시간대 때문에 실패했는지 확인 (시간대 축 재계획 근거)
            if pref:
                c2, u2 = weather_split(window_no_pref)
                if any(minutes([w]) >= min_window for w in normalize(c2 + u2)):
                    issues.append({"code": "PREFERRED_TIME", "detail": "원하는 시간대 밖에는 촬영 가능한 구간이 있습니다."})
            if not issues:
                issues.append({"code": "NO_WINDOW", "detail": f"연속 {min_window}분 이상인 촬영 구간이 없습니다."})

    if chosen and sky:  # 근거로 보여줄 촬영 구간의 시간별 날씨
        rows = [r for r in sky["hourly"] if chosen[0] - timedelta(hours=1) < parse(r["time"]) < chosen[1]]
        diag["weather_in_window"] = [f"{r['time'][11:16]} {r['sky']}" + (f" 강수확률 {r['pop']}%" if r.get("pop") is not None else "")
                                     for r in rows]

    latest_departure = None
    if chosen and travel and not request.get("depart_time"):
        latest = chosen[0] - timedelta(minutes=rules.SETUP_BUFFER_MIN + travel["duration_min"])
        latest_departure = iso(latest)
        if latest < now:
            verdict, chosen = "fail", None
            issues.append({"code": "TOO_LATE", "detail": f"늦어도 {latest_departure[11:16]}에는 출발해야 했습니다."})

    return {
        "spot": {k: spot.get(k) for k in ("spot_id", "name", "lat", "lon", "address")},
        "date": day.isoformat(),
        "verdict": verdict,
        "window": {"start": iso(chosen[0]), "end": iso(chosen[1]), "minutes": minutes([chosen])} if chosen else None,
        "confirmed_minutes": minutes(confirmed),
        "unknown_minutes": minutes(unknown),
        "latest_departure": latest_departure,
        "issues": issues,
        "facts": diag,
    }


def rank_key(ev: dict):
    travel = (ev["facts"].get("travel") or {}).get("duration_min", 9999)
    return (-VERDICT_RANK[ev["verdict"]], -(ev["window"] or {}).get("minutes", 0), travel)


# ── 재계획 ────────────────────────────────────────────────
def approx_illumination(day: date) -> float:
    """후보 날짜를 고르기 위한 근사 밝기(%). 실제 판정은 천문연 월령 Tool 값으로 다시 한다."""
    jd = datetime.combine(day, time(21), KST).timestamp() / 86400 + 2440587.5
    age = (jd - 2451550.1) % 29.530588853
    return (1 - math.cos(2 * math.pi * age / 29.530588853)) / 2 * 100


def choose_replan(evals: list[dict], *, mode: str, tried: dict, replan_count: int, today: date,
                  spot_fixed: bool, has_preferred: bool, banned_axes=frozenset()) -> dict | None:
    """재계획 축과 근거. 재계획하지 않으면 None. banned_axes: 로깅 Agent 가 맞지 않는다고 판정한 축."""
    if any(e["verdict"] == "ok" for e in evals) or replan_count >= rules.MAX_REPLANS:
        return None
    used_axes = set(tried.get("axes", []))
    tentative = [e for e in evals if e["verdict"] == "tentative"]
    if tentative:
        # '잠정'이라도 은하수가 달 때문에 짧게만 가능하면, 달 없는 날짜도 함께 찾아 비교해 준다
        best = max(e["window"]["minutes"] for e in tentative)
        moon_limited = all(any(i["code"] == "MOON" for i in e["issues"]) for e in tentative)
        if (mode == "milkyway" and moon_limited and best < rules.MOON_SHORT_WINDOW_MIN and "date" not in used_axes
                and "date" not in banned_axes):
            dates = pick_dates(mode, today, set(tried.get("dates", [])))
            if dates:
                return {"axis": "date", "dates": dates,
                        "reason": f"달 때문에 촬영 가능 시간이 {best}분뿐이라, 달이 어두운 {', '.join(dates)} 도 찾아봅니다."}
        return None  # 예보 미발표 구간이 남은 '잠정' 추천은 그대로 답한다

    codes = Counter(i["code"] for e in evals for i in e["issues"])

    if codes["PREFERRED_TIME"] and has_preferred and "time" not in used_axes and "time" not in banned_axes:
        return {"axis": "time", "reason": "원하는 시간대에는 조건이 맞지 않지만 다른 시간대에는 촬영할 수 있어, 시간대를 넓혀 다시 봅니다."}

    weather_like = codes["CLOUDY"] + codes["WARNING"]
    far_like = codes["TOO_FAR"] + codes["NO_ROUTE"]
    can_move = not spot_fixed and "place" not in used_axes and "place" not in banned_axes
    if (far_like or weather_like > codes["MOON"]) and can_move:
        if far_like >= weather_like:
            why = "경로를 찾을 수 없는 후보지가 있습니다" if codes["NO_ROUTE"] >= codes["TOO_FAR"] else "이동시간이 너무 깁니다"
        else:
            why = "후보지 날씨가 좋지 않습니다"
        return {"axis": "place", "reason": f"{why}. 아직 보지 않은 다른 후보지로 다시 찾습니다."}
    if far_like and all(any(i["code"] in ("TOO_FAR", "NO_ROUTE") for i in e["issues"]) for e in evals):
        return None  # 모든 후보가 거리 때문에 탈락했고 장소를 바꿀 수 없으면, 날짜를 바꿔도 소용없다

    if "date" in banned_axes:
        return None
    dates = pick_dates(mode, today, set(tried.get("dates", [])))
    if not dates:
        return None
    if codes["TIDE"]:
        why = "그날은 낮 시간에 간조가 없습니다"
    elif codes["MOON"] and mode == "milkyway":
        why = "달이 밤 대부분 떠 있어 은하수 촬영이 어렵습니다"
    elif weather_like:
        why = "그날 날씨가 맞지 않습니다"
    else:
        why = "그날은 조건을 만족하는 시간이 없습니다"
    return {"axis": "date", "reason": f"{why}. 날짜를 바꿔 {', '.join(dates)} 을(를) 다시 봅니다.", "dates": dates}


def pick_dates(mode: str, today: date, tried: set[str], count: int = 2) -> list[str]:
    """아직 보지 않은 날짜 중 후보.

    - 은하수: 30일 안에서 달이 어두운 날 우선. 기상청 예보는 10일까지라, 그 뒤 날짜는 날씨 없이 '잠정'으로 평가된다.
      (11/18 기준 10일 안은 보름 전후라 내내 밝다 → 다음 그믐을 찾으려면 범위를 넓혀야 한다)
    - 일출·일몰: 예보 가능한 10일 안에서 가까운 날 우선.
    """
    horizon = 30 if mode == "milkyway" else 10
    pool = [today + timedelta(days=i) for i in range(0, horizon + 1)]
    pool = [d for d in pool if d.isoformat() not in tried]
    if mode == "milkyway":
        pool.sort(key=lambda d: (round(approx_illumination(d) / 10), d))  # 밝기 10% 단위로 묶고 가까운 날 우선
    return [d.isoformat() for d in pool[:count]]
