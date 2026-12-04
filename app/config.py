"""환경 설정. 키는 .env 에서만 읽는다. (NF3001)"""
from __future__ import annotations

import os
from datetime import timedelta, timezone
from pathlib import Path
from urllib.parse import quote

from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parents[1]
load_dotenv(ROOT_DIR / ".env")

KST = timezone(timedelta(hours=9))
HTTP_TIMEOUT = float(os.getenv("HTTP_TIMEOUT", "10"))

SECRET_ENV_NAMES = ("DATA_GO_KR_KEY", "KAKAO_REST_KEY", "OPENAI_API_KEY")


def get_secret(name: str) -> str | None:
    """비어 있으면 None. 호출 시점마다 읽으므로 테스트에서 환경변수를 바꿔도 반영된다."""
    value = os.getenv(name, "").strip()
    return value or None


def mask(text: str) -> str:
    """로그·오류 상세에 키가 섞이지 않도록 원문과 URL 인코딩 형태를 모두 가린다. (NF3002)"""
    for name in SECRET_ENV_NAMES:
        key = get_secret(name)
        if key and len(key) >= 8:  # 너무 짧은 값은 일반 글자까지 지워 JSON 을 깨뜨리므로 키로 보지 않는다
            text = text.replace(key, "***").replace(quote(key, safe=""), "***")
    return text
