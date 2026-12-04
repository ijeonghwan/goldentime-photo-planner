"""시간 변환. 모든 출력 시각은 KST 오프셋을 붙인 ISO 8601 (docs/tool_spec.md §1.3)."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta

from app.config import KST


def parse_hhmm(day: date, value) -> datetime | None:
    """천문연의 'HHMM' → datetime. '----'(그날 해당 현상 없음)이나 빈 값은 None."""
    text = str(value or "").strip()
    if len(text) < 4 or not text[:4].isdigit():
        return None
    hour, minute = int(text[:2]), int(text[2:4])
    if hour == 24:  # 24:00 표기 방어
        return datetime.combine(day + timedelta(days=1), time(0, minute), KST)
    return datetime.combine(day, time(hour, minute), KST)


def parse_ymd_hm(ymd: str, hm: str) -> datetime:
    """기상청 'yyyyMMdd' + 'HHmm' → datetime."""
    return datetime.strptime(f"{ymd}{hm}", "%Y%m%d%H%M").replace(tzinfo=KST)


def iso(dt: datetime | None) -> str | None:
    return dt.astimezone(KST).isoformat(timespec="minutes") if dt else None


def floor_hour(dt: datetime) -> datetime:
    return dt.replace(minute=0, second=0, microsecond=0)


def hourly_range(start: datetime, end: datetime) -> list[datetime]:
    """start 가 속한 정시부터 end 이하의 정시까지."""
    out, cur = [], floor_hour(start)
    while cur <= end:
        out.append(cur)
        cur += timedelta(hours=1)
    return out
