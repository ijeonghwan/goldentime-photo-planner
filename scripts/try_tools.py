"""구현된 Tool 을 실제 API 로 호출해 응답을 눈으로 확인한다.

사용법:
  python scripts/try_tools.py                      # 안반데기, 오늘 밤
  python scripts/try_tools.py 2026-11-21           # 날짜 지정
  python scripts/try_tools.py 2026-11-21 37.5 127  # 날짜 + 위경도
"""
from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.stdout.reconfigure(encoding="utf-8")

from app.config import KST  # noqa: E402
from app.tools import ToolContext, get_moon_phase, get_sky_forecast, get_sun_moon_times, use_context  # noqa: E402


def show(title: str, result: dict) -> None:
    print(f"\n━━ {title} ━━ ok={result['ok']} {result['meta']['elapsed_ms']}ms cache_hit={result['meta']['cache_hit']}")
    print(json.dumps(result.get("data") or result.get("error"), ensure_ascii=False, indent=1)[:2500])
    for w in result.get("warnings", []):
        print(f"  ⚠ {w}")


def main(argv: list[str]) -> None:
    day = argv[0] if argv else datetime.now(KST).date().isoformat()
    lat, lon = (float(argv[1]), float(argv[2])) if len(argv) >= 3 else (37.6262, 128.7393)
    events: list[dict] = []
    with use_context(ToolContext(session_id="try", emit=events.append)):
        sun = get_sun_moon_times(lat=lat, lon=lon, date=day)
        show("get_sun_moon_times", sun)
        show("get_moon_phase", get_moon_phase(date=day))
        night = (sun.get("data") or {}).get("dark_night") or {}
        window = {"start": night["start"], "end": night["end"]} if night.get("start") and night.get("end") else {}
        show("get_sky_forecast (천문박명 사이)" if window else "get_sky_forecast (하루)",
             get_sky_forecast(lat=lat, lon=lon, date=day, **window))
    print(f"\n이벤트 {len(events)}개 발행: " + ", ".join(f"{e['type']}:{e['tool']}" for e in events))


if __name__ == "__main__":
    main(sys.argv[1:])
