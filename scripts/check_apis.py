"""
외부 API 호출 확인 스크립트 (기획 검증 2.7 - 도메인 조건 확인 / 도구 연결 확인)

사용법:
    python scripts/check_apis.py              # 전체 점검
    python scripts/check_apis.py kakao kma    # 일부만 점검
    python scripts/check_apis.py --list       # 점검 항목 목록

각 API를 실제로 한 번씩 호출하고,
  - 성공/실패 여부와 핵심 값 요약을 출력하고
  - 원본 응답을 scripts/out/<이름>.json 에 저장합니다. (Tool 출력 구조 대조용)
'결과 없음' 같은 실패 케이스도 일부 호출해서 실패 코드 설계에 쓸 실제 응답을 남깁니다.
"""

from __future__ import annotations

import json
import math
import os
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl

import requests
from dotenv import load_dotenv

# Windows 콘솔에서 한글 깨짐 방지
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = Path(__file__).resolve().parent / "out"
load_dotenv(ROOT / ".env")

KST = timezone(timedelta(hours=9))
TIMEOUT = 10

# 테스트 지점: 강릉 안반데기 (대표 은하수 촬영지) / 출발지: 서울시청
SPOT = {"name": "안반데기", "lat": 37.6262, "lon": 128.7393, "sido": "강원"}
ORIGIN = {"name": "서울시청", "lat": 37.5665, "lon": 126.9780}


# ─────────────────────────────────────────────────────────
# 공통 유틸
# ─────────────────────────────────────────────────────────
class CheckError(Exception):
    """점검 실패. message 는 화면에 그대로 출력되므로 키를 담지 않는다."""


def env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise CheckError(f"환경변수 {name} 가 비어 있습니다 (.env 확인)")
    return value


def mask(text: str) -> str:
    """오류 메시지에 키가 섞여 나오지 않도록 가린다. (NF3002)"""
    for name in ("DATA_GO_KR_KEY", "KAKAO_REST_KEY", "OPENAI_API_KEY"):
        key = os.getenv(name, "").strip()
        if key:
            text = text.replace(key, "***")
            text = text.replace(requests.utils.quote(key, safe=""), "***")
    return text


def save(name: str, payload) -> None:
    OUT_DIR.mkdir(exist_ok=True)
    path = OUT_DIR / f"{name}.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def xml_to_obj(elem: ET.Element):
    children = list(elem)
    if not children:
        return (elem.text or "").strip()
    result: dict = {}
    for child in children:
        value = xml_to_obj(child)
        if child.tag in result:
            if not isinstance(result[child.tag], list):
                result[child.tag] = [result[child.tag]]
            result[child.tag].append(value)
        else:
            result[child.tag] = value
    return result


def http_get(url: str, *, params=None, headers=None):
    """GET 후 JSON 또는 XML 을 dict 로 바꿔 돌려준다."""
    try:
        resp = requests.get(url, params=params, headers=headers, timeout=TIMEOUT)
    except requests.RequestException as e:
        raise CheckError(f"네트워크 오류: {mask(type(e).__name__ + ': ' + str(e))[:200]}")

    text = resp.text.strip()
    body = None
    try:
        body = resp.json()
    except ValueError:
        if text.startswith("<"):
            try:
                root = ET.fromstring(text)
                body = {root.tag: xml_to_obj(root)}
            except ET.ParseError:
                pass
    if body is None:
        raise CheckError(f"HTTP {resp.status_code}, 해석할 수 없는 응답: {mask(text[:150])}")
    if resp.status_code >= 400:
        raise CheckError(f"HTTP {resp.status_code}: {mask(json.dumps(body, ensure_ascii=False)[:200])}")
    return body


def data_go_kr_items(body: dict, name: str) -> list[dict]:
    """공공데이터포털 공통 응답(response.header/body.items.item)을 풀어 item 목록을 반환."""
    # 인증 실패 등은 OpenAPI_ServiceResponse 형태로 온다
    if "OpenAPI_ServiceResponse" in body:
        hdr = body["OpenAPI_ServiceResponse"].get("cmmMsgHeader", {})
        raise CheckError(f"인증/서비스 오류: {hdr.get('returnAuthMsg') or hdr.get('errMsg')} "
                         f"(코드 {hdr.get('returnReasonCode')}) - 활용신청 여부와 Decoding 키 확인")
    response = body.get("response", body)
    header = response.get("header", {})
    code = str(header.get("resultCode", ""))
    if code == "03":  # NO_DATA: 기상청은 결과가 없으면 오류 코드로 답한다 (예: 발효 중인 특보 없음)
        save(name, body)
        return []
    if code not in ("00", "0", "000", "INFO-000", ""):
        raise CheckError(f"resultCode={code} {header.get('resultMsg')}")
    items = (response.get("body") or {}).get("items") or {}
    if isinstance(items, dict):
        items = items.get("item", [])
    if isinstance(items, dict):
        items = [items]
    save(name, body)
    return items or []


def latlon_to_grid(lat: float, lon: float) -> tuple[int, int]:
    """위경도 → 기상청 격자(nx, ny). 기상청 공식 LCC 변환식."""
    RE, GRID, SLAT1, SLAT2, OLON, OLAT, XO, YO = 6371.00877, 5.0, 30.0, 60.0, 126.0, 38.0, 43, 136
    D = math.pi / 180.0
    re = RE / GRID
    slat1, slat2, olon, olat = SLAT1 * D, SLAT2 * D, OLON * D, OLAT * D
    sn = math.log(math.cos(slat1) / math.cos(slat2)) / math.log(
        math.tan(math.pi * 0.25 + slat2 * 0.5) / math.tan(math.pi * 0.25 + slat1 * 0.5))
    sf = math.tan(math.pi * 0.25 + slat1 * 0.5) ** sn * math.cos(slat1) / sn
    ro = re * sf / math.tan(math.pi * 0.25 + olat * 0.5) ** sn
    ra = re * sf / math.tan(math.pi * 0.25 + lat * D * 0.5) ** sn
    theta = lon * D - olon
    theta = (theta + math.pi) % (2 * math.pi) - math.pi
    theta *= sn
    return int(ra * math.sin(theta) + XO + 0.5), int(ro - ra * math.cos(theta) + YO + 0.5)


# 중기육상예보 구역 코드 (시도 이름 → regId). 강원은 영동/영서를 시군으로 나눈다.
MID_LAND_REG = {
    "서울": "11B00000", "인천": "11B00000", "경기": "11B00000",
    "충북": "11C10000", "대전": "11C20000", "세종": "11C20000", "충남": "11C20000",
    "전북": "11F10000", "광주": "11F20000", "전남": "11F20000",
    "대구": "11H10000", "경북": "11H10000", "부산": "11H20000", "울산": "11H20000", "경남": "11H20000",
    "제주": "11G00000",
}
GANGWON_YEONGDONG = ("강릉", "동해", "삼척", "속초", "고성", "양양", "태백")


def mid_land_reg_id(sido: str, sigungu: str) -> str | None:
    if sido.startswith("강원"):
        return "11D20000" if sigungu.startswith(GANGWON_YEONGDONG) else "11D10000"
    for prefix, reg in MID_LAND_REG.items():
        if sido.startswith(prefix):
            return reg
    # '전북특별자치도', '충청북도' 같은 정식 명칭 대응
    alias = {"충청북": "충북", "충청남": "충남", "전라북": "전북", "전북특별": "전북", "전라남": "전남",
             "경상북": "경북", "경상남": "경남"}
    for k, v in alias.items():
        if sido.startswith(k):
            return MID_LAND_REG[v]
    return None


def kma_base_datetime(now: datetime) -> tuple[str, str]:
    """단기예보 발표시각(02,05,...,23시, 발표 10분 후 제공) 중 가장 최근 것."""
    t = now - timedelta(minutes=15)
    for hour in (23, 20, 17, 14, 11, 8, 5, 2):
        if t.hour >= hour:
            return t.strftime("%Y%m%d"), f"{hour:02d}00"
    return (t - timedelta(days=1)).strftime("%Y%m%d"), "2300"


# ─────────────────────────────────────────────────────────
# 점검 항목
# ─────────────────────────────────────────────────────────
def check_kakao_local() -> str:
    """F3002 후보 검색: 카카오 로컬 키워드 검색"""
    headers = {"Authorization": f"KakaoAK {env('KAKAO_REST_KEY')}"}
    url = "https://dapi.kakao.com/v2/local/search/keyword.json"
    body = http_get(url, headers=headers, params={"query": "천문대", "x": SPOT["lon"], "y": SPOT["lat"],
                                                   "radius": 20000, "sort": "distance", "size": 5})
    if "errorType" in body or "code" in body and body.get("code", 0) < 0:
        raise CheckError(f"카카오 오류: {body.get('message') or body.get('msg')}")
    save("kakao_local", body)
    docs = body.get("documents", [])

    # 결과 없음 케이스 (실패 코드 NO_RESULT 설계용)
    empty = http_get(url, headers=headers, params={"query": "존재하지않는장소qzx987"})
    save("kakao_local_empty", empty)

    names = ", ".join(f"{d['place_name']}({int(d['distance'])/1000:.1f}km)" for d in docs[:3]) or "없음"
    return f"{SPOT['name']} 20km 내 천문대 {len(docs)}건: {names} | 결과없음 케이스 documents={len(empty.get('documents', []))}"


def check_kasi_riseset() -> str:
    """F3003 상세: 천문연 출몰시각 (일출·일몰·천문박명·월출·월몰)"""
    today = datetime.now(KST).strftime("%Y%m%d")
    body = http_get("http://apis.data.go.kr/B090041/openapi/service/RiseSetInfoService/getLCRiseSetInfo",
                    params={"serviceKey": env("DATA_GO_KR_KEY"), "locdate": today,
                            "longitude": SPOT["lon"], "latitude": SPOT["lat"], "dnYn": "Y"})
    items = data_go_kr_items(body, "kasi_riseset")
    if not items:
        raise CheckError("응답은 왔지만 item 이 비어 있음")
    it = items[0]
    f = lambda k: (str(it.get(k, "")).strip() or "-")
    return (f"{today} 일몰 {f('sunset')} / 천문박명 끝 {f('aste')} / 천문박명 시작 {f('astm')} "
            f"/ 월출 {f('moonrise')} / 월몰 {f('moonset')}")


def check_kasi_moonphase() -> str:
    """F3003 상세: 천문연 월령"""
    now = datetime.now(KST)
    body = http_get("http://apis.data.go.kr/B090041/openapi/service/LunPhInfoService/getLunPhInfo",
                    params={"serviceKey": env("DATA_GO_KR_KEY"), "solYear": now.strftime("%Y"),
                            "solMonth": now.strftime("%m"), "solDay": now.strftime("%d")})
    items = data_go_kr_items(body, "kasi_moonphase")
    if not items:
        raise CheckError("응답은 왔지만 item 이 비어 있음")
    age = items[0].get("lunAge", "-")
    return f"{now:%Y-%m-%d} 월령 {age} (0≈삭/그믐, 15≈보름)"


def check_kma_forecast() -> str:
    """F3004 보조: 기상청 단기예보 (구름 SKY, 강수확률 POP)"""
    nx, ny = latlon_to_grid(SPOT["lat"], SPOT["lon"])
    base_date, base_time = kma_base_datetime(datetime.now(KST))
    body = http_get("http://apis.data.go.kr/1360000/VilageFcstInfoService_2.0/getVilageFcst",
                    params={"serviceKey": env("DATA_GO_KR_KEY"), "pageNo": 1, "numOfRows": 1000,
                            "dataType": "JSON", "base_date": base_date, "base_time": base_time,
                            "nx": nx, "ny": ny})
    items = data_go_kr_items(body, "kma_forecast")
    if not items:
        raise CheckError("예보 item 이 비어 있음")
    sky_map = {"1": "맑음", "3": "구름많음", "4": "흐림"}
    night = [i for i in items if i["category"] == "SKY" and i["fcstTime"] in ("2100", "0000", "0300")][:3]
    pops = [int(i["fcstValue"]) for i in items if i["category"] == "POP"]
    last = max(i["fcstDate"] for i in items)
    sky = ", ".join(f"{i['fcstDate'][4:]} {i['fcstTime'][:2]}시 {sky_map.get(i['fcstValue'], i['fcstValue'])}"
                    for i in night)
    return (f"격자({nx},{ny}) 발표 {base_date} {base_time} | {sky} | 최대 강수확률 {max(pops)}% "
            f"| 예보 마지막 날짜 {last} (이후는 확인 불가)")


def check_kma_ultra() -> str:
    """초단기예보: 6시간 이내, 매시 30분 발표(45분 이후 제공)"""
    nx, ny = latlon_to_grid(SPOT["lat"], SPOT["lon"])
    t = datetime.now(KST) - timedelta(minutes=45)
    body = http_get("http://apis.data.go.kr/1360000/VilageFcstInfoService_2.0/getUltraSrtFcst",
                    params={"serviceKey": env("DATA_GO_KR_KEY"), "pageNo": 1, "numOfRows": 100,
                            "dataType": "JSON", "base_date": t.strftime("%Y%m%d"),
                            "base_time": t.strftime("%H") + "30", "nx": nx, "ny": ny})
    items = data_go_kr_items(body, "kma_ultra")
    if not items:
        raise CheckError("초단기예보 item 이 비어 있음")
    sky_map = {"1": "맑음", "3": "구름많음", "4": "흐림"}
    sky = [f"{i['fcstTime'][:2]}시 {sky_map.get(i['fcstValue'], i['fcstValue'])}"
           for i in items if i["category"] == "SKY"]
    return f"발표 {t:%H}30 | 하늘: {', '.join(sky)}"


def check_kakao_region() -> str:
    """좌표 → 행정구역 (중기예보 구역 코드 결정용, Tool 내부 처리)"""
    body = http_get("https://dapi.kakao.com/v2/local/geo/coord2regioncode.json",
                    headers={"Authorization": f"KakaoAK {env('KAKAO_REST_KEY')}"},
                    params={"x": SPOT["lon"], "y": SPOT["lat"]})
    save("kakao_region", body)
    docs = body.get("documents", [])
    if not docs:
        raise CheckError("행정구역 결과 없음")
    d = docs[0]
    reg = mid_land_reg_id(d["region_1depth_name"], d["region_2depth_name"])
    return f"{d['address_name']} → 중기예보 구역 {reg}"


def check_kma_mid() -> str:
    """중기육상예보: 3~10일 뒤 오전/오후 하늘상태·강수확률 (06시/18시 발표)"""
    now = datetime.now(KST)
    if now.hour >= 18:
        tm_fc = now.strftime("%Y%m%d") + "1800"
    elif now.hour >= 6:
        tm_fc = now.strftime("%Y%m%d") + "0600"
    else:
        tm_fc = (now - timedelta(days=1)).strftime("%Y%m%d") + "1800"
    reg_id = "11D20000"  # 강원영동 (안반데기)
    body = http_get("http://apis.data.go.kr/1360000/MidFcstInfoService/getMidLandFcst",
                    params={"serviceKey": env("DATA_GO_KR_KEY"), "pageNo": 1, "numOfRows": 10,
                            "dataType": "JSON", "regId": reg_id, "tmFc": tm_fc})
    items = data_go_kr_items(body, "kma_mid")
    if not items:
        raise CheckError(f"중기예보 item 이 비어 있음 (tmFc={tm_fc})")
    it = items[0]
    wf = [f"{k}={v}" for k, v in it.items() if k.startswith("wf")][:6]
    return f"발표 {tm_fc} 구역 {reg_id} | {', '.join(wf)} ... (필드 {len(it)}개, 전체는 out/kma_mid.json)"


def check_kma_warning() -> str:
    """기상특보 현황: 발효 중인 특보 (없으면 NO_DATA 로 옴)"""
    body = http_get("http://apis.data.go.kr/1360000/WthrWrnInfoService/getPwnStatus",
                    params={"serviceKey": env("DATA_GO_KR_KEY"), "pageNo": 1, "numOfRows": 10,
                            "dataType": "JSON"})
    items = data_go_kr_items(body, "kma_warning")
    if not items:
        return "현재 발효 중인 특보 없음 (resultCode 03 NO_DATA → '특보 없음'으로 해석해야 함)"
    text = " ".join(str(v) for v in items[0].values())
    gangwon = "강원 관련 특보 있음" if "강원" in text else "강원 관련 특보 없음"
    return f"특보 현황 {len(items)}건 | {gangwon} | {text[:120]}..."


def check_airkorea() -> str:
    """F3004 보조: 에어코리아 시도별 실시간 측정"""
    body = http_get("http://apis.data.go.kr/B552584/ArpltnInforInqireSvc/getCtprvnRltmMesureDnsty",
                    params={"serviceKey": env("DATA_GO_KR_KEY"), "returnType": "json", "numOfRows": 100,
                            "pageNo": 1, "sidoName": SPOT["sido"], "ver": "1.0"})
    items = data_go_kr_items(body, "airkorea")
    if not items:
        raise CheckError("측정소 item 이 비어 있음")
    target = next((i for i in items if "강릉" in str(i.get("stationName", ""))
                   or "옥천동" in str(i.get("stationName", ""))), items[0])
    # 점검 장애 시 '-' 로 오는 값이 있음 → 실패 코드(NO_VALUE) 설계 참고
    missing = sum(1 for i in items if str(i.get("pm25Value", "-")) in ("-", "", "None"))
    return (f"{SPOT['sido']} 측정소 {len(items)}곳, {target.get('stationName')} PM10 {target.get('pm10Value')} "
            f"/ PM2.5 {target.get('pm25Value')} ({target.get('dataTime')}) | PM2.5 값 없음 {missing}곳")


def check_kakao_mobility() -> str:
    """F3004 보조: 카카오모빌리티 자동차 길찾기 (이동 시간)"""
    body = http_get("https://apis-navi.kakaomobility.com/v1/directions",
                    headers={"Authorization": f"KakaoAK {env('KAKAO_REST_KEY')}"},
                    params={"origin": f"{ORIGIN['lon']},{ORIGIN['lat']}",
                            "destination": f"{SPOT['lon']},{SPOT['lat']}", "priority": "RECOMMEND"})
    save("kakao_mobility", body)
    if "routes" not in body:
        raise CheckError(f"카카오모빌리티 오류: {body.get('msg') or body} "
                         f"(카카오 디벨로퍼스에서 카카오모빌리티 API 사용 설정이 필요할 수 있음)")
    route = body["routes"][0]
    if route.get("result_code") != 0:
        raise CheckError(f"경로 없음: result_code={route.get('result_code')} {route.get('result_msg')}")
    s = route["summary"]
    return f"{ORIGIN['name']} → {SPOT['name']}: {s['distance']/1000:.0f}km, {s['duration']//60}분"


KHOA_TIDE_URL = "https://apis.data.go.kr/1192136/tideFcstHghLw/GetTideFcstHghLwApiService"


def check_khoa_tide() -> str:
    """국립해양조사원 조석예보(고·저조): 예보지점의 만조/간조 시각과 조위"""
    url = os.getenv("KHOA_TIDE_URL", "").strip() or KHOA_TIDE_URL
    req_date = (datetime.now(KST) + timedelta(days=3)).strftime("%Y%m%d")
    params = {"obsCode": "DT_0018", "reqDate": req_date, "type": "json", "numOfRows": 20}
    params.update(dict(parse_qsl(os.getenv("KHOA_TIDE_PARAMS", "").strip())))
    params["serviceKey"] = env("DATA_GO_KR_KEY")
    body = http_get(url, params=params)
    items = data_go_kr_items(body, "khoa_tide")
    if not items:
        raise CheckError(f"item 없음 (obsCode={params['obsCode']}, reqDate={params['reqDate']})")
    rows = ", ".join(f"{i['predcDt'][11:]} {i['predcTdlvVl']:.0f}cm(extrSe={i['extrSe']})" for i in items)
    return f"{items[0]['obsvtrNm']} {params['reqDate']} | {rows}"


def check_khoa_tide_bad_station() -> str:
    """조석예보 실패 케이스: 존재하지 않는 예보지점 코드 (실패 코드 설계용)"""
    body = http_get(KHOA_TIDE_URL, params={"serviceKey": env("DATA_GO_KR_KEY"), "obsCode": "DT_9999",
                                           "type": "json"})
    save("khoa_tide_bad_station", body)
    return f"응답: {json.dumps(body, ensure_ascii=False)[:160]}"


def check_llm() -> str:
    """도구 연결 확인: LLM 호출 + Tool 명세를 줬을 때 Tool 호출을 선택하는지"""
    from openai import OpenAI

    client = OpenAI(api_key=env("OPENAI_API_KEY"), base_url=os.getenv("OPENAI_BASE_URL") or None,
                    timeout=30)
    model = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
    try:
        r1 = client.chat.completions.create(model=model, max_tokens=20,
                                            messages=[{"role": "user", "content": "'연결 성공'이라고만 답해"}])
        tools = [{"type": "function", "function": {
            "name": "get_sun_moon_times",
            "description": "촬영 날짜와 장소의 일몰, 천문박명, 월출·월몰 시각이 필요할 때 사용한다.",
            "parameters": {"type": "object", "properties": {
                "date": {"type": "string", "description": "YYYY-MM-DD"},
                "lat": {"type": "number"}, "lon": {"type": "number"}},
                "required": ["date", "lat", "lon"]}}}]
        r2 = client.chat.completions.create(model=model, tools=tools, messages=[
            {"role": "user", "content": "오늘 강릉 안반데기(37.6262, 128.7393)에서 별 보려면 몇 시부터 어두워져?"}])
    except Exception as e:
        raise CheckError(f"LLM 호출 실패: {mask(type(e).__name__ + ': ' + str(e))[:200]}")

    calls = r2.choices[0].message.tool_calls or []
    save("llm", {"plain": r1.model_dump(), "tool_call": r2.model_dump()})
    if not calls:
        raise CheckError(f"LLM 응답은 왔으나 Tool 을 선택하지 않음: {r2.choices[0].message.content[:80]}")
    return (f"{model} 응답 '{(r1.choices[0].message.content or '').strip()}' | "
            f"Tool 선택: {calls[0].function.name}({calls[0].function.arguments})")


def check_gms_credit() -> str:
    """GMS Key 유효성 및 잔여 크레딧 확인 (https://gms.ssafy.io/gmsapi/key-info)"""
    body = http_get("https://gms.ssafy.io/gmsapi/key-info",
                    headers={"Authorization": f"Bearer {env('OPENAI_API_KEY')}"})
    if "remainCredit" not in body:
        raise CheckError(f"예상과 다른 응답: {mask(json.dumps(body, ensure_ascii=False)[:150])}")
    total, used, remain = body.get("totalCredit"), body.get("usedCredit"), body["remainCredit"]
    return f"잔여 크레딧 {remain} / 전체 {total} (사용 {used}) | 만료 {body.get('expiredDate')}"


class SkipCheck(Exception):
    pass


CHECKS = {
    "kakao": ("카카오 로컬 (후보 검색)", check_kakao_local),
    "riseset": ("천문연 출몰시각", check_kasi_riseset),
    "moon": ("천문연 월령", check_kasi_moonphase),
    "region": ("카카오 좌표→행정구역", check_kakao_region),
    "kma": ("기상청 단기예보", check_kma_forecast),
    "ultra": ("기상청 초단기예보", check_kma_ultra),
    "mid": ("기상청 중기예보", check_kma_mid),
    "warn": ("기상청 기상특보", check_kma_warning),
    "air": ("에어코리아 대기질", check_airkorea),
    "route": ("카카오모빌리티 길찾기", check_kakao_mobility),
    "tide": ("국립해양조사원 조석예보(고·저조)", check_khoa_tide),
    "tide_bad": ("조석예보 잘못된 지점코드 (실패 케이스)", check_khoa_tide_bad_station),
    "gms": ("GMS Key 크레딧", check_gms_credit),
    "llm": ("LLM + Tool 호출 선택", check_llm),
}


def main(argv: list[str]) -> int:
    if "--list" in argv:
        for key, (label, _) in CHECKS.items():
            print(f"  {key:8} {label}")
        return 0

    selected = [a for a in argv if not a.startswith("-")] or list(CHECKS)
    unknown = [s for s in selected if s not in CHECKS]
    if unknown:
        print(f"알 수 없는 항목: {unknown}. --list 로 확인하세요.")
        return 2

    print(f"API 호출 점검 ({datetime.now(KST):%Y-%m-%d %H:%M} KST) - 테스트 지점 {SPOT['name']}\n")
    results = []
    for key in selected:
        label, fn = CHECKS[key]
        start = time.perf_counter()
        try:
            msg, status = fn(), "OK"
        except SkipCheck as e:
            msg, status = str(e), "SKIP"
        except CheckError as e:
            msg, status = str(e), "FAIL"
        except Exception as e:  # 예상 못한 예외도 스크립트를 멈추지 않는다
            msg, status = mask(f"{type(e).__name__}: {e}")[:200], "FAIL"
        ms = (time.perf_counter() - start) * 1000
        results.append((key, status))
        print(f"[{status:4}] {label} ({ms:.0f}ms)\n       {msg}\n")

    ok = sum(1 for _, s in results if s == "OK")
    external_ok = sum(1 for k, s in results if s == "OK" and k not in ("llm", "gms", "region", "tide_bad"))
    print("─" * 60)
    line = f"성공 {ok}/{len(results)}  |  이번 실행에서 외부 API 성공 {external_ok}종"
    if len(results) == len(CHECKS):  # 전체 실행일 때만 도메인 조건 판정
        line += f" ({'도메인 조건 3종 충족' if external_ok >= 3 else '3종 미달 - 16시 전 해결 필요'})"
    print(line)
    print(f"원본 응답 저장 위치: {OUT_DIR}")
    return 0 if all(s != "FAIL" for _, s in results) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
