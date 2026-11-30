import logging

from fastapi import APIRouter, Depends
import asyncpg

from database import get_db
from middleware.auth import get_current_user
from models.heartbeat import HeartbeatIn, HeartbeatOut
from services import android_v2, push_service
from services.heartbeat_service import process_heartbeat

router = APIRouter(prefix="/api/v1", tags=["heartbeat"])
logger = logging.getLogger(__name__)


@router.post("/heartbeat", response_model=HeartbeatOut)
async def heartbeat(
    body: HeartbeatIn,
    user: dict = Depends(get_current_user),
    db: asyncpg.Connection = Depends(get_db),
):
    # 보호자 푸시는 DB 작업이 끝난 뒤 **응답과 무관하게 백그라운드에서** 보낸다.
    # 예전에는 푸시 발송(FCM 왕복 수백 ms)을 기다리는 내내 DB 커넥션을 쥐고 있어 풀(10개)이
    # API 처리량의 천장이었다. 푸시 실패는 어차피 삼키므로(안부 수신 성공과 무관) 응답을 먼저 돌려도
    # 의미가 같다. 상세는 services/push_service.py의 "응답 뒤로 미루는 보호자 푸시" 주석.
    groups, token = push_service.begin_deferred_pushes()
    try:
        result = await process_heartbeat(db, user["user_id"], body.model_dump())
    finally:
        push_service.end_deferred_pushes(token)
        # 처리 도중 예외가 나도, 그 전에 이미 확정된 상태 변경(예: 경고 해소)의 푸시는 나가야 한다.
        push_service.spawn_deferred_pushes(groups)
    # Android FCM v2 서버 신호(체크리스트 Phase C ①) — **모든 응답 경로**(처리·중복·지난 기록)에 싣는다.
    # 앱은 안부를 매일 보내므로, 서버 스위치를 내리면 다음 안부 응답에서 전 기기가 정각 동작으로 돌아간다.
    # 조회 실패는 None — 앱은 이전 값을 유지한다(안부 수신 자체는 이미 끝났다).
    try:
        if body.v2_capable is True:
            await android_v2.mark_capable(db, user["user_id"], body.device_id)
        result["android_v2_active"] = await android_v2.is_active_for(db, user["user_id"], body.device_id)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[heartbeat] android_v2_active 조회 실패 device={body.device_id[:8]}: {e}")
    return HeartbeatOut(**result)
