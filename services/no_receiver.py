"""지금 이 사람의 안부를 받을 사람이 없는가 — 최종보고 §1-9·§7 (2026-12-18 결정).

**받을 사람 없음**: 안전 코드가 있는 사람(G+S·옛 대상자)인데
- 무료 체험·구독 중인 보호자가 한 명도 없고(연결된 보호자가 아직 없어도 해당),
- 나를 위한 안부도 이용 중이 아니다(등록·`status='active'`·**본인** 구독이 살아 있음).

⚠️ 본인 구독은 "받을 사람"을 정하지 않는다 — 본인 구독은 나를 위한 안부에만 쓰인다. 본인이 구독 중이어도
보호자가 없고 나를 위한 안부를 쓰지 않으면 받을 사람이 없다. 관리자의 나를 위한 안부 발송 정지
(`self_care_control.stopped_at`)는 보지 않는다 — 잠깐 멈춘 동안 모든 이용자가 "받을 사람 없음"으로 바뀌지 않게.

**안부 보내기는 멈추지 않는다.** 서버는 그대로 받아 기록하고(`heartbeat_logs`·`last_seen`), iOS 정시 트리거·Android
v2 구제 푸시도 그대로 보낸다 — 기록이 끊기면 뒤에 보호자가 결제·연결한 날 "며칠째 소식 없음" 거짓 경고가 난다
(백그라운드가 막힌 Android 기기는 v2가 유일한 트리거다). 달라지는 것:
- 응답·`/devices/me`의 `no_receiver=true` — 앱이 알림을 바꾼다(iOS "오늘의 안부를 기록했습니다", Android는 띄우지 않음).
- +60분·+2시간 본인 미전송 안내를 보내지 않는다(받을 사람이 없는데 재촉하지 않는다).

"구독 중인 보호자"의 정의는 `/devices/me`의 `reachable_guardian_count`와 같다(plan≠expired, expires_at>NOW) — 앱이
보고·긴급 버튼을 끄는 기준과 어긋나지 않게.
"""
from __future__ import annotations

import logging

import asyncpg

logger = logging.getLogger(__name__)

_ACTIVE = "s.plan <> 'expired' AND s.expires_at > NOW()"

_NO_RECEIVER_SQL = f"""
    SELECT u.id FROM users u
     WHERE u.id = ANY($1::int[])
       AND u.invite_code IS NOT NULL
       AND NOT EXISTS (SELECT 1 FROM guardians g
                         JOIN subscriptions s ON s.user_id = g.guardian_user_id
                        WHERE g.subject_user_id = u.id AND {_ACTIVE})
       AND NOT EXISTS (SELECT 1 FROM self_care sc
                         JOIN subscriptions s ON s.user_id = sc.user_id
                        WHERE sc.user_id = u.id AND sc.status = 'active' AND {_ACTIVE})
"""


async def no_receiver_user_ids(db: asyncpg.Connection, user_ids) -> set[int]:
    """주어진 사용자 중 지금 안부를 받을 사람이 없는 사람."""
    ids = sorted({int(u) for u in user_ids})
    if not ids:
        return set()
    rows = await db.fetch(_NO_RECEIVER_SQL, ids)
    return {r["id"] for r in rows}


async def has_no_receiver(db: asyncpg.Connection, user_id: int) -> bool:
    return bool(await no_receiver_user_ids(db, [user_id]))


async def notify_subscription_ended(
    db: asyncpg.Connection, user_id: int, fcm_token: str | None, locale: str | None,
) -> str:
    """구독(무료 체험 포함)이 끝난 날의 알림 — 보낸 종류를 돌려준다.

    - 안전 코드가 있고, 결제한 보호자 덕에 안부가 계속 전해지며, 본인이 지켜보는 사람도 없고, 나를 위한 안부도
      쓰지 않는다 → 보내지 않는다(본인에게 달라지는 것이 없다). 앱이 대시보드 만료 카드를 감추는 조건
      (`coveredByPayingGuardian`)과 같다.
    - 그 밖 → 기존 "프리미엄 구독이 만료되었습니다."
    """
    from services import push_service

    if not fcm_token:
        return "no_token"
    covered = await db.fetchval(
        f"""SELECT u.invite_code IS NOT NULL
                   AND EXISTS (SELECT 1 FROM guardians g JOIN subscriptions s ON s.user_id = g.guardian_user_id
                                WHERE g.subject_user_id = u.id AND {_ACTIVE})
                   AND NOT EXISTS (SELECT 1 FROM guardians w WHERE w.guardian_user_id = u.id)
                   AND NOT EXISTS (SELECT 1 FROM self_care sc WHERE sc.user_id = u.id)
              FROM users u WHERE u.id = $1""",
        user_id,
    )
    if covered:
        return "skip"
    await push_service.push_subscription_expired(fcm_token, locale=locale or "ko_KR")
    return "expired"
