"""예약시각 기반 스케줄러 잡의 "대상 선점" — 창(window) + 슬롯 표시.

## 왜 이 모듈이 있나

세 잡(iOS 트리거 / Android +60m 조기 알림 / +2h 미수신 체크)은 예전에 "지금이 예약시각과
**정확히 같은 분**인가"로 대상을 골랐다. 그 구조의 문제는 전부 같은 뿌리였다:

  · tick 하나를 놓치면(배포·재시작·잡 지연·풀 고갈) 그 분 집단이 **조용히 영구 누락**된다.
    기본 예약시각이 18:00이라 가장 큰 집단이 하필 18:00·19:00·20:00 세 분에 몰린다.
  · advisory lock은 겹쳐 도는 실행만 막을 뿐 "분당 1회"를 보장하지 않아, 레플리카가 둘 이상이면
    같은 분에 잡이 두 번 돌 수 있다(미수신 체크는 그러면 주의→경고로 한 번에 오른다).
  · 대상을 SELECT한 뒤 한참 뒤에 처리하므로, 그 사이 안부를 보낸 사람에게도 알림이 나갔다.

## 해법

대상 조건을 `fire ≤ now < fire + 창`으로 넓히고, **선점과 재확인을 한 문장으로** 처리한다:

    UPDATE devices SET <slot_column> = fire ... WHERE ... AND last_seen < 로컬자정
           AND <slot_column> IS DISTINCT FROM fire  RETURNING ...

`<slot_column>`에는 **그날 발화 슬롯의 UTC 시각(timestamptz)**을 저장한다.

⚠️ **날짜(DATE)가 아니라 슬롯 시각을 저장하는 이유 — 되돌리지 말 것.**
날짜로 저장하면 "오늘은 이미 처리했다"가 되어, 예약시각을 18:00 → 21:00으로 바꾼 날 21:00
트리거가 영영 나가지 않는다(PRD: "미전송 + 새 시각이 미래 → 그 시각에 트리거"). 슬롯 시각이면
새 슬롯은 다른 값이라 정상 발화하고, **같은 슬롯의 중복만** 막힌다. 이전의 정확일치 방식과
의미가 동일하다.

## 불변 규칙

  · **하한은 반드시 `fire ≤ now`다.** 정각보다 일찍 보내면 안 된다 — iOS 확장은 예약시각 전에
    도착한 트리거를 무시하고(`scheduledTimePassed`), 일찍 보낸 +60m 알림은 정상 기기를 깨운다.
  · **창은 자정에서 자연히 잘린다.** "오늘"이 now에서 다시 파생되므로 자정을 넘기면 fire가
    새 날의 미래 시각이 되어 아무도 매칭되지 않는다(예약시각 21시 상한과 같은 구조적 제약).
  · **now는 파라미터다.** DB `now()`를 쓰면 DST·자정·시간대별 경계를 결정적으로 테스트할 수 없다.
  · `FOR UPDATE SKIP LOCKED`는 동시에 같은 행을 선점하려는 두 인스턴스 중 하나만 통과시키고,
    heartbeat 처리 중인 행(그 트랜잭션이 행을 잠금)은 이번 tick에서 건너뛴다 — 안부가 막 도착하는
    중이므로 건너뛰는 것이 맞고, 창 안이면 다음 tick에 다시 평가된다.
  · 바깥 UPDATE의 `last_seen < 로컬자정`은 서브쿼리 스냅샷 이후에 도착한 안부를 걸러내는
    **재확인**이다(READ COMMITTED의 UPDATE는 최신 행 버전을 다시 평가한다).
"""
from __future__ import annotations

from datetime import datetime
from typing import Sequence

import asyncpg

# 슬롯 표시 컬럼 — 잡마다 하나. 컬럼명은 SQL에 직접 들어가므로 화이트리스트로만 받는다.
SLOT_IOS_TRIGGER = "ios_trigger_slot"
SLOT_EARLY_NET = "early_net_slot"
SLOT_MISSED_CHECK = "missed_check_slot"
# Android FCM v2 구제 트리거(앱 저장소 .ref/Android-FCM-v2-정시트리거-체크리스트.md)
SLOT_ANDROID_V2_TRIGGER = "android_v2_trigger_slot"
SLOT_COLUMNS = (SLOT_IOS_TRIGGER, SLOT_EARLY_NET, SLOT_MISSED_CHECK, SLOT_ANDROID_V2_TRIGGER)

# 잡별 발화 오프셋(예약시각 기준 분)
OFFSET_IOS_TRIGGER = 0
OFFSET_EARLY_NET = 60
OFFSET_MISSED_CHECK = 120
# ⚠️ v2는 정각이 아니라 **+10분**이다(2026-11-30 결정). 앱의 알람·워커가 정각에 먼저 보내고, v2는 그때까지
# 안부가 없는 기기(백그라운드 차단·딥 Doze)만 구제한다 — 보낸 기기는 선점 조건(last_seen)에서 자연히 빠진다.
# 그래서 v2 발송량이 "그 시각 전체"가 아니라 "+10분까지 못 보낸 기기"로 줄고, 앱과 시각을 맞출 필요도 없다.
OFFSET_ANDROID_V2_TRIGGER = 10


def fire_time_sql(now_param: str, offset_expr: str, device_alias: str = "d", tz_expr: str = "zz.tz") -> str:
    """기기 로컬 날짜 기준 '오늘의 발화 슬롯'을 UTC timestamptz로 만드는 SQL 식.

    now_param: now를 가리키는 SQL 식(예: "$1::timestamptz").
    tz_expr:   유효한 IANA 이름을 주는 식. 불량 zone 1건이 매분 전체 쿼리를 throw시키지 않도록
               호출부가 pg_timezone_names LEFT JOIN + COALESCE로 서울 폴백을 보장해야 한다.
    """
    return (
        f"((date_trunc('day', {now_param} AT TIME ZONE {tz_expr}) "
        f"+ make_interval(mins => {device_alias}.heartbeat_hour * 60 + {device_alias}.heartbeat_minute + {offset_expr})) "
        f"AT TIME ZONE {tz_expr})"
    )


def local_midnight_sql(now_param: str, tz_expr: str = "zz.tz") -> str:
    """기기 로컬 '오늘 자정'을 UTC timestamptz로."""
    return f"(date_trunc('day', {now_param} AT TIME ZONE {tz_expr}) AT TIME ZONE {tz_expr})"


async def claim_due_devices(
    db: asyncpg.Connection,
    *,
    slot_column: str,
    offset_minutes: int,
    window_minutes: int,
    now: datetime,
    limit: int,
    platform: str | None = None,
    need_fcm_token: bool = False,
    need_push_heartbeat: bool = False,
    only_android_v2_test: bool = False,
    exclude_android_v2_test: bool = False,
    android_v2_targets: bool = False,
) -> list[asyncpg.Record]:
    """발화 시각이 지났고(창 안이며) 오늘 안부가 없고 아직 선점되지 않은 기기를 **선점해** 돌려준다.

    선점된 행은 slot_column이 이번 슬롯 시각으로 채워져 같은 슬롯에서 다시 선택되지 않는다.
    한 번에 최대 `limit`건만 선점한다 — 나머지는 다음 tick(창 안)에 이어서 처리된다. 한 번에
    전부 선점하면 처리 도중 프로세스가 죽을 때 선점만 되고 처리되지 않은 대상이 커진다.

    반환 컬럼: dev_pk, user_id, device_id, platform, fcm_token, locale, battery_level,
              suspicious_count, heartbeat_hour, heartbeat_minute, last_seen, fire_utc, local_midnight
    """
    if slot_column not in SLOT_COLUMNS:
        raise ValueError(f"알 수 없는 슬롯 컬럼: {slot_column}")
    if now.tzinfo is None:
        raise ValueError("now는 timezone-aware여야 한다")

    extra = []
    if platform is not None:
        extra.append("AND d.platform = $5")
    if need_fcm_token:
        extra.append("AND d.fcm_token IS NOT NULL AND d.fcm_token != ''")
    if need_push_heartbeat:
        extra.append("AND d.supports_push_heartbeat = true")
    # Android FCM v2 실기기 시험 모드(시험 전용): 정각 v2 잡은 시험 기기만, +60분 잡은 시험 기기 제외
    if only_android_v2_test:
        extra.append("AND d.android_v2_test = true")
    if exclude_android_v2_test:
        extra.append("AND d.android_v2_test = false")
    # 정각 v2 잡의 대상 — 앱에 주는 `android_v2_active`와 **같은 조건 문자열**(services/android_v2.py)
    if android_v2_targets:
        from services.android_v2 import target_condition_sql
        extra.append(target_condition_sql("d"))
    extra_sql = "\n                    ".join(extra)

    sql = f"""
        WITH due AS (
            SELECT d.id AS dev_pk, d.user_id, d.device_id, d.platform, d.fcm_token, d.locale,
                   d.battery_level, d.suspicious_count, d.heartbeat_hour, d.heartbeat_minute,
                   d.last_seen, s.fire_utc, s.local_midnight
              FROM users u
              JOIN devices d ON d.user_id = u.id
              LEFT JOIN pg_timezone_names z ON z.name = d.timezone
              CROSS JOIN LATERAL (SELECT COALESCE(z.name, 'Asia/Seoul') AS tz) zz
              CROSS JOIN LATERAL (
                    SELECT {local_midnight_sql("$1::timestamptz")} AS local_midnight,
                           {fire_time_sql("$1::timestamptz", "$2::int")} AS fire_utc
              ) s
             WHERE u.invite_code IS NOT NULL
                    {extra_sql}
               AND s.fire_utc <= $1::timestamptz
               AND $1::timestamptz < s.fire_utc + make_interval(mins => $3::int)
               AND d.last_seen < s.local_midnight
               AND d.{slot_column} IS DISTINCT FROM s.fire_utc
             ORDER BY d.id
             LIMIT $4
               FOR UPDATE OF d SKIP LOCKED
        )
        UPDATE devices d
           SET {slot_column} = due.fire_utc
          FROM due
         WHERE d.id = due.dev_pk
           AND d.last_seen < due.local_midnight
        RETURNING due.dev_pk, due.user_id, due.device_id, due.platform, due.fcm_token, due.locale,
                  due.battery_level, due.suspicious_count, due.heartbeat_hour, due.heartbeat_minute,
                  due.last_seen, due.fire_utc, due.local_midnight
    """
    args: list = [now, offset_minutes, window_minutes, limit]
    if platform is not None:
        args.append(platform)
    return await db.fetch(sql, *args)


async def release_claims(
    db: asyncpg.Connection,
    *,
    slot_column: str,
    claims: Sequence[tuple[int, datetime]],
) -> int:
    """선점을 되돌려 다음 tick(창 안)에 재시도되게 한다.

    ⚠️ **알림 쓰기(alerts)가 없는 순수 푸시 잡(iOS 트리거, +60m)에서만 쓴다.** FCM이 수락하지
    않은 건만 되돌린다 — 이미 FCM이 받은 건은 되돌리지 않으므로 같은 슬롯을 두 번 보내지 않는다
    (iOS의 "정각 1회, 재시도 금지" 원칙은 "수락된 푸시를 다시 보내지 않는다"는 뜻이다. 푸시를 또
    보내도 잠든 기기가 깨어나는 시각은 같기 때문이다. FCM 서버가 거부한 건은 애초에 기기로
    가지 않았으므로 해당 없다).
    미수신 체크는 alerts 에스컬레이션이 얽혀 있어 되돌리면 두 단계가 한 번에 오를 수 있으므로
    절대 쓰지 말 것.

    `slot_column = 슬롯` 조건이 있어, 그 사이 더 새로운 슬롯이 선점됐다면 건드리지 않는다.
    """
    if slot_column not in SLOT_COLUMNS:
        raise ValueError(f"알 수 없는 슬롯 컬럼: {slot_column}")
    if not claims:
        return 0
    ids = [c[0] for c in claims]
    slots = [c[1] for c in claims]
    result = await db.execute(
        f"""UPDATE devices d SET {slot_column} = NULL
              FROM unnest($1::int[], $2::timestamptz[]) AS t(id, slot)
             WHERE d.id = t.id AND d.{slot_column} = t.slot""",
        ids, slots,
    )
    return int(result.rsplit(" ", 1)[-1]) if result else 0
