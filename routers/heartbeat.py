from fastapi import APIRouter, Depends
import asyncpg

from database import get_db
from middleware.auth import get_current_user
from models.heartbeat import HeartbeatIn, HeartbeatOut
from services import push_service
from services.heartbeat_service import process_heartbeat

router = APIRouter(prefix="/api/v1", tags=["heartbeat"])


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
    return HeartbeatOut(**result)
