"""셀프케어 메일 대기열 — 넣기와 보내기(매분, self_care_daily.run).

넣는 쪽은 DB만 바꾸고, 업체에 보내는 일은 이 파일의 `send_waiting`만 한다. 안부 수신이나 앱 요청이 메일 업체를
기다리지 않게 하려는 것이다.

· 본인 메일(self): 날짜를 센 트랜잭션 안에서 넣는다 — 세지 않은 날에는 나가지 않는다.
· 연락 메일(contact): 연락할 시각이 지나면 곳마다 한 통. 한 통도 나가지 못했으면 다음 날 다시 예정이 잡힌다.

· 저장된 메시지(message): 본인이 누른 것. 첫 통은 요청 안에서 보내고(self_care_message) 나머지만 여기서 보낸다.
  시험 메일(test)은 한 통뿐이라 요청 안에서 끝난다.
· 도움 요청(sos): 저장된 메시지와 같지만 먼저 보내고, 첫 통이 실패해도 한동안 여기서 다시 보낸다.

끊긴 소식을 알리는 메일은 곳마다 한 통뿐이다. 본인이 확인돼도 다시 보내지 않는다(2026-12-17 결정).

⚠️ 보내기 직전에 한 번 더 확인한다(_CLAIM_SQL). 대기하는 사이에 본인이 확인됐거나 발송이 멈췄으면(self_care_guard) 취소한다.
   취소된 연락은 다음 날짜 세기가 다시 예정을 잡는다.
⚠️ 주소·닉네임·글은 로그와 오류 알림에 남기지 않는다.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Mapping
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import asyncpg

from database import get_sched_pool
from services.mail_service import MailError, send_mail
from services.notify import notify_error
from services.self_care_crypto import decrypt_json, encrypt_json, keyed_hash
from services.self_care_links import make_link
from services.self_care_mail import Mail, ask_mail, contact_mail
from services.self_care_rules import contact_key

logger = logging.getLogger(__name__)

# 업체가 같은 열쇠의 중복을 막아 주는 시간이 24시간이라 그 안에서만 다시 보낸다.
GIVE_UP_AFTER = timedelta(hours=23)
_RETRY_MIN = (1, 2, 5, 10, 20, 30)
# 매분 도는 날짜 세기를 밀어내지 않게 한 번에 이만큼만 보내고 나머지는 다음 분에 보낸다.
_MAX_SECONDS = 40
# 업체의 초당 요청 한도에 걸리지 않게 띄우는 간격. 걸리면 그 분에는 더 보내지 못한다.
_GAP_SECONDS = 0.5


def zone(name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(name or "Asia/Seoul")
    except Exception:  # noqa: BLE001 — 모르는 시간대
        return ZoneInfo("Asia/Seoul")


async def enqueue(
    db: asyncpg.Connection, user_id: int, kind: str, to: str, mail: Mail, *,
    dedupe_key: str, now: datetime, expires_at: datetime, first_try_at: datetime | None = None,
) -> int | None:
    """줄 번호를 돌려준다. 같은 열쇠가 이미 있으면 실패·취소된 것만 다시 살린다(그 밖에는 None)."""
    payload = {"to": to, "subject": mail.subject, "text": mail.text, "html": mail.html}
    return await db.fetchval(
        """INSERT INTO self_care_messages (user_id, kind, channel, to_hash, dedupe_key, status, payload_enc,
                                           next_try_at, expires_at, created_at)
           VALUES ($1, $2, 'email', $3, $4, 'sending', $5, $6, $7, $8)
           ON CONFLICT (dedupe_key) DO UPDATE SET
             status = 'sending', payload_enc = EXCLUDED.payload_enc, attempts = 0, next_try_at = EXCLUDED.next_try_at,
             expires_at = EXCLUDED.expires_at, created_at = EXCLUDED.created_at
           WHERE self_care_messages.status IN ('failed', 'canceled')
           RETURNING id""",
        user_id, kind, keyed_hash(contact_key("email", to)), dedupe_key, encrypt_json(payload),
        first_try_at or now, expires_at, now,
    )


def _cycle(row: asyncpg.Record) -> str:
    """소식이 끊긴 한 번의 기간 — 마지막으로 확인된 시각이 같으면 같은 기간이다."""
    return str(int(row["last_proof_at"].timestamp()))


# ─────────────────────────── 본인 메일 ───────────────────────────

def wants_self_mail(missed: int, contact_after: int | None) -> bool:
    """7일 이상으로 정했으면 연락 7일 전부터 매일, 그보다 짧으면 마지막 날 한 번.

    정한 날이 지난 뒤 예정이 다시 잡히면 호출부가 이 판정과 무관하게 한 번 더 보낸다(내일 연락한다는 예고).
    """
    if not contact_after or missed > contact_after:
        return False
    return missed > contact_after - 7 if contact_after >= 7 else missed == contact_after


async def queue_self_mail(db: asyncpg.Connection, row: asyncpg.Record, now: datetime) -> None:
    """row는 방금 하루를 센 사람(self_care_daily._COUNT_SQL의 RETURNING)."""
    missed, after = row["missed_days"], row["contact_after_days"]
    profile = decrypt_json(row["profile_enc"])
    mail = ask_mail(
        row["locale"], profile["nickname"], missed, row["today"] + timedelta(days=after - missed + 1),
        last=missed >= after,
        url=await make_link(db, row["user_id"], "alive", locale=row["locale"], now=now),
    )
    await enqueue(
        db, row["user_id"], "self", profile["my_email"], mail,
        dedupe_key=f"self:{row['user_id']}:{_cycle(row)}:{missed}", now=now, expires_at=row["next_9am"])


# ─────────────────────────── 연락 메일 ───────────────────────────

async def mail_contacts(db: asyncpg.Connection, user_id: int) -> list[str]:
    """거절하지 않은 연락받을 분의 이메일 주소."""
    return [decrypt_json(r["value_enc"])["value"] for r in await db.fetch(
        "SELECT value_enc FROM self_care_contacts WHERE user_id = $1 AND status = 'ok' AND method = 'email' ORDER BY position",
        user_id)]


def last_location(row: asyncpg.Record) -> tuple[str, datetime] | None:
    """(지도 주소, 저장한 시각 — 본인 시간대). 저장한 위치가 없거나 넣지 않기로 했으면 None."""
    return saved_location(row) if row["include_location"] else None


def saved_location(row: asyncpg.Record) -> tuple[str, datetime] | None:
    """넣기로 했는지는 보지 않는다 — 미리 보기는 저장된 값이 아니라 화면의 체크를 따른다."""
    if not row["last_location_enc"]:
        return None
    loc = decrypt_json(row["last_location_enc"])
    at = datetime.fromisoformat(loc["captured_at"].replace("Z", "+00:00")).astimezone(zone(row["tz"]))
    return map_url(loc["lat"], loc["lng"]), at


def map_url(lat: float, lng: float) -> str:
    return f"https://www.google.com/maps/search/?api=1&query={lat},{lng}"


async def queue_contact_mail(db: asyncpg.Connection, row: asyncpg.Record, now: datetime) -> int:
    """연락할 시각이 된 사람 1명. 호출부가 self_care 행을 잠그고 부른다. 넣은 통수를 돌려준다."""
    user_id = row["user_id"]
    contacts = await mail_contacts(db, user_id)
    if not contacts:
        # 예정이 잡힌 뒤 모두 거절했다 — 보낼 곳이 없다.
        await db.execute("UPDATE self_care SET contact_due_at = NULL WHERE user_id = $1", user_id)
        return 0
    profile, locale = decrypt_json(row["profile_enc"]), row["locale"]
    for to in contacts:
        to_hash = keyed_hash(contact_key("email", to))
        mail = contact_mail(
            locale, profile["nickname"], row["missed_days"], profile["message"], location=last_location(row),
            refuse_url=await make_link(db, user_id, "refuse", locale=locale, now=now, value_hash=to_hash))
        await enqueue(
            db, user_id, "contact", to, mail,
            # 날수를 넣는다 — 모두 실패해 다음 날 다시 만든 메일은 내용이 다르므로 새 열쇠여야 한다.
            dedupe_key=f"contact:{user_id}:{_cycle(row)}:{row['missed_days']}:{to_hash}",
            now=now, expires_at=now + GIVE_UP_AFTER)
    await db.execute(
        "UPDATE self_care SET contact_due_at = NULL, contact_queued_at = $2 WHERE user_id = $1", user_id, now)
    return len(contacts)


async def drop_waiting(db: asyncpg.Connection, user_id: int) -> None:
    """그만두기·탈퇴 — 보내지 않은 메일을 지운다."""
    await db.execute(
        """UPDATE self_care_messages SET payload_enc = NULL, status = 'canceled'
            WHERE user_id = $1 AND payload_enc IS NOT NULL""", user_id)


# ─────────────────────────── 보내기 ───────────────────────────

# 한 통을 집으며 다음 시도 시각을 먼저 적는다 — 보내다 서버가 죽어도 같은 열쇠로 다시 보내 한 통만 간다.
_CLAIM_SQL = f"""
    UPDATE self_care_messages m
       SET attempts = m.attempts + 1,
           next_try_at = $1::timestamptz
                         + make_interval(mins => (ARRAY{list(_RETRY_MIN)})[LEAST(m.attempts + 1, {len(_RETRY_MIN)})])
     WHERE m.id = (SELECT id FROM self_care_messages
                    WHERE status = 'sending' AND payload_enc IS NOT NULL AND next_try_at <= $1
                    ORDER BY kind = 'sos' DESC, kind IN ('contact', 'message') DESC, id
                    LIMIT 1 FOR UPDATE SKIP LOCKED)
 RETURNING m.id, m.user_id, m.kind, m.dedupe_key, m.payload_enc, m.attempts, m.expires_at <= $1 AS expired,
           -- 본인이 누른 메시지와 도움 요청은 그 뒤에 본인이 확인됐거나 발송이 멈췄다고 취소하지 않는다.
           CASE WHEN m.kind IN ('message', 'sos') THEN EXISTS (SELECT 1 FROM self_care sc WHERE sc.user_id = m.user_id)
           ELSE EXISTS (
               SELECT 1 FROM self_care sc
                WHERE sc.user_id = m.user_id AND sc.status = 'active' AND sc.last_proof_at < m.created_at
                  AND (m.kind <> 'contact' OR sc.contact_queued_at IS NOT NULL)
                  AND EXISTS (SELECT 1 FROM subscriptions s WHERE s.user_id = sc.user_id
                                 AND s.plan <> 'expired' AND s.expires_at > $1))
           AND EXISTS (SELECT 1 FROM self_care_control c
                        WHERE c.stopped_at IS NULL AND (m.kind <> 'contact' OR c.held_at IS NULL)) END AS still_needed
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
                await close(db, m, "canceled")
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
                    await close(db, m, "failed")
            # 잠깐의 끊김은 다음 분에 다시 보내면 된다. 이어지면 사람이 봐야 한다.
            if given_up or m["attempts"] == 3:
                await notify_error(f"셀프케어 메일({m['kind']}){' 포기' if given_up else ''}", e)
            if isinstance(e, MailError) and e.limited:
                break
            continue
        sent += 1
        async with pool.acquire() as db:
            await mark_sent(db, m, provider_id, now)
    if sent or failed:
        logger.info("[셀프케어] 메일 — 성공 %d통 / 실패 %d통", sent, failed)


async def mark_sent(db: asyncpg.Connection, m: Mapping, provider_id: str | None, now: datetime) -> None:
    async with db.transaction():
        if m["kind"] == "contact":
            # 보내는 사이에 확인됐어도 연락은 나갔다 — 앱이 알릴 수 있게 적는다.
            await db.execute(
                """UPDATE self_care SET contact_sent_at = $2, contact_pushed_at = NULL
                    WHERE user_id = $1 AND contact_sent_at IS NULL""", m["user_id"], now)
        await db.execute(
            "UPDATE self_care_messages SET status = 'sent', sent_at = $2, provider_id = $3, payload_enc = NULL WHERE id = $1",
            m["id"], now, provider_id)


async def close(db: asyncpg.Connection, m: Mapping, status: str) -> None:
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
