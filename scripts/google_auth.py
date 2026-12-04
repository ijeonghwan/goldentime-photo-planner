"""Google Calendar 최초 연결 (1회). 브라우저가 열리면 로그인하고 권한(캘린더 일정)을 허용한다.

준비: Google Cloud 콘솔에서 만든 'OAuth 클라이언트 ID (데스크톱 앱)' JSON 을 secrets/google_client.json 에 둔다.
사용법: python scripts/google_auth.py            # 연결
        python scripts/google_auth.py --status   # 상태만 확인
결과: secrets/google_token.json (git 에 올리지 않음)
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.stdout.reconfigure(encoding="utf-8")

from app.tools.calendar import SCOPES, client_file, connection_status, token_file  # noqa: E402


def main(argv: list[str]) -> None:
    if "--status" in argv:
        print(connection_status())
        return
    if not client_file().exists():
        print(f"OAuth 클라이언트 파일이 없습니다: {client_file()}\n"
              "Google Cloud 콘솔 → API 및 서비스 → 사용자 인증 정보 → OAuth 클라이언트 ID(데스크톱 앱) → JSON 다운로드 후 위 경로에 저장")
        sys.exit(1)
    from google_auth_oauthlib.flow import InstalledAppFlow

    flow = InstalledAppFlow.from_client_secrets_file(str(client_file()), SCOPES)
    creds = flow.run_local_server(port=0, prompt="consent", open_browser=True)
    token_file().parent.mkdir(parents=True, exist_ok=True)
    token_file().write_text(creds.to_json(), encoding="utf-8")
    print(f"연결 완료: {token_file()}")
    print(connection_status())


if __name__ == "__main__":
    main(sys.argv[1:])
