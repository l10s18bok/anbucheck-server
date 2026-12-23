from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import logging
from typing import Optional

import asyncpg

from services import push_service

logger = logging.getLogger(__name__)

KST = timezone(timedelta(hours=9))

_LEVEL_KEY_MAP = {
    "urgent":  "urgent_enabled",
    "warning": "warning_enabled",
    "caution": "caution_enabled",
    "info":    "info_enabled",
}


async def get_guardian_settings(db: asyncpg.Connection, guardian_user_id: int) -> dict:
    """보호자 알림 설정 조회 — 없으면 기본값(모두 ON) 반환.
    guardian_timezone: 보호자 기기 timezone (IANA 문자열, 기본 'Asia/Seoul')."""
    row = await db.fetchrow(
        """SELECT gns.*, COALESCE(d.timezone, 'Asia/Seoul') AS guardian_timezone
           FROM guardian_notification_settings gns
           LEFT JOIN devices d ON d.user_id = gns.guardian_user_id
           WHERE gns.guardian_user_id = $1""",
        guardian_user_id,
    )
    if row is None:
        tz_row = await db.fetchrow(
            "SELECT COALESCE(timezone, 'Asia/Seoul') AS tz FROM devices WHERE user_id = $1",
            guardian_user_id,
        )
        return {
            "all_enabled": True, "urgent_enabled": True, "warning_enabled": True,
            "caution_enabled": True, "info_enabled": True,
            "dnd_enabled": False, "dnd_start": None, "dnd_end": None,
            "guardian_timezone": tz_row["tz"] if tz_row else "Asia/Seoul",
        }
    return dict(row)


def is_in_dnd(settings: dict) -> bool:
    """현재 보호자 로컬 시각이 방해금지 시간대인지 확인.
    settings['guardian_timezone']: IANA timezone 문자열 (기본 'Asia/Seoul')."""
    if not settings["dnd_enabled"]:
        return False
    dnd_start = settings.get("dnd_start")
    dnd_end   = settings.get("dnd_end")
    if not dnd_start or not dnd_end:
        return False

    try:
        tz = ZoneInfo(settings.get("guardian_timezone") or "Asia/Seoul")
    except (ZoneInfoNotFoundError, Exception):
        tz = ZoneInfo("Asia/Seoul")

    now_local   = datetime.now(tz)
    now_minutes = now_local.hour * 60 + now_local.minute
    # 모델에서 "HH:MM" 형식을 강제하지만, 과거에 저장된 비정상 값이 남아 있어도
    # 알림 발송 경로가 500으로 터지지 않게 방어적으로 파싱한다(파싱 실패 = DND 미적용).
    try:
        start_h, start_m = map(int, dnd_start.split(":"))
        end_h,   end_m   = map(int, dnd_end.split(":"))
    except (ValueError, AttributeError):
        return False
    start_minutes = start_h * 60 + start_m
    end_minutes   = end_h   * 60 + end_m

    if start_minutes <= end_minutes:
        return start_minutes <= now_minutes <= end_minutes
    # 자정을 넘기는 경우 (예: 22:00 ~ 07:00)
    return now_minutes >= start_minutes or now_minutes <= end_minutes


def should_send(settings: dict, level: str) -> bool:
    """알림 자체를 보낼지 여부 (DND와 무관한 ON/OFF 설정만 확인)
    긴급(urgent) 알림은 스위치 OFF여도 항상 발송"""
    if level == "urgent":
        return True
    if not settings["all_enabled"]:
        return False
    key = _LEVEL_KEY_MAP.get(level)
    if key and not settings[key]:
        return False
    return True


def should_push(settings: dict, level: str) -> bool:
    """Push 발송 여부 — DND 시간대면 Push 미발송 (urgent는 DND 무관 항상 발송)"""
    if level == "urgent":
        return True
    return not is_in_dnd(settings)


async def get_active_alerts(db: asyncpg.Connection, guardian_user_id: int, subject_user_id: int | None = None) -> list[dict]:
    """보호자에게 연결된 대상자의 활성 경고 목록 조회"""
    query = """
        SELECT a.id, a.subject_user_id, u.invite_code, a.status,
               a.days_inactive, a.last_seen_at, a.created_at
        FROM alerts a
        JOIN users u ON a.subject_user_id = u.id
        JOIN guardians g ON g.subject_user_id = a.subject_user_id
        WHERE g.guardian_user_id = $1
          AND a.status = 'active'
    """
    params: list = [guardian_user_id]
    if subject_user_id is not None:
        query += " AND a.subject_user_id = $2"
        params.append(subject_user_id)
    query += " ORDER BY a.created_at DESC"

    rows = await db.fetch(query, *params)

    return [
        {
            **dict(row),
            "last_seen_at": row["last_seen_at"].isoformat() if row["last_seen_at"] else None,
            "created_at": row["created_at"].isoformat() if row["created_at"] else None,
        }
        for row in rows
    ]


async def clear_alert(db: asyncpg.Connection, alert_id: int, guardian_user_id: int) -> None:
    # 권한 확인
    row = await db.fetchrow(
        """SELECT a.id FROM alerts a
           JOIN guardians g ON g.subject_user_id = a.subject_user_id
           WHERE a.id = $1 AND g.guardian_user_id = $2""",
        alert_id, guardian_user_id,
    )

    if row is None:
        from fastapi import HTTPException, status
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="경고를 찾을 수 없습니다")

    await db.execute("DELETE FROM alerts WHERE id = $1", alert_id)


async def clear_all_alerts(
    db: asyncpg.Connection, subject_user_id: int, guardian_user_id: int
) -> dict:
    # 권한 확인
    row = await db.fetchrow(
        "SELECT id FROM guardians WHERE subject_user_id = $1 AND guardian_user_id = $2",
        subject_user_id, guardian_user_id,
    )

    if row is None:
        from fastapi import HTTPException, status
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="권한이 없습니다")

    active_alerts = await db.fetch(
        "SELECT id, alert_level FROM alerts WHERE subject_user_id = $1 AND status = 'active'",
        subject_user_id,
    )

    if not active_alerts:
        cleared_levels: list[str] = []
        cleared_count = 0
    else:
        cleared_levels = list({row["alert_level"] for row in active_alerts})
        cleared_count = len(active_alerts)

    await db.execute(
        "DELETE FROM alerts WHERE subject_user_id = $1 AND status = 'active'",
        subject_user_id,
    )
    # suspicious_count 리셋
    await db.execute(
        "UPDATE devices SET suspicious_count = 0 WHERE user_id = $1",
        subject_user_id,
    )

    # 경고가 있었을 때만 다른 보호자에게 알림 발송
    if cleared_count > 0:
        from services.heartbeat_service import _save_notification_event, _get_active_guardians, _get_invite_code, _push_to_guardians

        invite_code = await _get_invite_code(db, subject_user_id)

        # notification_events 저장
        await _save_notification_event(
            db, subject_user_id, invite_code,
            "info", "✅ 안부 확인 완료",
            "보호자 중 한 명이 대상자의 안전을 직접 확인했습니다.",
            message_key="cleared_by_guardian",
        )

        # 요청 보호자를 제외한 다른 보호자에게 Push 발송
        guardians = await _get_active_guardians(db, subject_user_id)
        other_guardians = [g for g in guardians if g["guardian_user_id"] != guardian_user_id]
        if other_guardians:
            await _push_to_guardians(
                db, other_guardians, "info",
                lambda token, locale, alias: push_service.push_alert_cleared(
                    token, subject_user_id, invite_code=invite_code, locale=locale, alias=alias,
                ),
            )

    now_kst = datetime.now(KST).strftime("%Y-%m-%dT%H:%M:%S+09:00")
    return {
        "cleared_count": cleared_count,
        "cleared_levels": cleared_levels,
        "cleared_by": guardian_user_id,
        "cleared_at": now_kst,
        "adaptive_cycle_reset": True,
        "message": "모든 경고가 클리어되었습니다. 적응형 주기가 정상(매일 고정 시각)으로 복원됩니다.",
    }


async def resolve_active_alerts(db: asyncpg.Connection, subject_user_id: int, include_emergency: bool = False, steps: int | None = None, activity: str | None = None) -> list[str]:
    """heartbeat 수신 시 활성 경고 해소 처리, 보호자 Push 발송 (DND 적용)

    include_emergency=True  — 대상자가 누른 SOS(`note='emergency_request'`)까지 해소한다.
      수동 보고와 **자동 heartbeat/회복 전송이 모두 이 값을 쓴다.** 호출부가 전부
      `suspicious=false` 분기 안이라 `걸음수>0 || 화면/잠금해제 || 오늘앱실행` 중 하나가
      확인된 상태이고, "쓰러진 사람 옆에서 폰이 혼자 SOS를 지우는" 경로는 그 조건에
      걸려 존재하지 않는다. 지우는 것은 사건이 아니라 대시보드 카드 등급이다 — SOS
      푸시는 이미 즉시·무조건 전 보호자에게 나갔고 알림 목록에도 그날 내내 남는다.
      ⚠️ 자동 경로를 False로 바꾸지 말 것. SOS 행을 지우는 다른 경로가 보호자의
         [건강 확인 완료]뿐이라, 아무도 누르지 않으면 카드가 **영구히 긴급**으로 박힌다
         (자정 정리도 만료도 push_count 상한도 없다). 2026-09-12 확정.

    include_emergency=False — 지난 기록 보정(backfill) 전용. 그건 "그 날 살아 있었다"는
      **사후** 증거라 지금의 SOS 상태를 말해 주지 못하므로 긴급은 남긴다.

    activity — 걸음수 비공개 대상자의 그날 활동량 등급(services/activity_level.py). steps가 없을 때만
      본문을 "오늘 활동량 : 활동적" 한 줄로 바꾼다.
    steps — "정상 복귀" 푸시 본문에 실을 오늘 걸음수. **오늘 날짜의 정시 전송**일 때만 넘긴다
      (회복 전송·지난 기록 보정·수동 보고는 None). 상세는 push_service.push_resolved.
    """
    from services.heartbeat_service import _save_notification_event, _get_active_guardians, _get_invite_code, _push_to_guardians

    # 조회와 삭제를 한 문장으로 한다 — 나누면 동시에 들어온 두 요청이 같은 경고를 보고 "정상 복귀"를 두 번 보낸다.
    active = await db.fetch(
        """DELETE FROM alerts
            WHERE subject_user_id = $1 AND status = 'active'
              AND ($2 OR note IS DISTINCT FROM 'emergency_request')
        RETURNING id, alert_level""",
        subject_user_id, include_emergency,
    )

    if not active:
        return []

    resolved_levels = [row["alert_level"] for row in active]

    # 정상 복귀 알림은 caution/warning/urgent 해소 시에만 발송
    # info(배터리)만 해소될 경우 정상 복귀 알림 없음
    if not bool(set(resolved_levels) & {"caution", "warning", "urgent"}):
        return resolved_levels

    invite_code = await _get_invite_code(db, subject_user_id)
    guardians = await _get_active_guardians(db, subject_user_id)

    await _save_notification_event(
        db, subject_user_id, invite_code,
        "info", "✅ 정상", "보호 대상자의 안부가 정상적으로 확인되었습니다.",
        message_key="resolved",
    )
    await _push_to_guardians(
        db, guardians, "info",
        lambda token, locale, alias: push_service.push_resolved(token, subject_user_id, invite_code=invite_code, locale=locale, alias=alias, steps=steps, activity=activity),
    )

    return resolved_levels


async def resolve_on_self_confirm(db: asyncpg.Connection, subject_user_id: int) -> bool:
    """대상자가 앱을 열었거나 [괜찮아요]를 눌렀다 — 남아 있는 보호자 경고를 **생긴 이유와 상관없이** 풀고 "정상 복귀"를 1회 보낸다.

    왜 필요한가: 경고는 사람 흔적이 있는 안부가 와야만 풀리는데, 오늘 안부가 이미 "활동 기록 없음"으로 갔으면
    앱을 열어도 새 안부가 나가지 않아 무사한데도 경고가 남는다(2026-12-23). 폰의 전송 기록은 서버와 어긋날 수
    있으므로 앱은 매번 부르고, 풀 것이 있는지는 여기서 판단한다.

    ⚠️ **안부 보고가 아니다** — last_seen·heartbeat_logs를 건드리지 말 것. 건드리면 그날 안부가 끝내 오지 않아도
       미수신 체크(+2h)가 지나간다.
    ⚠️ **긴급 도움 요청(SOS)이 떠 있으면 아무것도 하지 않는다.** 요청 직후 앱을 다시 열기만 해도 긴급이 지워지거나,
       SOS는 남았는데 함께 있던 주의가 풀리며 "정상"이 가면 보호자가 진짜 위험을 놓친다.
    ⚠️ 배터리 안내(info)만 있으면 그대로 둔다 — 안부에 대한 경고가 아니다.
    경고와 suspicious_count는 함께 지운다(한쪽만 지우면 다음 한 번에 상위 등급으로 튄다).

    푸시는 커밋된 뒤에만, 응답을 기다리게 하지 않고 보낸다 — 되돌려졌는데 "정상"이 나가면 안 된다.
    """
    groups, token = push_service.begin_deferred_pushes()
    try:
        async with db.transaction():
            resolved = await _resolve_on_self_confirm(db, subject_user_id)
    finally:
        push_service.end_deferred_pushes(token)
    push_service.spawn_deferred_pushes(groups)
    return resolved


async def _resolve_on_self_confirm(db: asyncpg.Connection, subject_user_id: int) -> bool:
    row = await db.fetchrow(
        """SELECT COALESCE(bool_or(note = 'emergency_request'), FALSE) AS sos,
                  COALESCE(bool_or(alert_level IN ('caution', 'warning', 'urgent')), FALSE) AS serious
             FROM alerts WHERE subject_user_id = $1 AND status = 'active'""",
        subject_user_id,
    )
    if row["sos"] or not row["serious"]:
        return False
    levels = await resolve_active_alerts(db, subject_user_id, include_emergency=False)
    if not levels:
        return False  # 동시에 들어온 다른 요청이 먼저 풀었다
    await db.execute("UPDATE devices SET suspicious_count = 0 WHERE user_id = $1", subject_user_id)
    logger.info("[본인 확인] 보호자 경고 해소 user_id=%s %s", subject_user_id, sorted(levels))
    return True


async def downgrade_alerts_on_suspicious(db: asyncpg.Connection, subject_user_id: int) -> None:
    """suspicious=true heartbeat 수신 시 warning/urgent 활성 경고를 caution으로 하향.
    정상 복귀 알림은 발송하지 않음 — 사람이 직접 폰을 사용한 증거가 없으므로.

    ⚠️ **SOS(`note='emergency_request'`)도 하향 대상이다 — 의도된 현행 동작**
       (2026-09-12 검토 후 유지 결정).
       방향이 거꾸로로 보인다: `suspicious=false`(사람 흔적 있음)는 SOS를 해소하는데,
       `suspicious=true`(사람 흔적 **전무**)는 긴급을 주의로 낮춘다. 도움을 요청한
       사람이 그 뒤로 폰을 전혀 안 만졌다는 뜻이니 경보를 낮출 이유가 아니라는
       지적이 가능하다.
       그럼에도 유지하는 근거는 **영구히 묻히지 않는다**는 것이다 — 바로 뒤에서
       `suspicious_count` 기반으로 새 경고가 생성되어(1회 주의 / 2회 경고 / 3회+ 긴급)
       걸음수 0이 사흘 이어지면 다시 긴급으로 올라간다.
       바꾸려면 위 UPDATE에 `AND (note IS NULL OR note != 'emergency_request')`
       한 줄을 더하면 된다. **그 전에 이 문단을 먼저 읽고, 버그로 오인해 고치지 말 것.**
    """
    await db.execute(
        """UPDATE alerts SET alert_level = 'caution'
           WHERE subject_user_id = $1 AND status = 'active'
             AND alert_level IN ('warning', 'urgent')""",
        subject_user_id,
    )
    logger.info(f"subject_user_id={subject_user_id}: suspicious heartbeat → warning/urgent 주의 등급 하향 (정상 복귀 알림 없음)")


async def has_active_alert(db: asyncpg.Connection, user_id: int, level: str) -> bool:
    """특정 등급의 활성 경고가 존재하는지 확인"""
    row = await db.fetchrow(
        "SELECT id FROM alerts WHERE subject_user_id = $1 AND alert_level = $2 AND status = 'active'",
        user_id, level,
    )
    return row is not None


async def create_alert(
    db: asyncpg.Connection,
    subject_user_id: int,
    alert_level: str,
    last_seen_at: datetime,
    days_inactive: int = 1,
) -> int:
    alert_id = await db.fetchval(
        """INSERT INTO alerts (subject_user_id, alert_level, status, days_inactive, last_seen_at)
           VALUES ($1, $2, 'active', $3, $4) RETURNING id""",
        subject_user_id, alert_level, days_inactive, last_seen_at,
    )
    return alert_id


