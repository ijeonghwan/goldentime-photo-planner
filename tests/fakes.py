"""외부 API 를 실제 응답 파일(tests/fixtures)로 대신하는 가짜 requests.get."""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime
from pathlib import Path
from unittest import mock

import requests

from app.config import KST

FIXTURES = Path(__file__).parent / "fixtures"
NOW = datetime(2026, 11, 18, 13, 33, tzinfo=KST)  # 응답을 저장한 시각
SPOT = {"lat": 37.6262, "lon": 128.7393}           # 안반데기 (강릉시 왕산면)
# 테스트는 실제 Google 캘린더에 절대 닿지 않는다: 로컬 캘린더 + 임시 파일 (Google 시험은 가짜 API 로 따로)
_CAL_DIR = tempfile.mkdtemp(prefix="gt_test_cal_")
FAKE_KEYS = {"DATA_GO_KR_KEY": "test-datagokr-key+/=", "KAKAO_REST_KEY": "test-kakao-key",
             "CALENDAR_BACKEND": "local", "LOCAL_CALENDAR_DB": os.path.join(_CAL_DIR, "calendar.db"),
             "OPENAI_API_KEY": ""}  # 실제 LLM 도 절대 부르지 않는다 (Worker·Planner LLM 은 가짜를 넣어 시험)

NO_DATA = {"response": {"header": {"resultCode": "03", "resultMsg": "NO_DATA"}}}
AUTH_ERROR_XML = ("<OpenAPI_ServiceResponse><cmmMsgHeader><errMsg>SERVICE ERROR</errMsg>"
                  "<returnAuthMsg>SERVICE_KEY_IS_NOT_REGISTERED_ERROR</returnAuthMsg>"
                  "<returnReasonCode>30</returnReasonCode></cmmMsgHeader></OpenAPI_ServiceResponse>")


def load(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


class FakeResponse:
    def __init__(self, body=None, status: int = 200, text: str | None = None):
        self.status_code = status
        self._body = body
        self.text = text if text is not None else json.dumps(body, ensure_ascii=False)

    def json(self):
        if self._body is None:
            raise ValueError("not json")
        return self._body


KAKAO_EMPTY = {"documents": [], "meta": {"is_end": True, "pageable_count": 0, "total_count": 0}}


def default_route(url: str, params: dict):
    if "search/keyword" in url:
        name = {"안반데기": "kakao_keyword_anbandegi", "중앙시장": "kakao_keyword_jungang",
                "서울시청": "kakao_keyword_seoul_cityhall", "서울역": "kakao_keyword_seoul_station",
                "안반대기": "kakao_keyword_anbandaegi_typo"}.get(params.get("query"))
        return FakeResponse(load(name) if name else KAKAO_EMPTY)
    if "search/address" in url:
        return FakeResponse(load("kakao_address_daegi") if params.get("query") == "강원 강릉시 왕산면 대기리"
                            else KAKAO_EMPTY)
    if "future/directions" in url:
        return FakeResponse(load("kakao_future_directions"))
    if "v1/directions" in url:
        return FakeResponse(load("kakao_directions"))
    if "tideFcstHghLw" in url:
        name = f"tide_{params.get('obsCode')}_{params.get('reqDate')}"
        return FakeResponse(load(name) if (FIXTURES / f"{name}.json").exists()
                            else {"header": {"resultCode": "03", "resultMsg": "NO_DATA"}})
    if "getMsrstnList" in url:  # 측정소정보 실제 응답 (강원 40곳, 2026-11-19)
        return FakeResponse(load("airkorea_stations_gangwon"))
    if "getLCRiseSetInfo" in url:
        name = f"kasi_riseset_{params['locdate']}"
        return FakeResponse(load(name)) if (FIXTURES / f"{name}.json").exists() else FakeResponse(NO_DATA)
    for key, name in (("getLunPhInfo", "kasi_moonphase"), ("getVilageFcst", "kma_forecast"),
                      ("getUltraSrtFcst", "kma_ultra"), ("getMidLandFcst", "kma_mid"),
                      ("getPwnStatus", "kma_warning"), ("coord2regioncode", "kakao_region"),
                      ("getCtprvnRltmMesureDnsty", "airkorea_gangwon")):
        if key in url:
            return FakeResponse(load(name))
    raise AssertionError(f"예상하지 못한 호출: {url}")


class FakeHttp:
    """overrides: {URL 일부: FakeResponse | Exception | callable(params)}"""

    def __init__(self, overrides: dict | None = None):
        self.overrides = overrides or {}
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, url, params=None, headers=None, timeout=None):
        params = dict(params or {})
        self.calls.append((url, params))
        for part, value in self.overrides.items():
            if part in url:
                if isinstance(value, Exception):
                    raise value
                return value(params) if callable(value) else value
        return default_route(url, params)

    def count(self, part: str) -> int:
        return sum(1 for url, _ in self.calls if part in url)

    def patch(self):
        return mock.patch("app.clients.http.requests.get", self)


TIMEOUT_ERROR = requests.Timeout("read timed out")


def offline_graph(analyzer, writer, *, repairer=None, planner_llm=None, checkpointer=None):
    """테스트용 그래프: Worker·Planner LLM 은 기본으로 끄고, 그 기능을 시험할 때만 가짜를 넣는다."""
    from app.agent.graph import build_graph

    return build_graph(analyzer, writer, checkpointer=checkpointer, repairer=repairer, planner_llm=planner_llm)
