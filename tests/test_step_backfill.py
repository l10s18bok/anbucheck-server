"""지난 걸음수 채우기(services/step_backfill.py) 테스트.

순수 로직(범위·빈 날 판정)은 항상 돈다. 실제 INSERT·부분 유니크 인덱스 충돌·차트 반영은
**실제 Postgres**가 있어야 검증되므로 TEST_DATABASE_URL이 있을 때만 돈다
(실행법은 tests/test_schedule_claim_pg.py 머리말과 같다).
"""
import asyncio
import os
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlparse

import pytest

from services.step_backfill import MAX_BACKFILL_DAYS, backfill_window, plan_fill

TEST_URL = os.environ.get("TEST_DATABASE_URL", "")
needs_pg = pytest.mark.skipif(not TEST_URL, reason="TEST_DATABASE_URL 미설정")
if TEST_URL:
    assert urlparse(TEST_URL).hostname in ("localhost", "127.0.0.1"), "테스트 DB는 로컬이어야 한다"

UTC = timezone.utc
TODAY = date(2026, 11, 29)
# 2026-11-29 03:00Z = 서울 12:00
NOW = datetime(2026, 11, 29, 3, 0, 0, tzinfo=UTC)


# ─────────────────────────── 순수 로직 ───────────────────────────

def test_window_is_yesterday_back_to_max_days():
    first, last = backfill_window(TODAY, date(2026, 1, 1))
    assert last == date(2026, 11, 28)            # 오늘은 절대 포함하지 않는다
    assert first == TODAY - timedelta(days=MAX_BACKFILL_DAYS)


def test_window_starts_at_registration_day():
    assert backfill_window(TODAY, date(2026, 11, 26)) == (date(2026, 11, 26), date(2026, 11, 28))


def test_window_empty_on_registration_day():
    assert backfill_window(TODAY, TODAY) is None


def test_plan_skips_today_filled_out_of_range_and_bad_values():
    window = (date(2026, 11, 20), date(2026, 11, 28))
    requested = {
        date(2026, 11, 29): 100,   # 오늘 → 거절
        date(2026, 11, 19): 100,   # 범위 밖
        date(2026, 11, 25): 100,   # 이미 값 있음
        date(2026, 11, 26): -1,    # 음수
        date(2026, 11, 27): 0,     # 0보는 채운다
        date(2026, 11, 28): 3120,
    }
    to_insert, skipped = plan_fill(requested, {date(2026, 11, 25)}, window)
    assert to_insert == [(date(2026, 11, 27), 0), (date(2026, 11, 28), 3120)]
    assert sorted(skipped) == [date(2026, 11, 19), date(2026, 11, 25), date(2026, 11, 26), date(2026, 11, 29)]


def test_plan_without_window_skips_all():
    to_insert, skipped = plan_fill({date(2026, 11, 28): 5}, set(), None)
    assert to_insert == [] and skipped == [date(2026, 11, 28)]


# ─────────────────────────── 실제 Postgres ───────────────────────────

def run(coro_fn):
    async def _main():
        import asyncpg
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


async def add_subject(db, created=datetime(2026, 10, 1, tzinfo=UTC)):
    user_id = await db.fetchval(
        "INSERT INTO users (role, invite_code, device_token, created_at) VALUES ('subject', 'INV-1', 'dt-1', $1) RETURNING id",
        created,
    )
    await db.execute(
        """INSERT INTO devices (user_id, device_id, platform, heartbeat_hour, heartbeat_minute, timezone)
           VALUES ($1, 'dev-1', 'android', 18, 0, 'Asia/Seoul')""",
        user_id,
    )
    return user_id


async def add_log(db, key, steps, server_ts):
    await db.execute(
        """INSERT INTO heartbeat_logs (device_id, steps_delta, suspicious, client_ts, server_ts, scheduled_key)
           VALUES ('dev-1', $1, 0, 'x', $2, $3)""",
        steps, server_ts, key,
    )


@needs_pg
def test_fills_only_empty_days_and_is_idempotent():
    from services.step_backfill import backfill_steps

    async def body(database):
        async with database.get_pool().acquire() as db:
            uid = await add_subject(db)
            # 11-27: 정시 전송(값 있음) / 11-26: 회복 전송만(걸음수 null) → 빈 날
            await add_log(db, "2026-11-27_18:00", 4000, datetime(2026, 11, 27, 9, 0, tzinfo=UTC))
            await add_log(db, "recovery_2026-11-26", None, datetime(2026, 11, 26, 1, 0, tzinfo=UTC))
            days = [(date(2026, 11, 26), 1500), (date(2026, 11, 27), 9999),
                    (date(2026, 11, 28), 0), (date(2026, 11, 29), 777)]
            r1 = await backfill_steps(db, uid, days, now=NOW)
            assert r1["filled"] == ["2026-11-26", "2026-11-28"]
            assert r1["skipped"] == ["2026-11-27", "2026-11-29"]
            # 같은 요청을 다시 보내도 결과가 같다(아무것도 더 들어가지 않는다)
            r2 = await backfill_steps(db, uid, days, now=NOW + timedelta(minutes=1))
            assert r2["filled"] == []
            # 정시 기록 값은 그대로, 오늘 행은 없다
            assert await db.fetchval(
                "SELECT count(*) FROM heartbeat_logs WHERE scheduled_key LIKE 'steps_%'") == 2
            assert await db.fetchval(
                "SELECT count(*) FROM heartbeat_logs WHERE scheduled_key = 'steps_2026-11-29'") == 0
    run(body)


@needs_pg
def test_does_not_touch_liveness_state():
    from services.step_backfill import backfill_steps

    async def body(database):
        async with database.get_pool().acquire() as db:
            uid = await add_subject(db)
            before = await db.fetchrow("SELECT last_seen, steps_delta, suspicious_count FROM devices")
            await backfill_steps(db, uid, [(date(2026, 11, 28), 321)], now=NOW)
            after = await db.fetchrow("SELECT last_seen, steps_delta, suspicious_count FROM devices")
            assert dict(before) == dict(after)
    run(body)


@needs_pg
def test_filled_day_shows_in_chart():
    from services.step_backfill import backfill_steps
    from services import subject_service

    async def body(database):
        async with database.get_pool().acquire() as db:
            uid = await add_subject(db)
            yesterday = (datetime.now(UTC) + timedelta(hours=9)).date() - timedelta(days=1)
            await backfill_steps(db, uid, [(yesterday, 2468)])
            hist = await subject_service.get_step_history_for_self(db, uid, days=7)
            assert hist[-2] == 2468      # 어제 칸
            assert hist[-1] == 0         # 오늘 칸은 비어 있다
    run(body)


@needs_pg
def test_conflict_on_existing_key_is_skipped():
    """과거 [내 걸음수]가 남긴 steps_<날짜> 행(걸음수 null은 없지만 방어)과 충돌해도 실패하지 않는다."""
    from services.step_backfill import backfill_steps

    async def body(database):
        async with database.get_pool().acquire() as db:
            uid = await add_subject(db)
            # 키는 있지만 걸음수가 null인 행 → 빈 날로 판정되지만 INSERT는 유니크 충돌
            await add_log(db, "steps_2026-11-28", None, datetime(2026, 11, 28, 3, 0, tzinfo=UTC))
            r = await backfill_steps(db, uid, [(date(2026, 11, 28), 50)], now=NOW)
            assert r == {"filled": [], "skipped": ["2026-11-28"]}
    run(body)
