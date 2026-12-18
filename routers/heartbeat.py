import logging

from fastapi import APIRouter, Depends
import asyncpg

from database import get_db
from middleware.auth import get_current_user
from models.heartbeat import HeartbeatIn, HeartbeatOut
from services import android_v2, push_service, send_gate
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
    # v2 콜백을 가진 앱(1.3.8~)의 안부 → `supports_push_heartbeat`를 켠다. 업데이트 후 앱을 열지 않는
    # 대상자도 안부 한 번으로 v2 대상이 된다. 실패해도 안부 수신은 이미 끝났다.
    # ⚠️ 응답의 `android_v2_active`는 2026-12-05부터 **계산하지 않는다**(항상 null). 어떤 앱도 읽지 않는
    # 진단 값인데 안부마다 조회 1회를 썼다. 진단은 관리자 엔드포인트(`is_active_for`)로 한다.
    if body.v2_capable is True:
        try:
            await android_v2.mark_capable(db, user["user_id"], body.device_id)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[heartbeat] v2 지원 표시 실패 device={body.device_id[:8]}: {e}")
    # 중복 재전송(dedup) 응답에도 같은 값을 싣는다 — 빠지면 재시도한 요청만 "전달 완료"가 된다.
    result["blocked"] = await send_gate.is_blocked(db, user["user_id"])
    # 이 기기가 멈춤 응답을 받았다는 표시 — 받은 기기부터 정시·v2 푸시를 끊는다(scheduler._drop_blocked).
    try:
        await send_gate.record_ack(db, user["user_id"], body.device_id, result["blocked"])
    except Exception as e:  # noqa: BLE001 — 표시 실패가 안부 응답을 막으면 안 된다
        logger.warning(f"[heartbeat] 멈춤 표시 실패 device={body.device_id[:8]}: {e}")
    return HeartbeatOut(**result)
