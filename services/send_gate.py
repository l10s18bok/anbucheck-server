"""구독이 끝나 안부 보내기가 멈췄는가 — 최종보고 §1-9·§7.

**멈춤 조건**: 안전 코드가 있는 보호자(G+S)인데 **본인 구독도, 나를 지켜보는 보호자 중 누구의 구독도**
살아 있지 않을 때. 한 명이라도 구독 중이면 멈추지 않는다.

- 순수 대상자(role=subject, 옛 S 모드)는 구독을 살 수 없으므로 멈춤으로 보지 않는다(기존 동작 그대로).
- 서버는 멈춘 사람의 안부도 **그대로 받아 기록한다**(`heartbeat_logs`·`last_seen`). 기록을 멈추면
  정시·+10분·+60분·+2시간 푸시가 매일 나가고, 다시 구독한 날 "며칠째 소식 없음" 거짓 경고가 생긴다.
- 멈춘 사람에게 달라지는 것: 응답의 `blocked=true`(앱이 "전달 완료" 대신 멈춤 안내를 띄운다),
  +60분·+2시간 본인 미전송 안내를 보내지 않음. 보호자 푸시·셀프케어는 원래 구독 조건으로 이미 멈춘다.
- "구독이 살아 있다"의 정의는 `heartbeat_service._get_active_guardians`와 같다(plan≠expired, expires_at>NOW).
"""
from __future__ import annotations

import logging

import asyncpg

logger = logging.getLogger(__name__)

_ACTIVE = "s.plan <> 'expired' AND s.expires_at > NOW()"

_BLOCKED_SQL = f"""
    SELECT u.id FROM users u
     WHERE u.id = ANY($1::int[])
       AND u.role = 'guardian' AND u.invite_code IS NOT NULL
       AND NOT EXISTS (SELECT 1 FROM subscriptions s WHERE s.user_id = u.id AND {_ACTIVE})
       AND NOT EXISTS (SELECT 1 FROM guardians g
                         JOIN subscriptions s ON s.user_id = g.guardian_user_id
                        WHERE g.subject_user_id = u.id AND {_ACTIVE})
"""


async def blocked_user_ids(db: asyncpg.Connection, user_ids) -> set[int]:
    """주어진 사용자 중 안부 보내기가 멈춘 사람."""
    ids = sorted({int(u) for u in user_ids})
    if not ids:
        return set()
    rows = await db.fetch(_BLOCKED_SQL, ids)
    return {r["id"] for r in rows}


async def is_blocked(db: asyncpg.Connection, user_id: int) -> bool:
    return bool(await blocked_user_ids(db, [user_id]))


async def notify_subscription_ended(
    db: asyncpg.Connection, user_id: int, fcm_token: str | None, locale: str | None, *, was_trial: bool,
) -> str:
    """구독(무료 체험 포함)이 끝난 날의 알림 하나 — 받는 사람에 따라 문구를 고른다. 보낸 종류를 돌려준다.

    - 안부가 멈춘 사람(G+S, 지켜보는 보호자도 구독 없음) → "…안부 보내기가 멈췄습니다. 구독하면 다시 시작됩니다."
    - 안전 코드가 있고 결제한 보호자 덕에 안부가 계속 가는데, 본인이 지켜보는 사람도 없다 → 보내지 않는다
      (본인에게 달라지는 것이 없다).
    - 그 밖(보호자 역할만 하는 사람, 지켜보는 사람이 있는 사람) → 기존 "프리미엄 구독이 만료되었습니다."
    """
    from services import push_service

    if not fcm_token:
        return "no_token"
    locale = locale or "ko_KR"
    has_code = await db.fetchval(
        "SELECT invite_code IS NOT NULL FROM users WHERE id = $1", user_id,
    )
    if has_code:
        if await is_blocked(db, user_id):
            await push_service.push_send_paused(fcm_token, locale=locale, was_trial=was_trial)
            return "paused"
        watches = await db.fetchval(
            "SELECT EXISTS (SELECT 1 FROM guardians WHERE guardian_user_id = $1)", user_id,
        )
        if not watches:
            return "skip"
    await push_service.push_subscription_expired(fcm_token, locale=locale)
    return "expired"


async def record_ack(db: asyncpg.Connection, user_id: int, device_id: str, blocked: bool) -> None:
    """이 기기가 받은 안부 응답의 `blocked`를 적는다 — 바뀔 때만 쓴다(안부마다 UPDATE 하지 않게)."""
    await db.execute(
        "UPDATE devices SET send_blocked_ack = $3 WHERE user_id = $1 AND device_id = $2 AND send_blocked_ack <> $3",
        user_id, device_id, blocked,
    )


async def acked_device_pks(db: asyncpg.Connection, dev_pks: list[int]) -> set[int]:
    """멈춤 응답을 이미 받은 기기 pk."""
    if not dev_pks:
        return set()
    rows = await db.fetch(
        "SELECT id FROM devices WHERE id = ANY($1::int[]) AND send_blocked_ack", dev_pks)
    return {r["id"] for r in rows}
