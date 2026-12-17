"""/api/v1/self-care — "나를 위한 안부"(셀프케어). 앱이 이미 이 모양으로 만들어져 있다.

앱이 알아듣는 상태 코드: 404 = 이 서버는 지원하지 않음(앱이 기능을 숨긴다) / 402 = 구독 필요 / 409 = 인원 한도 /
410 = 다시 인증 / 429 = 너무 많음 / 400 = (인증번호 확인에서만) 번호가 틀림.
"""
from datetime import datetime, timezone

import asyncpg
from fastapi import APIRouter, Depends, HTTPException

from config import CHECK_EMAIL_RATE_LIMIT
from database import get_db
from middleware import rate_limit
from middleware.auth import require_guardian
from models.self_care import (
    CheckEmailIn, CheckEmailOut, ConfirmAliveIn, ConfirmEmailIn, ConfirmEmailOut, PreviewOut, SelfCareIn,
    SendMessageIn, VerifyEmailIn, VerifyEmailOut,
)
from services import (
    self_care_alive, self_care_crypto, self_care_domain, self_care_message, self_care_service, self_care_verify,
)
from services.self_care_rules import clean_email


async def _require_enabled() -> None:
    """스위치(SELF_CARE_ENABLED)가 꺼져 있거나 암호화 열쇠가 없으면 없는 주소로 답한다."""
    if not self_care_crypto.is_enabled():
        raise HTTPException(status_code=404, detail="Not Found")


router = APIRouter(prefix="/api/v1/self-care", tags=["self-care"], dependencies=[Depends(_require_enabled)])


@router.get("")
async def get_self_care(
    user: dict = Depends(require_guardian),
    db: asyncpg.Connection = Depends(get_db),
):
    return await self_care_service.get_self_care(db, user["user_id"])


@router.put("")
async def save_self_care(
    body: SelfCareIn,
    user: dict = Depends(require_guardian),
    db: asyncpg.Connection = Depends(get_db),
):
    return await self_care_service.save_self_care(db, user["user_id"], body)


@router.delete("", status_code=204)
async def stop_self_care(
    user: dict = Depends(require_guardian),
    db: asyncpg.Connection = Depends(get_db),
):
    async with db.transaction():
        await self_care_service.delete_self_care(db, user["user_id"])


@router.post("/pause")
async def pause(
    user: dict = Depends(require_guardian),
    db: asyncpg.Connection = Depends(get_db),
):
    return {"status": await self_care_service.set_paused(db, user["user_id"], True)}


@router.post("/resume")
async def resume(
    user: dict = Depends(require_guardian),
    db: asyncpg.Connection = Depends(get_db),
):
    return {"status": await self_care_service.set_paused(db, user["user_id"], False)}


@router.post("/confirm")
async def confirm(
    body: ConfirmAliveIn = ConfirmAliveIn(),
    user: dict = Depends(require_guardian),
    db: asyncpg.Connection = Depends(get_db),
):
    """본인이 앱을 열었거나 알림·[괜찮아요]를 눌렀다. 안부 보고(POST /heartbeat)가 아니다."""
    return await self_care_alive.confirm_from_app(db, user["user_id"], body.locale, datetime.now(timezone.utc))


@router.post("/verify-email", response_model=VerifyEmailOut)
async def verify_email(
    body: VerifyEmailIn,
    user: dict = Depends(require_guardian),
    db: asyncpg.Connection = Depends(get_db),
):
    return await self_care_verify.send_code(db, user["user_id"], body.email, body.locale)


@router.post("/verify-email/confirm", response_model=ConfirmEmailOut)
async def confirm_email(
    body: ConfirmEmailIn,
    user: dict = Depends(require_guardian),
    db: asyncpg.Connection = Depends(get_db),
):
    return {"token": await self_care_verify.confirm_code(db, user["user_id"], body.email, body.code)}


@router.post("/check-email", response_model=CheckEmailOut)
async def check_email(
    body: CheckEmailIn,
    user: dict = Depends(require_guardian),
    db: asyncpg.Connection = Depends(get_db),
):
    """연락받을 분을 추가하거나 바꿀 때 한 번 — @ 뒤쪽이 메일을 받는 곳인지. 메일은 보내지 않는다."""
    email = clean_email(body.email)
    await rate_limit.enforce(db, f"self_care_check_email:{user['user_id']}", CHECK_EMAIL_RATE_LIMIT)
    return {"deliverable": await self_care_domain.can_receive(email)}


@router.post("/message")
async def send_message(
    body: SendMessageIn = SendMessageIn(),
    user: dict = Depends(require_guardian),
    db: asyncpg.Connection = Depends(get_db),
):
    """[저장된 메시지 보내기]. 한 통이라도 실제로 나갔을 때만 200이다."""
    await self_care_message.send_message(db, user["user_id"], body.message, datetime.now(timezone.utc))
    return {"sent": True}


@router.post("/test-email")
async def send_test_email(
    user: dict = Depends(require_guardian),
    db: asyncpg.Connection = Depends(get_db),
):
    """[내 이메일로 시험 메일 받기] — 저장된 내용으로. 실제로 나갔을 때만 200이다."""
    await self_care_message.send_test(db, user["user_id"], datetime.now(timezone.utc))
    return {"sent": True}


@router.post("/preview", response_model=PreviewOut)
async def preview(
    body: SelfCareIn,
    user: dict = Depends(require_guardian),
    db: asyncpg.Connection = Depends(get_db),
):
    """연락받을 분께 갈 메일 — 화면에 쓰던 내용으로 만들고 저장하지 않는다."""
    return await self_care_message.preview(db, user["user_id"], body)
