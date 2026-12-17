"""나를 위한 안부 발송 차단의 상태 조회와 스위치(services/self_care_guard.py). X-Admin-Key로 보호한다.

응답에는 사람 수만 있고 누구인지는 없다.
"""
import logging
from datetime import datetime, timezone

import asyncpg
from fastapi import APIRouter, Depends, Query

from database import get_db
from routers.admin_diag import _verify_admin
from services import self_care_guard as guard
from services.notify import notify_attention

router = APIRouter(prefix="/api/v1/admin/self-care", tags=["admin_self_care"], dependencies=[Depends(_verify_admin)])
logger = logging.getLogger(__name__)


@router.get("")
async def state(db: asyncpg.Connection = Depends(get_db)):
    return await guard.read(db, datetime.now(timezone.utc))


@router.post("/contact-hold")
async def contact_hold(
    on: bool = Query(..., description="true면 연락 메일만 멈춘다. false면 풀고 밀린 연락을 1분 안에 보낸다"),
    db: asyncpg.Connection = Depends(get_db),
):
    return await _switch(db, guard.set_hold, on, "연락 메일")


@router.post("/stop")
async def stop(
    on: bool = Query(..., description="true면 자동으로 나가는 푸시와 메일을 모두 멈춘다(날짜 세기·본인 확인·인증번호는 계속)"),
    db: asyncpg.Connection = Depends(get_db),
):
    return await _switch(db, guard.set_stop, on, "푸시와 메일 전체")


async def _switch(db: asyncpg.Connection, change, on: bool, what: str) -> dict:
    now = datetime.now(timezone.utc)
    await change(db, on, now)
    logger.warning("[셀프케어] 관리자가 %s %s", what, "멈춤" if on else "다시 시작")
    if not on:  # 멈춤은 매분 작업이 1분 안에 알린다
        await notify_attention(f"**나를 위한 안부 — {what} 다시 시작**")
    return await guard.read(db, now)
