import asyncio
import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Query, Request
import asyncpg

from database import get_db
from middleware.auth import get_current_user, require_guardian, require_subject
from middleware import rate_limit
from models.user import UserRegisterIn, UserRegisterOut, SubscriptionOut, EnableSubjectIn
from services.user_service import register_user, generate_unique_invite_code
from services import push_service
from i18n.messages import get_message
from config import DEFAULT_HEARTBEAT_HOUR, DEFAULT_HEARTBEAT_MINUTE, REGISTER_RATE_LIMIT
from services.self_care_service import delete_self_care
from services.trial_service import resolve_trial

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/users", tags=["users"])


@router.get("/check-device")
async def check_device(
    device_id: str = Query(..., description="기기 고유 ID"),
    db: asyncpg.Connection = Depends(get_db),
):
    """기존 등록 여부 확인 (순수 조회, 데이터 수정 없음)"""
    row = await db.fetchrow(
        "SELECT u.role, u.invite_code FROM devices d JOIN users u ON u.id = d.user_id WHERE d.device_id = $1",
        device_id,
    )
    if row is None:
        return {"exists": False}
    return {"exists": True, "role": row["role"], "has_invite_code": row.get("invite_code") is not None}


@router.post("", response_model=UserRegisterOut, status_code=201)
async def register(body: UserRegisterIn, request: Request, db: asyncpg.Connection = Depends(get_db)):
    # 미인증 엔드포인트 — 클라이언트 IP 기준 rate limit으로 자원 고갈/DB bloat 방지.
    # (register_user는 device_id 멱등이라 같은 기기 반복은 무해하나, 매번 새 device_id로
    #  신규 row를 양산하는 남용은 device_id 키로 못 막으므로 IP 키를 쓴다.)
    await rate_limit.enforce(db, f"register:{rate_limit.client_ip(request)}", REGISTER_RATE_LIMIT)

    if body.role not in ("subject", "guardian"):
        from fastapi import HTTPException, status
        raise HTTPException(status_code=400, detail="role은 'subject' 또는 'guardian'이어야 합니다")

    # 새로 대상자(옛 S 모드)로 가입하는 길은 없앴다(2026-12-18, 최종보고 §1-8). 새 앱은 모두 보호자로 가입하고
    # 안전 코드는 설정 [내 안전 코드 생성]으로 만든다. 막는 것은 **처음 보는 기기**뿐이다 — 이미 대상자로 가입한
    # 기기의 재설치(FirstRunEntry → mode=subject)와 401 복구(api_connect.dart)는 같은 device_id로 role=subject를
    # 다시 보내므로 그대로 통과시켜야 한다(막으면 앱이 로그인 정보를 지워 옛 대상자의 안부가 멈춘다).
    # 옛 앱(모드 선택 화면이 있는 버전)은 이 거부를 "서버에 연결할 수 없습니다"로 보여 준다 — 새 버전이 스토어에
    # 나온 뒤에 배포한다.
    if body.role == "subject":
        known = await db.fetchval("SELECT 1 FROM devices WHERE device_id = $1", body.device.device_id)
        if not known:
            from fastapi import HTTPException
            raise HTTPException(status_code=403, detail="새로 대상자로 가입할 수 없습니다. 보호자로 가입해 주세요.")

    result = await register_user(db, body.role, body.device.model_dump(), share_steps=body.share_steps)

    sub = None
    if result["subscription"]:
        sub = SubscriptionOut(**result["subscription"])

    return UserRegisterOut(
        user_id=result["user_id"],
        device_token=result["device_token"],
        invite_code=result["invite_code"],
        subscription=sub,
        existing_role=result.get("existing_role"),
    )


@router.post("/enable-subject")
async def enable_subject(
    body: EnableSubjectIn | None = None,
    user: dict = Depends(require_guardian),
    db: asyncpg.Connection = Depends(get_db),
):
    """보호자가 대상자 기능을 활성화 (G+S)

    body는 선택이다 — 구버전 앱은 본문 없이 호출하므로 None이면 share_steps를 건드리지 않는다
    (DB 값 그대로 = 기존 사용자는 공개). 새 앱은 share_steps=false를 실어 **새로 대상자가 되는**
    G+S를 기본 비공개로 시작한다. 이미 활성화된 경우(아래 조기 반환)는 바꾸지 않는다.
    """
    user_id = user["user_id"]

    # 이미 활성화 여부 확인
    existing = await db.fetchrow(
        "SELECT invite_code FROM users WHERE id = $1", user_id
    )
    if existing and existing["invite_code"]:
        return {
            "invite_code": existing["invite_code"],
            "heartbeat_hour": DEFAULT_HEARTBEAT_HOUR,
            "heartbeat_minute": DEFAULT_HEARTBEAT_MINUTE,
            "message": "이미 안부 보호가 활성화되어 있습니다",
        }

    # invite_code 발급
    invite_code = await generate_unique_invite_code(db)

    async with db.transaction():
        await db.execute(
            "UPDATE users SET invite_code = $1, updated_at = NOW() WHERE id = $2",
            invite_code, user_id,
        )
        if body is not None and body.share_steps is not None:
            await db.execute(
                "UPDATE users SET share_steps = $1 WHERE id = $2", body.share_steps, user_id,
            )
        # heartbeat 스케줄 기본값 설정
        await db.execute(
            """UPDATE devices SET heartbeat_hour = $1, heartbeat_minute = $2,
               suspicious_count = 0, updated_at = NOW()
               WHERE user_id = $3""",
            DEFAULT_HEARTBEAT_HOUR, DEFAULT_HEARTBEAT_MINUTE, user_id,
        )

    # 현재 heartbeat 시각 조회
    dev = await db.fetchrow(
        "SELECT heartbeat_hour, heartbeat_minute FROM devices WHERE user_id = $1 ORDER BY updated_at DESC LIMIT 1",
        user_id,
    )

    return {
        "invite_code": invite_code,
        "heartbeat_hour": dev["heartbeat_hour"] if dev else DEFAULT_HEARTBEAT_HOUR,
        "heartbeat_minute": dev["heartbeat_minute"] if dev else DEFAULT_HEARTBEAT_MINUTE,
        "message": "안부 보호가 활성화되었습니다",
    }


@router.delete("/disable-subject")
async def disable_subject(
    user: dict = Depends(require_guardian),
    db: asyncpg.Connection = Depends(get_db),
):
    """보호자가 대상자 기능을 해제 (G+S → G)"""
    user_id = user["user_id"]

    # invite_code 확인
    row = await db.fetchrow("SELECT invite_code FROM users WHERE id = $1", user_id)
    if not row or not row["invite_code"]:
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail="안부 보호가 활성화되어 있지 않습니다")

    invite_code = row["invite_code"]

    # 나를 보호하는 보호자에게 Push 알림
    guardians = await db.fetch(
        """SELECT DISTINCT ON (g.guardian_user_id) g.alias, d.fcm_token, d.locale FROM guardians g
           JOIN devices d ON d.user_id = g.guardian_user_id
           WHERE g.subject_user_id = $1 AND d.fcm_token IS NOT NULL AND d.fcm_token != ''
           ORDER BY g.guardian_user_id, d.updated_at DESC""",
        user_id,
    )
    if guardians:
        coros = [
            push_service.send_push(
                g["fcm_token"],
                get_message(g.get("locale") or "ko_KR", "push_subject_withdrawn_title"),
                push_service.decorate_body(
                    get_message(g.get("locale") or "ko_KR", "push_subject_withdrawn_body", invite_code=invite_code),
                    g.get("alias"),
                ),
                data={"type": "subject_withdrawn", "invite_code": invite_code},
                # `anbu_subject_`로 시작하지 않는 태그 — 앱의 트레이 정리(보호자 알림을 눌러 알림 목록으로
                # 들어갈 때)가 이 접두사를 지우는데, 연결 해제 알림은 알림 목록에 없어 보호자가 지울 때까지 남아야 한다.
                notification_tag=f"anbu_withdrawn_{invite_code}",
            )
            for g in guardians
        ]
        await asyncio.gather(*coros, return_exceptions=True)

    async with db.transaction():
        # invite_code 삭제
        await db.execute(
            "UPDATE users SET invite_code = NULL, updated_at = NOW() WHERE id = $1",
            user_id,
        )
        # 나를 보호하는 보호자 연결 해제
        await db.execute(
            "DELETE FROM guardians WHERE subject_user_id = $1", user_id
        )
        # 내 안부를 보내지 않으므로 나를 위한 안부도 끝낸다(저장한 이메일·글 삭제)
        await delete_self_care(db, user_id)
        # 대상자 관련 경고/알림 삭제
        await db.execute("DELETE FROM alerts WHERE subject_user_id = $1", user_id)
        await db.execute("DELETE FROM notification_events WHERE subject_user_id = $1", user_id)
        # heartbeat 관련 필드 초기화
        await db.execute(
            """UPDATE devices SET suspicious_count = 0, steps_delta = NULL,
               battery_level = NULL, updated_at = NOW()
               WHERE user_id = $1""",
            user_id,
        )

    return {"message": "안부 보호가 해제되었습니다"}


@router.post("/switch-to-guardian")
async def switch_to_guardian(
    user: dict = Depends(require_subject),
    db: asyncpg.Connection = Depends(get_db),
):
    """대상자가 보호자 기능을 추가로 활성화 (S → G+S).

    role을 guardian으로 전환하고 3개월 무료 체험 구독을 생성한다.
    기존 invite_code와 heartbeat 예약은 그대로 유지되어 S 기능은 계속 동작하며,
    이후에는 기존 G+S 사용자와 동일한 경로로 취급된다.
    """
    user_id = user["user_id"]

    # 기존 subscription 존재 여부 확인 (방어적 — 정상 흐름에선 subject에게 없음)
    existing_sub = await db.fetchrow(
        "SELECT id FROM subscriptions WHERE user_id = $1", user_id
    )

    # ⚠️ 트랜잭션보다 **먼저** device_id를 확보한다. 정렬은 아래 응답 구성용 조회와
    # 반드시 같아야 한다(ORDER BY updated_at DESC LIMIT 1) — 다른 규칙을 쓰면 한 요청
    # 안에서 두 쿼리가 서로 다른 기기 행을 가리킬 수 있다.
    dev = await db.fetchrow(
        "SELECT device_id, heartbeat_hour, heartbeat_minute FROM devices "
        "WHERE user_id = $1 ORDER BY updated_at DESC LIMIT 1",
        user_id,
    )

    # 체험은 기기 단위 1회. 이 경로를 빼면 "subject 가입 → 전환 → 탈퇴" 루프로
    # register_user 쪽 차단이 그대로 우회된다 (services/trial_service.py 참조).
    # devices 행이 0건인 이론적 경우는 차단하지 않고 기존 동작(90일)으로 흘린다.
    # ⚠️ 실제로 부여할 때만 호출한다 — resolve_trial은 이력을 남기므로, INSERT를
    # 건너뛰는 분기에서 부르면 아무것도 주지 않은 채 체험만 소진시킨다.
    plan: str | None = None
    expires_at_dt: datetime | None = None
    if existing_sub is None:
        plan, expires_at_dt = await resolve_trial(db, dev["device_id"] if dev else None)

    async with db.transaction():
        await db.execute(
            "UPDATE users SET role = 'guardian', updated_at = NOW() WHERE id = $1",
            user_id,
        )
        if existing_sub is None:
            await db.execute(
                "INSERT INTO subscriptions (user_id, plan, expires_at) VALUES ($1, $2, $3)",
                user_id, plan, expires_at_dt,
            )

    # 현재 invite_code 조회 (응답 구성용)
    u = await db.fetchrow("SELECT invite_code FROM users WHERE id = $1", user_id)
    sub = await db.fetchrow(
        "SELECT plan, expires_at FROM subscriptions WHERE user_id = $1 ORDER BY id DESC LIMIT 1",
        user_id,
    )
    sub_expires = sub["expires_at"] if sub and sub["expires_at"] else expires_at_dt
    now = datetime.now(timezone.utc)

    return {
        "invite_code": u["invite_code"] if u else None,
        "heartbeat_hour": dev["heartbeat_hour"] if dev else DEFAULT_HEARTBEAT_HOUR,
        "heartbeat_minute": dev["heartbeat_minute"] if dev else DEFAULT_HEARTBEAT_MINUTE,
        "subscription": {
            "plan": sub["plan"] if sub else (plan or "free_trial"),
            "expires_at": sub_expires.isoformat() if sub_expires else None,
            # ⚠️ 하드코딩 True 금지 — 재전환 시 복원된 만료일이 과거일 수 있고,
            # 클라(subject_home_controller)가 이 값을 그대로 로컬 subscription_active에
            # 저장하므로 만료 상태가 "구독 활성"으로 표시된다.
            "is_active": bool(sub_expires and sub_expires > now),
        },
        "message": "보호자 기능이 활성화되었습니다",
    }


@router.delete("/me", status_code=204)
async def delete_me(
    user: dict = Depends(get_current_user),
    db: asyncpg.Connection = Depends(get_db),
):
    """현재 사용자 계정 및 관련 데이터 전체 삭제 (탈퇴)"""
    user_id = user["user_id"]
    role = user["role"]

    # invite_code 유무 확인 — G+S 사용자의 대상자 데이터 삭제 판단용
    invite_row = await db.fetchrow("SELECT invite_code FROM users WHERE id = $1", user_id)
    has_invite_code = invite_row and invite_row["invite_code"]

    # 대상자 데이터가 있으면 (role=subject 또는 G+S) 연결된 보호자에게 Push
    if has_invite_code:
        invite_code = invite_row["invite_code"]
        guardians = await db.fetch(
            # DISTINCT ON — 보호자 1명당 가장 최근 갱신된 devices 1건으로만 발송.
            # 기기 교체 등으로 devices 행이 여러 개면 단순 JOIN은 같은 보호자에게
            # 탈퇴 Push를 N회 보낸다 (PRD-BackEnd §6.7 불변 규칙).
            # 바로 위 disable_subject의 동일 목적 쿼리와 형태를 맞춘 것.
            """SELECT DISTINCT ON (g.guardian_user_id) g.alias, d.fcm_token, d.locale
               FROM guardians g
               JOIN devices d ON d.user_id = g.guardian_user_id
               WHERE g.subject_user_id = $1 AND d.fcm_token IS NOT NULL AND d.fcm_token != ''
               ORDER BY g.guardian_user_id, d.updated_at DESC""",
            user_id,
        )
        if guardians:
            coros = [
                push_service.send_push(
                    g["fcm_token"],
                    get_message(g.get("locale") or "ko_KR", "push_subject_withdrawn_title"),
                    push_service.decorate_body(
                        get_message(g.get("locale") or "ko_KR", "push_subject_withdrawn_body", invite_code=invite_code),
                        g.get("alias"),
                    ),
                    data={"type": "subject_withdrawn", "invite_code": invite_code},
                # `anbu_subject_`로 시작하지 않는 태그 — 앱의 트레이 정리(보호자 알림을 눌러 알림 목록으로
                # 들어갈 때)가 이 접두사를 지우는데, 연결 해제 알림은 알림 목록에 없어 보호자가 지울 때까지 남아야 한다.
                notification_tag=f"anbu_withdrawn_{invite_code}",
                )
                for g in guardians
            ]
            await asyncio.gather(*coros, return_exceptions=True)

    # 연결된 기기의 device_id 목록 조회 (heartbeat_logs 삭제용)
    device_ids = await db.fetch(
        "SELECT device_id FROM devices WHERE user_id = $1", user_id
    )

    async with db.transaction():
        # heartbeat_logs (device_id 기준)
        for row in device_ids:
            await db.execute(
                "DELETE FROM heartbeat_logs WHERE device_id = $1", row["device_id"]
            )

        # ── 대상자 데이터 삭제 (invite_code 있으면) ──
        if has_invite_code:
            await db.execute("DELETE FROM notification_events WHERE subject_user_id = $1", user_id)
            await db.execute("DELETE FROM alerts WHERE subject_user_id = $1", user_id)
            await db.execute("DELETE FROM guardians WHERE subject_user_id = $1", user_id)

        # ── 보호자 데이터 삭제 (role=guardian이면) ──
        if role == "guardian":
            await db.execute("DELETE FROM guardian_notification_settings WHERE guardian_user_id = $1", user_id)
            await db.execute("DELETE FROM dismissed_notifications WHERE guardian_user_id = $1", user_id)
            await db.execute("DELETE FROM guardians WHERE guardian_user_id = $1", user_id)
            await db.execute("DELETE FROM subscriptions WHERE user_id = $1", user_id)

        # ── role=subject인 경우 (순수 대상자) 이전 호환 ──
        if role == "subject":
            await db.execute("DELETE FROM notification_events WHERE subject_user_id = $1", user_id)
            await db.execute("DELETE FROM alerts WHERE subject_user_id = $1", user_id)
            await db.execute("DELETE FROM guardians WHERE subject_user_id = $1", user_id)

        # ── 공통 삭제 ──
        await delete_self_care(db, user_id)
        await db.execute("DELETE FROM devices WHERE user_id = $1", user_id)
        await db.execute("DELETE FROM users WHERE id = $1", user_id)
