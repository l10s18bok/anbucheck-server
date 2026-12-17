"""셀프케어 발송 차단 — 우리 쪽 문제로 여러 사람의 연락 메일이 한꺼번에 나가는 것을 막는다.

상태는 DB 한 줄(self_care_control)이고 두 가지가 따로 움직인다.
· 연락 멈춤(held_at): 아래 기준을 넘으면 **저절로** 걸리고, 사람이 풀 때까지 그대로다. 연락 메일만 막는다.
· 전체 정지(stopped_at): 사람이 건다. 매분 도는 푸시와 메일을 모두 막는다. 날짜 세기·본인 확인과, 본인이 눌러서
  나가는 메일(인증번호, 저장된 메시지)은 계속된다. `SELF_CARE_ENABLED`를 끄면 본인 확인까지 멈추므로 급할 때는 이것을 쓴다.

거는 기준은 둘 중 하나다.
· 어제까지 확인되던 사람이 한꺼번에 끊김 — 안부를 받지 못하는 장애는 첫날 여기서 걸린다.
· 연락할 사람이 너무 많음 — 저녁에 예정이 잡힐 때 걸리므로 다음 날 아침 9시까지 살펴볼 시간이 있다.

⚠️ 걸려 있는 동안에는 정말 연락이 필요한 사람의 연락도 늦어진다. 그래서 밀린 사람이 있으면 1시간마다 다시 알린다.
⚠️ 장애였다면 고친 뒤 **안부가 다시 들어와 사람들이 확인될 때까지 기다렸다가** 푼다. 먼저 풀면 밀린 연락이 나간다.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import asyncpg

import config
from database import get_sched_pool
from services.notify import notify_attention

logger = logging.getLogger(__name__)

# 한꺼번에 끊김: 이 인원 이상이면서, 어제까지 확인되던 사람의 이 비율 이상
LOST_MIN, LOST_RATIO = 5, 0.30
# 연락할 사람: 둘 중 큰 값을 넘으면
CONTACT_MIN, CONTACT_RATIO = 5, 0.02
# 풀고 나서 이 시간 동안은 다시 걸지 않는다 — 방금 보내도 된다고 판단한 사람들이 나가야 한다.
QUIET = timedelta(hours=24)
REMIND = timedelta(hours=1)

# 이미 오래 끊긴 사람(앱을 지운 사람 등)은 "한꺼번에 끊김"의 양쪽에서 뺀다. 남겨 두면 쌓여서 장애처럼 보인다.
_STATE_SQL = """
    WITH people AS (
        SELECT sc.*, sc.missed_days = 1 AND sc.counted_at > $1::timestamptz - INTERVAL '24 hours' AS newly_lost,
               EXISTS (SELECT 1 FROM self_care_contacts c WHERE c.user_id = sc.user_id AND c.status = 'ok') AS has_contact
          FROM self_care sc JOIN users u ON u.id = sc.user_id AND u.invite_code IS NOT NULL
         WHERE sc.status = 'active'
           AND EXISTS (SELECT 1 FROM subscriptions s
                        WHERE s.user_id = sc.user_id AND s.plan <> 'expired' AND s.expires_at > $1::timestamptz)
    )
    SELECT c.held_at, c.hold_reason, c.stopped_at, c.quiet_until, c.notified_at, n.*,
           (SELECT count(DISTINCT m.user_id) FROM self_care_messages m
             WHERE m.kind = 'contact' AND m.status <> 'canceled'
               AND m.created_at > GREATEST($1::timestamptz - INTERVAL '24 hours', c.quiet_until)) AS contacted_today
      FROM self_care_control c,
           (SELECT count(*) FILTER (WHERE newly_lost) AS newly_lost,
                   count(*) FILTER (WHERE newly_lost OR missed_days = 0) AS until_yesterday,
                   count(*) FILTER (WHERE has_contact) AS with_contact,
                   count(*) FILTER (WHERE contact_due_at IS NOT NULL) AS to_contact,
                   count(*) FILTER (WHERE contact_due_at <= $1::timestamptz) AS overdue
              FROM people) n
     WHERE c.id = 1
"""


async def read(db: asyncpg.Connection, now: datetime) -> dict:
    s = dict(await db.fetchrow(_STATE_SQL, now))
    s["contact_limit"] = max(CONTACT_MIN, int(s["with_contact"] * CONTACT_RATIO))
    return s


def why_hold(s: dict) -> str | None:
    if s["newly_lost"] >= LOST_MIN and s["newly_lost"] >= s["until_yesterday"] * LOST_RATIO:
        return f"어제까지 확인되던 {s['until_yesterday']}명 중 {s['newly_lost']}명이 한꺼번에 확인되지 않음"
    n = s["to_contact"] + s["contacted_today"]
    if n > s["contact_limit"]:
        return f"하루에 연락할 사람이 {n}명(기준 {s['contact_limit']}명)"
    return None


async def is_stopped(db: asyncpg.Connection) -> bool:
    return bool(await db.fetchval("SELECT stopped_at IS NOT NULL FROM self_care_control WHERE id = 1"))


async def check(now: datetime) -> bool:
    """연락 메일을 만들어도 되는가. 날짜를 센 뒤, 연락 메일을 만들기 전에 부른다.

    ⚠️ 여기서 난 오류를 삼키지 말 것 — 확인하지 못했으면 보내지 않아야 한다.
    """
    pool = get_sched_pool()
    async with pool.acquire() as db:
        s = await read(db, now)
        if s["held_at"] is None and not (s["quiet_until"] and now < s["quiet_until"]):
            reason = why_hold(s)
            if reason:
                await db.execute(
                    "UPDATE self_care_control SET held_at = $1, hold_reason = $2, notified_at = NULL WHERE id = 1", now, reason)
                logger.error("[셀프케어] 연락 멈춤 — %s", reason)
                s.update(held_at=now, hold_reason=reason, notified_at=None)
    if s["held_at"] is None and s["stopped_at"] is None:
        return True
    if s["notified_at"] is None or (s["overdue"] and now - s["notified_at"] >= REMIND):
        await notify_attention(_describe(s))
        async with pool.acquire() as db:
            await db.execute("UPDATE self_care_control SET notified_at = $1 WHERE id = 1", now)
    return False


def _describe(s: dict) -> str:
    lines = []
    if s["stopped_at"]:
        lines.append("**나를 위한 안부 — 푸시와 메일을 모두 멈춘 상태**")
    if s["held_at"]:
        lines.append(f"**나를 위한 안부 — 연락 메일을 멈춤**\n이유: {s['hold_reason']}")
    lines.append(f"연락 예정 {s['to_contact']}명, 그중 이미 시각이 지난 사람 {s['overdue']}명")
    lines.append("장애였다면 고친 뒤 안부가 다시 들어와 예정이 줄어든 다음에 푸세요. 풀면 남은 사람에게 연락이 나갑니다.")
    lines.append("상태: `GET /api/v1/admin/self-care` · 풀기: `POST …/contact-hold?on=false`, `POST …/stop?on=false`")
    return "\n".join(lines)


async def set_hold(db: asyncpg.Connection, on: bool, now: datetime) -> None:
    if on:
        await db.execute(
            """UPDATE self_care_control SET held_at = $1, hold_reason = '관리자가 멈춤', notified_at = NULL
                WHERE id = 1 AND held_at IS NULL""", now)
    else:
        await db.execute(
            """UPDATE self_care_control SET held_at = NULL, hold_reason = NULL, quiet_until = $1
                WHERE id = 1 AND held_at IS NOT NULL""", now + QUIET)


async def set_stop(db: asyncpg.Connection, on: bool, now: datetime) -> None:
    async with db.transaction():
        if on:
            await db.execute(
                "UPDATE self_care_control SET stopped_at = $1, notified_at = NULL WHERE id = 1 AND stopped_at IS NULL", now)
            return
        # 멈춘 사이에 마지막 날이 된 사람은 "내일 연락드립니다"를 받지 못했다 — 예정을 비워 다음 저녁에 예고부터 하고 그다음 날 연락한다.
        await db.execute(
            """UPDATE self_care SET contact_due_at = NULL
                WHERE contact_due_at IS NOT NULL AND counted_at >= (SELECT stopped_at FROM self_care_control WHERE id = 1)""")
        await db.execute("UPDATE self_care_control SET stopped_at = NULL WHERE id = 1")


async def check_daily_mail(now: datetime) -> None:
    """오늘 나간 메일이 무료 한도(하루 100통)에 가까워지면 하루 한 번 알린다. 메일은 막지 않는다."""
    if not config.MAIL_DAILY_ALERT:
        return
    # 업체의 하루는 UTC 0시(한국 오전 9시)에 바뀐다. 전날 만들어 오늘 나간 것도 세려고 만든 날은 이틀치를 본다.
    midnight = now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    async with get_sched_pool().acquire() as db:
        sent = await db.fetchval(
            """SELECT count(*) FROM self_care_messages
                WHERE created_at >= $1::timestamptz - INTERVAL '1 day' AND sent_at >= $1 AND status = 'sent'""", midnight)
        if sent <= config.MAIL_DAILY_ALERT:
            return
        first = await db.fetchval(
            """UPDATE self_care_control SET mail_alerted_on = $1
                WHERE id = 1 AND mail_alerted_on IS DISTINCT FROM $1 RETURNING 1""", midnight.date())
    if first:
        await notify_attention(
            f"**나를 위한 안부 — 오늘 나간 메일이 {config.MAIL_DAILY_ALERT}통을 넘음 ({sent}통)**\n"
            "무료 한도는 하루 100통이고 한국 시각 오전 9시에 다시 시작합니다. 넘으면 인증번호와 연락 메일이 나가지 않습니다.\n"
            "유료로 바꾼 뒤에는 `MAIL_DAILY_ALERT`를 올리거나 0으로 끄세요.")
