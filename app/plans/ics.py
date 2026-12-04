"""계획 → iCalendar(RFC 5545) 텍스트. 외부 라이브러리 없이 필요한 필드만 쓴다."""
from __future__ import annotations

from datetime import datetime, timezone

MODE_LABEL = {"milkyway": "은하수·별", "sunset": "일몰", "sunrise": "일출", "sea_parting": "바다갈라짐"}
ALARM_MIN = 60  # 시작 1시간 전 알림


def _escape(text: str) -> str:
    return (text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
            .replace("\r\n", "\\n").replace("\n", "\\n"))


def _utc(iso: str) -> str:
    return datetime.fromisoformat(iso).astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _fold(line: str) -> str:
    """75 바이트마다 줄을 접는다 (한글이 잘리지 않도록 글자 단위로)."""
    out, cur = [], ""
    for ch in line:
        if len((cur + ch).encode("utf-8")) > (75 if not out else 74):
            out.append(cur)
            cur = ""
        cur += ch
    out.append(cur)
    return "\r\n ".join(out)


def plan_to_ics(plan: dict, now: datetime | None = None) -> str:
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    desc = [plan.get("summary") or ""]
    if plan.get("reasons"):
        desc += ["", "근거:"] + [f"- {r}" for r in plan["reasons"]]
    desc.append("\n골든타임 촬영 플래너에서 만든 계획")
    lines = [
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//golden-time//planner//KO", "CALSCALE:GREGORIAN", "METHOD:PUBLISH",
        "BEGIN:VEVENT",
        f"UID:{plan['plan_id']}@golden-time",
        f"DTSTAMP:{stamp}",
        f"DTSTART:{_utc(plan['start'])}",
        f"DTEND:{_utc(plan['end'])}",
        f"SUMMARY:{_escape('📷 ' + plan['title'])}",
        f"DESCRIPTION:{_escape(chr(10).join(desc).strip())}",
    ]
    spot = plan.get("spot")
    if spot:
        lines += [f"LOCATION:{_escape(spot['name'])}", f"GEO:{spot['lat']:.6f};{spot['lon']:.6f}"]
    if plan.get("mode") in MODE_LABEL:
        lines.append(f"CATEGORIES:{_escape(MODE_LABEL[plan['mode']])}")
    lines += ["BEGIN:VALARM", "ACTION:DISPLAY", f"DESCRIPTION:{_escape(plan['title'])} 1시간 전",
              f"TRIGGER:-PT{ALARM_MIN}M", "END:VALARM", "END:VEVENT", "END:VCALENDAR"]
    return "\r\n".join(_fold(l) for l in lines) + "\r\n"
