"""셀프케어의 "마지막 위치" — 긴급 요청과 위치 공유로 받은 위치 1건을 남겨 소식이 끊겼을 때 메일에 넣는다.

알림 기록(notification_events)의 위치는 자정에 지워져 연락할 때는 남아 있지 않으므로 따로 둔다. 새 위치가 오면 덮어쓴다.
정기 안부에는 위치가 없다 — 본인이 직접 보낸 위치만 온다.
⚠️ 좌표는 암호문으로만 저장하고 로그에 남기지 않는다.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import asyncpg

from models.emergency import LocationPayload
from services.notify import notify_error_soon
from services.self_care_crypto import encrypt_json, is_enabled

logger = logging.getLogger(__name__)

KEEP = timedelta(days=30)


async def save_last_location(
    db: asyncpg.Connection, user_id: int, location: LocationPayload, now: datetime
) -> bool:
    """저장했으면 True. 등록하지 않았거나 내 구독이 끝났으면 저장하지 않는다(연락에 쓰이지 않을 위치다).

    여기서 난 오류가 보호자에게 가는 긴급 알림·위치 공유를 막지 않게 한다.
    """
    if not is_enabled():
        return False
    at = min(location.captured_at or now, now).astimezone(timezone.utc)
    try:
        result = await db.execute(
            """UPDATE self_care SET last_location_enc = $2, last_location_at = $3
                WHERE user_id = $1
                  AND EXISTS (SELECT 1 FROM subscriptions s WHERE s.user_id = $1
                                 AND s.plan <> 'expired' AND s.expires_at > $4)""",
            user_id,
            encrypt_json({
                "lat": location.latitude, "lng": location.longitude, "accuracy": location.accuracy_meters,
                "captured_at": at.strftime("%Y-%m-%dT%H:%M:%SZ"),
            }),
            at, now,
        )
    except Exception as e:  # noqa: BLE001
        logger.error("[셀프케어] 마지막 위치 저장 실패 user_id=%s: %r", user_id, e)
        notify_error_soon("셀프케어 마지막 위치 저장", e)
        return False
    return result == "UPDATE 1"


async def forget_old_locations(db: asyncpg.Connection, now: datetime) -> None:
    """30일이 지난 위치를 지운다. 소식이 끊겨 연락을 앞둔 사람의 것은 연락할 때까지 남긴다."""
    await db.execute(
        """UPDATE self_care sc SET last_location_enc = NULL, last_location_at = NULL
            WHERE sc.last_location_at < $1
              AND NOT (sc.status = 'active' AND sc.missed_days > 0 AND sc.contact_sent_at IS NULL
                       AND sc.contact_after_days IS NOT NULL
                       AND EXISTS (SELECT 1 FROM self_care_contacts c WHERE c.user_id = sc.user_id AND c.status = 'ok')
                       AND EXISTS (SELECT 1 FROM subscriptions s WHERE s.user_id = sc.user_id
                                      AND s.plan <> 'expired' AND s.expires_at > $2))""",
        now - KEEP, now)
