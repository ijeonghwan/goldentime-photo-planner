"""외부 API 공통 HTTP 호출. 네트워크·HTTP 오류를 ToolError 로 바꾼다."""
from __future__ import annotations

import json
import xml.etree.ElementTree as ET

import requests

from app.config import HTTP_TIMEOUT, mask
from app.core import ErrorCode, ToolError


def _xml_to_obj(elem: ET.Element):
    children = list(elem)
    if not children:
        return (elem.text or "").strip()
    result: dict = {}
    for child in children:
        value = _xml_to_obj(child)
        if child.tag in result:
            if not isinstance(result[child.tag], list):
                result[child.tag] = [result[child.tag]]
            result[child.tag].append(value)
        else:
            result[child.tag] = value
    return result


def _parse_body(resp: requests.Response) -> dict | None:
    try:
        return resp.json()
    except ValueError:
        text = resp.text.strip()
        if text.startswith("<"):
            try:
                root = ET.fromstring(text)
                return {root.tag: _xml_to_obj(root)}
            except ET.ParseError:
                return None
    return None


def get_json(url: str, *, source: str, params: dict | None = None, headers: dict | None = None) -> dict:
    """GET 후 JSON(또는 XML)을 dict 로 반환. source 는 사용자 메시지에 쓰는 API 이름."""
    try:
        resp = requests.get(url, params=params, headers=headers, timeout=HTTP_TIMEOUT)
    except requests.Timeout:
        raise ToolError(ErrorCode.TIMEOUT, f"{source} 응답이 {HTTP_TIMEOUT:.0f}초 안에 오지 않았습니다.")
    except requests.RequestException as e:
        raise ToolError(ErrorCode.UPSTREAM_ERROR, f"{source}에 연결하지 못했습니다.",
                        detail=f"{type(e).__name__}: {e}")

    body = _parse_body(resp)
    snippet = mask(json.dumps(body, ensure_ascii=False)[:300] if body is not None else resp.text[:300])
    status = resp.status_code
    if status in (401, 403):
        raise ToolError(ErrorCode.AUTH_FAILED, f"{source} 인증에 실패했습니다. 서버 키 설정을 확인하세요.",
                        detail=f"HTTP {status} {snippet}")
    if status == 429:
        raise ToolError(ErrorCode.RATE_LIMITED, f"{source} 호출 한도를 넘었습니다.", detail=snippet)
    if status >= 400:
        raise ToolError(ErrorCode.UPSTREAM_ERROR, f"{source}에서 오류가 발생했습니다.",
                        detail=f"HTTP {status} {snippet}")
    if body is None:
        raise ToolError(ErrorCode.UPSTREAM_ERROR, f"{source} 응답을 해석하지 못했습니다.",
                        detail=f"HTTP {status} {snippet}")
    return body
