"""행정구역 → 기상청 구역 매핑, 기상특보 문장 해석.

특보 응답(getPwnStatus)의 실제 형태 (2026-11-18 관측):
  t6 (발효 중): "o 한파주의보 : 강원도(태백, 삼척산지, ...), 경상북도(청송, ...)\\r\\no 풍랑주의보 : ..."
  t7 (예비특보): "(1) 강풍 예비특보\\r\\no 11월 18일 오후(12시~18시) : 강원도(..., 강릉산지, ...), 제주도(서귀포시남부 제외), ..."
"""
from __future__ import annotations

import re

# ── 시도 이름 정규화 ───────────────────────────────────────
_SIDO_PREFIXES = [
    ("강원", "강원"), ("전북", "전북"), ("전라북", "전북"), ("전남", "전남"), ("전라남", "전남"),
    ("경북", "경북"), ("경상북", "경북"), ("경남", "경남"), ("경상남", "경남"),
    ("충북", "충북"), ("충청북", "충북"), ("충남", "충남"), ("충청남", "충남"),
    ("제주", "제주"), ("경기", "경기"), ("서울", "서울"), ("인천", "인천"), ("부산", "부산"),
    ("대구", "대구"), ("광주", "광주"), ("대전", "대전"), ("울산", "울산"), ("세종", "세종"),
]


def normalize_sido(name: str) -> str | None:
    """'강원특별자치도' / '강원도' → '강원'. 시도가 아닌 이름('서해5도', '울릉도.독도')은 None."""
    name = name.strip()
    for prefix, key in _SIDO_PREFIXES:
        if name.startswith(prefix):
            return key
    return None


def sigungu_short(name: str) -> str:
    """'강릉시' → '강릉', '평창군' → '평창', '창원시 의창구' → '창원'."""
    first = name.strip().split()[0] if name.strip() else ""
    return first[:-1] if len(first) > 2 and first[-1] in "시군구" else first


# ── 중기육상예보 구역 ──────────────────────────────────────
_MID_LAND_REG = {
    "서울": "11B00000", "인천": "11B00000", "경기": "11B00000",
    "충북": "11C10000", "대전": "11C20000", "세종": "11C20000", "충남": "11C20000",
    "전북": "11F10000", "광주": "11F20000", "전남": "11F20000",
    "대구": "11H10000", "경북": "11H10000", "부산": "11H20000", "울산": "11H20000", "경남": "11H20000",
    "제주": "11G00000",
}
_GANGWON_YEONGDONG = ("강릉", "동해", "삼척", "속초", "고성", "양양", "태백")


def mid_land_reg_id(sido: str, sigungu: str) -> str | None:
    key = normalize_sido(sido)
    if key == "강원":
        return "11D20000" if sigungu_short(sigungu) in _GANGWON_YEONGDONG else "11D10000"
    return _MID_LAND_REG.get(key or "")


# ── 기상특보 해석 ─────────────────────────────────────────
def _split_top(text: str, sep: str = ",") -> list[str]:
    """괄호 안의 구분자는 무시하고 나눈다. '보령(도서제외), 군산(옥도면 제외)' 같은 중첩 대응."""
    parts, depth, buf = [], 0, []
    for ch in text:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == sep and depth == 0:
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    if "".join(buf).strip():
        parts.append("".join(buf).strip())
    return [p for p in parts if p]


def _parse_areas(text: str) -> list[dict]:
    areas = []
    for item in _split_top(text):
        m = re.match(r"^([^()]+?)\s*\((.*)\)$", item)
        if m:
            areas.append({"region": m.group(1).strip(), "zones": _split_top(m.group(2))})
        else:
            areas.append({"region": item.strip(), "zones": []})
    return areas


def _lines(text: str | None) -> list[str]:
    return [ln.strip() for ln in str(text or "").replace("\r", "").split("\n") if ln.strip()]


def parse_warnings(t6: str | None, t7: str | None) -> list[dict]:
    """특보 현황 문장을 [{kind, level, status, period, areas:[{region, zones}]}] 로 분해한다."""
    out: list[dict] = []
    for line in _lines(t6):
        m = re.match(r"^o\s*(.+?)\s*:\s*(.+)$", line)
        if not m:
            continue
        title = m.group(1).replace(" ", "")
        level = next((lv for lv in ("경보", "주의보") if title.endswith(lv)), "")
        kind = title[: -len(level)] if level else title
        out.append({"kind": kind, "level": level or "특보", "status": "active", "period": None,
                    "areas": _parse_areas(m.group(2))})

    kind = None
    for line in _lines(t7):
        header = re.match(r"^\(\d+\)\s*(.+?)\s*예비특보", line)
        if header:
            kind = header.group(1).strip()
            continue
        m = re.match(r"^o\s*(.+?)\s+:\s*(.+)$", line)
        if m and kind:
            out.append({"kind": kind, "level": "예비특보", "status": "preliminary",
                        "period": m.group(1).strip(), "areas": _parse_areas(m.group(2))})
    return out


def _strip_parens(text: str) -> str:
    return re.sub(r"\(.*?\)", "", text).strip()


def match_warnings(parsed: list[dict], sido: str, sigungu: str) -> list[dict]:
    """촬영지 시군구에 해당하는 특보만 고른다.

    - 시도가 같은 구역 목록에서 시군구 이름으로 시작하는 구역을 찾는다 ('강릉' → '강릉산지').
    - 산지/평지는 좌표만으로 구분할 수 없으므로 둘 다 포함한다 (보수적 판단).
    - 구역 목록이 '… 제외' 뿐이면 시도 전체 특보로 보고, 제외 문장은 그대로 붙여 보여준다.
    - 시도 이름만으로는 매칭하지 않는다 (강원 전체를 잡아 버리므로).
    - 해상 구역(…앞바다, …먼바다)은 육상 촬영지와 매칭하지 않는다. 바다갈라짐 모드의 해상 특보는 별도 과제.
    """
    sido_key, short = normalize_sido(sido), sigungu_short(sigungu)
    if not short:
        return []
    result = []
    for w in parsed:
        zones: list[str] = []
        for area in w["areas"]:
            if "바다" in area["region"]:  # '제주도남쪽바깥먼바다' 같은 해상 구역은 '제주'로 시작해도 육상이 아니다
                continue
            region_key = normalize_sido(area["region"])
            if region_key is None:  # '울릉도.독도' 처럼 시도 없이 나오는 구역
                if area["region"].startswith(short):
                    zones.append(area["region"])
                continue
            if region_key != sido_key:
                continue
            cleaned = [_strip_parens(z) for z in area["zones"]]
            includes = [z for z in cleaned if not z.endswith("제외")]
            excludes = " ".join(z for z in cleaned if z.endswith("제외"))
            if not includes:
                # '서귀포시남부 제외' 처럼 시군구 일부만 빠지는 경우가 있어, 제외 문장이 있어도 포함하고 그대로 보여준다
                zones.append(area["region"] + " 전역" + (f"({excludes})" if excludes else ""))
            else:
                zones.extend(z for z in includes if z.startswith(short))
        if zones:
            result.append({"kind": w["kind"], "level": w["level"], "status": w["status"],
                           "period": w["period"], "zones": zones, "match_basis": "sigungu"})
    return result
