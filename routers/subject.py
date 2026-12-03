from fastapi import APIRouter, Depends
import asyncpg

from database import get_db
from middleware.auth import require_guardian
from middleware import rate_limit
from models.guardian import (
    SubjectLinkIn, SubjectLinkOut, SubjectListOut, SubjectOut, AlertSummary, StepHistoryOut,
    SubjectAliasSyncIn,
)
from services.subject_service import (
    link_subject, get_subjects, unlink_subject, get_step_history_for_subject, sync_aliases,
)
from config import LINK_RATE_LIMIT

router = APIRouter(prefix="/api/v1/subjects", tags=["subjects"])


@router.post("/link", response_model=SubjectLinkOut)
async def link(
    body: SubjectLinkIn,
    user: dict = Depends(require_guardian),
    db: asyncpg.Connection = Depends(get_db),
):
    # 인증된 보호자(user_id) 기준 rate limit — invite_code 무차별 열거 시도 차단.
    await rate_limit.enforce(db, f"link:{user['user_id']}", LINK_RATE_LIMIT)
    result = await link_subject(db, user["user_id"], body.invite_code)
    s = result["subject"]
    alert = AlertSummary(**s["alert"]) if s["alert"] else None
    return SubjectLinkOut(
        guardian_id=result["guardian_id"],
        subject=SubjectOut(
            guardian_id=s["guardian_id"],
            user_id=s["user_id"],
            invite_code=s["invite_code"],
            last_seen=s["last_seen"],
            status=s["status"],
            alert=alert,
            share_steps=s.get("share_steps", True),
        ),
    )


@router.get("", response_model=SubjectListOut)
async def list_subjects(
    user: dict = Depends(require_guardian),
    db: asyncpg.Connection = Depends(get_db),
):
    result = await get_subjects(db, user["user_id"])
    subjects = []
    for s in result["subjects"]:
        alert = AlertSummary(**s["alert"]) if s["alert"] else None
        subjects.append(
            SubjectOut(
                guardian_id=s["guardian_id"],
                user_id=s["user_id"],
                invite_code=s["invite_code"],
                last_seen=s["last_seen"],
                status=s["status"],
                alert=alert,
                device_id=s.get("device_id"),
                heartbeat_hour=s.get("heartbeat_hour", 18),
                heartbeat_minute=s.get("heartbeat_minute", 0),
                battery_level=s.get("battery_level"),
                weekly_steps=s.get("weekly_steps", []),
                utc_offset_minutes=s.get("utc_offset_minutes"),
                share_steps=s.get("share_steps", True),
            )
        )
    return SubjectListOut(
        subjects=subjects,
        max_subjects=result["max_subjects"],
        can_add_more=result["can_add_more"],
        subscription_active=result["subscription_active"],
    )


@router.put("/aliases")
async def put_aliases(
    body: SubjectAliasSyncIn,
    user: dict = Depends(require_guardian),
    db: asyncpg.Connection = Depends(get_db),
):
    """대상자 별칭 동기화 — 보호자 Push 본문에 "누구의 알림인지"를 표시하기 위함.

    개별 저장(1개짜리 맵)과 앱 업데이트 후 백필(맵 전체)이 같은 경로를 쓴다.
    별칭이 없으면 Push는 기존 정형 문구 그대로 나가므로, 이 호출이 실패해도
    앱 기능에는 영향이 없다(클라는 fire-and-forget으로 호출한다).
    """
    updated = await sync_aliases(db, user["user_id"], body.aliases)
    return {"updated": updated}


@router.delete("/{guardian_id}/unlink")
async def unlink(
    guardian_id: int,
    user: dict = Depends(require_guardian),
    db: asyncpg.Connection = Depends(get_db),
):
    await unlink_subject(db, guardian_id, user["user_id"])
    return {"message": "대상자 연결이 해제되었습니다"}


@router.get("/{subject_user_id}/step-history", response_model=StepHistoryOut)
async def step_history(
    subject_user_id: int,
    days: int = 30,
    user: dict = Depends(require_guardian),
    db: asyncpg.Connection = Depends(get_db),
):
    # 7 ≤ days ≤ 30 으로 제한
    days = max(7, min(30, days))
    history = await get_step_history_for_subject(
        db, guardian_user_id=user["user_id"], subject_user_id=subject_user_id, days=days,
    )
    return StepHistoryOut(step_history=history)
