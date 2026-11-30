"""진단·시험 전용 — Android FCM v2 구제 트리거(AndroidConfigV2 RemoteNotification).

앱 저장소 `.ref/Android-FCM-v2-정시트리거-체크리스트.md` A-1. 두 엔드포인트:

- `POST /api/v1/admin/android-v2-trigger` — 시각·미수신 조건 없이 v2 트리거 1건을 **지정 기기 하나**에 즉시 발사
- `POST /api/v1/admin/android-v2-test-mode` — 기기별 실기기 시험 모드(`devices.android_v2_test`) 켜기/끄기
- `POST /api/v1/admin/android-v2-exclude` — 기기별 자동 제외(③, `devices.android_v2_excluded`) 직접 설정·해제
- `POST /api/v1/admin/android-v2-exclude-reset-all` — ③ 전체 일괄 해제(**푸시를 보내지 않는다** — 아래 "기기 하나"
  규칙은 발송 엔드포인트에 대한 것이다)

⚠️ **발송 대상은 항상 기기 하나다.** `device_id`는 필수이고 접두어 8자 이상이며, 일치하는 Android 기기가
정확히 1대가 아니면 거부한다. 진단 푸시를 실사용자에게 오발송한 사고가 두 번 있었다
(ios_nse_field_notes §9.5 조건 누락으로 22명, §18.14 대상 증가를 놓쳐 2명) — "생략하면 전체 발송"
같은 형태는 이 라우터에 두지 않는다.

⚠️ X-Admin-Key로 보호된다(ADMIN_SECRET_KEY, fail-closed — admin_diag와 같은 검증).
"""
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Query

from database import get_db
from routers.admin_diag import _verify_admin
from services.push_service import push_android_v2_trigger

router = APIRouter(prefix="/api/v1", tags=["admin_android_v2"])
logger = logging.getLogger(__name__)

_DEVICE_ID_DESC = (
    "대상 기기 `device_id`의 **접두어 8자 이상**(필수). 일치하는 Android 기기가 정확히 1대일 때만 동작한다."
)


async def _resolve_one_android_device(db: asyncpg.Connection, device_id: str) -> asyncpg.Record:
    prefix = (device_id or "").strip()
    if len(prefix) < 8:
        raise HTTPException(status_code=400, detail="device_id는 접두어 8자 이상이어야 합니다")
    rows = await db.fetch(
        """SELECT d.id, d.device_id, d.fcm_token, d.locale, d.timezone, d.heartbeat_hour,
                  d.heartbeat_minute, d.last_seen, d.supports_push_heartbeat, d.android_v2_test,
                  d.android_v2_excluded, d.android_v2_miss_streak, d.user_id,
                  u.role, u.invite_code IS NOT NULL AS has_invite_code
             FROM devices d JOIN users u ON u.id = d.user_id
            WHERE d.platform = 'android' AND d.device_id LIKE $1 || '%'
            LIMIT 2""",
        prefix,
    )
    if not rows:
        raise HTTPException(status_code=404, detail="일치하는 Android 기기가 없습니다")
    if len(rows) > 1:
        raise HTTPException(status_code=400, detail="일치하는 기기가 2대 이상입니다 — 접두어를 늘리세요")
    return rows[0]


def _local_date(tz_name: str | None) -> str:
    try:
        tz = ZoneInfo(tz_name) if tz_name else ZoneInfo("Asia/Seoul")
    except Exception:
        tz = ZoneInfo("Asia/Seoul")
    return datetime.now(tz).strftime("%Y-%m-%d")


def _state(r: asyncpg.Record) -> dict:
    return {
        "device_id": r["device_id"][:8],
        "role": r["role"],
        "has_invite_code": r["has_invite_code"],
        "schedule": f"{r['heartbeat_hour']:02d}:{r['heartbeat_minute']:02d}",
        "timezone": r["timezone"],
        "last_seen": r["last_seen"].isoformat() if r["last_seen"] else None,
        "supports_push_heartbeat": r["supports_push_heartbeat"],
        "android_v2_test": r["android_v2_test"],
        "android_v2_excluded": r["android_v2_excluded"],
        "android_v2_miss_streak": r["android_v2_miss_streak"],
        "has_fcm_token": r["fcm_token"] is not None,
    }


@router.post("/admin/android-v2-trigger")
async def android_v2_trigger(
    device_id: str = Query(..., description=_DEVICE_ID_DESC),
    dry_run: bool = Query(False, description="발송 없이 대상 상태만 조회"),
    fire_date: str | None = Query(
        None,
        description="data.fire_date 덮어쓰기(기본: 기기 로컬 오늘). 어제 날짜면 '자정 넘긴 트리거' 시험",
    ),
    _: None = Depends(_verify_admin),
    db: asyncpg.Connection = Depends(get_db),
):
    r = await _resolve_one_android_device(db, device_id)
    state = _state(r)
    if r["role"] != "subject" and not r["has_invite_code"]:
        raise HTTPException(status_code=400, detail="대상자(S·G+S) 기기가 아닙니다")
    if r["fcm_token"] is None:
        raise HTTPException(status_code=400, detail="FCM 토큰이 없습니다")
    date = fire_date or _local_date(r["timezone"])
    if dry_run:
        return {"sent": False, "dry_run": True, "fire_date": date, "device": state}
    ok = await push_android_v2_trigger(r["fcm_token"], r["locale"] or "ko_KR", fire_date=date)
    logger.info(f"[admin v2 trigger] device={r['device_id'][:8]} fire_date={date} sent={ok}")
    return {"sent": ok, "fire_date": date, "device": state}


@router.post("/admin/android-v2-test-mode")
async def android_v2_test_mode(
    device_id: str = Query(..., description=_DEVICE_ID_DESC),
    enabled: bool = Query(..., description="true면 시험 모드 켜기 — 전체 확대 스위치 없이도 이 기기를 v2 구제 대상으로(1.3.8+74부터 앱 동작은 바뀌지 않는다)"),
    _: None = Depends(_verify_admin),
    db: asyncpg.Connection = Depends(get_db),
):
    r = await _resolve_one_android_device(db, device_id)
    # updated_at은 건드리지 않는다 — /devices/me가 updated_at 순으로 기기를 고른다.
    await db.execute("UPDATE devices SET android_v2_test = $1 WHERE id = $2", enabled, r["id"])
    logger.info(f"[admin v2 test-mode] device={r['device_id'][:8]} enabled={enabled}")
    r2 = await _resolve_one_android_device(db, device_id)
    return {"device": _state(r2), "note": "앱은 다음 /devices/me 조회(앱 실행·대시보드 진입) 때 반영한다"}


@router.post("/admin/android-v2-exclude")
async def android_v2_exclude(
    device_id: str = Query(..., description=_DEVICE_ID_DESC),
    excluded: bool = Query(..., description="true면 v2 대상에서 제외(손으로 건 제외는 만료되지 않는다), false면 해제 + 미수신 횟수 0"),
    _: None = Depends(_verify_admin),
    db: asyncpg.Connection = Depends(get_db),
):
    """③ 자동 제외를 손으로 걸거나 푼다 — 시험(체크리스트 Phase C 시험 (c)(d))과 오판 복구용."""
    from services.android_v2 import is_active_for

    r = await _resolve_one_android_device(db, device_id)
    # updated_at은 건드리지 않는다 — /devices/me가 updated_at 순으로 기기를 고른다.
    await db.execute(
        # 손으로 건 제외는 excluded_at을 NULL로 둬 7일 만료(services/android_v2.expire_exclusions)에서 빠진다.
        "UPDATE devices SET android_v2_excluded = $1, android_v2_excluded_at = NULL, "
        "android_v2_miss_streak = CASE WHEN $1 THEN android_v2_miss_streak ELSE 0 END, "
        "android_v2_miss_since = CASE WHEN $1 THEN android_v2_miss_since ELSE NULL END WHERE id = $2",
        excluded, r["id"],
    )
    logger.info(f"[admin v2 exclude] device={r['device_id'][:8]} excluded={excluded}")
    r2 = await _resolve_one_android_device(db, device_id)
    return {
        "device": _state(r2),
        "android_v2_active": await is_active_for(db, r2["user_id"], r2["device_id"]),
    }


@router.post("/admin/android-v2-exclude-reset-all")
async def android_v2_exclude_reset_all(
    _: None = Depends(_verify_admin),
    db: asyncpg.Connection = Depends(get_db),
):
    """③ 전체 일괄 해제 — 구글 쪽 장애로 많은 기기가 한꺼번에 제외된 날의 복구용(평소에는 7일 만료가 처리)."""
    from services.android_v2 import reset_all_exclusions

    n = await reset_all_exclusions(db)
    logger.info(f"[admin v2 exclude reset-all] {n}대 해제")
    return {"reset": n}
