"""대상자 위치 공유 — 안부 알림을 탭한 대상자가 현재 위치만 보호자에게 보낸다.

⚠️ **안부 보고(POST /heartbeat)가 아니다.** last_seen·suspicious_count·경고 상태를 건드리지 않는다.
건드리면 iOS 정각 트리거·Android v2 구제·미수신 체크가 `last_seen < 오늘 로컬 자정` 필터로 그 기기를
그날 건너뛰어 정시 안부가 사라진다(heartbeat_service의 last_seen 주석 참조). 안부는 안부 경로가 따로 보낸다.

위치는 긴급 위치와 같은 `notification_events`의 location_* 칸에 저장되어 **기기 로컬 자정 정리 때 함께
삭제된다**(scheduler의 notification_events 정리) — 보관 정책이 긴급 위치와 같다.
"""
import logging
from datetime import datetime, timezone

import asyncpg

from i18n.messages import get_message
from models.emergency import LocationPayload
from services import push_service
from services.heartbeat_service import (
    _get_active_guardians,
    _get_invite_code,
    _push_to_guardians,
    _save_notification_event,
)
from services.self_care_location import save_last_location

logger = logging.getLogger(__name__)

# 보호자 알림 설정에서 '정보' 스위치를 따른다(긴급 아님 — DND도 지킨다).
_LEVEL = "info"


async def process_location_share(
    db: asyncpg.Connection,
    user_id: int,
    device_id: str,
    location: LocationPayload,
) -> dict:
    invite_code = await _get_invite_code(db, user_id)
    # 나를 위한 안부를 쓰면 보호자가 없어도 마지막 위치 1건을 남긴다(30일, services/self_care_location.py).
    saved = await save_last_location(db, user_id, location, datetime.now(timezone.utc))

    linked = await db.fetchval(
        "SELECT count(*) FROM guardians WHERE subject_user_id = $1", user_id,
    )
    if not linked:
        # 보낼 사람이 없으면 알림 기록도 남기지 않는다 — 아무도 읽지 않을 위치를 남길 이유가 없다.
        logger.info(f"[위치 공유] user_id={user_id} 연결된 보호자 없음 — 발송 생략, 마지막 위치 저장={saved}")
        return {"status": "ok", "guardians": 0, "saved": saved}

    await _save_notification_event(
        db, user_id, invite_code,
        _LEVEL,
        get_message("ko_KR", "push_location_share_title"),
        get_message("ko_KR", "push_location_share_body"),
        message_key="location_share",
        location_lat=location.latitude,
        location_lng=location.longitude,
        location_accuracy=location.accuracy_meters,
        location_captured_at=location.captured_at,
    )

    guardians = await _get_active_guardians(db, user_id)
    lat, lng, acc = location.latitude, location.longitude, location.accuracy_meters
    await _push_to_guardians(
        db, guardians, _LEVEL,
        lambda token, locale, alias: push_service.push_location_share(
            token, user_id, invite_code=invite_code, locale=locale, alias=alias,
            lat=lat, lng=lng, accuracy=acc,
        ),
    )

    logger.info(
        f"[위치 공유] user_id={user_id} device_id={device_id} "
        f"연결 보호자 {linked}명 / 발송 대상 {len(guardians)}명"
    )
    return {"status": "ok", "guardians": int(linked), "saved": saved}
