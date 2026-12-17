"""셀프케어 — 본인이 확인되는 모든 경로(앱 열기·알림 누르기·[괜찮아요]·사람 흔적이 있는 안부)가 지나는 곳.

⚠️ `devices.last_seen`으로 대신 판정하지 말 것 — 흔적이 하나도 없는 안부(suspicious)에도 갱신된다.
⚠️ 잠시 멈춘 사람도 확인 시각은 남기지만 멈춤은 풀지 않는다. 풀기는 `/resume`만 한다.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta, tzinfo

import asyncpg
from fastapi import HTTPException, status

from i18n.messages import get_message
from services import self_care_outbox as outbox
from services.self_care_crypto import is_enabled

logger = logging.getLogger(__name__)


async def confirm_alive(db: asyncpg.Connection, user_id: int, now: datetime) -> asyncpg.Record | None:
    """지금 확인됐다 — 세던 날짜와 연락 예정을 없앤다. 등록하지 않았으면 None, 아니면 **바꾸기 전** 값.

    `contact_sent_at`은 여기서 비우지 않는다. 안부가 앱보다 먼저 도착해도 앱을 열었을 때 "연락드렸습니다"를 알릴 수
    있어야 해서다. 앱이 확인을 보내면(confirm_from_app) 비우고, 새로 세기 시작할 때도 비운다(self_care_daily).
    """
    return await db.fetchrow(
        """UPDATE self_care sc
              SET last_proof_at = GREATEST(sc.last_proof_at, $2), missed_days = 0,
                  contact_due_at = NULL, contact_queued_at = NULL
             FROM (SELECT user_id, missed_days, contact_after_days, contact_sent_at, locale
                     FROM self_care WHERE user_id = $1 FOR UPDATE) old
            WHERE sc.user_id = old.user_id
        RETURNING old.*""",
        user_id, now,
    )


async def confirm_from_heartbeat(
    db: asyncpg.Connection, user_id: int, *, now: datetime, past_day: date | None, tz: tzinfo
) -> None:
    """사람 흔적이 있는 안부가 왔다. past_day는 뒤늦게 도착한 지난 기록의 날짜(오늘 기록이면 None).

    지난 기록은 **그 날짜까지만** 확인된 것으로 보고, 그 뒤에 센 날은 남긴다.
    안부 저장과 같은 트랜잭션에서 부르되 여기서 난 오류가 안부 수신을 막지 않게 한다.
    """
    if not is_enabled():
        return
    try:
        async with db.transaction():
            if past_day is None:
                await confirm_alive(db, user_id, now)
                return
            await db.execute(
                """UPDATE self_care sc
                      SET last_proof_at = GREATEST(sc.last_proof_at, $2), missed_days = n.missed,
                          contact_due_at = CASE WHEN n.missed >= sc.contact_after_days THEN sc.contact_due_at END,
                          contact_queued_at = CASE WHEN n.missed >= sc.contact_after_days THEN sc.contact_queued_at END
                     FROM (SELECT user_id,
                                  LEAST(missed_days, GREATEST(COALESCE(last_counted_date - $3::date, 0), 0)) AS missed
                             FROM self_care WHERE user_id = $1 FOR UPDATE) n
                    WHERE sc.user_id = n.user_id""",
                # 그날이 끝나기 직전 — 날짜만 뜻이 있다.
                user_id, datetime.combine(past_day, time.max, tzinfo=tz) - timedelta(seconds=1), past_day,
            )
    except Exception as e:  # noqa: BLE001
        logger.error("[셀프케어] 안부로 확인 실패 user_id=%s: %r", user_id, e)


async def confirm_from_app(db: asyncpg.Connection, user_id: int, locale: str | None, now: datetime) -> dict:
    """POST /self-care/confirm. 앱은 missed_days를 **확인되기 전의 날수**로 읽고, message가 비면 자기 문구를 쓴다."""
    async with db.transaction():
        old = await confirm_alive(db, user_id, now)
        if old is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="등록되어 있지 않습니다")
        await db.execute("UPDATE self_care SET contact_sent_at = NULL WHERE user_id = $1", user_id)

    missed, after, contacted = old["missed_days"], old["contact_after_days"], old["contact_sent_at"]
    safe_sent = await tell_safe(db, user_id, contacted, now)
    message = ""
    if contacted or (after and missed >= after):
        message = get_message(locale or old["locale"], "self_care_confirm_last")
    elif missed:
        message = get_message(locale or old["locale"], "self_care_confirm_normal")
    if missed:
        logger.info("[셀프케어] 본인 확인 user_id=%s %d일째", user_id, missed)
    return {
        "missed_days": missed,
        "message": message,
        "contact_sent_at": contacted.strftime("%Y-%m-%dT%H:%M:%SZ") if contacted else None,
        # 메일은 1분 안에 나간다. 앱은 이 값이 참일 때만 "무사하다는 소식도 전했습니다"를 보여 준다.
        "safe_sent": safe_sent,
    }


async def confirm_from_mail(db: asyncpg.Connection, user_id: int, now: datetime) -> bool | None:
    """본인 메일의 확인 페이지에서 [괜찮아요]를 눌렀다. 무사 소식을 전하면 True, 그만둔 사람이면 None.

    연락 기록은 남긴다 — 앱을 열었을 때 연락했다고 알려야 한다.
    """
    old = await confirm_alive(db, user_id, now)
    if old is None:
        return None
    logger.info("[셀프케어] 메일에서 본인 확인 user_id=%s %d일째", user_id, old["missed_days"])
    return await tell_safe(db, user_id, old["contact_sent_at"], now)


async def tell_safe(db: asyncpg.Connection, user_id: int, contacted_at: datetime | None, now: datetime) -> bool:
    """연락한 분께 무사 소식을 보내게 하고, 보내기로 했는지 돌려준다.

    ⚠️ 확인 트랜잭션이 끝난 뒤에 부른다 — 여기서 실패해도 확인은 남고, 매분 작업이 다시 넣는다.
    """
    if contacted_at is None:
        return False
    try:
        await outbox.queue_safe_mail(db, now, user_id)
        return await outbox.was_told_safe(db, user_id, contacted_at)
    except Exception as e:  # noqa: BLE001
        logger.error("[셀프케어] 무사 메일 만들기 실패 user_id=%s: %r", user_id, e)
        return False
