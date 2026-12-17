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
from contextlib import contextmanager

_DEFAULT_FROM = "Anbu <no-reply@mail.averic.co.kr>"
_DEFAULT_URL = "https://api.resend.com/emails"
_TIMEOUT_SECONDS = 8

# 요청 안에서 보내는 동안(인증번호, 저장된 메시지, 시험 메일)에는 그 요청이 DB 커넥션을 쥐고 있다. 업체가 느려져도 안부 수신이 쓸
# 커넥션(기본 10개)을 다 차지하지 않게 동시에 보내는 수를 묶고, 넘치면 기다리지 않고 거절한다.
_MAX_IN_REQUEST = 3
_in_request = 0


class MailError(Exception):
    """메일을 보내지 못했다. `rejected`면 받는 주소나 내용이 문제라 다시 보내도 소용없고,
    `limited`면 업체의 한도(초당·하루)에 걸려 지금은 다른 메일도 나가지 않는다."""

    def __init__(self, reason: str, *, rejected: bool = False, limited: bool = False) -> None:
        super().__init__(reason)
        self.rejected = rejected
        self.limited = limited


@contextmanager
def request_slot():
    """요청 안에서 보낼 때 감싼다. 자리가 없으면 MailError."""
    global _in_request
    if _in_request >= _MAX_IN_REQUEST:
        raise MailError("동시에 보내는 요청이 너무 많음")
    _in_request += 1
    try:
        yield
    finally:
        _in_request -= 1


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
    ⚠️ 같은 열쇠에는 글자까지 같은 내용만 보낸다. 내용이 다르면 업체가 409로 거절하고 메일은 나가지 않는다.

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
