import asyncio
import logging
from datetime import datetime, timezone

import asyncpg

from i18n.messages import get_message
from models.emergency import LocationPayload
from services import alert_service, push_service
from services.alert_service import get_guardian_settings, should_send, should_push
from services.heartbeat_service import (
    _save_notification_event,
    _get_active_guardians,
    _get_invite_code,
)
from services.self_care_location import save_last_location
from services.self_care_message import send_sos

logger = logging.getLogger(__name__)


async def process_emergency(
    db: asyncpg.Connection,
    user_id: int,
    device_id: str,
    location: LocationPayload | None = None,
    message: str | None = None,
    to_guardians: bool = True,
    to_contact: bool = False,
) -> dict:
    """대상자가 긴급 도움 요청 버튼을 눌렀을 때.

    ⚠️ 보호자가 먼저다. 연락받을 분(나를 위한 안부)께 가는 메일은 업체를 기다리므로 그 뒤에 보내고, 거기서 무엇이
    실패해도 이 요청은 성공으로 답한다 — 실패로 답하면 이미 보호자에게 간 요청을 "전송 실패"로 안내하게 된다.
    """
    now_dt = datetime.now(timezone.utc)
    # 사용자 메시지 정규화 — 공백만 있으면 없는 것으로 간주
    note = (message or "").strip() or None

    sent_guardians = await _notify_guardians(db, user_id, device_id, location, note, now_dt) if to_guardians else 0
    if location:
        await save_last_location(db, user_id, location, now_dt)
    sent_contact = await send_sos(db, user_id, location=location, note=note, now=now_dt) if to_contact else False

    return {
        "status": "ok", "message": "긴급 알림이 발송되었습니다",
        "sent_guardians": sent_guardians, "sent_contact": sent_contact,
    }


async def _notify_guardians(
    db: asyncpg.Connection, user_id: int, device_id: str, location: LocationPayload | None, note: str | None,
    now_dt: datetime,
) -> int:
    """경고와 알림 기록을 남기고 보호자 전원에게 푸시한다 → 실제로 나간 수.
    location이 있으면 notification_events에 좌표를 저장하고 FCM data에도 포함.
    note(대상자가 함께 남긴 말)가 있으면 message_params.note로 저장하고,
    보호자 푸시 본문을 대상자 원문으로 치환한다(방식 A — 번역 없이 육성 그대로 전달).
    긴급 위치와 동일하게 긴급 이벤트에 종속된 휘발성 데이터로, 자정 정리 시 함께 삭제된다."""
    # 1. 대상자 정보 조회
    invite_code = await _get_invite_code(db, user_id)

    # 2. 대상자 기기 last_seen 조회
    dev_row = await db.fetchrow(
        "SELECT last_seen FROM devices WHERE user_id = $1 AND device_id = $2",
        user_id, device_id,
    )
    last_seen_dt = dev_row["last_seen"] if dev_row else now_dt

    # 3. urgent alert 즉시 생성 (기존 경고 에스컬레이션 무시)
    alert_id = await alert_service.create_alert(
        db, user_id, "urgent", last_seen_dt, days_inactive=0,
    )
    # note에 emergency 표시
    await db.execute(
        "UPDATE alerts SET note = 'emergency_request' WHERE id = $1",
        alert_id,
    )

    # 4. notification_event 저장 (위치 포함 가능)
    loc_lat = location.latitude if location else None
    loc_lng = location.longitude if location else None
    loc_acc = location.accuracy_meters if location else None
    loc_cap = location.captured_at if location else None

    await _save_notification_event(
        db, user_id, invite_code,
        "urgent",
        get_message("ko_KR", "push_emergency_title"),
        get_message("ko_KR", "push_emergency_body"),
        message_key="emergency",
        message_params={"note": note} if note else None,
        location_lat=loc_lat,
        location_lng=loc_lng,
        location_accuracy=loc_acc,
        location_captured_at=loc_cap,
    )

    # 5. 활성 보호자에게 긴급 Push 발송 (DND 무시 — urgent 등급)
    guardians = await _get_active_guardians(db, user_id)
    sent = 0
    if guardians:
        coros = []
        for g in guardians:
            settings = await get_guardian_settings(db, g["guardian_user_id"])
            # urgent는 should_send/should_push 모두 True 반환
            if not should_send(settings, "urgent"):
                continue
            locale = g.get("locale") or "ko_KR"
            coros.append(
                push_service.push_emergency(
                    g["fcm_token"], user_id,
                    invite_code=invite_code, locale=locale,
                    lat=loc_lat, lng=loc_lng, accuracy=loc_acc,
                    message=note,
                    # 이 경로는 _push_to_guardians를 쓰지 않고 직접 순회하므로
                    # alias를 여기서 직접 넘겨야 한다 (누락 시 제목에 별칭 미표시)
                    alias=g.get("alias"),
                )
            )
        if coros:
            sent = sum(r is True for r in await asyncio.gather(*coros, return_exceptions=True))

    logger.info(
        f"[긴급 도움 요청] user_id={user_id}, alert_id={alert_id}, "
        f"보호자 {len(guardians)}명 중 {sent}명 발송, location={'O' if location else 'X'}"
    )

    return sent
