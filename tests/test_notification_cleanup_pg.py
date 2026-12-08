"""알림 정리(services/scheduler.cleanup_notifications)의 **실제 Postgres** 테스트.

규칙: 대상자와 연결된 모든 보호자 기기의 '오늘 로컬 0시' 중 가장 이른 시각보다 전에 만든 알림만 지운다.
(보호자 목록은 보호자 시간대 기준 오늘 것을 보여 주므로, 누군가에게 아직 오늘인 알림은 남아야 한다.)

실행·안전장치는 tests/test_schedule_claim_pg.py와 같다(TEST_DATABASE_URL, 로컬 주소만, 매 테스트 스키마 초기화).
"""
import asyncio
import os
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import asyncpg
import pytest

TEST_URL = os.environ.get("TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(not TEST_URL, reason="TEST_DATABASE_URL 미설정")

if TEST_URL:
    _host = urlparse(TEST_URL).hostname
    assert _host in ("localhost", "127.0.0.1"), f"테스트 DB는 로컬이어야 한다: {_host}"

UTC = timezone.utc
# 2026-12-08 01:00Z = 서울 12-08 10:00 = 뉴욕 12-07 20:00
NOW = datetime(2026, 12, 8, 1, 0, tzinfo=UTC)
SEOUL_MIDNIGHT = datetime(2026, 12, 7, 15, 0, tzinfo=UTC)
NY_MIDNIGHT = datetime(2026, 12, 7, 5, 0, tzinfo=UTC)
MIN = timedelta(minutes=1)


def run(coro_fn):
    async def _main():
        conn = await asyncpg.connect(TEST_URL)
        try:
            await conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
        finally:
            await conn.close()
        os.environ["DATABASE_URL"] = TEST_URL
        import database
        await database.init_pool()
        try:
            return await coro_fn(database)
        finally:
            await database.close_pool()
    return asyncio.run(_main())


_seq = 0


async def add_user(db, role, tz=None):
    global _seq
    _seq += 1
    uid = await db.fetchval(
        "INSERT INTO users (role, invite_code, device_token) VALUES ($1, $2, $3) RETURNING id",
        role, f"INV-{_seq:04d}" if role == "subject" else None, f"dt-{_seq}",
    )
    if tz is not None:
        await db.execute(
            "INSERT INTO devices (user_id, device_id, platform, timezone) VALUES ($1, $2, 'android', $3)",
            uid, f"dev-{_seq}", tz,
        )
    return uid


async def add_events(db, sid, *times):
    for t in times:
        await db.execute(
            "INSERT INTO notification_events (subject_user_id, alert_level, title, body, created_at) "
            "VALUES ($1, 'info', 't', 'b', $2)", sid, t,
        )


async def remaining(db, sid):
    return [r["created_at"] for r in await db.fetch(
        "SELECT created_at FROM notification_events WHERE subject_user_id = $1 ORDER BY created_at", sid)]


def test_guardian_behind_subject_keeps_guardians_today():
    """보고된 문제 — 한국 대상자·뉴욕 보호자: 뉴욕에선 아직 오늘인 알림을 한국 자정에 지우면 안 된다."""
    async def body(database):
        from services.scheduler import cleanup_notifications
        async with database.get_pool().acquire() as db:
            s = await add_user(db, "subject", "Asia/Seoul")
            g = await add_user(db, "guardian", "America/New_York")
            await db.execute("INSERT INTO guardians (subject_user_id, guardian_user_id) VALUES ($1, $2)", s, g)
            await add_events(db, s, NY_MIDNIGHT - MIN, NY_MIDNIGHT + MIN, SEOUL_MIDNIGHT + MIN)
            deleted = await cleanup_notifications(db, NOW)
            assert deleted == 1
            assert await remaining(db, s) == [NY_MIDNIGHT + MIN, SEOUL_MIDNIGHT + MIN]
    run(body)


def test_subject_without_guardian_and_invalid_or_missing_timezone():
    async def body(database):
        from services.scheduler import cleanup_notifications
        async with database.get_pool().acquire() as db:
            alone = await add_user(db, "subject", "Asia/Seoul")
            bad = await add_user(db, "subject", "Not/AZone")       # 잘못된 이름 → 서울
            nodev = await add_user(db, "subject")                  # 기기 없음 → 서울
            for sid in (alone, bad, nodev):
                await add_events(db, sid, SEOUL_MIDNIGHT - MIN, SEOUL_MIDNIGHT + MIN)
            assert await cleanup_notifications(db, NOW) == 3
            for sid in (alone, bad, nodev):
                assert await remaining(db, sid) == [SEOUL_MIDNIGHT + MIN]
    run(body)


def test_subject_behind_guardian_uses_subject_midnight_and_earliest_of_many():
    async def body(database):
        from services.scheduler import cleanup_notifications
        async with database.get_pool().acquire() as db:
            s = await add_user(db, "subject", "America/New_York")
            g1 = await add_user(db, "guardian", "Asia/Seoul")
            g2 = await add_user(db, "guardian", "Asia/Kolkata")
            for g in (g1, g2):
                await db.execute("INSERT INTO guardians (subject_user_id, guardian_user_id) VALUES ($1, $2)", s, g)
            await add_events(db, s, NY_MIDNIGHT - MIN, NY_MIDNIGHT + MIN)
            assert await cleanup_notifications(db, NOW) == 1
            assert await remaining(db, s) == [NY_MIDNIGHT + MIN]
            # 다시 돌려도(평소 15분 실행) 더 지우지 않는다
            assert await cleanup_notifications(db, NOW) == 0
    run(body)
