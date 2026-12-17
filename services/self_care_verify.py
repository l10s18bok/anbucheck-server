"""셀프케어 — 내 이메일 인증번호.

6자리, 10분 유효, 60초 뒤 다시 받기, 5번 틀리면 새 번호. 맞으면 24시간짜리 확인표를 준다(PUT /self-care의 email_token).

⚠️ 60초 대기는 **같은 주소로 다시 받을 때만** 건다. 앱은 주소를 고치거나 번호를 5번 틀리면 대기 없이 [다시 받기]를
   켜 주므로(self_care_forms.dart), 서버가 사용자 단위로 막으면 오타를 바로 고친 사람이 거절된다.
   마구 보내는 것은 하루 횟수(사용자별·주소별)로 막는다.
"""
from __future__ import annotations

import hmac
import logging
import secrets
import uuid
from datetime import datetime, timedelta, timezone

import asyncpg
from fastapi import HTTPException, status

from i18n.messages import get_message
from services.mail_service import MailError, send_mail
from services.notify import notify_error
from services.self_care_crypto import keyed_hash, make_email_token
from services.self_care_rules import bad_request, clean_email, contact_key

logger = logging.getLogger(__name__)

COOLDOWN_SECONDS = 60
EXPIRES_SECONDS = 600
MAX_ATTEMPTS = 5
DAILY_LIMIT = 10  # 24시간 동안 — 한 사용자가 보내는 수, 한 주소가 받는 수 각각

# 메일 업체를 기다리는 동안 요청이 DB 커넥션을 쥐고 있다. 업체가 느려져도 안부 수신이 쓸 커넥션(기본 10개)을
# 다 차지하지 않게 동시에 보내는 수를 묶고, 넘치면 기다리지 않고 거절한다.
_MAX_SENDING = 3
_sending = 0


def _too_many() -> HTTPException:
    return HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, detail="요청이 너무 많습니다. 잠시 후 다시 시도해 주세요.")


def _code_hash(user_id: int, email: str, code: str) -> str:
    return keyed_hash(f"code:{user_id}:{email.lower()}:{code}")


async def send_code(
    db: asyncpg.Connection, user_id: int, raw_email: str, locale: str | None, *, now: datetime | None = None
) -> dict:
    """번호를 만들어 메일로 보낸다. 새 번호를 보내면 앞 번호는 쓸 수 없다."""
    global _sending
    email = clean_email(raw_email)
    if _sending >= _MAX_SENDING:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail="잠시 후 다시 시도해 주세요.")
    _sending += 1
    try:
        return await _send_code(db, user_id, email, locale, now or datetime.now(timezone.utc))
    finally:
        _sending -= 1


async def _send_code(db: asyncpg.Connection, user_id: int, email: str, locale: str | None, now: datetime) -> dict:
    to_hash = keyed_hash(contact_key("email", email))
    code = f"{secrets.randbelow(1_000_000):06d}"
    code_hash = _code_hash(user_id, email, code)
    dedupe_key = f"verify:{uuid.uuid4()}"

    async with db.transaction():
        # 같은 사람이 동시에 두 번 눌러도 한 통만 나가게 줄을 세운다.
        await db.execute("SELECT 1 FROM users WHERE id = $1 FOR UPDATE", user_id)
        waiting = await db.fetchval(
            """SELECT 1 FROM self_care_email_codes
                WHERE user_id = $1 AND email_hash = $2 AND attempts < $3 AND sent_at > $4""",
            user_id, to_hash, MAX_ATTEMPTS, now - timedelta(seconds=COOLDOWN_SECONDS),
        )
        sent = await db.fetchrow(
            """SELECT count(*) FILTER (WHERE user_id = $1) AS by_user,
                      count(*) FILTER (WHERE to_hash = $2) AS by_address
                 FROM self_care_messages
                WHERE kind = 'verify' AND status <> 'failed' AND created_at > $3
                  AND (user_id = $1 OR to_hash = $2)""",
            user_id, to_hash, now - timedelta(days=1),
        )
        if waiting or sent["by_user"] >= DAILY_LIMIT or sent["by_address"] >= DAILY_LIMIT:
            raise _too_many()
        await db.execute(
            """INSERT INTO self_care_email_codes (user_id, email_hash, code_hash, attempts, sent_at, expires_at)
               VALUES ($1, $2, $3, 0, $4, $5)
               ON CONFLICT (user_id) DO UPDATE SET
                 email_hash = EXCLUDED.email_hash, code_hash = EXCLUDED.code_hash, attempts = 0,
                 sent_at = EXCLUDED.sent_at, expires_at = EXCLUDED.expires_at""",
            user_id, to_hash, code_hash, now, now + timedelta(seconds=EXPIRES_SECONDS),
        )
        await db.execute(
            """INSERT INTO self_care_messages (user_id, kind, channel, to_hash, dedupe_key, status, created_at)
               VALUES ($1, 'verify', 'email', $2, $3, 'sending', $4)""",
            user_id, to_hash, dedupe_key, now,
        )

    try:
        provider_id = await send_mail(
            to=email,
            subject=get_message(locale or "en_US", "mail_self_care_code_subject", code=code),
            text=get_message(locale or "en_US", "mail_self_care_code_body", code=code),
            idempotency_key=dedupe_key,
        )
    except MailError as e:
        # 나가지 않은 번호가 60초 대기를 걸지 않게 지운다. 그 사이 새 번호를 받았으면 그것은 남긴다.
        await db.execute(
            "DELETE FROM self_care_email_codes WHERE user_id = $1 AND code_hash = $2", user_id, code_hash)
        await db.execute("UPDATE self_care_messages SET status = 'failed' WHERE dedupe_key = $1", dedupe_key)
        if e.rejected:
            raise bad_request("이 주소로 메일을 보낼 수 없습니다")
        logger.warning("[셀프케어] 인증번호 발송 실패 user_id=%s: %s", user_id, e)
        await notify_error("셀프케어 인증번호 발송", e)
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail="메일을 보내지 못했습니다")

    await db.execute(
        "UPDATE self_care_messages SET status = 'sent', provider_id = $2 WHERE dedupe_key = $1",
        dedupe_key, provider_id,
    )
    logger.info("[셀프케어] 인증번호 발송 user_id=%s", user_id)
    return {"cooldown": COOLDOWN_SECONDS, "expires": EXPIRES_SECONDS}


async def confirm_code(
    db: asyncpg.Connection, user_id: int, raw_email: str, code: str, *, now: datetime | None = None
) -> str:
    """맞으면 확인표. 틀림 400 / 만료·받은 적 없음 410 / 5번 틀림 429.

    ⚠️ 트랜잭션으로 감싸지 말 것 — 틀렸을 때 예외와 함께 틀린 횟수까지 되돌아가 무한히 시도할 수 있게 된다.
    """
    now = now or datetime.now(timezone.utc)
    email = clean_email(raw_email)
    email_hash = keyed_hash(contact_key("email", email))
    # 비교하기 전에 횟수부터 올린다 — 동시에 여러 번호를 넣어도 5번을 넘지 못한다.
    row = await db.fetchrow(
        """UPDATE self_care_email_codes SET attempts = attempts + 1
            WHERE user_id = $1 AND email_hash = $2 AND expires_at > $3 AND attempts < $4
        RETURNING code_hash, attempts""",
        user_id, email_hash, now, MAX_ATTEMPTS,
    )
    if row is None:
        used_up = await db.fetchval(
            "SELECT 1 FROM self_care_email_codes WHERE user_id = $1 AND email_hash = $2 AND expires_at > $3",
            user_id, email_hash, now,
        )
        if used_up:
            raise _too_many()
        raise HTTPException(status.HTTP_410_GONE, detail="인증번호의 시간이 지났습니다")
    if not hmac.compare_digest(row["code_hash"], _code_hash(user_id, email, code.strip())):
        if row["attempts"] >= MAX_ATTEMPTS:
            raise _too_many()
        raise bad_request("인증번호가 맞지 않습니다")
    # 번호는 지우지 않는다 — 응답이 끊겨 같은 번호를 다시 넣어도 통과해야 한다(10분 뒤에는 어차피 못 쓴다).
    await db.execute(
        "UPDATE self_care_email_codes SET attempts = 0 WHERE user_id = $1 AND code_hash = $2",
        user_id, row["code_hash"],
    )
    return make_email_token(user_id, email)
