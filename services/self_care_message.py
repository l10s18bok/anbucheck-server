"""본인이 눌러서 바로 보내는 메일 — [저장된 메시지 보내기]와 [도움이 필요해요](연락받을 분께), [내 이메일로 시험 메일
받기], 그리고 보낼 내용 미리 보기.

앱은 200을 받으면 "보냈습니다"를 띄운다. 그래서 **한 통이라도 업체가 실제로 받은 뒤에만** 200으로 답하고,
나머지 분께는 대기열(self_care_outbox)이 이어서 보낸다. 한 통도 못 보냈으면 모두 취소하고 실패로 답한다 — 나중에 저절로
나가면 사용자가 다시 눌러 두 번 가게 된다.
도움 요청만 다르다. 두 번 가는 것보다 가지 않는 것이 나쁘므로 첫 통이 실패해도 다시 보내되, 누른 지 1시간이 지나면
보내지 않는다.

본인이 직접 누른 것이라 연락 멈춤·전체 정지(self_care_guard)에 걸리지 않고, 잠시 멈춘 사람도 보낼 수 있다. 본인 확인
시각과 연락 기록은 바꾸지 않는다.
⚠️ 이메일·닉네임·글은 로그에 남기지 않는다.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

import asyncpg
from fastapi import HTTPException, status

from models.emergency import LocationPayload
from services import self_care_outbox as outbox
from services.mail_service import MailError, request_slot, send_mail
from services.notify import notify_error, notify_error_soon
from services.self_care_crypto import decrypt_json, is_enabled, keyed_hash
from services.self_care_links import make_link
from services.self_care_mail import Mail, contact_mail, message_mail, sos_mail, trial_mail
from services.self_care_rules import bad_request, clean_days, clean_message, clean_nickname, contact_key, mail_note
from services.self_care_service import stop_reason

logger = logging.getLogger(__name__)

DAILY_LIMIT = 5  # 24시간에 누를 수 있는 횟수(통수가 아니다). 메시지·도움 요청·시험 메일을 따로 센다
# 답을 받지 못한 앱에서 같은 글을 다시 보내면 또 보내지 않는다.
SAME_TEXT = timedelta(minutes=2)
# 앱은 30초에서 끊는다. 이 시간이 지나면 새로 시도하지 않는다(한 통은 길어야 8초).
_GIVE_UP_SECONDS = 15
# 요청이 보내는 동안 매분 작업이 같은 줄을 집지 않게 미뤄 둔다.
_HOLD = timedelta(minutes=5)
# 도움 요청은 보호자 푸시가 끝난 뒤에 보내므로 요청 안에서 기다리는 시간도, 미뤄 두는 시간도 짧게 잡는다.
_SOS_GIVE_UP_SECONDS = 8
_SOS_HOLD = timedelta(minutes=1)
_SOS_RETRY = timedelta(hours=1)

Waiting = list[tuple[dict, str, Mail]]  # (대기열의 줄, 주소, 메일)

_ROW_SQL = """SELECT sc.*, (SELECT timezone FROM devices WHERE user_id = sc.user_id
                              ORDER BY updated_at DESC, id DESC LIMIT 1) AS tz
                FROM self_care sc WHERE user_id = $1"""


async def send_message(db: asyncpg.Connection, user_id: int, raw: str | None, now: datetime) -> None:
    """raw가 있으면 이번에만 그 글로 보내고 저장된 글은 바꾸지 않는다."""
    text = None if raw is None else clean_message(raw)
    await _send(db, user_id, "저장된 메시지", lambda: _queue_message(db, user_id, text, now), now)


async def send_test(db: asyncpg.Connection, user_id: int, now: datetime) -> None:
    """연락받을 분께 갈 메일을 저장된 내용으로 만들어 내 이메일로 보낸다."""
    await _send(db, user_id, "시험 메일", lambda: _queue_test(db, user_id, now), now)


async def send_sos(
    db: asyncpg.Connection, user_id: int, *, location: LocationPayload | None, note: str | None, now: datetime
) -> bool:
    """도움 요청을 연락받을 분께 → 한 통이라도 나갔는가. 보내지 못한 이유가 무엇이든 예외를 던지지 않는다."""
    waiting: Waiting = []
    try:
        if not is_enabled():
            return False
        waiting = await _queue_sos(db, user_id, location, mail_note(note), now)
        with request_slot():
            await _send_first(db, "도움 요청", waiting, now, give_up_seconds=_SOS_GIVE_UP_SECONDS)
        return True
    except HTTPException as e:  # 등록 안 함·구독 끝남·받을 분 없음·횟수 넘음
        logger.warning("[셀프케어] 도움 요청을 보내지 않음 user_id=%s: %s", user_id, e.detail)
    except Exception as e:  # noqa: BLE001
        logger.error("[셀프케어] 도움 요청 발송 실패 user_id=%s: %r", user_id, e)
        notify_error_soon("셀프케어 도움 요청 발송", e)
        if waiting:
            await _retry_soon(db, waiting, now)
    return False


async def _retry_soon(db: asyncpg.Connection, waiting: Waiting, now: datetime) -> None:
    try:
        await db.execute(
            """UPDATE self_care_messages SET next_try_at = $2
                WHERE id = ANY($1::int[]) AND status = 'sending'""", [m["id"] for m, _, _ in waiting], now)
    except Exception as e:  # noqa: BLE001 — 미뤄 둔 시각이 지나면 어차피 다시 보낸다
        logger.error("[셀프케어] 도움 요청 다시 보내기 예약 실패: %r", e)


async def preview(db: asyncpg.Connection, user_id: int, body) -> dict:
    """등록·수정 화면에 쓰던 내용 그대로(저장하지 않는다) 연락받을 분께 갈 메일. 주소(URL)는 빼고 글자만 준다."""
    if not body.contacts:
        raise bad_request("연락받을 분이 없습니다")  # 다른 사람에게 연락하지 않기 — 보낼 메일이 없다
    days = clean_days(body.contact_after_days)
    row = await db.fetchrow(_ROW_SQL, user_id)  # 등록 전이면 없다 — 저장된 위치도 없다
    where = outbox.saved_location(row) if row and body.include_location else None
    mail = contact_mail(
        body.locale or "en_US", clean_nickname(body.nickname), days, clean_message(body.message),
        location=(None, where[1]) if where else None, refuse_url=None)
    return {"subject": mail.subject, "body": mail.text.strip()}


async def _send(
    db: asyncpg.Connection, user_id: int, what: str, queue: Callable[[], Awaitable[Waiting]], now: datetime
) -> None:
    waiting: Waiting = []
    try:
        with request_slot():
            waiting = await queue()
            if waiting:
                await _send_first(db, what, waiting, now)
    except MailError as e:
        await db.execute(
            """UPDATE self_care_messages SET status = 'canceled', payload_enc = NULL
                WHERE id = ANY($1::int[]) AND status = 'sending'""", [m["id"] for m, _, _ in waiting])
        if e.rejected:
            raise bad_request("이 주소로 메일을 보낼 수 없습니다")
        logger.warning("[셀프케어] %s 발송 실패 user_id=%s: %s", what, user_id, e)
        await notify_error(f"셀프케어 {what} 발송", e)
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail="메일을 보내지 못했습니다")


async def _lock(db: asyncpg.Connection, user_id: int) -> asyncpg.Record:
    """보낼 수 있는 사람인지 보고 행을 잠근다 — 동시에 두 번 눌러도 횟수를 넘지 않게."""
    row = await db.fetchrow(_ROW_SQL + " FOR UPDATE", user_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="등록되어 있지 않습니다")
    if await stop_reason(db, user_id):
        raise HTTPException(status.HTTP_402_PAYMENT_REQUIRED, detail="구독이 필요합니다")
    return row


async def _enqueue(
    db: asyncpg.Connection, user_id: int, kind: str, to: str, mail: Mail, key: str, now: datetime,
    hold: timedelta = _HOLD, give_up_after: timedelta = outbox.GIVE_UP_AFTER
):
    row_id = await outbox.enqueue(
        db, user_id, kind, to, mail, dedupe_key=key, now=now,
        first_try_at=now + hold, expires_at=now + give_up_after)
    return {"id": row_id, "user_id": user_id, "kind": kind, "dedupe_key": key}, to, mail


async def _check_times(db: asyncpg.Connection, user_id: int, kind: str, now: datetime) -> None:
    times = await db.fetchval(
        """SELECT count(DISTINCT created_at) FROM self_care_messages
            WHERE user_id = $1 AND kind = $2 AND status IN ('sent', 'sending') AND created_at > $3""",
        user_id, kind, now - timedelta(days=1))
    if times >= DAILY_LIMIT:
        raise HTTPException(status.HTTP_409_CONFLICT, detail="하루에 보낼 수 있는 횟수를 넘었습니다")


async def _contacts(db: asyncpg.Connection, user_id: int) -> list[str]:
    contacts = await outbox.mail_contacts(db, user_id)
    if not contacts:
        raise bad_request("보낼 수 있는 연락받을 분이 없습니다")
    return contacts


async def _refuse_url(db: asyncpg.Connection, user_id: int, locale: str, to_hash: str, now: datetime) -> str:
    return await make_link(db, user_id, "refuse", locale=locale, now=now, value_hash=to_hash)


async def _queue_sos(
    db: asyncpg.Connection, user_id: int, location: LocationPayload | None, note: str | None, now: datetime
) -> Waiting:
    async with db.transaction():
        row = await _lock(db, user_id)
        contacts = await _contacts(db, user_id)
        await _check_times(db, user_id, "sos", now)
        profile, tz = decrypt_json(row["profile_enc"]), outbox.zone(row["tz"])
        where = location and (
            outbox.map_url(location.latitude, location.longitude),
            min(location.captured_at or now, now).astimezone(tz))
        waiting = []
        for to in contacts:
            to_hash = keyed_hash(contact_key("email", to))
            mail = sos_mail(
                row["locale"], profile["nickname"], now.astimezone(tz), note, profile["message"], location=where,
                refuse_url=await _refuse_url(db, user_id, row["locale"], to_hash, now))
            key = f"sos:{user_id}:{int(now.timestamp() * 1000)}:{to_hash}"
            waiting.append(await _enqueue(db, user_id, "sos", to, mail, key, now, _SOS_HOLD, _SOS_RETRY))
        return waiting


async def _queue_test(db: asyncpg.Connection, user_id: int, now: datetime) -> Waiting:
    async with db.transaction():
        row = await _lock(db, user_id)
        if not row["profile_enc"]:
            raise bad_request("내 이메일이 없습니다")  # 다른 사람에게 연락하지 않기
        await _check_times(db, user_id, "test", now)
        profile = decrypt_json(row["profile_enc"])
        mail = trial_mail(
            row["locale"], profile["nickname"], row["contact_after_days"], profile["message"],
            location=outbox.last_location(row))
        return [await _enqueue(
            db, user_id, "test", profile["my_email"], mail, f"test:{user_id}:{int(now.timestamp() * 1000)}", now)]


async def _queue_message(db: asyncpg.Connection, user_id: int, text: str | None, now: datetime) -> Waiting:
    """받을 분마다 한 줄씩 넣는다. 방금 보낸 글이면 빈 목록."""
    async with db.transaction():
        row = await _lock(db, user_id)
        contacts = await _contacts(db, user_id)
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
                refuse_url=await _refuse_url(db, user_id, row["locale"], to_hash, now))
            key = f"{prefix}{int(now.timestamp() * 1000)}:{to_hash}"
            waiting.append(await _enqueue(db, user_id, "message", to, mail, key, now))
        return waiting


async def _send_first(
    db: asyncpg.Connection, what: str, waiting: Waiting, now: datetime, give_up_seconds: float = _GIVE_UP_SECONDS
) -> None:
    """한 통이 나갈 때까지 차례로 보낸다. 나가면 나머지를 매분 작업에 넘기고, 모두 실패하면 MailError."""
    started = time.monotonic()
    ids = [m["id"] for m, _, _ in waiting]
    error: MailError | None = None
    for m, to, mail in waiting:
        for last_try in (False, True):
            if time.monotonic() - started > give_up_seconds:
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
            logger.info("[셀프케어] %s user_id=%s %d곳", what, m["user_id"], len(waiting))
            return
    raise error or MailError("보내기 시간 초과")
