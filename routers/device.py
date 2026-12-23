import logging

from fastapi import APIRouter, Depends, HTTPException, status
import asyncpg

from config import HEARTBEAT_HOUR_MIN, HEARTBEAT_HOUR_MAX, STEPS_RATE_LIMIT
from database import get_db
from middleware import rate_limit
from middleware.auth import get_current_user, require_subject_feature
from models.device import (
    FcmTokenIn, HeartbeatScheduleIn, HeartbeatScheduleOut, DeviceInfoOut, StepsSnapshotIn,
    StepsBackfillIn, StepsBackfillOut, ShareStepsIn, ShareStepsOut,
)
from models.guardian import StepHistoryOut
from services import alert_service, no_receiver, push_service
from services.step_backfill import backfill_steps
from services.subject_service import record_steps_snapshot
from services.timezone_sync import validated_new_timezone

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/devices", tags=["devices"])


@router.get("/me", response_model=DeviceInfoOut)
async def get_my_device(
    user: dict = Depends(get_current_user),
    db: asyncpg.Connection = Depends(get_db),
):
    row = await db.fetchrow(
        "SELECT device_id, heartbeat_hour, heartbeat_minute, last_seen, android_v2_test FROM devices WHERE user_id = $1 ORDER BY updated_at DESC LIMIT 1",
        user["user_id"],
    )
    if row is None:
        raise HTTPException(status_code=404, detail="기기 정보를 찾을 수 없습니다")

    # 구독 활성 여부: 보호자는 본인 구독, 대상자는 연결된 보호자 중 활성 구독 존재 여부
    if user["role"] == "subject":
        sub_active = await db.fetchval(
            """SELECT EXISTS(
                 SELECT 1 FROM guardians g
                 JOIN subscriptions s ON s.user_id = g.guardian_user_id
                 WHERE g.subject_user_id = $1
                   AND s.plan != 'expired'
                   AND s.expires_at > NOW()
               )""",
            user["user_id"],
        )
    else:
        sub_active = await db.fetchval(
            "SELECT EXISTS(SELECT 1 FROM subscriptions WHERE user_id = $1 AND plan != 'expired' AND expires_at > NOW())",
            user["user_id"],
        )

    # 구독 플랜 조회 (보호자 본인만)
    sub_plan = None
    if user["role"] == "guardian":
        sub_plan = await db.fetchval(
            "SELECT plan FROM subscriptions WHERE user_id = $1 ORDER BY expires_at DESC LIMIT 1",
            user["user_id"],
        )

    # 연결된 보호자 수
    guardian_count = await db.fetchval(
        "SELECT COUNT(*) FROM guardians WHERE subject_user_id = $1",
        user["user_id"],
    ) or 0

    reachable_guardian_count = await db.fetchval(
        """SELECT COUNT(*) FROM guardians g
            WHERE g.subject_user_id = $1
              AND EXISTS (SELECT 1 FROM subscriptions s WHERE s.user_id = g.guardian_user_id
                             AND s.plan != 'expired' AND s.expires_at > NOW())""",
        user["user_id"],
    ) or 0

    # 보호자+대상자(G+S) 여부
    user_row = await db.fetchrow(
        "SELECT invite_code, share_steps FROM users WHERE id = $1", user["user_id"]
    )
    is_also_subject = (
        user["role"] == "guardian"
        and user_row is not None
        and user_row["invite_code"] is not None
    )
    invite_code = user_row["invite_code"] if user_row else None

    return DeviceInfoOut(
        device_id=row["device_id"],
        heartbeat_hour=row["heartbeat_hour"],
        heartbeat_minute=row["heartbeat_minute"],
        last_seen=row["last_seen"].isoformat() if row["last_seen"] else None,
        subscription_active=sub_active or False,
        subscription_plan=sub_plan,
        guardian_count=guardian_count,
        reachable_guardian_count=reachable_guardian_count,
        no_receiver=await no_receiver.has_no_receiver(db, user["user_id"]),
        is_also_subject=is_also_subject,
        invite_code=invite_code,
        android_v2_test=bool(row["android_v2_test"]),
        share_steps=bool(user_row["share_steps"]) if user_row else True,
    )


@router.put("/fcm-token")
async def update_fcm_token(
    body: FcmTokenIn,
    user: dict = Depends(get_current_user),
    db: asyncpg.Connection = Depends(get_db),
):
    # supports_push_heartbeat는 locale 유무와 무관하게 항상 기록한다 — 이 플래그가
    # 현재 실행 중인 클라를 반영해야 게이팅이 정확해진다(§구버전 하위호환).
    #
    # Android FCM v2 자동 제외(③)는 **토큰이 바뀌면 풀린다** — 재설치·새 앱 데이터라 v2 콜백이 다시 동작할
    # 수 있다. SET의 오른쪽은 갱신 전 값을 보므로 `fcm_token IS DISTINCT FROM $1`은 옛 토큰과의 비교다.
    _v2_reset = (
        "android_v2_excluded = CASE WHEN fcm_token IS DISTINCT FROM $1 THEN false ELSE android_v2_excluded END, "
        "android_v2_miss_streak = CASE WHEN fcm_token IS DISTINCT FROM $1 THEN 0 ELSE android_v2_miss_streak END, "
        "android_v2_excluded_at = CASE WHEN fcm_token IS DISTINCT FROM $1 THEN NULL ELSE android_v2_excluded_at END, "
        "android_v2_miss_since = CASE WHEN fcm_token IS DISTINCT FROM $1 THEN NULL ELSE android_v2_miss_since END, "
    )
    if body.locale:
        await db.execute(
            "UPDATE devices SET " + _v2_reset + "fcm_token = $1, locale = $2, "
            "supports_push_heartbeat = $3, updated_at = NOW() WHERE user_id = $4",
            body.fcm_token, body.locale, body.supports_push_heartbeat, user["user_id"],
        )
    else:
        await db.execute(
            "UPDATE devices SET " + _v2_reset + "fcm_token = $1, "
            "supports_push_heartbeat = $2, updated_at = NOW() WHERE user_id = $3",
            body.fcm_token, body.supports_push_heartbeat, user["user_id"],
        )

    # 기기 시간대 동기화 — 위 토큰 갱신과 **독립된** 별도 UPDATE다. 실패해도 토큰 갱신
    # 결과에 영향을 주지 않는다(validated_new_timezone은 raise하지 않고, UPDATE는 try).
    # 보호자 기기는 heartbeat를 보내지 않으므로 이 경로가 보호자 시간대(방해금지 판정)를
    # 갱신하는 유일한 수단이다.
    if body.timezone:
        try:
            current_tz = await db.fetchval(
                "SELECT timezone FROM devices WHERE user_id = $1 ORDER BY updated_at DESC LIMIT 1",
                user["user_id"],
            )
            new_tz = await validated_new_timezone(db, body.timezone, current_tz)
            if new_tz is not None:
                await db.execute(
                    "UPDATE devices SET timezone = $1 WHERE user_id = $2",
                    new_tz, user["user_id"],
                )
                logger.info(f"[tz change] user_id={user['user_id']} {current_tz}→{new_tz} (fcm-token)")
        except Exception as e:
            logger.warning(f"[tz change] fcm-token 시간대 갱신 실패 — 옛 값 유지: {e}")
    return {"message": "FCM 토큰이 갱신되었습니다"}


@router.api_route("/{device_id}/heartbeat-schedule", methods=["PATCH", "PUT"], response_model=HeartbeatScheduleOut)
async def update_heartbeat_schedule(
    device_id: str,
    body: HeartbeatScheduleIn,
    user: dict = Depends(get_current_user),
    db: asyncpg.Connection = Depends(get_db),
):
    h, m = body.heartbeat_hour, body.heartbeat_minute
    # 모델(HeartbeatScheduleIn)이 이미 같은 범위로 거르지만, 여기서도 한 번 더 막는다 —
    # 22시 이상이 DB에 들어가면 그 대상자는 미수신 판정 자체가 실행되지 않아 경고가
    # 조용히 사라진다(config.HEARTBEAT_HOUR_MAX 주석 참조). 이 값이 새는 경로는
    # 이 엔드포인트 하나뿐이므로(등록은 DEFAULT_HEARTBEAT_HOUR 상수 고정) 여기가 유일한 관문이다.
    if not (HEARTBEAT_HOUR_MIN <= h <= HEARTBEAT_HOUR_MAX):
        raise HTTPException(
            status_code=400,
            detail=f"heartbeat 시각은 {HEARTBEAT_HOUR_MIN:02d}:00~{HEARTBEAT_HOUR_MAX:02d}:59 사이여야 합니다",
        )
    if not (0 <= m <= 59):
        raise HTTPException(status_code=400, detail="heartbeat 분은 0~59 사이여야 합니다")

    # 대상자(또는 대상자 기능 활성화된 보호자)만 변경 가능
    if user["role"] == "subject":
        pass  # 대상자는 항상 허용
    elif user["role"] == "guardian":
        has_invite = await db.fetchval(
            "SELECT invite_code FROM users WHERE id = $1", user["user_id"]
        )
        if not has_invite:
            raise HTTPException(status_code=403, detail="대상자만 heartbeat 시각을 변경할 수 있습니다")
    else:
        raise HTTPException(status_code=403, detail="대상자만 heartbeat 시각을 변경할 수 있습니다")
    row = await db.fetchrow(
        "SELECT id FROM devices WHERE device_id = $1 AND user_id = $2",
        device_id, user["user_id"],
    )
    if row is None:
        raise HTTPException(status_code=403, detail="권한이 없습니다")

    await db.execute(
        """UPDATE devices SET heartbeat_hour = $1, heartbeat_minute = $2,
           updated_at = NOW() WHERE device_id = $3 AND user_id = $4""",
        h, m, device_id, user["user_id"],
    )

    return HeartbeatScheduleOut(
        device_id=device_id,
        heartbeat_hour=h,
        heartbeat_minute=m,
        message="heartbeat 시각이 변경되었습니다. 다음 확인부터 적용됩니다.",
    )


@router.put("/me/share-steps", response_model=ShareStepsOut)
async def update_share_steps(
    body: ShareStepsIn,
    user: dict = Depends(require_subject_feature),
    db: asyncpg.Connection = Depends(get_db),
):
    """대상자가 보호자에게 걸음수를 보여 줄지 정한다(안부 시각 설정 창의 스위치).

    ⚠️ **표시만 바꾼다** — false면 보호자 Push 본문에서 걸음수를 빼고(heartbeat_service), 보호자 앱이
    그래프 대신 활동량 라벨+애니메이션을 그린다. 걸음수 수집·저장·조회 API는 그대로다.
    예약시각·heartbeat 상태는 건드리지 않는다.
    """
    await db.execute(
        "UPDATE users SET share_steps = $1, updated_at = NOW() WHERE id = $2",
        body.share_steps, user["user_id"],
    )
    return ShareStepsOut(share_steps=body.share_steps)


@router.post("/me/steps", response_model=StepHistoryOut)
async def sync_my_steps(
    body: StepsSnapshotIn,
    user: dict = Depends(require_subject_feature),
    db: asyncpg.Connection = Depends(get_db),
):
    """[내 걸음수] — 최근 N일 이력을 돌려주되 오늘 칸에 요청의 당일 걸음수를 얹는다(저장하지 않음).

    ⚠️ **안부 보고(POST /heartbeat)와 별개 경로다.** 이 요청은 last_seen을 갱신하지 않고
    보호자 Push도 보내지 않는다 — 사용자가 걸음수를 확인한 것과 "오늘 안부가 확인됐다"는
    것은 다른 사실이며, 전자로 후자를 대신하면 미수신 체크(+2h)와 보호자 경고가 조용히
    사라진다. 자세한 근거는 services.subject_service.record_steps_snapshot 참조.

    인증은 require_subject_feature — 대상자 또는 invite_code를 가진 G+S 보호자.
    구독 상태로 게이팅하지 않는다(본인 데이터이며, 앱이 버튼 자체를 숨긴다).
    """
    await rate_limit.enforce(db, f"steps:{user['user_id']}", STEPS_RATE_LIMIT)
    history = await record_steps_snapshot(
        db, user_id=user["user_id"], steps_delta=body.steps_delta, days=body.days,
    )
    return StepHistoryOut(step_history=history)


@router.post("/me/steps-backfill", response_model=StepsBackfillOut)
async def backfill_my_steps(
    body: StepsBackfillIn,
    user: dict = Depends(require_subject_feature),
    db: asyncpg.Connection = Depends(get_db),
):
    """지난 걸음수 채우기 — 안부를 보내지 못한 날의 걸음수를 기기 기록으로 채운다.

    앱이 포그라운드에서 하루 한 번 최근 일별 걸음수를 보내면 서버가 **값이 없는 지난 날만**
    `steps_<날짜>` 차트 전용 기록으로 채운다. 안부 보고가 아니다 — last_seen·경고·보호자 Push를
    건드리지 않고, 오늘은 받지 않는다. 근거와 불변 규칙은 services.step_backfill 참조.
    """
    await rate_limit.enforce(db, f"steps_backfill:{user['user_id']}", STEPS_RATE_LIMIT)
    result = await backfill_steps(
        db, user_id=user["user_id"], days=[(d.date, d.steps) for d in body.days],
    )
    return StepsBackfillOut(**result)


@router.post("/me/app-opened")
async def app_opened(
    user: dict = Depends(require_subject_feature),
    db: asyncpg.Connection = Depends(get_db),
):
    """대상자가 앱을 열었다 — 보호자에게 떠 있는 경고가 있으면 풀고 "정상 복귀"를 1회 보낸다.

    안부 보고(POST /heartbeat)가 아니다. 근거와 불변 규칙은 alert_service.resolve_on_app_open 참조.
    """
    groups, token = push_service.begin_deferred_pushes()
    try:
        async with db.transaction():
            resolved = await alert_service.resolve_on_app_open(db, user["user_id"])
    finally:
        push_service.end_deferred_pushes(token)
    # 커밋된 뒤에만 보낸다 — 되돌려졌는데 "정상"이 나가면 안 된다.
    push_service.spawn_deferred_pushes(groups)
    return {"resolved": resolved}
