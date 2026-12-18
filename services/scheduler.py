"""APScheduler 기반 스케줄러

- 매 1분: heartbeat 미수신 경고 체크 (예약시각 +2h ~ +3h 창)
- 매 1분: iOS heartbeat 트리거 푸시 (예약시각 ~ +30m 창)
- 매 1분: Android 조기 미전송 알림 (예약시각 +60m ~ +90m 창, 미전송 대상)
- 매 1분(30초): 셀프케어 날짜 세기와 매일 묻는 알림 (예약시각 +2h, services/self_care_daily.py)

⚠️ 위 세 잡은 "정확히 그 분"이 아니라 **창 + 슬롯 선점** 방식이다. 설계 근거와 불변 규칙은
services/schedule_claim.py 상단 주석을 먼저 읽을 것.
- 15분마다(40초): 대상자·보호자 모두 자정이 지난 알림 삭제
- 매일 00:00 KST: 구독 만료 체크
- 매일 03:00 KST: 보호자 미연결 대상자 정리
- 매일 04:00 KST: 30일 초과 heartbeat_logs 삭제 + Android v2 자동 제외 7일 만료
"""
from __future__ import annotations

import asyncio
import functools
import logging
import os
import threading
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.events import EVENT_JOB_ERROR, EVENT_JOB_MAX_INSTANCES, EVENT_JOB_MISSED

import asyncpg

from database import (
    DbUnreachableError,
    get_sched_pool,
    try_advisory_lock,
    LOCK_HEARTBEAT_CHECK,
    LOCK_CLEANUP_NOTI,
    LOCK_SUB_EXPIRE,
    LOCK_CLEANUP_SUBJECTS,
    LOCK_CLEANUP_LOGS,
    LOCK_IOS_HB_TRIGGER,
    LOCK_EARLY_SAFETY_NET,
    LOCK_ANDROID_V2_TRIGGER,
    LOCK_SELF_CARE,
    LOCK_TRIAL_NOTICE,
)
from i18n.messages import get_message
from services.alert_service import get_guardian_settings, should_send, should_push
from services.heartbeat_service import _save_notification_event, _get_active_guardians, _get_invite_code, _push_to_guardians
from services import db_outage, self_care_daily, send_gate
from services.self_care_crypto import is_enabled as self_care_enabled
from services.self_care_location import forget_old_locations
from services.schedule_claim import (
    OFFSET_ANDROID_V2_TRIGGER,
    OFFSET_EARLY_NET,
    OFFSET_IOS_TRIGGER,
    OFFSET_MISSED_CHECK,
    SLOT_ANDROID_V2_TRIGGER,
    SLOT_EARLY_NET,
    SLOT_IOS_TRIGGER,
    SLOT_MISSED_CHECK,
    claim_due_devices,
    release_claims,
)

logger = logging.getLogger(__name__)

# 잡 기본값을 명시한다.
#  · misfire_grace_time=30: 이벤트 루프가 잠깐 바빠 tick 시작이 늦어도 1초(기본값)에 버려지지 않는다.
#    시작이 늦어져도 아래 잡들은 창 + 슬롯 선점이라 같은 tick에서 정상 처리된다.
#  · coalesce=True: 밀린 실행이 여러 번 쌓여도 한 번만 돈다.
#  · max_instances=1: 같은 잡이 겹쳐 돌지 않는다. 이전 실행이 길어져 tick이 건너뛰어져도 창 안이면
#    다음 tick이 이어서 처리한다(예전에는 그 분 집단이 영구 누락). 건너뜀은 아래 리스너가 알린다.
scheduler = AsyncIOScheduler(
    timezone="Asia/Seoul",
    job_defaults={"misfire_grace_time": 30, "coalesce": True, "max_instances": 1},
)

# ── 창(window) 길이(분) ──────────────────────────────────────────────
# 발화 시각(fire)부터 이 시간 안에서만 대상으로 잡는다. 상한을 두는 이유:
#  · iOS 트리거 / +60m 알림: 너무 늦게 가면 의미가 없다. +60m 알림 창(~+90m)은 +2h 미수신 체크보다
#    먼저 끝나야 하고, iOS 트리거는 오프라인 폴백(+45m)이 사용자 유도를 이미 맡는다.
#  · 미수신 체크: +3h까지(2026-11-30, 30분→60분). 그 뒤엔 그날 판정을 포기한다(다음 날 사다리로 넘어감).
#    넓힌 이유: 한 tick 처리량에 상한이 있어(아래) 서버 장애일처럼 미수신이 한꺼번에 몰리면 창이 끝나
#    **그날 보호자 경고가 나가지 않는다**. 늦게라도 나가는 쪽이 낫다(평소에는 +2h 직후에 끝난다).
#    예약시각 상한이 21:00이라 +3h는 자정에서 정확히 끝난다(창은 자정에서 자연히 잘린다 — schedule_claim).
IOS_TRIGGER_WINDOW_MIN = 30
EARLY_NET_WINDOW_MIN = 30
MISSED_CHECK_WINDOW_MIN = 60

# 한 번에 선점하는 최대 건수. 한 번에 전부 선점하면 처리 도중 프로세스가 죽을 때
# "선점만 되고 처리되지 않은" 대상이 커진다. 못 잡은 나머지는 다음 tick(창 안)이 이어받는다.
PUSH_JOB_BATCH = 1500
MISSED_CHECK_BATCH = 300
# 미수신 체크는 한 tick 안에서 이 시간(초) 안에 끝날 만큼만 "선점 → 처리"를 반복한다(2026-11-30). 예전에는
# tick당 1회(300건)라 처리 속도와 무관하게 분당 300건이 상한이었다. 다음 묶음은 **직전 묶음이 걸린 시간만큼 더
# 해도 예산 안일 때만** 시작한다 — 묶음 하나가 수십 초라(실측 300건 37초), 시작 시각만 보면 60초를 넘겨 다음
# tick이 버려진다(Discord "겹침" 경보).
MISSED_CHECK_TICK_BUDGET_S = 45

# 푸시 전용 잡의 동시 발송 상한 — FCM 대량 트리거 풀(push_service._FCM_THREADS, 기본 20)과 맞춘다.
# 보호자 알림은 별도 풀(_FCM_GUARDIAN_EXECUTOR)이라 이 잡들이 가득 차도 밀리지 않는다(2026-12-05).
_PUSH_JOB_CONCURRENCY = int(os.getenv("FCM_THREADS", "20"))
# 미수신 체크 동시 처리 수. 행마다 자기 DB 커넥션을 쓰므로 스케줄러 풀(database.py 주석 참조) 안에서 정한다.
# ⚠️ 풀에서 락 커넥션 5개 + 여유 2개를 뺀 값을 넘지 않게 묶는다 — 넘으면 다른 잡의 락 획득이 시간 초과돼
# "DB 응답 없음" 거짓 경보가 난다. (Railway 변수로 SCHED_POOL_MAX=10이 남아 있으면 3이 된다.)
_SCHED_POOL_MAX = int(os.getenv("SCHED_POOL_MAX", "16"))
MISSED_CHECK_CONCURRENCY = max(1, min(int(os.getenv("MISSED_CHECK_CONCURRENCY", "8")), _SCHED_POOL_MAX - 7))


def _singleton(lock_key: int):
    """잡을 advisory lock으로 감싸 멀티 인스턴스에서 단 하나만 실행하게 한다.

    락을 못 잡으면(다른 인스턴스가 실행 중) 즉시 양보한다. 락 보유 인스턴스가
    죽어도 다음 fire 때 다른 인스턴스가 락을 잡아 자가 치유된다 (SPOF 없음).
    잡 본문은 DB 트랜잭션으로 감싸지 않고 기존처럼 짧은 statement를 유지한다
    — push 네트워크 호출 동안 tx/락을 길게 들고 있지 않기 위함.

    락 쿼리는 매분 도는 DB 상태 점검을 겸한다: 락 단계가 `DbUnreachableError`로 끝나면 잡 오류로
    올리지 않고 `db_outage.mark_down`으로 넘기고(장애 알림은 시작 1건만), 정상 왕복하면
    `mark_up`(장애 중이었으면 복구 1건). 잡 본문의 오류는 그대로 EVENT_JOB_ERROR로 알린다.
    """
    def deco(fn):
        @functools.wraps(fn)
        async def wrapper():
            try:
                async with try_advisory_lock(lock_key) as acquired:
                    db_outage.mark_up()
                    if not acquired:
                        logger.debug("[%s] 다른 인스턴스가 실행 중 — 스킵", fn.__name__)
                        return
                    await fn()
            except DbUnreachableError as e:
                logger.warning("[%s] DB 응답 없음 — 이번 tick 건너뜀: %s", fn.__name__, e)
                db_outage.mark_down(fn.__name__, e)
        return wrapper
    return deco


# ─────────────────────────────────────────────────────────────
# 2. Heartbeat 미수신 경고 체크 (매 1분)
# ─────────────────────────────────────────────────────────────

async def job_heartbeat_check() -> None:
    """예약시각 +2h ~ +3h 창에서 오늘 안부가 없는 대상을 선점해 미수신 판정을 한다.

    **정확히 +2h인 분**이 아니라 창 + 슬롯 선점이다(services/schedule_claim.py). tick을 놓치거나
    잡이 길어져도 창 안이면 다음 tick이 이어받고, 같은 슬롯을 두 번 처리하지 않는다 — 레플리카가
    둘 이상이어도 같은 분에 주의→경고가 한 번에 오르지 않는다.

    한 tick 안에서 `MISSED_CHECK_TICK_BUDGET_S`초까지 "300건 선점 → 처리"를 반복한다(_run_missed_check).

    미수신 판정은 기기 로컬 타임존(devices.timezone) 기준이다 — "오늘 자정"과 "예약시각 +2h"를
    모두 기기 로컬 시각으로 계산한 뒤 UTC instant로 환산한다. 불량 zone은 pg_timezone_names
    LEFT JOIN으로 'Asia/Seoul' 폴백시켜 1건이 매분 전체 쿼리를 throw시키는 일을 막는다.

    ⚠️ **선점은 되돌리지 않는다**(release_claims 금지). 이 잡은 alerts를 쓰므로, 처리 도중 실패를
    되돌려 재시도하면 같은 날 주의→경고가 한 번에 오를 수 있다. 실패한 행은 오류 알림으로 드러내고
    그날은 포기한다(다음 날 사다리가 이어진다).
    """
    await _run_missed_check(datetime.now(timezone.utc))


async def _run_missed_check(now: datetime, *, budget_s: float | None = None) -> int:
    """미수신 체크 1 tick. 처리한 사용자 수를 돌려준다(테스트용).

    ⚠️ 묶음은 **순차**다 — 앞 묶음을 다 처리한 뒤 다음 묶음을 선점한다. 같은 사용자의 기기 둘이 서로 다른
    묶음에 들어가도 동시에 처리되지 않는다(아래 "사용자 단위 직렬화"는 묶음 안의 동시 처리만 막는다).
    """
    if budget_s is None:
        budget_s = MISSED_CHECK_TICK_BUDGET_S
    loop = asyncio.get_running_loop()
    started = loop.time()
    pool = get_sched_pool()
    total_claimed = total_rows = 0
    failed: list = []
    sem = asyncio.Semaphore(MISSED_CHECK_CONCURRENCY)

    async def _one(row) -> None:
        async with sem:
            # ⚠️ 행마다 **자기 커넥션**을 쓴다 — asyncpg 커넥션 하나로 동시 쿼리를 돌리면
            # "another operation is in progress" 오류가 난다.
            async with pool.acquire() as db:
                await _process_missed_heartbeat(db, dict(row))

    while True:
        batch_started = loop.time()
        async with pool.acquire() as db:
            claimed = await claim_due_devices(
                db,
                slot_column=SLOT_MISSED_CHECK,
                offset_minutes=OFFSET_MISSED_CHECK,
                window_minutes=MISSED_CHECK_WINDOW_MIN,
                now=now,
                limit=MISSED_CHECK_BATCH,
                # invite_code가 있는 대상자만(claim_due_devices가 users.invite_code IS NOT NULL 보장).
            )
        if not claimed:
            break

        # **사용자 단위 직렬화**: alerts는 사용자 단위인데 선점은 기기 행 단위다. 한 사용자의 기기가
        # 둘 이상이면 같은 묶음에서 둘 다 처리되어 has_active_alert/create_alert의 check-then-insert가
        # 겹치고 주의→경고가 한 번에 오른다. 사용자당 한 행(가장 최근에 본 기기)만 처리한다.
        by_user: dict = {}
        for r in claimed:
            cur = by_user.get(r["user_id"])
            if cur is None or r["last_seen"] > cur["last_seen"]:
                by_user[r["user_id"]] = r
        rows = list(by_user.values())

        results = await asyncio.gather(*(_one(r) for r in rows), return_exceptions=True)
        failed.extend(r for r in results if isinstance(r, BaseException))
        total_claimed += len(claimed)
        total_rows += len(rows)
        now_t = loop.time()
        if len(claimed) < MISSED_CHECK_BATCH or (now_t - started) + (now_t - batch_started) > budget_s:
            break

    for exc in failed:
        logger.error("[미수신 체크] 행 처리 실패: %r", exc)
    if failed:
        from services.notify import notify_error
        await notify_error("미수신 체크 행 처리 실패", failed[0])
    if total_claimed:
        elapsed_ms = int((loop.time() - started) * 1000)
        logger.info(
            "[미수신 체크] 처리 — 선점 %d건 / 사용자 %d명 / 실패 %d건 / %dms",
            total_claimed, total_rows, len(failed), elapsed_ms,
        )
    return total_rows


async def _process_missed_heartbeat(db: asyncpg.Connection, row: dict) -> None:
    user_id = row["user_id"]

    # **처리 직전 재확인.** 선점 시점과 이 행을 실제로 처리하는 시점 사이에는 (병렬도·FCM 왕복에 따라)
    # 수 초~수십 초가 있다. 그 사이 안부가 도착했다면 "안부 확인이 필요합니다" 푸시와 보호자 경고를
    # 보내면 안 된다(예전엔 SELECT 후 순차 처리라 뒤쪽 행일수록 이 오발송 위험이 컸다).
    # dev_pk/local_midnight가 없는 호출(테스트 등)은 기존처럼 그대로 진행한다.
    if row.get("dev_pk") is not None and row.get("local_midnight") is not None:
        fresh = await db.fetchval("SELECT last_seen FROM devices WHERE id = $1", row["dev_pk"])
        if fresh is None or fresh >= row["local_midnight"]:
            logger.info("[미수신 체크] 선점 후 안부 도착 — 스킵 user_id=%s", user_id)
            return
        row = {**row, "last_seen": fresh}

    # None은 "0%"가 아니라 "모름"이다(배터리를 싣지 않은 heartbeat, G+S 해제 시 초기화 등).
    # `or 0`으로 읽으면 실제로 안부가 끊긴 날 '배터리 방전 추정 (0%)'만 보내고 return해,
    # 주의→경고→긴급 사다리가 매일 거기서 멈춘다. 모르면 배터리 분기를 건너뛰고 미수신 판정으로 간다.
    battery_level = row["battery_level"]

    # 0. 대상자 본인 안부유도 푸시 (Android 한정, 구독·보호자 유무와 무관).
    #    iOS는 클라의 정시 로컬알림(gs_deadman)이 PRIMARY 트리거이므로 서버 푸시 제외.
    #    아래 보호자 gate(_get_active_guardians) **앞**에 두어, 보호자가 없거나 전원
    #    구독 만료여도 대상자에겐 "앱을 열어 안부를 보내달라"는 푸시가 전달되게 한다.
    #    스케줄러가 미수신일마다 하루 1회 발화하므로, 사용자가 무시하면 다음 날 같은
    #    시각에 재발송되어 기존 일일 로컬 안전망 알림의 "무시 시 반복"을 그대로 대체한다.
    #    셀프케어 사용자에게는 같은 시각에 '나를 위한 안부'의 묻는 알림이 가므로 이것은 보내지 않는다.
    #    구독이 끝나 안부 보내기가 멈춘 사람에게도 보내지 않는다 — 보내 봐야 받을 사람이 없다(services/send_gate).
    #    그 사람은 아래 보호자 조회도 비어 여기서 끝난다.
    if row.get("platform") == "android" and row.get("fcm_token") and not await self_care_daily.will_ask(
        db, user_id, now=datetime.now(timezone.utc), local_midnight=row.get("local_midnight") or datetime.now(timezone.utc),
    ) and not await send_gate.is_blocked(db, user_id):
        from services.push_service import push_subject_safety_net
        await push_subject_safety_net(row["fcm_token"], row.get("locale") or "ko_KR")

    guardians = await _get_active_guardians(db, user_id)
    if not guardians:
        return

    last_seen_dt = row["last_seen"]
    from services.alert_service import create_alert, has_active_alert
    from services.push_service import (
        push_battery_dead, push_caution, push_warning, push_urgent
    )

    invite_code = await _get_invite_code(db, user_id)

    # 1. 마지막 배터리 < 20% → **첫 미수신일만** '배터리 방전 추정'을 알리고, 둘째 날부터는 아래 사다리로 오른다.
    #
    # ⚠️ 정보 등급에서 끝내지 말 것(2026-12-14). 예전엔 정보 경고가 하나라도 있으면 아무것도 보내지 않고
    # return해서, 배터리가 부족한 채 안부가 끊긴 대상자는 며칠이 지나도 보호자에게 주의·경고·긴급이 가지
    # 않았다(배터리 부족 heartbeat가 정보 경고를 이미 만들어 두므로 방전 알림조차 안 갔다). 충전을 잊은
    # 것이라면 하루면 돌아온다 — 이틀째부터는 배터리로 설명하지 않는다.
    #
    # 첫날인지는 경고 유무가 아니라 **마지막 안부 날짜**로 본다(어제 안부가 있었으면 첫날) — 보호자가 확인
    # 완료로 경고를 지워도 방전 알림으로 되돌아가지 않는다. local_midnight가 없는 호출은 첫날로 본다.
    battery_low = battery_level is not None and battery_level < 20
    midnight = row.get("local_midnight")
    if battery_low and (midnight is None or last_seen_dt >= midnight - timedelta(days=1)):
        if not await has_active_alert(db, user_id, "info"):
            await create_alert(db, user_id, "info", last_seen_dt)
        await _save_notification_event(
            db, user_id, invite_code,
            "info",
            get_message("ko_KR", "push_battery_dead_title"),
            get_message("ko_KR", "push_battery_dead_body", battery_level=battery_level),
            message_key="battery_dead",
            message_params={"battery_level": battery_level},
        )
        await _push_to_guardians(
            db, guardians, "info",
            lambda token, locale, alias: push_battery_dead(token, user_id, battery_level, invite_code=invite_code, locale=locale, alias=alias),
        )
        return
    # 방전을 알린 첫날만큼 일수를 더한다 — 긴급 본문의 "N일간"이 실제보다 하루 적어지지 않게.
    skipped = 1 if battery_low else 0

    # 2. 누적 미수신 등급 판정
    has_urgent  = await has_active_alert(db, user_id, "urgent")
    has_warning = await has_active_alert(db, user_id, "warning")
    has_caution = await has_active_alert(db, user_id, "caution")

    if has_urgent:
        await _escalate_urgent_if_needed(db, user_id, last_seen_dt, guardians, invite_code)

    elif has_warning:
        urgent_days = 3 + skipped
        await create_alert(db, user_id, "urgent", last_seen_dt, days_inactive=urgent_days)
        await _save_notification_event(
            db, user_id, invite_code,
            "urgent",
            get_message("ko_KR", "push_urgent_title"),
            get_message("ko_KR", "push_urgent_body", days=urgent_days),
            message_key="urgent",
            message_params={"days": urgent_days},
        )
        await _push_to_guardians(
            db, guardians, "urgent",
            lambda token, locale, alias: push_urgent(token, user_id, days=urgent_days, invite_code=invite_code, locale=locale, alias=alias),
        )

    elif has_caution:
        await create_alert(db, user_id, "warning", last_seen_dt, days_inactive=2 + skipped)
        await _save_notification_event(
            db, user_id, invite_code,
            "warning",
            get_message("ko_KR", "push_warning_title"),
            get_message("ko_KR", "push_warning_body"),
            message_key="warning",
        )
        await _push_to_guardians(
            db, guardians, "warning",
            lambda token, locale, alias: push_warning(token, user_id, invite_code=invite_code, locale=locale, alias=alias),
        )

    else:
        await create_alert(db, user_id, "caution", last_seen_dt, days_inactive=1 + skipped)
        await _save_notification_event(
            db, user_id, invite_code,
            "caution",
            get_message("ko_KR", "push_caution_title"),
            get_message("ko_KR", "push_caution_missing_body"),
            message_key="caution_missing",
        )
        await _push_to_guardians(
            db, guardians, "caution",
            lambda token, locale, alias: push_caution(token, user_id, invite_code=invite_code, locale=locale, alias=alias),
        )


async def _escalate_urgent_if_needed(
    db: asyncpg.Connection,
    user_id: int,
    last_seen_dt: datetime,
    guardians: list,
    invite_code: str | None = None,
) -> None:
    """긴급이 이어지는 날 — 일수를 올리고 **매일** 푸시를 보낸다.

    ⚠️ 횟수 제한을 다시 넣지 말 것(2026-12-14). 예전엔 5번까지만 보내 9일째부터 조용히 멈췄고, 보호자는
    해결된 것으로 오해할 수 있었다. 멈추는 조건은 셋뿐이다 — 안부가 다시 옴 / 보호자가 확인 완료를 누름 /
    구독·무료 체험이 끝남(`_get_active_guardians`가 거른다). push_count는 기록용으로만 남긴다.
    """
    from services.push_service import push_urgent_secondary
    row = await db.fetchrow(
        """UPDATE alerts SET days_inactive = days_inactive + 1, push_count = push_count + 1
           WHERE subject_user_id = $1 AND alert_level = 'urgent' AND status = 'active'
           RETURNING days_inactive""",
        user_id,
    )
    days = row["days_inactive"] if row else 0

    await _save_notification_event(
        db, user_id, invite_code,
        "urgent",
        get_message("ko_KR", "push_urgent_title"),
        get_message("ko_KR", "push_urgent_body", days=days),
        message_key="urgent",
        message_params={"days": days},
    )
    await _push_to_guardians(
        db, guardians, "urgent",
        lambda token, locale, alias, d=days: push_urgent_secondary(token, user_id, days=d, invite_code=invite_code, locale=locale, alias=alias),
    )


# ─────────────────────────────────────────────────────────────
# 3. 알림 정리 (15분마다) — 대상자·연결된 보호자 모두의 자정이 지난 알림 삭제
# ─────────────────────────────────────────────────────────────
#
# ⚠️ 대상자 시간대 하나만 보고 지우지 말 것(2026-12-08). 보호자 목록은 **보호자 시간대** 기준 "오늘 0시
# 이후"를 보여 주는데(routers/notifications.py), 대상자가 보호자보다 시간이 앞선 지역(예: 대상자 한국·
# 보호자 뉴욕)이면 대상자 자정(뉴욕 오전 10시)에 지워져 보호자가 **아직 오늘 받은 알림·긴급 위치를 잃었다**.
# 그래서 컷오프는 대상자와 연결된 모든 보호자 기기의 "오늘 로컬 0시" 중 **가장 이른 값**이다 — 누군가에게
# 아직 오늘인 알림은 남는다. 그래도 보관은 **최대 24시간**이다 — 각자의 '다음 자정'은 누구에게나 24시간 안에
# 오고, 알림은 그중 가장 늦은 자정에 지워지기 때문(서머타임 바뀌는 날만 25시간). 처리방침(averic-lab 20개 언어)이
# "대상자와 보호자 모두의 자정이 지나면, 최대 24시간"으로 고지하니 규칙을 바꾸면 그 문구도 함께 고친다.
#
# 15분마다 도는 이유: 인도(+5:30)·네팔(+5:45) 같은 30·45분 시간대의 자정도 늦어도 15분 안에 지운다.
# 부하(대상자 10만·알림 30만 실측, 12-08): 기기 시간대 이름 조회 1회(15ms) + 집합 DELETE 1회(평소 0.3초).
# 시간대별 0시는 기기에 있는 시간대 이름(수백 개)마다 한 번만 계산한다 — 대상자별 왕복·계산 없음.

_CLEANUP_FALLBACK_TZ = "Asia/Seoul"

_CLEANUP_DELETE_SQL = """
WITH tzc(tz, cut) AS (SELECT * FROM unnest($1::text[], $2::timestamptz[])),
     s AS (SELECT DISTINCT subject_user_id AS sid FROM notification_events),
     viewers AS (
        SELECT s.sid, d.timezone AS tz FROM s JOIN devices d ON d.user_id = s.sid
        UNION ALL
        SELECT s.sid, gd.timezone FROM s
          JOIN guardians g ON g.subject_user_id = s.sid
          JOIN devices gd ON gd.user_id = g.guardian_user_id
     ),
     cut AS (
        -- 기기가 없거나 시간대 표에 없는 이름이면 기본값($3, 서울 0시)
        SELECT s.sid, MIN(COALESCE(tzc.cut, $3)) AS cutoff
          FROM s LEFT JOIN viewers v ON v.sid = s.sid LEFT JOIN tzc ON tzc.tz = v.tz
         GROUP BY s.sid
     )
DELETE FROM notification_events ne USING cut
 WHERE ne.subject_user_id = cut.sid AND ne.created_at < cut.cutoff"""


def local_midnight_utc(tz_name: str | None, now: datetime) -> datetime:
    """그 시간대의 '오늘 0시'를 UTC로. 없거나 잘못된 이름이면 Asia/Seoul로 본다."""
    tz = ZoneInfo(_CLEANUP_FALLBACK_TZ)
    if tz_name:
        try:
            tz = ZoneInfo(tz_name)
        except Exception:  # ZoneInfoNotFoundError·빈 문자열·경로 문자 등 — 기본값으로
            pass
    return now.astimezone(tz).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)


async def cleanup_notifications(db: asyncpg.Connection, now: datetime) -> int:
    """대상자·연결된 보호자 기기 모두의 '오늘 로컬 0시' 중 가장 이른 시각보다 전에 만든 알림을 지운다."""
    tz_names = [r["timezone"] for r in await db.fetch("SELECT DISTINCT timezone FROM devices")]
    cutoffs = [local_midnight_utc(n, now) for n in tz_names]
    result = await db.execute(
        _CLEANUP_DELETE_SQL, tz_names, cutoffs, local_midnight_utc(None, now)
    )
    return int(result.split()[-1]) if result else 0


async def job_cleanup_notifications() -> None:
    """15분마다 — 대상자·보호자 모두의 자정이 지난 알림 삭제."""
    async with get_sched_pool().acquire() as db:
        deleted = await cleanup_notifications(db, datetime.now(timezone.utc))
    if deleted:
        logger.info(f"[알림 정리] 삭제 완료 — {deleted}건")


async def job_self_care() -> None:
    """셀프케어 — 확인되지 않은 날을 세고 본인에게 묻는다."""
    await self_care_daily.run(datetime.now(timezone.utc))


# ─────────────────────────────────────────────────────────────
# 4. 구독 만료 체크 (매일 00:00 KST)
# ─────────────────────────────────────────────────────────────

async def job_subscription_expire_check() -> None:
    """만료 시각이 지난 구독을 expired로 바꾸고, 그날 알림 하나를 보낸다.

    문구는 받는 사람에 따라 다르다(send_gate.notify_subscription_ended) — 안부 보내기가 멈춘 사람에게는
    "…안부 보내기가 멈췄습니다", 결제한 보호자 덕에 안부가 계속 가고 지켜보는 사람도 없는 사람에게는 보내지 않고,
    그 밖에는 기존 "프리미엄 구독이 만료되었습니다". ⚠️ 체험인지는 expired로 바꾸기 **전에** 읽는다.
    """
    async with get_sched_pool().acquire() as db:
        expired = await db.fetch(
            """SELECT u.id AS user_id, s.plan,
                      (SELECT d.fcm_token FROM devices d WHERE d.user_id = u.id
                        ORDER BY d.updated_at DESC LIMIT 1) AS fcm_token,
                      (SELECT d.locale FROM devices d WHERE d.user_id = u.id
                        ORDER BY d.updated_at DESC LIMIT 1) AS locale
               FROM users u
               JOIN subscriptions s ON u.id = s.user_id
               WHERE u.role = 'guardian'
                 AND s.plan IN ('free_trial', 'yearly')
                 AND s.expires_at < NOW()""",
        )

        for row in expired:
            await db.execute(
                "UPDATE subscriptions SET plan = 'expired', updated_at = NOW() WHERE user_id = $1",
                row["user_id"],
            )
        # 모두 expired로 바꾼 **뒤에** 문구를 고른다 — 같은 날 끝난 두 사람이 서로를 지켜볼 때 앞사람 판정이
        # 아직 안 바뀐 뒷사람 구독을 "살아 있음"으로 보지 않게.
        for row in expired:
            try:
                await send_gate.notify_subscription_ended(
                    db, row["user_id"], row["fcm_token"], row["locale"],
                    was_trial=row["plan"] == "free_trial",
                )
            except Exception as e:  # noqa: BLE001 — 한 사람의 실패가 나머지 알림을 막지 않게
                logger.warning("구독 만료 알림 실패 user_id=%s: %s", row["user_id"], e)

        if expired:
            logger.info(f"구독 만료 처리: {len(expired)}명")


# ─────────────────────────────────────────────────────────────
# 4-b. 무료 체험 끝나기 7일·1일 전 알림 (매시 정각+50초, 사용자 시간대 10시~21시)
# ─────────────────────────────────────────────────────────────

# 사용자 시간대로 이 시각 이후에만 보낸다 — 한밤중 알림을 피한다. 상한을 넘기면 그날은 보내지 않는다.
TRIAL_NOTICE_FROM_HOUR = 10
TRIAL_NOTICE_UNTIL_HOUR = 21  # 이 시각(포함)까지


async def job_trial_ending_notice(now: datetime | None = None) -> int:
    """무료 체험이 끝나면 **안부 보내기가 멈출 사람**에게만 7일 전·1일 전 알림. 보낸 건수를 돌려준다(테스트용).

    - 유료 구독에는 보내지 않는다 — 자동 갱신되는데 서버가 해지 여부를 모른다.
    - 안전 코드가 없는 보호자, 결제한 보호자 덕에 안부가 계속 갈 사람은 받지 않는다(멈출 것이 없다).
    - 날짜는 사용자 기기 시간대로 센다(만료 날짜 − 오늘 = 7 또는 1). 보낸 만료 시각을 `notice_*_for`에 적어
      같은 체험에 두 번 보내지 않는다. 그 사이 사용자가 구독하면 plan이 바뀌어 빠진다.
    """
    from zoneinfo import ZoneInfo
    from services.push_service import push_trial_ending

    now = now or datetime.now(timezone.utc)
    sent = 0
    async with get_sched_pool().acquire() as db:
        rows = await db.fetch(
            """SELECT s.user_id, s.expires_at, s.notice_7d_for, s.notice_1d_for,
                      d.fcm_token, d.locale, d.timezone
                 FROM subscriptions s
                 JOIN users u ON u.id = s.user_id AND u.role = 'guardian' AND u.invite_code IS NOT NULL
                 JOIN LATERAL (SELECT fcm_token, locale, timezone FROM devices
                                WHERE user_id = s.user_id ORDER BY updated_at DESC LIMIT 1) d ON TRUE
                WHERE s.plan = 'free_trial'
                  AND s.expires_at > $1::timestamptz
                  AND s.expires_at < $1::timestamptz + INTERVAL '9 days'
                  AND d.fcm_token IS NOT NULL AND d.fcm_token <> ''
                  AND NOT EXISTS (SELECT 1 FROM guardians g
                                    JOIN subscriptions gs ON gs.user_id = g.guardian_user_id
                                   WHERE g.subject_user_id = s.user_id
                                     AND gs.plan <> 'expired' AND gs.expires_at > $1::timestamptz)""",
            now,
        )
        for r in rows:
            try:
                tz = ZoneInfo(r["timezone"] or "Asia/Seoul")
            except Exception:  # noqa: BLE001
                tz = ZoneInfo("Asia/Seoul")
            local_now = now.astimezone(tz)
            if not (TRIAL_NOTICE_FROM_HOUR <= local_now.hour <= TRIAL_NOTICE_UNTIL_HOUR):
                continue
            days_left = (r["expires_at"].astimezone(tz).date() - local_now.date()).days
            if days_left == 7:
                column, already = "notice_7d_for", r["notice_7d_for"]
            elif days_left == 1:
                column, already = "notice_1d_for", r["notice_1d_for"]
            else:
                continue
            if already == r["expires_at"]:
                continue
            # 먼저 적고 보낸다 — 두 번 보내는 것보다 한 번 빠지는 쪽이 낫다(알림 하나일 뿐이다).
            claimed = await db.fetchval(
                f"""UPDATE subscriptions SET {column} = expires_at
                     WHERE user_id = $1 AND plan = 'free_trial' AND expires_at = $2
                       AND {column} IS DISTINCT FROM expires_at
                 RETURNING 1""",
                r["user_id"], r["expires_at"],
            )
            if not claimed:
                continue
            try:
                if await push_trial_ending(r["fcm_token"], r["locale"] or "ko_KR", days_left=days_left):
                    sent += 1
            except Exception as e:  # noqa: BLE001
                logger.warning("체험 종료 예고 실패 user_id=%s: %s", r["user_id"], e)
    if sent:
        logger.info("[체험 종료 예고] %d건", sent)
    return sent


# ─────────────────────────────────────────────────────────────
# 5. 보호자 미연결 대상자 정리 (매일 03:00 KST)
# ─────────────────────────────────────────────────────────────

async def job_cleanup_orphan_subjects() -> None:
    async with get_sched_pool().acquire() as db:
        subjects_rows = await db.fetch(
            """SELECT u.id FROM users u
               WHERE u.invite_code IS NOT NULL
                 AND u.role = 'subject'
                 AND u.created_at < NOW() - INTERVAL '30 days'
                 AND NOT EXISTS (
                   SELECT 1 FROM guardians g WHERE g.subject_user_id = u.id
                 )""",
        )
        subjects = [row["id"] for row in subjects_rows]

        for user_id in subjects:
            device_rows = await db.fetch(
                "SELECT device_id FROM devices WHERE user_id = $1", user_id
            )
            for dev in device_rows:
                await db.execute(
                    "DELETE FROM heartbeat_logs WHERE device_id = $1", dev["device_id"]
                )

            await db.execute("DELETE FROM alerts WHERE subject_user_id = $1", user_id)
            await db.execute("DELETE FROM notification_events WHERE subject_user_id = $1", user_id)
            await db.execute("DELETE FROM devices WHERE user_id = $1", user_id)
            await db.execute("DELETE FROM users WHERE id = $1", user_id)

        if subjects:
            logger.info(f"보호자 미연결 대상자 정리: {len(subjects)}명")


# ─────────────────────────────────────────────────────────────
# 6. heartbeat_logs 30일 초과 삭제 (매일 04:00 KST)
# ─────────────────────────────────────────────────────────────

async def job_cleanup_old_logs() -> None:
    async with get_sched_pool().acquire() as db:
        await db.execute(
            "DELETE FROM heartbeat_logs WHERE server_ts < NOW() - INTERVAL '30 days'"
        )
        # rate_limits 윈도우는 60초짜리라 1시간만 지나도 무의미 — 테이블 무한 증식 방지.
        await db.execute(
            "DELETE FROM rate_limits WHERE window_start < NOW() - INTERVAL '1 hour'"
        )
        # 셀프케어 메일 기록 — 인증번호와 탈퇴한 사람의 것은 하루 발송 횟수를 세는 동안만 남긴다. 나머지는 같은 메일이
        # 두 번 나가지 않게 가장 긴 기간(90일)보다 오래 둔다.
        await db.execute(
            """DELETE FROM self_care_messages
                WHERE ((kind = 'verify' OR user_id IS NULL) AND created_at < NOW() - INTERVAL '2 days')
                   OR created_at < NOW() - INTERVAL '120 days'"""
        )
        await db.execute("DELETE FROM self_care_links WHERE expires_at < NOW()")
        await forget_old_locations(db, datetime.now(timezone.utc))
        # Android FCM v2 ③ 자동 제외 7일 만료 — 실패해도 로그 정리는 이미 끝났다.
        try:
            from services.android_v2 import expire_exclusions
            await expire_exclusions(db, datetime.now(timezone.utc))
        except Exception as e:  # noqa: BLE001
            logger.error("[Android v2] 자동 제외 만료 실패: %s", e)
    logger.info("30일 초과 heartbeat_logs + 만료 rate_limits 삭제 완료")


# ─────────────────────────────────────────────────────────────
# 스케줄러 등록
# ─────────────────────────────────────────────────────────────

def _notify_in_thread(context: str, exc: BaseException | None = None, tb_text: str | None = None) -> None:
    """Discord 통보를 별도 스레드로 보낸다.

    notify_error_sync는 블로킹 urllib이다. APScheduler 리스너는 이벤트 루프 스레드에서 호출될 수
    있어 그 자리에서 직접 부르면 **네트워크 응답을 기다리는 동안 루프가 멈춘다** — 그 사이 API
    요청과 다른 잡이 함께 정지한다(알림이 필요한 순간은 대개 이미 바쁠 때다).
    """
    from services.notify import notify_error_sync
    threading.Thread(
        target=notify_error_sync,
        args=(context,),
        kwargs={"exc": exc, "tb_text": tb_text},
        daemon=True,
    ).start()


def _on_job_error(event) -> None:
    """잡 실행 중 예외 발생 시 Discord로 통보.

    event.traceback은 사전 포맷된 스택 문자열이라 그대로 넘긴다(예외 객체의
    __traceback__은 리스너까지 살아오지 않는 경우가 있음).
    """
    _notify_in_thread(
        f"스케줄러 잡 '{event.job_id}'",
        exc=event.exception,
        tb_text=event.traceback,
    )


def _on_job_skipped(event) -> None:
    """tick이 **건너뛰어졌을 때** Discord로 통보 — 이전에는 로그 한 줄(WARNING)만 남아 아무도 몰랐다.

    · EVENT_JOB_MAX_INSTANCES: 이전 실행이 아직 끝나지 않아 이번 tick을 버렸다 = 잡이 1분보다
      오래 걸리고 있다(부하가 한계에 닿기 시작했다는 가장 이른 신호).
    · EVENT_JOB_MISSED: 이벤트 루프가 misfire_grace_time(30초)보다 오래 막혀 tick이 버려졌다.
    세 잡은 창 방식이라 건너뛴 tick이 영구 누락으로 이어지지는 않지만, 규모가 한계에 닿고 있다는
    경보이므로 반드시 사람이 알아야 한다. 같은 잡·같은 종류는 5분에 1회만 통보된다(notify 스로틀).
    DB 장애 중(db_outage.is_down())에는 생략한다 — 원인은 "DB 응답 없음" 한 건으로 이미 알렸다.
    """
    if db_outage.is_down():
        # 원인이 DB 장애임을 이미 알렸다(db_outage). 같은 사건을 잡마다 다시 알리지 않는다.
        logger.warning("tick 건너뜀(%s) — DB 장애 중이라 통보 생략", event.job_id)
        return
    if event.code == EVENT_JOB_MAX_INSTANCES:
        kind, detail = "겹침", "이전 실행이 아직 끝나지 않아 tick을 건너뜀(잡이 1분보다 오래 걸림)"
    else:
        kind, detail = "지연", "실행 시작이 늦어 tick을 건너뜀(이벤트 루프가 오래 막힘)"
    when = getattr(event, "scheduled_run_times", None) or getattr(event, "scheduled_run_time", None)
    _notify_in_thread(
        f"스케줄러 tick 누락({kind}) '{event.job_id}'",
        exc=RuntimeError(f"{detail} — 예정 {when}"),
    )


# ─────────────────────────────────────────────────────────────
# 푸시 전용 잡 공통 — 선점한 대상에게 동시 발송하고 FCM이 수락하지 않은 건만 선점 해제
# ─────────────────────────────────────────────────────────────

async def _drop_blocked(db: asyncpg.Connection, targets, *, once_more: bool = False):
    """선점한 대상에서 **안부 보내기가 멈춘 사람**(services/send_gate)을 뺀다.

    구독이 끝나면 대상자에게 가는 안부 계열 푸시(iOS 정시·Android v2·+60분·+2시간)를 모두 멈춘다(2026-12-18 사용자 결정 —
    앱도 알람·워커·미전송 예약 알림을 멈춘다, 앱 PRD §9.8.1). 공용 선점 SQL은 건드리지 않고 선점 **뒤에** 거른다.
    뺀 행은 선점을 풀지 않는다 — 다음 tick에 다시 잡히지 않고 그날 슬롯을 쓴 것으로 끝난다.
    다시 구독하면(본인 또는 지켜보는 보호자) 다음 예약시각부터 이 필터를 그냥 통과해 자연히 다시 보낸다 —
    그 푸시를 받은 앱이 안부를 보내고 `blocked: false`를 받아 알람·워커·미전송 예약을 되살린다.

    [once_more] (정시·v2 트리거): 멈춤 응답을 **아직 받지 못한 기기**에는 한 번 더 보낸다(`devices.send_blocked_ack`).
    iPhone은 이 응답이 와야 미리 깔린 미전송 예약(최대 7일치)을 지운다 — 결제하던 보호자의 구독이 끝나 멈춘 사람,
    만료 당일 폰이 꺼져 있던 사람은 만료 알림을 받지 못하므로 이 한 번이 유일한 기회다. 그날 iPhone에는 조용한 안내
    하나가 뜬다(확장은 알림을 숨길 수 없다). 응답을 받은 다음 날부터는 보내지 않는다.
    """
    if not targets:
        return targets
    blocked = await send_gate.blocked_user_ids(db, [t["user_id"] for t in targets])
    if not blocked:
        return targets
    stopped = [t for t in targets if t["user_id"] in blocked]
    if once_more:
        acked = await send_gate.acked_device_pks(db, [t["dev_pk"] for t in stopped])
        stopped = [t for t in stopped if t["dev_pk"] in acked]
    drop = {t["dev_pk"] for t in stopped}
    return [t for t in targets if t["dev_pk"] not in drop]


async def _send_claimed_pushes(targets, *, slot_column: str, push_fn) -> int:
    """선점한 대상에게 동시에(상한 _PUSH_JOB_CONCURRENCY) 푸시하고 성공 건수를 돌려준다.

    send_push는 예외를 자체 처리해 bool을 돌려주지만, gather가 한 건의 사고로 전체를 중단시키지
    않도록 return_exceptions로 한 번 더 막는다. **FCM이 수락하지 않은 건(False/예외)만** 선점을
    해제해 다음 tick(창 안)에 재시도되게 한다 — 이미 수락된 건은 절대 되돌리지 않는다.
    죽은 토큰은 send_push가 이미 devices.fcm_token을 NULL로 만들어 다음 선점 쿼리에서 자연히 빠진다.
    """
    sem = asyncio.Semaphore(_PUSH_JOB_CONCURRENCY)

    async def _send(row) -> bool:
        async with sem:
            return await push_fn(row["fcm_token"], row["locale"] or "ko_KR")

    results = await asyncio.gather(*(_send(r) for r in targets), return_exceptions=True)
    failed = [(r["dev_pk"], r["fire_utc"]) for r, res in zip(targets, results) if res is not True]
    if failed:
        try:
            async with get_sched_pool().acquire() as db:
                await release_claims(db, slot_column=slot_column, claims=failed)
        except Exception as e:  # noqa: BLE001 — 해제 실패가 잡을 죽이면 안 된다(다음 슬롯부터 정상)
            logger.error("[선점 해제 실패] %s %d건: %s", slot_column, len(failed), e)
    return len(targets) - len(failed)


# ─────────────────────────────────────────────────────────────
# 2-b. iOS 예약시각 heartbeat 트리거 푸시 (매 1분)
# ─────────────────────────────────────────────────────────────

# iOS 트리거 잡이 매분 몇 초에 도는가 — 기기 시계 오차 여유(setup_scheduler 주석, 2026-12-06).
IOS_TRIGGER_SECOND = 15


async def job_ios_heartbeat_trigger() -> None:
    """iOS 대상자 기기로 **예약시각 정각(+15초)**에 트리거 푸시를 보낸다.

    ⚠️ +15초는 기기 시계가 몇 초 늦은 아이폰 대비다 — 확장은 예약시각 전에 도착한 트리거를 버린다
    (`IOS_TRIGGER_SECOND`, setup_scheduler 주석).

    iOS는 앱이 강제 종료되면 어떤 스케줄러도 돌지 않는다. 킬 상태에서도 실행되는
    유일한 경로가 표시형 푸시가 띄우는 **Notification Service Extension**이며,
    그 확장이 heartbeat를 직접 전송한다(실측 근거:
    kr.co.anbucheck/.claude/docs/ios_nse_field_notes.md — 킬 상태에서 확장 실행,
    HTTPS 왕복 성공, 걸음수 조회까지 확인).

    ⚠️ **+2h가 아니라 정각이다.** 미수신 체크(job_heartbeat_check, +2h)보다 먼저
    도착해야 그날의 안부가 제때 전달되고 거짓 미수신 경고가 나가지 않는다.

    ⚠️ **같은 슬롯을 다시 보내지 않는다 — "정각 1회" 원칙의 정확한 의미(2026-10 창 방식 전환 후).**

    대상 선택이 "정확히 그 분"에서 **창(예약시각 ~ +30분) + 슬롯 선점**으로 바뀌었다
    (services/schedule_claim.py). 그래서 tick을 놓친 날(배포·재시작·잡 지연)에도 최대 +1분 안에
    발송되고(예전엔 그 분 집단이 영구 누락 — ios_nse_field_notes §13.2②), 한 번 FCM이 **수락한**
    푸시는 절대 다시 보내지 않는다. 다시 시도하는 것은 **FCM이 수락하지 않은 건뿐**이다
    (send_push가 False — 그 푸시는 기기로 간 적이 없다). 아래 "재시도를 넣지 말 것"의 근거는
    "푸시를 또 보내도 잠든 기기가 깨어나는 시각은 같다"인데, 수락된 푸시에만 해당하는 이야기다.
    정각보다 **일찍** 보내는 일은 없다(하한 fire ≤ now) — 확장이 예약시각 전 트리거를 무시한다.

    ⚠️ **정각 1회만 보낸다. 재시도를 넣지 말 것.** (위 설명대로 "수락된 푸시의 재발송"에 한한다)

    한때 +5분·+10분 재시도를 넣었다가 되돌렸다(2026-08-26). 이유:

    · **재시도는 잠든 기기를 깨우지 못한다.** 푸시는 기기를 깨우는 수단이 아니라,
      APNs가 보관하고 있다가 **기기가 스스로 깨어날 때** 전달되는 것이다. 몇 번을 더
      보내든 깨어나는 시점은 달라지지 않는다.
    · 유일한 이득은 **APNs 보관 슬롯 재확보**였다(앱당 1칸이라 다른 푸시가 오면 우리
      것이 버려진다). 그런데 마지막 재시도 뒤에 알림이 하나만 더 와도 다시 밀리므로
      **확률을 조금 낮출 뿐 없애지 못한다.**
    · 그리고 그 덮어쓰기 가설 자체가 **아직 확정되지 않았다** — 2026-08-23에 29초 간격
      두 건 중 나중 것만 도착한 관측과 APNs 문서가 맞아떨어질 뿐, 내부를 직접 본 것은 아니다.
    · **사용자 유도는 이미 보장돼 있다.** 트리거가 유실된 날에도 클라의 오프라인 폴백
      알림(예약시각 +45분)이 발화한다. 알림이 필요한 순간에 알림은 반드시 뜬다.

    이 한 번의 발사가 **자동 전송과 사용자 유도를 겸한다** — 기기가 깨어 있으면 확장이
    탭 없이 보내고, 아니면 깨어나는 순간 전달되거나 원본 문구(탭 유도)가 표시된다.
    실패해도 최악이 기존 동작이라는 원칙이 여기서도 유지된다.

    ⚠️ **`supports_push_heartbeat` 게이팅은 전제조건이다.** 확장이 없는 구버전 iOS
    앱은 기존 gs_deadman 정시 로컬 알림을 그대로 갖고 있어, 이 푸시까지 받으면 같은
    시각에 알림이 2개 뜬다. 대상이 고령 사용자라 그 혼란은 이 앱이 없애려는 문제
    그 자체다. 새 클라만 플래그를 올리므로 구버전은 발송 대상에서 자동 제외된다.

    부수 효과: 이 잡을 앱 배포보다 먼저 켜도 그 시점엔 플래그가 true인 기기가 없어
    **실제 발송이 0건**이다. 앱이 퍼지며 점진 전환되고, 문제가 생기면 조건 한 줄로
    전원 롤백된다.

    쿼리 구조는 job_heartbeat_check와 동일하다(기기 로컬 타임존 기준 + 불량 zone은
    pg_timezone_names LEFT JOIN으로 'Asia/Seoul' 폴백). 차이는 +120분 오프셋이 없다는 것뿐.
    """
    from services.push_service import push_heartbeat_trigger

    started = asyncio.get_running_loop().time()
    now = datetime.now(timezone.utc)
    async with get_sched_pool().acquire() as db:
        targets = await claim_due_devices(
            db,
            slot_column=SLOT_IOS_TRIGGER,
            offset_minutes=OFFSET_IOS_TRIGGER,
            window_minutes=IOS_TRIGGER_WINDOW_MIN,
            now=now,
            limit=PUSH_JOB_BATCH,
            platform="ios",
            need_fcm_token=True,
            need_push_heartbeat=True,
        )
        targets = await _drop_blocked(db, targets, once_more=True)
    if not targets:
        return

    # 병렬 발송 — 예전엔 `for ... await`라 n번째 사용자가 n×(FCM 왕복) 늦게 받았고 대상이 늘면
    # 1분 tick을 넘겨 다음 tick이 버려졌다.
    ok = await _send_claimed_pushes(
        targets, slot_column=SLOT_IOS_TRIGGER, push_fn=push_heartbeat_trigger,
    )
    elapsed_ms = int((asyncio.get_running_loop().time() - started) * 1000)
    logger.info(
        "[iOS 트리거 푸시] 발송 — 대상 %d건 / 성공 %d건 / %dms", len(targets), ok, elapsed_ms,
    )


# ─────────────────────────────────────────────────────────────
# 2-c. Android 조기 미전송 알림 (매 1분 / 예약시각 +60m)
# ─────────────────────────────────────────────────────────────

async def job_early_safety_net() -> None:
    """예약시각 **+60분**까지 안부가 오지 않은 Android 기기에 **미전송 알림**을 먼저 보낸다.

    **이 잡은 미전송을 "해결"하지 않는다. 막혀 있던 것을 "뚫는다".**

    `RUN_ANY_IN_BACKGROUND: ignore` 상태에서는 0차 알람과 1차 WorkManager job이
    한 게이트에 동시에 막혀, 그날 안부를 내보내는 것이 서버 푸시 하나뿐이 된다
    (kr.co.anbucheck/.claude/docs/android_scheduling_field_notes.md §8).
    지금까지 그 역할을 해 온 것은 `job_heartbeat_check`(+2h)의 안전망 푸시인데,
    **그 푸시를 쏘는 tick이 보호자 경고를 만드는 바로 그 tick**이라 안부가 7~14초 뒤
    도착하는데도 매일 미수신 판정이 먼저 났다. 이 잡이 1시간 앞서 같은 문을 연다.

    ⚠️⚠️ **데이터 전용(사일런트) 푸시로 되돌리지 말 것.** 2026-09-13에 그렇게 배포했다가
    다음 날 되돌렸다. FCM 공식 문서가 명시한다:
    "If FCM detects a pattern in which messages don't result in user-facing
    notifications, your messages may be deprioritized to normal priority" /
    "When the device is in Doze mode, delivery may be delayed".
    ⚠️ 실측 근거는 **아직 없다** — 09-14 A66-Q1OR(매일 +2h 표시형 알림 12~14초 뒤 전송하던
    기기)이 18:30 사일런트에 무반응이었으나, **같은 날 20:00 표시형에도 무반응**이라 기기 도달
    불가로 판정 불가였다. 교체 근거는 문서이며, **표시형이 문을 연다는 것은 실측됐다**
    (필드노트 §8.9·§8.10.2 — 삼성폰 9일). 게다가 "your messages"라 앱 전체 메시지가 강등될
    위험까지 있어, 효과 없는 사일런트가 유일하게 문을 여는 +2h 알림을 해칠 수 있었다.

    ⚠️ **왜 +60분인가 (+30분이 아니라)** — allow-while-idle 알람의 배달 창이
    **[예약시각, +60분]**이다(`dumpsys alarm`의 `window=+1h0m0s`). +30분이면 알람이 창
    후반(실측 +29~32분)에 뜨는 **정상 기기까지** 매일 알림음을 듣게 된다 — 09-13 테스트폰은
    +30분 알림 20초 전에 보냈다. +60분이면 정상 기기는 이미 보낸 뒤라 **막힌 기기만** 받고,
    +2h 판정까지 60분 여유가 남는다.

    **`push_subject_safety_net`을 그대로 재사용하는 이유** (새 함수를 만들지 말 것):
    - `type=subject_safety_net` → 탭 시 기존과 동일하게 safety_home으로 라우팅
    - `tag=anbu_safety_net` → 안부 전송 성공 시 앱이 `cancelSubjectSafetyNet()`으로 **이 태그의
      알림을 지운다**(실측: 뜬 지 1.7초 만에 소멸). 막힌 기기에서도 몇 초 안에 사라진다
    - +60분에 못 뚫려 +2h 알림이 또 가도 **같은 태그라 쌓이지 않고 교체**된다
    - 문구("💗 안부 확인이 필요합니다")도 +60분 시점에 그대로 참이다

    ⚠️ **소리·진동이 난다.** 안드로이드 8+는 소리를 서버가 아니라 앱의 알림 채널이 정하고,
    앱에는 `anbu_alerts`(Importance.high) 채널 하나뿐이다. 조용히 하려면 앱에 저중요도
    채널을 추가해야 한다(서버가 없는 채널을 지정하면 FCM이 기본 채널로 폴백 → 소리 남).
    막힌 기기는 원래 +2h에 같은 알림을 받았으므로 **새 부담이 아니라 시각이 당겨지는 것**이다.

    ⚠️ **`job_heartbeat_check`와 완전히 별개다.** 함수·쿼리·advisory lock·job id가
    모두 독립이며 그 잡은 한 글자도 바뀌지 않았다. 끄려면 `setup_scheduler`의
    `add_job` 한 줄만 주석 처리하면 정확히 이전 동작으로 돌아간다.

    ⚠️ **`AND d.platform = 'android'`는 필수다.** `job_heartbeat_check`의 쿼리에는 platform
    필터가 없고 Android 게이팅이 `_process_missed_heartbeat` 안에 있다. 그대로 복사하면
    iOS 대상자에게도 가서 **APNs 보관 슬롯(앱당 1칸)을 빼앗아 그날 트리거를 소실**시킨다
    (ios_nse_field_notes.md §13.5). 이 줄을 지우지 말 것.

    ⚠️ **보호자 경고를 만들지 않는다.** 경고 생성·에스컬레이션·`alerts` 적재는 전부 +2h 잡의
    몫이다. 여기서 하는 일은 대상자 본인에게 알림 1건이 전부다.

    **+2h 잡과의 관계는 자동으로 정리된다** — 뚫려서 안부가 나가면 `last_seen`이 오늘이 되어
    +2h 쿼리가 그 기기를 떨어뜨린다. 못 뚫리면 +2h가 기존대로 동작한다 — **최악이 현재 동작이다.**

    **부하·누락 방지**: 대상은 +60분까지 미전송인 부분집합이고 루프 본문이 FCM 1회뿐이라 동시 발송이
    안전하다. 대상 선택은 "정확히 +60분인 분"이 아니라 **창(+60m ~ +90m) + 슬롯 선점**이다
    (services/schedule_claim.py) — tick을 놓쳐도 다음 tick이 이어받는다. 창 상한(+90m)은 +2h 미수신
    체크보다 먼저 끝나 두 알림이 겹치지 않게 한다. FCM이 수락하지 않은 건만 선점을 해제해 재시도한다.
    기기별 발송 로그는 `send_push`가 `subject_safety_net (토큰 앞 10자)`로 남긴다.
    """
    from services.push_service import push_subject_safety_net

    started = asyncio.get_running_loop().time()
    now = datetime.now(timezone.utc)
    async with get_sched_pool().acquire() as db:
        targets = await claim_due_devices(
            db,
            slot_column=SLOT_EARLY_NET,
            offset_minutes=OFFSET_EARLY_NET,
            window_minutes=EARLY_NET_WINDOW_MIN,
            now=now,
            limit=PUSH_JOB_BATCH,
            platform="android",
            need_fcm_token=True,
            # v2 기기도 받는다(2026-11-30) — +10분 v2로도 못 보낸 기기의 다음 구제 단계다. 예전 시험 기간에는
            # 시험 기기를 뺐다(이 푸시의 임시 허용이 v2 실패일 결과를 흐려서). 이제 시험 기기도 운영과 같다.
        )
        targets = await _drop_blocked(db, targets)  # 안부 보내기가 멈춘 사람 제외
    if not targets:
        return

    ok = await _send_claimed_pushes(
        targets, slot_column=SLOT_EARLY_NET, push_fn=push_subject_safety_net,
    )
    elapsed_ms = int((asyncio.get_running_loop().time() - started) * 1000)
    logger.info(
        "[조기 미전송 알림] 발송 — 대상 %d건 / 성공 %d건 / %dms",
        len(targets), ok, elapsed_ms,
    )


# ─────────────────────────────────────────────────────────────
# 2-d. Android FCM v2 구제 트리거 (매 1분 / 예약시각 +10m, 미전송 대상)
# ─────────────────────────────────────────────────────────────

# ⚠️ 킬 스위치 — **기본 켜짐**(2026-11-28 실기기 S3 시작, 사용자 요청). 끄려면 Railway 변수
# `ENABLE_ANDROID_V2_TRIGGER=false` 또는 이 기본값을 되돌린다. 켜져 있어도 **시험 모드 기기
# (`android_v2_test`)에만** 보낸다(시험 단계). Railway 변수 대신 코드 기본값을 바꾼 이유: 변수 변경은
# 재배포를 일으키는데 Aside로 배포·재시작을 하지 않는 것이 이 저장소 규칙이다(.ref/ASIDE-OPS.md §1).
# 프로덕션 확대는 services/android_v2.py의 `ANDROID_V2_ALL_DEVICES`로 한다(대상 = `supports_push_heartbeat`) —
# 그 플래그 없이 구버전 앱에 보내면 원본 알림이 그대로 떠 **정상인 날에도 매일 정각에
# "아직 전하지 못했습니다"**가 된다. 이 스위치를 꺼도 앱 동작은 바뀌지 않는다 — 알람·워커는 언제나 정각이고
# v2는 +10분 구제일 뿐이다(2026-11-30 구제 방식). 2026-12-05 Railway에 `ANDROID_V2_ALL_DEVICES=true`를 넣었다.
ENABLE_ANDROID_V2_TRIGGER = os.getenv("ENABLE_ANDROID_V2_TRIGGER", "true").lower() == "true"
# 창: 예약시각 +10분 ~ +30분(오프셋은 schedule_claim.OFFSET_ANDROID_V2_TRIGGER). +60분 미전송 알림보다 먼저 끝난다.
ANDROID_V2_TRIGGER_WINDOW_MIN = 20


async def job_android_v2_trigger() -> None:
    """Android 대상자 기기로 **예약시각 +10분**에, 그때까지 안부가 없으면 FCM v2(AndroidConfigV2 RemoteNotification) 트리거.

    ⚠️ **정각이 아니다**(2026-11-30 결정). 앱의 알람·워커가 정각에 먼저 보내고, 이 잡은 +10분까지 못 보낸
    기기(백그라운드 차단·딥 Doze)만 구제한다. 보낸 기기는 선점 조건(`last_seen < 로컬자정`)에서 빠지므로
    v2 발송량이 "그 시각 전체"가 아니라 "못 보낸 기기"로 줄고, 앱과 시각을 맞추는 장치가 필요 없다.

    앱(Kotlin `AnbuMessagingService`)이 GMS 콜백에서 20초 안에 안부를 직접 보낸다 — iOS 트리거
    (`job_ios_heartbeat_trigger`)와 같은 구조. 앱 자체 예약(알람·WorkManager)은 백그라운드 차단
    (`RUN_ANY_IN_BACKGROUND: ignore`)에 함께 막히지만, 이 푸시는 Google Play 서비스가 앱을 깨운다
    (에뮬레이터에서 차단·딥 Doze·강제 중지 상태 모두 전송 확인, 2026-11-28).

    - 창 + 슬롯 선점은 iOS 잡과 같다 — tick을 놓쳐도 +30분까지 보내고, FCM이 **수락하지 않은**
      건만 다음 tick에 다시 시도한다(수락된 푸시는 같은 슬롯에서 다시 보내지 않는다).
    - `fire_date`는 기기 로컬 날짜 — 앱이 자정 넘긴 어제 트리거를 걸러낸다.
    - 앱 저장소 `.ref/Android-FCM-v2-정시트리거-체크리스트.md`.
    """
    if not ENABLE_ANDROID_V2_TRIGGER:
        return
    from services.push_service import push_android_v2_trigger

    started = asyncio.get_running_loop().time()
    now = datetime.now(timezone.utc)
    async with get_sched_pool().acquire() as db:
        targets = await claim_due_devices(
            db,
            slot_column=SLOT_ANDROID_V2_TRIGGER,
            offset_minutes=OFFSET_ANDROID_V2_TRIGGER,
            window_minutes=ANDROID_V2_TRIGGER_WINDOW_MIN,
            now=now,
            limit=PUSH_JOB_BATCH,
            platform="android",
            need_fcm_token=True,
            # 대상 조건은 services/android_v2.py 한 곳 — 관리자 진단(`is_active_for`)과 같은 판정이다.
            # 시험 모드 기기, 또는 전체 확대 스위치(ANDROID_V2_ALL_DEVICES) + v2 지원 앱. 자동 제외 기기는 빠진다.
            android_v2_targets=True,
        )
        targets = await _drop_blocked(db, targets, once_more=True)
    if not targets:
        return

    # 기기 로컬 날짜(슬롯 발화 시각 기준) — 앱이 자정 넘긴 어제 트리거를 걸러낸다.
    # ⚠️ 시간대는 **별도 조회**로 가져온다. claim_due_devices의 SQL은 iOS 트리거·+60분·+2h 미수신 체크가
    # 함께 쓰므로, 그 SQL을 바꾸지 않아 기존 잡의 동작이 운영과 바이트 단위로 같게 유지된다.
    # 조회에 실패하거나 시간대가 이상하면 날짜 없이 보낸다(앱은 fire_date가 없으면 진행한다).
    tz_by_pk: dict = {}
    try:
        async with get_sched_pool().acquire() as db:
            rows = await db.fetch(
                "SELECT id, timezone FROM devices WHERE id = ANY($1::int[])",
                [r["dev_pk"] for r in targets],
            )
        tz_by_pk = {row["id"]: row["timezone"] for row in rows}
    except Exception as e:  # noqa: BLE001
        logger.error("[Android v2 트리거] 시간대 조회 실패 — fire_date 없이 발송: %s", e)

    def _local_date(r) -> str | None:
        try:
            return r["fire_utc"].astimezone(ZoneInfo(tz_by_pk.get(r["dev_pk"]) or "Asia/Seoul")).strftime("%Y-%m-%d")
        except Exception:  # noqa: BLE001
            return None

    fire_date_by_token = {r["fcm_token"]: _local_date(r) for r in targets}

    async def _push(token: str, locale: str) -> bool:
        return await push_android_v2_trigger(token, locale, fire_date=fire_date_by_token.get(token))

    ok = await _send_claimed_pushes(targets, slot_column=SLOT_ANDROID_V2_TRIGGER, push_fn=_push)
    elapsed_ms = int((asyncio.get_running_loop().time() - started) * 1000)
    logger.info(
        "[Android v2 트리거] 발송 — 대상 %d건 / 성공 %d건 / %dms", len(targets), ok, elapsed_ms,
    )


def _android_v2_all_devices() -> bool:
    from services.android_v2 import ANDROID_V2_ALL_DEVICES
    return ANDROID_V2_ALL_DEVICES


def setup_scheduler() -> AsyncIOScheduler:
    # 잡 실행 예외를 단일 리스너로 포착해 Discord 알림으로 보낸다(매 분 도는 미수신
    # 체크가 조용히 죽는 것을 방지). 7개 잡 전부 이 리스너 하나로 커버된다.
    scheduler.add_listener(_on_job_error, EVENT_JOB_ERROR)
    # 건너뛴 tick(잡이 1분을 넘김 / 루프가 오래 막힘)도 알린다 — 부하 한계의 조기 경보.
    scheduler.add_listener(_on_job_skipped, EVENT_JOB_MAX_INSTANCES | EVENT_JOB_MISSED)

    # 각 잡을 advisory lock으로 감싼다 — 멀티 인스턴스에서 같은 시각에 여러 스케줄러가
    # fire해도 락을 잡은 하나만 실제로 실행되어 중복 push/중복 정리를 차단한다.
    scheduler.add_job(_singleton(LOCK_HEARTBEAT_CHECK)(job_heartbeat_check), CronTrigger(second=0), id="heartbeat_check", replace_existing=True)
    logger.info("스케줄러 등록: Heartbeat 미수신 체크 — 매 분 정각 실행")
    # ⚠️ iOS 트리거만 **매분 15초**에 돈다(2026-12-06). 0초에 보내면 시계가 몇 초 늦은 아이폰에서 확장이
    # 트리거를 "예약시각 전 도착"(`before-schedule` — 자정 넘겨 배달된 어제 트리거를 거르는 가드)으로 보고
    # 버린다. 실측: 테스트 아이폰 시계가 2.1초 늦어 19:00:01 발송분이 폰 시각 18:59:59에 도착 → 미전송.
    # 15초면 폰 시계가 15초까지 늦어도 통과한다. 0초로 되돌리지 말 것(ios_nse_field_notes §23).
    scheduler.add_job(_singleton(LOCK_IOS_HB_TRIGGER)(job_ios_heartbeat_trigger), CronTrigger(second=IOS_TRIGGER_SECOND), id="ios_hb_trigger", replace_existing=True)
    logger.info("스케줄러 등록: iOS heartbeat 트리거 푸시 — 매 분 %d초 실행(예약시각 +%d초 발송)", IOS_TRIGGER_SECOND, IOS_TRIGGER_SECOND)
    # ⚠️ 이 한 줄이 조기 미전송 알림 전체의 on/off 스위치다 — 주석 처리하면
    # job_heartbeat_check(+2h)만 남아 정확히 이전 동작으로 돌아간다.
    scheduler.add_job(_singleton(LOCK_EARLY_SAFETY_NET)(job_early_safety_net), CronTrigger(second=0), id="early_safety_net", replace_existing=True)
    logger.info("스케줄러 등록: Android 조기 미전송 알림 — 매 분 정각 실행(예약시각 +60m 미전송 대상)")
    scheduler.add_job(_singleton(LOCK_ANDROID_V2_TRIGGER)(job_android_v2_trigger), CronTrigger(second=0), id="android_v2_trigger", replace_existing=True)
    logger.info(
        "스케줄러 등록: Android FCM v2 구제 트리거 — 매 분 정각 실행(예약시각 +10m 미전송 대상, %s, 대상 %s)",
        "켜짐" if ENABLE_ANDROID_V2_TRIGGER else "꺼짐",
        "v2 지원 전 기기" if _android_v2_all_devices() else "시험 모드 기기만",
    )
    if self_care_enabled():
        scheduler.add_job(_singleton(LOCK_SELF_CARE)(job_self_care), CronTrigger(second=30), id="self_care", replace_existing=True)
        logger.info("스케줄러 등록: 셀프케어 날짜 세기 — 매 분 30초 실행(예약시각 +2h)")
    # 40초: 0초(미수신·조기 미전송·v2)·15초(iOS 트리거) 잡과 겹치지 않게 한다.
    scheduler.add_job(_singleton(LOCK_CLEANUP_NOTI)(job_cleanup_notifications), CronTrigger(minute="*/15", second=40), id="cleanup_noti", replace_existing=True)
    logger.info("스케줄러 등록: 알림 정리 — 15분마다(대상자·보호자 모두 자정이 지난 알림)")
    scheduler.add_job(_singleton(LOCK_SUB_EXPIRE)(job_subscription_expire_check), CronTrigger(hour=0, minute=0, timezone="Asia/Seoul"), id="sub_expire", replace_existing=True)
    logger.info("스케줄러 등록: 구독 만료 체크 — 매일 00:00 KST")
    scheduler.add_job(_singleton(LOCK_TRIAL_NOTICE)(job_trial_ending_notice), CronTrigger(minute=0, second=50), id="trial_notice", replace_existing=True)
    logger.info("스케줄러 등록: 무료 체험 끝나기 7일·1일 전 알림 — 매시 50초(사용자 시간대 %d~%d시)", TRIAL_NOTICE_FROM_HOUR, TRIAL_NOTICE_UNTIL_HOUR)
    scheduler.add_job(_singleton(LOCK_CLEANUP_SUBJECTS)(job_cleanup_orphan_subjects), CronTrigger(hour=3, minute=0, timezone="Asia/Seoul"), id="cleanup_subjects", replace_existing=True)
    logger.info("스케줄러 등록: 보호자 미연결 대상자 정리 — 매일 03:00 KST")
    scheduler.add_job(_singleton(LOCK_CLEANUP_LOGS)(job_cleanup_old_logs), CronTrigger(hour=4, minute=0, timezone="Asia/Seoul"), id="cleanup_logs", replace_existing=True)
    logger.info("스케줄러 등록: heartbeat_logs 30일 초과 삭제 — 매일 04:00 KST")
    return scheduler
