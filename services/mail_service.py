"""이메일 발송 — 업체를 바꾸기 쉽게 메일을 보내는 코드는 이 파일 하나에만 둔다(지금은 Resend).

환경변수
· `MAIL_BACKEND=resend` — 적어야만 실제로 보낸다. ⚠️ 기본은 **발송 실패**다. `.env`에 실제 열쇠가 있어서
  시험을 돌리는 것만으로 메일이 나갈 수 있고, 반대로 "보낸 척"하면 설정을 빠뜨린 서버가 조용히 메일을 잃는다.
· `RESEND_API_KEY`, `MAIL_FROM`(보내는 주소), `RESEND_API_URL`(시험용 가짜 서버로 돌릴 때만)

⚠️ 주소·제목·본문은 로그와 예외 문구에 남기지 않는다(오류는 Discord로도 나간다).
"""
from __future__ import annotations

import asyncio
import http.client
import json
import os
import urllib.error
import urllib.request

_DEFAULT_FROM = "Anbu <no-reply@mail.averic.co.kr>"
_DEFAULT_URL = "https://api.resend.com/emails"
_TIMEOUT_SECONDS = 8


class MailError(Exception):
    """메일을 보내지 못했다. `rejected`면 받는 주소나 내용이 문제라 다시 보내도 소용없고,
    `limited`면 업체의 한도(초당·하루)에 걸려 지금은 다른 메일도 나가지 않는다."""

    def __init__(self, reason: str, *, rejected: bool = False, limited: bool = False) -> None:
        super().__init__(reason)
        self.rejected = rejected
        self.limited = limited


def _post(payload: dict, idempotency_key: str) -> str | None:
    if os.environ.get("MAIL_BACKEND", "") != "resend":
        raise MailError("MAIL_BACKEND 미설정")
    key = os.environ.get("RESEND_API_KEY", "")
    if not key:
        raise MailError("RESEND_API_KEY 미설정")
    req = urllib.request.Request(
        os.environ.get("RESEND_API_URL") or _DEFAULT_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Idempotency-Key": idempotency_key,
            "User-Agent": "AnbuServer/1.0",  # Resend는 User-Agent가 없거나 기본값이면 막는다
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT_SECONDS) as res:
            body = res.read()
    except urllib.error.HTTPError as e:
        # 업체의 message에는 받는 주소가 들어갈 수 있어 오류 이름만 남긴다.
        try:
            name = str(json.loads(e.read()).get("name"))[:60]
        except Exception:  # noqa: BLE001 — JSON이 아닌 오류 페이지
            name = "unknown"
        if e.code == 409 and name == "invalid_idempotent_request":
            return None  # 같은 열쇠로 이미 받아 준 메일이 있다 — 나간 것이다
        raise MailError(f"Resend {e.code} {name}", rejected=e.code == 422, limited=e.code == 429) from None
    except (OSError, http.client.HTTPException) as e:  # URLError·시간 초과·연결 끊김
        raise MailError(f"Resend 연결 실패 ({type(e).__name__})") from None
    try:
        return json.loads(body).get("id")
    except (ValueError, AttributeError):
        return None  # 받아 준 것은 확실하다(2xx) — 번호만 모른다


async def send_mail(
    *, to: str, subject: str, text: str, idempotency_key: str, html: str | None = None
) -> str | None:
    """메일 1통. 업체가 준 번호를 돌려주고, 실패하면 MailError. 같은 idempotency_key는 24시간 안에 한 번만 나간다.

    html을 주면 text는 글자만 읽는 프로그램에 보인다.
    """
    payload = {
        "from": os.environ.get("MAIL_FROM") or _DEFAULT_FROM,
        "to": [to],
        "subject": subject,
        "text": text,
    }
    if html:
        payload["html"] = html
    return await asyncio.to_thread(_post, payload, idempotency_key)
