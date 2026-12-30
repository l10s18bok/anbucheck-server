"""셀프케어 — 안부가 확인되지 않은 날을 세고, 본인에게 묻고, 정한 날이 지나면 연락한다(매분, scheduler.job_self_care).

메일을 만들고 보내는 일은 self_care_outbox가, 한꺼번에 많이 나가는 것을 막는 일은 self_care_guard가 한다.

예약시각 2시간 뒤에 "오늘 이 사람이 확인됐는가"(`last_proof_at`이 기기 현지 오늘인가) 하나만 본다.

⚠️ `schedule_claim.claim_due_devices`를 쓰지 말 것 — 오늘 안부가 온 기기를 건너뛰므로 안부는 왔지만 사람 흔적이 없는
   날을 세지 못한다.
⚠️ 보호자 경고 단계(주의 → 경고 → 긴급)와 별개다. 그쪽은 배터리가 부족하던 폰의 첫날을 세지 않는다.

하루에 한 번만 세는 근거는 `last_counted_date`, 알림을 한 번만 보내는 근거는 `push_day`다. 둘을 나눈 이유는 세는 것은
되돌리지 않고 알림만 다시 시도하기 위해서다. 그날 자정까지 세지 못했으면 그날은 세지 않은 날이 된다.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timedelta

import asyncpg

from database import get_sched_pool
from i18n.dates import month_day
from i18n.messages import MESSAGES, get_message, resolve_locale
from services.push_service import push_self_care_check
from services import self_care_guard as guard, self_care_outbox as outbox
from services.notify import notify_error
from services.schedule_claim import fire_time_sql, local_midnight_sql
from services.self_care_crypto import is_enabled

logger = logging.getLogger(__name__)

CHECK_AFTER_MIN = 120
# 서버가 이만큼 멈추면 우리 탓에 안부를 못 받은 날로 본다. 예약시각 트리거의 발송 창(30분)을 통째로 놓치는 길이다.
OUTAGE_MIN = 30
# 알림을 FCM이 받지 않으면 센 뒤 이 시간 동안만 매분 다시 보낸다.
PUSH_RETRY_MIN = 30
COUNT_BATCH = 500  # 세는 동안 이 사람들의 행이 잠긴다(본인 메일까지 한 트랜잭션)
PUSH_BATCH = 100  # 작게 나눠 그때그때 다시 고른다 — 보내는 사이에 확인된 사람에게 나가지 않게.
PUSH_TTL = timedelta(hours=23)
CONTACT_BATCH = 50
# 연락할 시각이 이만큼 지나도록 못 넣었으면(긴 장애, 구독이 끝났다 되살아남) 버리고 다음 날짜 세기가 다시 잡게 한다.
# 밤중이나 한참 지난 날수로 연락하지 않으려는 것이다.
CONTACT_STALE = timedelta(hours=12)

# 세는 대상: 쓰는 중이고, 내 안부 기능이 켜져 있고, 내 체험·구독이 살아 있는 사람. 기기는 가장 최근 것 하나.
# ⚠️ 기기를 LATERAL로 고르지 말 것 — 사람마다 시간대 목록 전체를 다시 훑는다(2만 명에 매분 1.7초 → 0.1초대).
_ACTIVE_SUBSCRIPTION = """EXISTS (SELECT 1 FROM subscriptions s
                 WHERE s.user_id = sc.user_id AND s.plan <> 'expired' AND s.expires_at > $1::timestamptz)"""
_TARGETS = f"""
          FROM self_care sc
          JOIN users u ON u.id = sc.user_id AND u.invite_code IS NOT NULL
          JOIN (SELECT DISTINCT ON (user_id) * FROM devices WHERE user_id IN (SELECT user_id FROM self_care)
                 ORDER BY user_id, updated_at DESC, id DESC) d ON d.user_id = sc.user_id
          LEFT JOIN pg_timezone_names z ON z.name = d.timezone
          CROSS JOIN LATERAL (SELECT COALESCE(z.name, 'Asia/Seoul') AS tz) zz
          CROSS JOIN LATERAL (SELECT
                ($1::timestamptz AT TIME ZONE zz.tz)::date AS today,
                {local_midnight_sql("$1::timestamptz")} AS midnight,
                {fire_time_sql("$1::timestamptz", "0")} AS fire_at,
                {fire_time_sql("$1::timestamptz", str(CHECK_AFTER_MIN))} AS check_at
          ) t
         WHERE sc.status = 'active' AND {_ACTIVE_SUBSCRIPTION}
           AND sc.last_proof_at < t.midnight"""
_HAS_CONTACT = "EXISTS (SELECT 1 FROM self_care_contacts c WHERE c.user_id = sc.user_id AND c.status = 'ok')"

_COUNT_SQL = f"""
    WITH due AS (
        SELECT sc.user_id, t.today, t.midnight,
               {_HAS_CONTACT} AS has_contact,
               sc.missed_days > 0 AND COALESCE(sc.contact_sent_at > sc.last_proof_at, FALSE) AS contacted,
               ((t.today + 1) + TIME '09:00') AT TIME ZONE zz.tz AS next_9am,
               EXISTS (SELECT 1 FROM self_care_outages o
                        WHERE LEAST(o.ended_at, t.check_at) - GREATEST(o.started_at, t.fire_at)
                              >= make_interval(mins => {OUTAGE_MIN})) AS outage
        {_TARGETS}
           AND t.check_at <= $1::timestamptz
           AND (sc.last_counted_date IS NULL OR sc.last_counted_date < t.today)
         ORDER BY sc.user_id LIMIT $2
           FOR UPDATE OF sc SKIP LOCKED FOR KEY SHARE OF u SKIP LOCKED  -- 순서가 반대인 저장 요청과 서로 기다리지 않게
    )
    UPDATE self_care sc SET
        last_counted_date = due.today,
        counted_at = $1::timestamptz,
        missed_days = sc.missed_days + CASE WHEN due.outage THEN 0 ELSE 1 END,
        push_day = CASE WHEN due.outage THEN due.today ELSE sc.push_day END,
        -- 연락한 뒤에 확인된 적이 있으면 지난번 연락 기록을 비운다. 남아 있으면 이번에 연락이 나가지 않는다.
        contact_sent_at = CASE WHEN due.contacted THEN sc.contact_sent_at WHEN due.outage THEN sc.contact_sent_at END,
        contact_due_at = CASE
            WHEN NOT due.outage AND due.has_contact AND sc.contact_due_at IS NULL AND sc.contact_queued_at IS NULL
                 AND NOT due.contacted AND sc.missed_days + 1 >= sc.contact_after_days THEN due.next_9am
            ELSE sc.contact_due_at END
      FROM due
     WHERE sc.user_id = due.user_id AND sc.last_proof_at < due.midnight
 RETURNING sc.user_id, sc.missed_days, due.outage, sc.contact_after_days, sc.profile_enc, sc.locale, sc.last_proof_at,
           due.today, due.next_9am, due.has_contact AND NOT due.contacted AS will_contact,
           COALESCE(sc.contact_due_at = due.next_9am, FALSE) AS contact_tomorrow
"""

_PUSH_SQL = f"""
        SELECT sc.user_id, sc.missed_days, sc.contact_due_at, t.today,
               CASE WHEN {_HAS_CONTACT} THEN sc.contact_after_days END AS contact_after,
               sc.contact_sent_at IS NOT NULL AS contacted,
               d.last_seen >= t.midnight AS heartbeat_came,
               d.fcm_token, d.platform, d.locale
        {_TARGETS}
           AND sc.last_counted_date = t.today AND sc.push_day IS DISTINCT FROM t.today
           AND sc.counted_at > $1::timestamptz - make_interval(mins => {PUSH_RETRY_MIN})
           AND sc.missed_days > 0
           -- 연락한 날 저녁에도 묻는다(2026-12-30) — 아침의 "연락을 드렸어요"는 그날 안부 전송이 성공하면
           -- 미전송 알림 자리와 함께 지워져(Android), 저녁에 누를 [괜찮아요]가 하나도 남지 않았다.
           AND d.fcm_token IS NOT NULL AND d.fcm_token <> ''
           AND sc.user_id > $2
         ORDER BY sc.user_id LIMIT $3
"""


# 연락할 시각이 지난 사람. 행을 잠근 채 메일을 대기열에 넣는다.
_CONTACT_SQL = f"""
        SELECT sc.user_id, sc.missed_days, sc.profile_enc, sc.locale, sc.include_location, sc.last_location_enc,
               sc.last_proof_at, zz.tz
        {_TARGETS}
           AND sc.contact_due_at <= $1::timestamptz AND sc.contact_queued_at IS NULL
           AND sc.user_id > $2
         ORDER BY sc.user_id LIMIT $3
           FOR UPDATE OF sc SKIP LOCKED FOR KEY SHARE OF u SKIP LOCKED
"""

# 연락 메일이 나간 사람에게 "연락을 드렸어요". 저녁에 묻는 알림과 별개로 한 번만 보낸다.
_CONTACTED_PUSH_SQL = f"""
        SELECT sc.user_id, d.fcm_token, d.platform, d.locale
        {_TARGETS}
           AND sc.contact_sent_at > $1::timestamptz - make_interval(mins => {PUSH_RETRY_MIN})
           AND sc.contact_pushed_at IS NULL
           AND d.fcm_token IS NOT NULL AND d.fcm_token <> ''
"""


def pick_message(
    missed: int, contact_after: int | None, *, contacted: bool, heartbeat_came: bool, contact_tomorrow: bool = False
) -> tuple[str, str]:
    """몇째 날인지에 따른 (제목 키, 본문 키). 문구와 순서는 앱 저장소 `.ref/나를-위한-안부-화면과-문구.md` §1.

    contact_after가 None이면 연락할 곳이 없는 사람(solo, 모두 거절)이라 연락을 예고하지 않는다.
    contact_tomorrow는 정한 날이 지난 뒤 예정이 다시 잡힌 경우다(전체 정지를 풀었거나 메일이 모두 실패). 그때도 예고한다.
    """
    if contacted:
        return "push_self_care_after_title", "push_self_care_after_body"
    if missed == 1:
        kind = "inactive" if heartbeat_came else "missing"
        return "push_self_care_first_title", f"push_self_care_first_body_{kind}"
    middle = missed - 2  # 중간 ①②를 번갈아 — 그 사이에 낀 예고 하루는 빼고 센다
    if contact_after:
        if missed == contact_after or contact_tomorrow:
            return "push_self_care_last_title", "push_self_care_last_body"
        if contact_after >= 5 and missed == contact_after - 2:
            return "push_self_care_notice_title", "push_self_care_notice_body"
        if contact_after >= 5 and missed > contact_after - 2:
            middle -= 1
    n = middle % 2 + 1
    return f"push_self_care_mid{n}_title", f"push_self_care_mid{n}_body"


def build_message(locale: str | None, missed: int, contact_after: int | None, today: date, **kw) -> tuple[str, str]:
    """(제목, 본문). 본문의 날짜는 소식을 기다리는 마지막 날이고, 연락은 그다음 날 아침이다."""
    title_key, body_key = pick_message(missed, contact_after, **kw)
    if missed == 2 and f"{title_key}_two" in MESSAGES[resolve_locale(locale)]:
        title_key = f"{title_key}_two"  # 한국어의 "이틀째"
    last_day = today + timedelta(days=(contact_after or missed) - missed)
    args = {"days": missed, "date": month_day(locale, last_day)}
    return get_message(locale, title_key, **args), get_message(locale, body_key, **args)


async def will_ask(db: asyncpg.Connection, user_id: int, *, now: datetime, local_midnight: datetime) -> bool:
    """오늘 이 사람에게 셀프케어 알림이 가는가 — 가면 기존 +2시간 미전송 알림을 보내지 않는다(같은 뜻의 알림이 두 번 울린다).

    멈췄거나 구독이 끝났거나 오늘 이미 확인된 사람, 관리자가 발송을 모두 멈춘 동안에는 셀프케어 알림이 가지 않으므로
    기존 알림을 그대로 받는다.
    시간대를 다시 풀지 않고 호출부가 이미 구한 자정을 받는다 — 미수신자마다 부르는 곳이다.
    """
    if not is_enabled():
        return False
    return bool(await db.fetchval(
        f"""SELECT EXISTS (SELECT 1 FROM self_care sc WHERE sc.user_id = $2 AND sc.status = 'active'
                              AND sc.last_proof_at < $3 AND {_ACTIVE_SUBSCRIPTION})
                  AND NOT EXISTS (SELECT 1 FROM self_care_control WHERE stopped_at IS NOT NULL)""",
        now, user_id, local_midnight))


async def _note_tick(db: asyncpg.Connection, now: datetime) -> None:
    async with db.transaction():
        last = await db.fetchval("SELECT last_tick_at FROM self_care_clock WHERE id = 1 FOR UPDATE")
        if last is not None and now - last >= timedelta(minutes=OUTAGE_MIN):
            await db.execute(
                "INSERT INTO self_care_outages (started_at, ended_at) VALUES ($1, $2) ON CONFLICT DO NOTHING", last, now)
            await db.execute("DELETE FROM self_care_outages WHERE ended_at < $1", now - timedelta(days=3))
            logger.warning("[셀프케어] 날짜 세기가 멈춰 있었음 %s ~ %s", last, now)
        await db.execute(
            """INSERT INTO self_care_clock (id, last_tick_at) VALUES (1, $1)
               ON CONFLICT (id) DO UPDATE SET last_tick_at = EXCLUDED.last_tick_at""", now)


async def run(now: datetime) -> None:
    """1분에 한 번. 세고 → 알림 → 연락할 사람의 메일을 넣고 → 메일을 보낸다."""
    pool = get_sched_pool()
    async with pool.acquire() as db:
        await _note_tick(db, now)
        stopped = await guard.is_stopped(db)
        counted = skipped = 0
        while True:
            async with db.transaction():  # 센 것과 그날의 본인 메일은 함께 남거나 함께 사라진다
                rows = await db.fetch(_COUNT_SQL, now, COUNT_BATCH)
                for r in rows:
                    if (not stopped and r["will_contact"] and not r["outage"]
                            and (r["contact_tomorrow"] or outbox.wants_self_mail(r["missed_days"], r["contact_after_days"]))):
                        await _guarded(db, "본인 메일 만들기", r["user_id"], outbox.queue_self_mail(db, r, now))
            skipped += sum(r["outage"] for r in rows)
            counted += len(rows)
            if len(rows) < COUNT_BATCH:
                break
    if counted:
        logger.info("[셀프케어] 확인 안 됨 %d명(서버 장애로 세지 않음 %d명)", counted - skipped, skipped)
    if not stopped:
        await _push_all(now)
    async with pool.acquire() as db:
        await db.execute("UPDATE self_care SET contact_due_at = NULL WHERE contact_due_at < $1", now - CONTACT_STALE)
    if await guard.check(now):
        async with pool.acquire() as db:
            await _queue_contacts(db, now)
    await outbox.send_waiting(now)
    if not stopped:
        await _push_contacted(now)
    await guard.check_daily_mail(now)


async def _guarded(db: asyncpg.Connection, what: str, user_id: int, work) -> int | None:
    """한 사람의 문제(암호를 풀지 못함, 설정 빠짐)가 같은 묶음의 다른 사람을 막지 않게 한다."""
    try:
        async with db.transaction():
            return await work
    except Exception as e:  # noqa: BLE001
        logger.error("[셀프케어] %s 실패 user_id=%s: %r", what, user_id, e)
        await notify_error(f"셀프케어 {what}", e)
        return None


async def _queue_contacts(db: asyncpg.Connection, now: datetime) -> None:
    last_id = 0
    while True:
        async with db.transaction():
            rows = await db.fetch(_CONTACT_SQL, now, last_id, CONTACT_BATCH)
            for r in rows:
                n = await _guarded(db, "연락 메일 만들기", r["user_id"], outbox.queue_contact_mail(db, r, now))
                if n:
                    logger.info("[셀프케어] 연락 user_id=%s %d일째 %d곳", r["user_id"], r["missed_days"], n)
        if len(rows) < CONTACT_BATCH:
            return
        last_id = rows[-1]["user_id"]


async def _push_contacted(now: datetime) -> None:
    pool = get_sched_pool()
    async with pool.acquire() as db:
        rows = await db.fetch(_CONTACTED_PUSH_SQL, now)
    if not rows:
        return
    results = await asyncio.gather(*(
        push_self_care_check(
            r["fcm_token"], r["platform"],
            get_message(r["locale"] or "ko_KR", "push_self_care_contacted_title"),
            get_message(r["locale"] or "ko_KR", "push_self_care_contacted_body"),
            ttl_seconds=int(PUSH_TTL.total_seconds()))
        for r in rows), return_exceptions=True)
    done = [r["user_id"] for r, ok in zip(rows, results) if ok is True]
    logger.info("[셀프케어] 연락했다는 알림 — 성공 %d건 / 실패 %d건", len(done), len(rows) - len(done))
    if done:
        async with pool.acquire() as db:
            await db.execute("UPDATE self_care SET contact_pushed_at = $2 WHERE user_id = ANY($1::int[])", done, now)


async def _push_all(now: datetime) -> None:
    pool = get_sched_pool()
    sent = failed = last_id = 0
    while True:
        async with pool.acquire() as db:
            rows = await db.fetch(_PUSH_SQL, now, last_id, PUSH_BATCH)
        if not rows:
            break
        last_id = rows[-1]["user_id"]
        results = await asyncio.gather(*(_push_one(r, now) for r in rows), return_exceptions=True)
        done = [r["user_id"] for r, ok in zip(rows, results) if ok is True]
        sent += len(done)
        failed += len(rows) - len(done)
        if done:
            async with pool.acquire() as db:
                # 그 사이 확인됐어도 오늘 알림은 이미 나갔다 — 조건 없이 적는다.
                await db.execute(
                    "UPDATE self_care SET push_day = last_counted_date WHERE user_id = ANY($1::int[])", done)
    if sent or failed:
        logger.info("[셀프케어] 묻는 알림 — 성공 %d건 / 실패 %d건", sent, failed)


async def _push_one(row: asyncpg.Record, now: datetime) -> bool:
    locale = row["locale"] or "ko_KR"
    title, body = build_message(
        locale, row["missed_days"], row["contact_after"], row["today"],
        contacted=row["contacted"], heartbeat_came=row["heartbeat_came"],
        contact_tomorrow=bool(row["contact_due_at"] and row["contact_due_at"] > now),
    )
    # 다음 날 알림이 오기 전까지만 보관한다. 마지막 날 것은 연락하는 시각까지다.
    due = row["contact_due_at"]
    ttl = min(PUSH_TTL, due - now) if due and due > now else PUSH_TTL
    return await push_self_care_check(
        row["fcm_token"], row["platform"], title, body, ttl_seconds=int(ttl.total_seconds()))
