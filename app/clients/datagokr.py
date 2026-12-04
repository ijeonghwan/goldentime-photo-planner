"""공공데이터포털(data.go.kr) 공통 처리."""
from __future__ import annotations

from app.clients.http import get_json
from app.config import get_secret
from app.core import ErrorCode, ToolError

# 공공데이터포털 공통 오류 코드 (실제 관측: 12, 30, 03, 10)
_CODE_MAP = {
    "10": ErrorCode.INVALID_ARGUMENT,     # INVALID_REQUEST_PARAMETER_ERROR (조석: 없는 지점 코드)
    "11": ErrorCode.INVALID_ARGUMENT,     # NO_MANDATORY_REQUEST_PARAMETERS_ERROR
    "12": ErrorCode.SERVICE_NOT_FOUND,    # NO_OPENAPI_SERVICE_ERROR
    "20": ErrorCode.AUTH_FAILED,          # SERVICE_ACCESS_DENIED_ERROR
    "22": ErrorCode.RATE_LIMITED,         # LIMITED_NUMBER_OF_SERVICE_REQUESTS_EXCEEDS_ERROR
    "30": ErrorCode.AUTH_FAILED,          # SERVICE_KEY_IS_NOT_REGISTERED_ERROR
    "31": ErrorCode.AUTH_FAILED,          # DEADLINE_HAS_EXPIRED_ERROR
    "32": ErrorCode.AUTH_FAILED,          # UNREGISTERED_IP_ERROR
}
_OK_CODES = {"00", "0", "000", "INFO-000", ""}


def service_key() -> str:
    key = get_secret("DATA_GO_KR_KEY")
    if not key:
        raise ToolError(ErrorCode.NOT_CONFIGURED, "공공데이터포털 키가 서버에 설정되어 있지 않습니다.")
    return key


def _raise_for_code(code: str, msg: str, source: str) -> None:
    err = _CODE_MAP.get(code, ErrorCode.UPSTREAM_ERROR)
    message = {
        ErrorCode.AUTH_FAILED: f"{source} 인증에 실패했습니다. 활용신청과 키를 확인하세요.",
        ErrorCode.SERVICE_NOT_FOUND: f"{source} 서비스를 찾을 수 없습니다. 활용신청 여부를 확인하세요.",
        ErrorCode.RATE_LIMITED: f"{source} 일일 호출 한도를 넘었습니다.",
        ErrorCode.INVALID_ARGUMENT: f"{source}가 요청 값을 거부했습니다.",
    }.get(err, f"{source}에서 오류가 발생했습니다.")
    raise ToolError(err, message, detail=f"resultCode={code} {msg}")


def fetch_items(url: str, params: dict, *, source: str) -> list[dict]:
    """공공데이터포털 API 를 호출해 item 목록을 반환한다.

    resultCode 03(NO_DATA)은 오류가 아니라 '결과 없음'이므로 빈 목록을 반환한다.
    빈 목록의 의미(특보 없음 / 예보 없음)는 호출한 Tool 이 정한다.
    """
    body = get_json(url, source=source, params={**params, "serviceKey": service_key()})

    # 인증 실패 등은 XML OpenAPI_ServiceResponse 로 온다 (HTTP 200)
    if "OpenAPI_ServiceResponse" in body:
        hdr = body["OpenAPI_ServiceResponse"].get("cmmMsgHeader", {}) or {}
        _raise_for_code(str(hdr.get("returnReasonCode", "")),
                        str(hdr.get("returnAuthMsg") or hdr.get("errMsg") or ""), source)

    response = body.get("response", body)
    header = response.get("header", {}) or {}
    code = str(header.get("resultCode", ""))
    if code == "03":
        return []
    if code not in _OK_CODES:
        _raise_for_code(code, str(header.get("resultMsg", "")), source)

    items = (response.get("body") or {}).get("items") or {}
    if isinstance(items, dict):
        items = items.get("item", [])
    if isinstance(items, dict):
        items = [items]
    return items or []
