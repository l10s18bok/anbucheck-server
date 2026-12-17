"""셀프케어 메일 대기열 — 넣기와 보내기(매분, self_care_daily.run).

넣는 쪽은 DB만 바꾸고, 업체에 보내는 일은 이 파일의 `send_waiting`만 한다. 안부 수신이나 앱 요청이 메일 업체를
기다리지 않게 하려는 것이다.

· 본인 메일(self): 날짜를 센 트랜잭션 안에서 넣는다 — 세지 않은 날에는 나가지 않는다.
· 연락 메일(contact): 연락할 시각이 지나면 곳마다 한 통. 한 통도 나가지 못했으면 다음 날 다시 예정이 잡힌다.
· 무사 메일(safe): 연락 메일이 **실제로 나간** 곳에만, 본인이 확인된 뒤 한 통.

⚠️ 보내기 직전에 한 번 더 확인한다(_CLAIM_SQL). 대기하는 사이에 본인이 확인됐으면 취소한다.
⚠️ 주소·닉네임·글은 로그와 오류 알림에 남기지 않는다.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, time as clock, timedelta
from zoneinfo import ZoneInfo

import asyncpg

from database import get_sched_pool
from services.mail_service import MailError, send_mail
from services.notify import notify_error
from services.self_care_crypto import decrypt_json, encrypt_json, keyed_hash
from services.self_care_links import make_link
from services.self_care_mail import Mail, ask_mail, contact_mail, safe_mail
from services.self_care_rules import contact_key

logger = logging.getLogger(__name__)

# 업체가 같은 열쇠의 중복을 막아 주는 시간이 24시간이라 그 안에서만 다시 보낸다.
GIVE_UP_AFTER = timedelta(hours=23)
_RETRY_MIN = (1, 2, 5, 10, 20, 30)
# 매분 도는 날짜 세기를 밀어내지 않게 한 번에 이만큼만 보내고 나머지는 다음 분에 보낸다.
_MAX_SECONDS = 40
# 업체의 초당 요청 한도에 걸리지 않게 띄우는 간격. 걸리면 그 분에는 더 보내지 못한다.
_GAP_SECONDS = 0.5


# 뒤늦게 온 지난 기록으로 확인됐을 때 `last_proof_at`에 넣는 시각 — 날짜만 뜻이 있다(self_care_alive).
DATE_ONLY = clock(23, 59, 58, 999999)


def _zone(name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(name or "Asia/Seoul")
    except Exception:  # noqa: BLE001 — 모르는 시간대
        return ZoneInfo("Asia/Seoul")


async def _enqueue(
    db: asyncpg.Connection, user_id: int | None, kind: str, to: str, mail: Mail, *,
    dedupe_key: str, now: datetime, expires_at: datetime, keep: dict | None = None,
) -> None:
    """keep은 보낸 뒤에도 남길 값이다. 같은 열쇠가 이미 있으면 실패·취소된 것만 다시 살린다."""
    payload = {"to": to, "subject": mail.subject, "text": mail.text, "html": mail.html, "keep": keep}
    await db.execute(
        """INSERT INTO self_care_messages (user_id, kind, channel, to_hash, dedupe_key, status, payload_enc,
                                           next_try_at, expires_at, created_at)
           VALUES ($1, $2, 'email', $3, $4, 'sending', $5, $6, $7, $6)
           ON CONFLICT (dedupe_key) DO UPDATE SET
             status = 'sending', payload_enc = EXCLUDED.payload_enc, attempts = 0, next_try_at = EXCLUDED.next_try_at,
             expires_at = EXCLUDED.expires_at, created_at = EXCLUDED.created_at
           WHERE self_care_messages.status IN ('failed', 'canceled')""",
        user_id, kind, keyed_hash(contact_key("email", to)), dedupe_key, encrypt_json(payload), now, expires_at,
    )


def _cycle(row: asyncpg.Record) -> str:
    """소식이 끊긴 한 번의 기간 — 마지막으로 확인된 시각이 같으면 같은 기간이다."""
    return str(int(row["last_proof_at"].timestamp()))


# ─────────────────────────── 본인 메일 ───────────────────────────

def wants_self_mail(missed: int, contact_after: int | None) -> bool:
    """7일 이상으로 정했으면 연락 7일 전부터 매일, 그보다 짧으면 마지막 날 한 번."""
    if not contact_after or missed > contact_after:
        return False
    return missed > contact_after - 7 if contact_after >= 7 else missed == contact_after


async def queue_self_mail(db: asyncpg.Connection, row: asyncpg.Record, now: datetime) -> None:
    """row는 방금 하루를 센 사람(self_care_daily._COUNT_SQL의 RETURNING)."""
    missed, after = row["missed_days"], row["contact_after_days"]
    profile = decrypt_json(row["profile_enc"])
    mail = ask_mail(
        row["locale"], profile["nickname"], missed, row["today"] + timedelta(days=after - missed + 1),
        last=missed == after,
        url=await make_link(db, row["user_id"], "alive", locale=row["locale"], now=now),
    )
    await _enqueue(
        db, row["user_id"], "self", profile["my_email"], mail,
        dedupe_key=f"self:{row['user_id']}:{_cycle(row)}:{missed}", now=now, expires_at=row["next_9am"])


# ─────────────────────────── 연락 메일 ───────────────────────────

async def queue_contact_mail(db: asyncpg.Connection, row: asyncpg.Record, now: datetime) -> int:
    """연락할 시각이 된 사람 1명. 호출부가 self_care 행을 잠그고 부른다. 넣은 통수를 돌려준다."""
    user_id = row["user_id"]
    contacts = await db.fetch(
        "SELECT value_enc FROM self_care_contacts WHERE user_id = $1 AND status = 'ok' AND method = 'email' ORDER BY position",
        user_id)
    if not contacts:
        # 예정이 잡힌 뒤 모두 거절했다 — 보낼 곳이 없다.
        await db.execute("UPDATE self_care SET contact_due_at = NULL WHERE user_id = $1", user_id)
        return 0
    profile, locale = decrypt_json(row["profile_enc"]), row["locale"]
    location = None
    if row["include_location"] and row["last_location_enc"]:
        loc = decrypt_json(row["last_location_enc"])
        at = datetime.fromisoformat(loc["captured_at"].replace("Z", "+00:00")).astimezone(_zone(row["tz"]))
        location = (f"https://www.google.com/maps/search/?api=1&query={loc['lat']},{loc['lng']}", at)
    for c in contacts:
        to = decrypt_json(c["value_enc"])["value"]
        to_hash = keyed_hash(contact_key("email", to))
        mail = contact_mail(
            locale, profile["nickname"], row["missed_days"], profile["message"], location=location,
            refuse_url=await make_link(db, user_id, "refuse", locale=locale, now=now, value_hash=to_hash))
        await _enqueue(
            db, user_id, "contact", to, mail,
            # 날수를 넣는다 — 모두 실패해 다음 날 다시 만든 메일은 내용이 다르므로 새 열쇠여야 한다.
            dedupe_key=f"contact:{user_id}:{_cycle(row)}:{row['missed_days']}:{to_hash}",
            now=now, expires_at=now + GIVE_UP_AFTER,
            keep={"to": to, "nickname": profile["nickname"], "locale": locale, "tz": row["tz"]})
    await db.execute(
        "UPDATE self_care SET contact_due_at = NULL, contact_queued_at = $2 WHERE user_id = $1", user_id, now)
    return len(contacts)


# ─────────────────────────── 무사 메일 ───────────────────────────

async def queue_safe_mail(
    db: asyncpg.Connection, now: datetime, user_id: int | None = None, *, leaving: bool = False
) -> None:
    """연락 메일이 나간 뒤에 확인된 사람의 무사 소식을 넣는다. 매분 전체를, 앱·메일에서 확인하면 그 사람만 본다.

    leaving: 그만두기·탈퇴. 앱에서 한 일이므로 무사한 것이고, 여기서 넣지 않으면 알릴 기회가 없다.
    """
    async with db.transaction():
        rows = await db.fetch(
            """SELECT m.id, m.user_id, m.payload_enc, GREATEST(sc.last_proof_at, m.created_at) AS proof_at,
                      EXISTS (SELECT 1 FROM self_care_refusals r
                               WHERE r.user_id = m.user_id AND r.value_hash = m.to_hash) AS refused
                 FROM self_care_messages m JOIN self_care sc ON sc.user_id = m.user_id
                WHERE m.kind = 'contact' AND m.status = 'sent' AND m.payload_enc IS NOT NULL
                  AND ($1::int IS NULL OR m.user_id = $1) AND ($2 OR sc.last_proof_at > m.created_at)
                ORDER BY m.id FOR UPDATE OF m""",
            user_id, leaving)
        for r in rows:
            if not r["refused"]:
                kept = decrypt_json(r["payload_enc"])["keep"]
                # 날짜만 아는 값이면 그 기록을 방금 받은 것이다 — 매분 도는 작업이라 지금이 받은 시각이다.
                date_only = (r["proof_at"].second, r["proof_at"].microsecond) == (DATE_ONLY.second, DATE_ONLY.microsecond)
                at = now if leaving or date_only else r["proof_at"]
                await _enqueue(
                    db, r["user_id"], "safe", kept["to"],
                    safe_mail(kept["locale"], kept["nickname"], at.astimezone(_zone(kept["tz"]))),
                    dedupe_key=f"safe:{r['id']}:{int(r['proof_at'].timestamp())}", now=now,
                    expires_at=now + GIVE_UP_AFTER)
            await db.execute("UPDATE self_care_messages SET payload_enc = NULL WHERE id = $1", r["id"])


async def was_told_safe(db: asyncpg.Connection, user_id: int, contacted_at: datetime | None) -> bool:
    """연락한 분께 무사 소식을 보냈거나 보내기로 했는가."""
    return contacted_at is not None and bool(await db.fetchval(
        """SELECT EXISTS (SELECT 1 FROM self_care_messages
                           WHERE user_id = $1 AND kind = 'safe' AND created_at >= $2 AND status <> 'failed')""",
        user_id, contacted_at))


async def drop_waiting(db: asyncpg.Connection, user_id: int) -> None:
    """그만두기·탈퇴 — 무사 메일만 남기고 보내지 않은 메일과 남은 주소를 지운다."""
    await db.execute(
        """UPDATE self_care_messages
              SET payload_enc = NULL, status = CASE WHEN status = 'sending' THEN 'canceled' ELSE status END
            WHERE user_id = $1 AND kind <> 'safe' AND payload_enc IS NOT NULL""", user_id)


# ─────────────────────────── 보내기 ───────────────────────────

# 한 통을 집으며 다음 시도 시각을 먼저 적는다 — 보내다 서버가 죽어도 같은 열쇠로 다시 보내 한 통만 간다.
_CLAIM_SQL = f"""
    UPDATE self_care_messages m
       SET attempts = m.attempts + 1,
           next_try_at = $1::timestamptz
                         + make_interval(mins => (ARRAY{list(_RETRY_MIN)})[LEAST(m.attempts + 1, {len(_RETRY_MIN)})])
     WHERE m.id = (SELECT id FROM self_care_messages
                    WHERE status = 'sending' AND payload_enc IS NOT NULL AND next_try_at <= $1
                    ORDER BY array_position(ARRAY['contact', 'safe', 'self'], kind), id
                    LIMIT 1 FOR UPDATE SKIP LOCKED)
 RETURNING m.id, m.user_id, m.kind, m.dedupe_key, m.payload_enc, m.attempts, m.expires_at <= $1 AS expired,
           m.kind = 'safe' OR EXISTS (
               SELECT 1 FROM self_care sc
                WHERE sc.user_id = m.user_id AND sc.status = 'active' AND sc.last_proof_at < m.created_at
                  AND (m.kind <> 'contact' OR sc.contact_queued_at IS NOT NULL)
                  AND EXISTS (SELECT 1 FROM subscriptions s WHERE s.user_id = sc.user_id
                                 AND s.plan <> 'expired' AND s.expires_at > $1)) AS still_needed
"""


async def send_waiting(now: datetime) -> None:
    """기다리는 메일을 한 통씩 보낸다. 커넥션은 업체를 기다리는 동안 쥐지 않는다."""
    pool = get_sched_pool()
    started = time.monotonic()
    sent = failed = 0
    while time.monotonic() - started < _MAX_SECONDS:
        async with pool.acquire() as db:
            m = await db.fetchrow(_CLAIM_SQL, now)
            if m is None:
                break
            if not m["still_needed"]:
                await _close(db, m, "canceled")
                continue
        if sent or failed:
            await asyncio.sleep(_GAP_SECONDS)
        try:
            payload = decrypt_json(m["payload_enc"])
            if m["expired"]:
                raise MailError("다시 보내기 시간 초과", rejected=True)
            provider_id = await send_mail(
                to=payload["to"], subject=payload["subject"], text=payload["text"], html=payload["html"],
                idempotency_key=m["dedupe_key"])
        except Exception as e:  # noqa: BLE001 — 한 통의 문제가 다른 사람의 메일을 막지 않게
            failed += 1
            given_up = not isinstance(e, MailError) or e.rejected
            logger.warning("[셀프케어] 메일 실패 id=%s %s %d번째%s: %r",
                           m["id"], m["kind"], m["attempts"], " — 포기" if given_up else "", e)
            if given_up:
                async with pool.acquire() as db:
                    await _close(db, m, "failed")
            # 잠깐의 끊김은 다음 분에 다시 보내면 된다. 이어지면 사람이 봐야 한다.
            if given_up or m["attempts"] == 3:
                await notify_error(f"셀프케어 메일({m['kind']}){' 포기' if given_up else ''}", e)
            if isinstance(e, MailError) and e.limited:
                break
            continue
        sent += 1
        async with pool.acquire() as db:
            await _mark_sent(db, m, payload, provider_id, now)
    if sent or failed:
        logger.info("[셀프케어] 메일 — 성공 %d통 / 실패 %d통", sent, failed)


async def _mark_sent(db: asyncpg.Connection, m: asyncpg.Record, payload: dict, provider_id: str | None, now: datetime):
    async with db.transaction():
        if m["kind"] == "contact":
            # 보내는 사이에 확인됐어도 연락은 나갔다 — 앱이 알릴 수 있게 적는다.
            await db.execute(
                """UPDATE self_care SET contact_sent_at = $2, contact_pushed_at = NULL
                    WHERE user_id = $1 AND contact_sent_at IS NULL""", m["user_id"], now)
        await db.execute(
            """UPDATE self_care_messages SET status = 'sent', sent_at = $2, provider_id = $3,
                      -- 보내는 사이에 그만뒀으면 주소를 남기지 않는다.
                      payload_enc = CASE WHEN status = 'sending' THEN $4 END
                WHERE id = $1""",
            m["id"], now, provider_id, encrypt_json({"keep": payload["keep"]}) if payload["keep"] else None)


async def _close(db: asyncpg.Connection, m: asyncpg.Record, status: str) -> None:
    """보내지 않고 끝낸다. 연락이 한 통도 나가지 못했으면 다음 날짜 세기가 예정을 다시 잡게 풀어 준다."""
    async with db.transaction():
        if m["kind"] == "contact":
            await db.execute(
                """UPDATE self_care sc SET contact_queued_at = NULL
                    WHERE user_id = $1 AND contact_sent_at IS NULL
                      AND NOT EXISTS (SELECT 1 FROM self_care_messages o WHERE o.user_id = sc.user_id
                                         AND o.kind = 'contact' AND o.status = 'sending' AND o.id <> $2)""",
                m["user_id"], m["id"])
        await db.execute("UPDATE self_care_messages SET status = $2, payload_enc = NULL WHERE id = $1", m["id"], status)
