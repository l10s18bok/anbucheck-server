"""Android FCM v2 구제 트리거 — **"이 기기에 v2를 보내는가"의 단일 판정** + 기기별 자동 제외.

앱 저장소 `.ref/Android-FCM-v2-정시트리거-체크리스트.md` Phase C.

## v2는 "구제"다 (2026-11-30 결정)
앱의 알람·워커는 **정각**에 먼저 보낸다. v2 잡(`job_android_v2_trigger`)은 예약시각 **+10분**에, 그때까지
안부가 없는 기기에만 보낸다. 예전에는 v2를 정각에 보내고 앱이 알람·워커를 +5분으로 미뤘는데, 그러려면 서버와
앱이 "이 기기에 v2가 가는가"를 매일 맞춰야 했다(`android_v2_active` 신호·앱 자체 복귀). 구제 방식에서는 맞출
것이 없다 — v2가 멈춰도 앱 동작은 그대로다.

## 판정을 한 곳에 두는 이유
발송 대상(`claim_due_devices(android_v2_targets=True)`)과 관리자 진단(`is_active_for`)이 같은 조건을 쓴다.
⚠️ 안부·`/devices/me` 응답의 `android_v2_active`는 **2026-12-05부터 계산하지 않는다**(항상 null) — 1.3.8+74부터
어떤 앱도 읽지 않는데 안부마다 조회 1회를 썼다. 그 전 시험 빌드는 `android_v2_test`를 읽는다.

## 판정 (모두 참이어야 v2 대상)
- 서버 스위치 `ENABLE_ANDROID_V2_TRIGGER`(scheduler.py — 끄면 v2 발송이 멈출 뿐 앱 동작은 그대로)
- Android · FCM 토큰 있음 · 대상자 기능 사용 중(`users.invite_code`)
- 자동 제외 아님(`devices.android_v2_excluded = false`, 아래 ③)
- 시험 모드 기기(`android_v2_test`) **또는** 전체 확대 스위치(`ANDROID_V2_ALL_DEVICES`) + v2 지원 앱
  (`supports_push_heartbeat` — 구버전에는 v2 콜백이 없어 원본 알림만 뜬다, D13)

## ③ 기기별 자동 제외
v2를 지원한다고 보고했는데 실제로는 콜백이 불리지 않는 기기(GMS가 v1로 바꿔 배달 → 원본 알림이 그대로
뜬다)는 v2로 구제되지 않고 원본 알림만 받는다. 그래서 v2를 보낸 날의 당일 안부가 "v2 콜백이 오늘
불리지 않았다"(`v2_received=false`)고 말하면 연속 횟수를 올리고, 3일 연속이면 그 기기를 v2 대상에서 뺀다.
콜백이 불렸으면(전송은 워커가 했더라도) 0으로 되돌린다.
- ⚠️ **"3회"는 첫 실패부터 7일(`V2_EXCLUDE_DAYS`) 안의 실패만 센다**(2026-11-30). 구제 방식에서는 대부분의 날
  v2 전에 안부가 나가 관찰 자체가 없으므로, 그대로 두면 몇 주에 걸친 띄엄띄엄 실패가 쌓여 제외됐다. 이번 횟수의
  첫 실패 시각(`android_v2_miss_since`)이 7일보다 오래됐으면 1부터 다시 세고 기준점을 지금으로 옮긴다.
  (진짜 이동 창보다 조금 덜 제외한다 — 제외가 해로운 쪽이라 안전한 방향이다.)
- ⚠️ **자동 제외는 7일 뒤 풀린다**(`expire_exclusions`, 매일 04:00 정리 잡). 구글 쪽 일시 문제로 많은 기기가
  한꺼번에 제외돼도 스스로 돌아온다. 다시 3회 실패하면 다시 제외된다. 관리자가 손으로 건 제외(`excluded_at` NULL)는
  만료되지 않는다. 전체를 즉시 풀려면 `POST /admin/android-v2-exclude-reset-all`.
- ⚠️ **`v2_received`가 없는 안부는 판정하지 않는다**(구버전·iOS·수동 보고). 시험폰 1.3.8+73은 이 필드를
  보내지 않으므로 이 규칙이 그 기기들을 건드리지 않는다.
- ⚠️ v2를 보내기 **전에** 도착한 안부(정각 알람·워커가 보낸 대부분의 안부)는 세지 않는다 — 그날 v2 슬롯
  (+10분 발송 때 찍힌다)이 이 안부보다 앞서야 한다. 그런 기기는 애초에 v2를 받지 않는다.
- 다시 넣는 방법: FCM 토큰이 바뀌면(재설치) 자동 해제(`routers/device.py`), 또는 관리자 엔드포인트.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime

import asyncpg

logger = logging.getLogger(__name__)

# 전체 확대 스위치 — **기본 꺼짐**. 꺼져 있으면 시험 모드 기기(`android_v2_test`)에만 보낸다.
# 프로덕션 확대(체크리스트 Phase C "추가" 첫 항목) 때 켠다. ✅ **2026-12-05 21:12 Railway 변수
# `ANDROID_V2_ALL_DEVICES=true`로 켰다**(사용자 결정, 1.3.8 Android 출시 당일) — 코드 기본값은 false 그대로다.
ANDROID_V2_ALL_DEVICES = os.getenv("ANDROID_V2_ALL_DEVICES", "false").lower() == "true"

# ③ 몇 번이면 제외하나 / 몇 일 안의 관찰만 세나 = 자동 제외가 몇 일 뒤 풀리나
V2_MISS_STREAK_LIMIT = 3
V2_EXCLUDE_DAYS = 7


def _trigger_enabled() -> bool:
    # scheduler.py가 이 모듈을 import하므로 순환을 피해 호출 시점에 읽는다.
    from services.scheduler import ENABLE_ANDROID_V2_TRIGGER
    return ENABLE_ANDROID_V2_TRIGGER


def target_condition_sql(alias: str = "d") -> str:
    """v2 대상 조건 중 **기기별 플래그 부분**(SQL 조각). 플랫폼·토큰·invite_code는 호출부가 함께 건다.

    `claim_due_devices`(발송)와 `is_active_for`(앱 신호)가 이 문자열을 그대로 쓴다.
    """
    if ANDROID_V2_ALL_DEVICES:
        flags = f"({alias}.android_v2_test = true OR {alias}.supports_push_heartbeat = true)"
    else:
        flags = f"{alias}.android_v2_test = true"
    return f"AND {alias}.android_v2_excluded = false AND {flags}"


async def is_active_for(db: asyncpg.Connection, user_id: int, device_id: str) -> bool:
    """서버가 지금 이 기기를 v2 대상으로 보는가(= 응답의 `android_v2_active`, 진단용)."""
    if not _trigger_enabled():
        return False
    return bool(await db.fetchval(
        f"""SELECT EXISTS(
               SELECT 1 FROM devices d JOIN users u ON u.id = d.user_id
                WHERE d.user_id = $1 AND d.device_id = $2
                  AND d.platform = 'android'
                  AND d.fcm_token IS NOT NULL AND d.fcm_token != ''
                  AND u.invite_code IS NOT NULL
                  {target_condition_sql("d")}
           )""",
        user_id, device_id,
    ))


async def mark_capable(db: asyncpg.Connection, user_id: int, device_id: str) -> None:
    """안부의 `v2_capable=true` → `supports_push_heartbeat`를 켠다(Android만, 이미 켜져 있으면 쓰기 없음).

    이 플래그를 켜는 경로가 `PUT /devices/fcm-token`(앱 포그라운드)뿐이면, 업데이트 후 앱을 열지 않는
    대상자 — 이 기능이 가장 필요한 사람 — 가 v2 대상에 들어오지 못한다. 안부는 앱을 열지 않아도 매일 온다.
    """
    status = await db.execute(
        "UPDATE devices SET supports_push_heartbeat = true "
        "WHERE user_id = $1 AND device_id = $2 AND platform = 'android' AND supports_push_heartbeat = false",
        user_id, device_id,
    )
    if status.endswith(" 1"):
        logger.info(f"[Android v2] 안부로 v2 지원 확인 — supports_push_heartbeat 켬 device={device_id[:8]}")


async def record_v2_outcome(
    db: asyncpg.Connection,
    *,
    device_id: str,
    v2_received: bool | None,
    local_midnight: datetime,
    now: datetime,
) -> None:
    """당일 안부 1건으로 ③ 연속 횟수를 갱신한다. 실패해도 호출부(heartbeat)를 막지 않는다.

    호출부 조건: 당일 안부(`is_todays_report`)이고 수동 보고가 아니며 새로 기록된 행(중복 아님).
    """
    if v2_received is None:
        return  # 판정 불가 — 구버전·iOS
    try:
        if v2_received:
            await db.execute(
                "UPDATE devices SET android_v2_miss_streak = 0, android_v2_miss_since = NULL "
                "WHERE device_id = $1 AND (android_v2_miss_streak != 0 OR android_v2_miss_since IS NOT NULL)",
                device_id,
            )
            return
        # 오늘 v2를 이 안부보다 **먼저** 보낸 경우에만 센다(슬롯은 FCM 수락 뒤에도 남는 선점 표시).
        # 이번 횟수의 첫 실패가 V2_EXCLUDE_DAYS보다 오래됐으면 1부터 다시 세고 기준점을 지금으로(위 모듈 주석).
        row = await db.fetchrow(
            """UPDATE devices d SET
                   android_v2_miss_streak = n.streak,
                   android_v2_miss_since = CASE WHEN n.cont THEN d.android_v2_miss_since ELSE $3 END,
                   android_v2_excluded = d.android_v2_excluded OR n.streak >= $4,
                   android_v2_excluded_at = CASE WHEN NOT d.android_v2_excluded AND n.streak >= $4
                                                 THEN $3 ELSE d.android_v2_excluded_at END
                  FROM (SELECT id, c.cont,
                               CASE WHEN c.cont THEN android_v2_miss_streak + 1 ELSE 1 END AS streak
                          FROM devices
                          CROSS JOIN LATERAL (SELECT COALESCE(android_v2_miss_since
                                   >= $3::timestamptz - make_interval(days => $5::int), false) AS cont) c
                         WHERE device_id = $1) n
                 WHERE d.id = n.id
                   AND d.android_v2_trigger_slot >= $2
                   AND d.android_v2_trigger_slot <= $3
            RETURNING d.android_v2_miss_streak, d.android_v2_excluded""",
            device_id, local_midnight, now, V2_MISS_STREAK_LIMIT, V2_EXCLUDE_DAYS,
        )
        if row is None:
            return
        if row["android_v2_excluded"] and row["android_v2_miss_streak"] == V2_MISS_STREAK_LIMIT:
            logger.warning(
                f"[Android v2] 자동 제외 — device={device_id[:8]} v2 콜백 {V2_MISS_STREAK_LIMIT}일 연속 미수신"
            )
        else:
            logger.info(
                f"[Android v2] 콜백 미수신 — device={device_id[:8]} streak={row['android_v2_miss_streak']}"
            )
    except Exception as e:  # noqa: BLE001 — 판정 실패가 안부 수신을 깨면 안 된다
        logger.warning(f"[Android v2] 연속 미수신 갱신 실패 device={device_id[:8]}: {e}")


async def expire_exclusions(db: asyncpg.Connection, now: datetime) -> int:
    """자동 제외된 지 `V2_EXCLUDE_DAYS`일이 지난 기기를 다시 v2 대상으로 되돌린다(매일 04:00 정리 잡).

    관리자가 손으로 건 제외(`android_v2_excluded_at` NULL)는 건드리지 않는다. 되돌린 기기 수를 돌려준다.
    """
    status = await db.execute(
        """UPDATE devices SET android_v2_excluded = false, android_v2_excluded_at = NULL,
                              android_v2_miss_streak = 0, android_v2_miss_since = NULL
            WHERE android_v2_excluded = true
              AND android_v2_excluded_at IS NOT NULL
              AND android_v2_excluded_at < $1::timestamptz - make_interval(days => $2::int)""",
        now, V2_EXCLUDE_DAYS,
    )
    n = int(status.rsplit(" ", 1)[-1]) if status else 0
    if n:
        logger.info(f"[Android v2] 자동 제외 만료 — {n}대 다시 v2 대상")
    return n


async def reset_all_exclusions(db: asyncpg.Connection) -> int:
    """모든 기기의 제외·미수신 횟수를 즉시 푼다(관리자 일괄 해제 — 구글 쪽 장애로 대량 제외된 날의 복구용)."""
    status = await db.execute(
        """UPDATE devices SET android_v2_excluded = false, android_v2_excluded_at = NULL,
                              android_v2_miss_streak = 0, android_v2_miss_since = NULL
            WHERE android_v2_excluded = true OR android_v2_miss_streak != 0
               OR android_v2_miss_since IS NOT NULL"""
    )
    return int(status.rsplit(" ", 1)[-1]) if status else 0
