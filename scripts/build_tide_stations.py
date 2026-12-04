"""조석 예보지점 표(data/tide_stations.json)를 만든다.

- 지점 코드·이름: 국립해양조사원 '오픈API 활용가이드_조석예보(고, 저조)' 1.1.2 코드 정보 (PDF)
- 좌표: 가이드에 없으므로 코드마다 API 를 한 번 호출해 응답의 lat·lot 을 쓴다 (짐작하지 않음)
- IE_ (해양과학기지, 먼바다) 는 촬영지와 무관하므로 제외

사용법: python scripts/build_tide_stations.py "<활용가이드 PDF 경로>"
        (PDF 읽기에 pypdf 가 필요하다: 개발용 도구이며 서비스 의존성에는 넣지 않는다)
"""
from __future__ import annotations

import json
import re
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.stdout.reconfigure(encoding="utf-8")

from app.clients.datagokr import fetch_items  # noqa: E402
from app.config import KST  # noqa: E402
from app.core import ToolError  # noqa: E402

URL = "https://apis.data.go.kr/1192136/tideFcstHghLw/GetTideFcstHghLwApiService"


def codes_from_pdf(path: Path) -> list[tuple[str, str]]:
    from pypdf import PdfReader

    text = "\n".join(p.extract_text() or "" for p in PdfReader(str(path)).pages)
    found = re.findall(r"\b((?:DT|SO)_\d{4})\s+([^\sA-Z][^\s]*)", text)
    seen, out = set(), []
    for code, name in found:
        if code not in seen:
            seen.add(code)
            out.append((code, name))
    return out


def main(argv: list[str]) -> None:
    pdf = Path(argv[0]) if argv else ROOT / "오픈API 활용가이드_조석예보(고, 저조)_261106.pdf"
    codes = codes_from_pdf(pdf)
    print(f"가이드에서 지점 {len(codes)}개 (DT/SO)")
    today = datetime.now(KST).strftime("%Y%m%d")
    stations, failed = [], []
    for i, (code, name) in enumerate(codes, 1):
        try:
            items = fetch_items(URL, {"obsCode": code, "reqDate": today, "type": "json", "numOfRows": 10},
                                source="조석예보")
        except ToolError as e:
            failed.append((code, name, e.code.value))
            continue
        if not items:
            failed.append((code, name, "NO_DATA"))
            continue
        it = items[0]
        stations.append({"code": code, "name": name, "api_name": it.get("obsvtrNm"),
                         "lat": float(it["lat"]), "lon": float(it["lot"])})
        if i % 25 == 0:
            print(f"  {i}/{len(codes)}")
    out = ROOT / "data" / "tide_stations.json"
    out.write_text(json.dumps({
        "_note": "코드·이름: 국립해양조사원 오픈API 활용가이드 조석예보(고, 저조) 1.1.2. 좌표: 같은 API 응답(lat, lot). "
                 "scripts/build_tide_stations.py 로 생성.",
        "generated": today, "stations": stations}, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"저장: {out} ({len(stations)}곳)")
    for code, name, why in failed:
        print(f"  제외 {code} {name}: {why}")


if __name__ == "__main__":
    main(sys.argv[1:])
