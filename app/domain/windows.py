"""시간 구간 연산. 구간은 [start, end) 반열린 구간, datetime 은 KST aware."""
from __future__ import annotations

from datetime import datetime, timedelta

Interval = tuple[datetime, datetime]


def parse(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def normalize(intervals: list[Interval]) -> list[Interval]:
    """정렬하고 겹치거나 맞닿은 구간을 합친다. 길이 0 이하는 버린다."""
    out: list[Interval] = []
    for start, end in sorted(i for i in intervals if i[1] > i[0]):
        if out and start <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], end))
        else:
            out.append((start, end))
    return out


def intersect(a: list[Interval], b: list[Interval]) -> list[Interval]:
    out = []
    for s1, e1 in normalize(a):
        for s2, e2 in normalize(b):
            s, e = max(s1, s2), min(e1, e2)
            if e > s:
                out.append((s, e))
    return normalize(out)


def subtract(a: list[Interval], b: list[Interval]) -> list[Interval]:
    out = normalize(a)
    for bs, be in normalize(b):
        nxt = []
        for s, e in out:
            if be <= s or bs >= e:
                nxt.append((s, e))
                continue
            if bs > s:
                nxt.append((s, bs))
            if be < e:
                nxt.append((be, e))
        out = nxt
    return normalize(out)


def minutes(intervals: list[Interval]) -> int:
    return round(sum((e - s).total_seconds() for s, e in intervals) / 60)


def hours_to_intervals(hours: list[datetime]) -> list[Interval]:
    """예보 시각(정시) 목록 → 각 시각부터 1시간짜리 구간의 합."""
    return normalize([(h, h + timedelta(hours=1)) for h in hours])


def longest(intervals: list[Interval]) -> Interval | None:
    return max(intervals, key=lambda i: i[1] - i[0], default=None)
