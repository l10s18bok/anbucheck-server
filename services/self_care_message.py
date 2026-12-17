"""[저장된 메시지 보내기](POST /self-care/message) — 본인이 눌러 연락받을 분께 바로 보낸다.

앱은 200을 받으면 "연락받을 분께 보냈습니다"를 띄운다. 그래서 **한 통이라도 업체가 실제로 받은 뒤에만** 200으로 답하고,
나머지 분께는 대기열(self_care_outbox)이 이어서 보낸다. 한 통도 못 보냈으면 모두 취소하고 실패로 답한다 — 나중에 저절로
나가면 사용자가 다시 눌러 두 번 가게 된다.

본인이 직접 누른 것이라 연락 멈춤·전체 정지(self_care_guard)에 걸리지 않고, 잠시 멈춘 사람도 보낼 수 있다. 본인 확인
시각과 연락 기록은 바꾸지 않는다.
⚠️ 이메일·닉네임·글은 로그에 남기지 않는다.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta

import asyncpg
from fastapi import HTTPException, status

from services import self_care_outbox as outbox
from services.mail_service import MailError, request_slot, send_mail
from services.notify import notify_error
from services.self_care_crypto import decrypt_json, keyed_hash
from services.self_care_links import make_link
from services.self_care_mail import Mail, message_mail
from services.self_care_rules import bad_request, clean_message, contact_key
from services.self_care_service import stop_reason

logger = logging.getLogger(__name__)

DAILY_LIMIT = 5  # 24시간에 보내기를 누를 수 있는 횟수(통수가 아니다)
# 답을 받지 못한 앱에서 같은 글을 다시 보내면 또 보내지 않는다.
SAME_TEXT = timedelta(minutes=2)
# 앱은 30초에서 끊는다. 이 시간이 지나면 새로 시도하지 않는다(한 통은 길어야 8초).
_GIVE_UP_SECONDS = 15
# 요청이 보내는 동안 매분 작업이 같은 줄을 집지 않게 미뤄 둔다.
_HOLD = timedelta(minutes=5)


async def send_message(db: asyncpg.Connection, user_id: int, raw: str | None, now: datetime) -> None:
    """raw가 있으면 이번에만 그 글로 보내고 저장된 글은 바꾸지 않는다."""
    text = None if raw is None else clean_message(raw)
    try:
        with request_slot():
            waiting = await _queue(db, user_id, text, now)
            if waiting:
                await _send_first(db, user_id, waiting, now)
    except MailError as e:
        if e.rejected:
            raise bad_request("이 주소로 메일을 보낼 수 없습니다")
        logger.warning("[셀프케어] 저장된 메시지 발송 실패 user_id=%s: %s", user_id, e)
        await notify_error("셀프케어 저장된 메시지 발송", e)
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail="메일을 보내지 못했습니다")


async def _queue(
    db: asyncpg.Connection, user_id: int, text: str | None, now: datetime
) -> list[tuple[dict, str, Mail]]:
    """받을 분마다 한 줄씩 넣는다 → [(줄, 주소, 메일)]. 방금 보낸 글이면 빈 목록."""
    async with db.transaction():
        row = await db.fetchrow(
            """SELECT sc.*, (SELECT timezone FROM devices WHERE user_id = sc.user_id
                              ORDER BY updated_at DESC, id DESC LIMIT 1) AS tz
                 FROM self_care sc WHERE user_id = $1 FOR UPDATE""", user_id)
        if row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="등록되어 있지 않습니다")
        if await stop_reason(db, user_id):
            raise HTTPException(status.HTTP_402_PAYMENT_REQUIRED, detail="구독이 필요합니다")
        contacts = await outbox.mail_contacts(db, user_id)
        if not contacts:
            raise bad_request("보낼 수 있는 연락받을 분이 없습니다")
        profile = decrypt_json(row["profile_enc"])
        body = text or profile["message"]
        prefix = f"message:{user_id}:{keyed_hash(f'message:{user_id}:{body}')[:16]}:"
        sent = await db.fetchrow(
            """SELECT count(DISTINCT created_at) AS times,
                      COALESCE(bool_or(status = 'sent' AND created_at > $2 AND starts_with(dedupe_key, $3)), FALSE) AS just_sent
                 FROM self_care_messages
                WHERE user_id = $1 AND kind = 'message' AND status IN ('sent', 'sending') AND created_at > $4""",
            user_id, now - SAME_TEXT, prefix, now - timedelta(days=1))
        if sent["just_sent"]:
            return []
        if sent["times"] >= DAILY_LIMIT:
            raise HTTPException(status.HTTP_409_CONFLICT, detail="하루에 보낼 수 있는 횟수를 넘었습니다")
        waiting = []
        for to in contacts:
            to_hash = keyed_hash(contact_key("email", to))
            mail = message_mail(
                row["locale"], profile["nickname"], body, saved=body == profile["message"],
                location=outbox.last_location(row),
                refuse_url=await make_link(db, user_id, "refuse", locale=row["locale"], now=now, value_hash=to_hash))
            key = f"{prefix}{int(now.timestamp() * 1000)}:{to_hash}"
            row_id = await outbox.enqueue(
                db, user_id, "message", to, mail, dedupe_key=key, now=now,
                first_try_at=now + _HOLD, expires_at=now + outbox.GIVE_UP_AFTER)
            waiting.append(({"id": row_id, "user_id": user_id, "kind": "message", "dedupe_key": key}, to, mail))
        return waiting


async def _send_first(db: asyncpg.Connection, user_id: int, waiting: list[tuple[dict, str, Mail]], now: datetime) -> None:
    """한 통이 나갈 때까지 차례로 보낸다. 나가면 나머지를 매분 작업에 넘기고, 모두 실패하면 취소하고 MailError."""
    started = time.monotonic()
    ids = [m["id"] for m, _, _ in waiting]
    error: MailError | None = None
    for m, to, mail in waiting:
        for last_try in (False, True):
            if time.monotonic() - started > _GIVE_UP_SECONDS:
                break
            try:
                provider_id = await send_mail(
                    to=to, subject=mail.subject, text=mail.text, html=mail.html, idempotency_key=m["dedupe_key"])
            except MailError as e:
                if error is None or error.rejected:  # 잠깐의 실패가 하나라도 있으면 "다시 시도"로 답한다
                    error = e
                if e.rejected:
                    await outbox.close(db, m, "failed")
                if e.limited and not last_try:  # 초당 한도 — 매분 작업과 겹쳤을 뿐이면 곧 풀린다
                    await asyncio.sleep(1)
                    continue
                break
            await outbox.mark_sent(db, m, provider_id, now)
            await db.execute(
                "UPDATE self_care_messages SET next_try_at = $2 WHERE id = ANY($1::int[]) AND status = 'sending'", ids, now)
            logger.info("[셀프케어] 저장된 메시지 user_id=%s %d곳", user_id, len(waiting))
            return
    await db.execute(
        "UPDATE self_care_messages SET status = 'canceled', payload_enc = NULL WHERE id = ANY($1::int[]) AND status = 'sending'",
        ids)
    raise error or MailError("보내기 시간 초과")
