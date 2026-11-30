"""2026-11-30 보완 — ③ 자동 제외 7일 만료·7일 안 관찰만 세기·일괄 해제 / 미수신 체크 tick 안 반복·60분 창.

실행 방법·안전장치는 tests/test_schedule_claim_pg.py와 같다(TEST_DATABASE_URL 없으면 건너뜀, 로컬만).
"""
from __future__ import annotations

from datetime import datetime, timedelta

from tests.test_schedule_claim_pg import NOW, UTC, add_device, claim, run

DAY = timedelta(days=1)


async def _miss(db, pk, at):
    """`at`에 그날 v2를 보냈고(슬롯) 그 뒤 v2_received=false 안부가 왔다."""
    from services.android_v2 import record_v2_outcome
    await db.execute("UPDATE devices SET android_v2_trigger_slot = $2 WHERE id = $1", pk, at - timedelta(minutes=5))
    dev = await db.fetchval("SELECT device_id FROM devices WHERE id = $1", pk)
    await record_v2_outcome(db, device_id=dev, v2_received=False, local_midnight=at - timedelta(hours=10), now=at)


async def _state(db, pk):
    r = await db.fetchrow(
        """SELECT android_v2_miss_streak s, android_v2_excluded e, android_v2_excluded_at ea
             FROM devices WHERE id = $1""", pk)
    return r["s"], r["e"], r["ea"]


def test_spread_out_misses_do_not_chain_past_7_days_from_the_first():
    """0·6·12일 실패 — 매번 앞 실패와는 7일 안이지만 첫 실패부터는 12일이라 제외되면 안 된다."""
    async def body(database):
        async with database.get_pool().acquire() as db:
            _, pk = await add_device(db, platform="android")
            await _miss(db, pk, NOW)
            await _miss(db, pk, NOW + 6 * DAY)
            assert (await _state(db, pk))[:2] == (2, False)
            await _miss(db, pk, NOW + 12 * DAY)
            assert (await _state(db, pk))[:2] == (1, False)  # 기준점이 12일째로 옮겨졌다
            await _miss(db, pk, NOW + 15 * DAY)
            await _miss(db, pk, NOW + 19 * DAY)
            assert (await _state(db, pk))[:2] == (3, True)   # 12·15·19일 — 첫 실패부터 7일 안
    run(body)


def test_misses_only_count_within_7_days():
    async def body(database):
        async with database.get_pool().acquire() as db:
            _, pk = await add_device(db, platform="android")
            for k in range(4):  # 10일 간격 실패 4회 — 띄엄띄엄 쌓여 제외되면 안 된다
                await _miss(db, pk, NOW + k * 10 * DAY)
                assert (await _state(db, pk))[:2] == (1, False)
            await _miss(db, pk, NOW + 41 * DAY)  # 30일째와 11일 간격 → 1부터
            assert (await _state(db, pk))[:2] == (1, False)
            await _miss(db, pk, NOW + 44 * DAY)  # 첫 실패(41일)부터 7일 안
            await _miss(db, pk, NOW + 47 * DAY)
            assert (await _state(db, pk))[:2] == (3, True)
            assert (await _state(db, pk))[2] == NOW + 47 * DAY
    run(body)


def test_auto_exclusion_expires_after_7_days_but_manual_does_not():
    async def body(database):
        from services.android_v2 import expire_exclusions
        async with database.get_pool().acquire() as db:
            _, auto = await add_device(db, platform="android")
            _, manual = await add_device(db, platform="android")
            for k in range(3):
                await _miss(db, auto, NOW + k * DAY)
            await db.execute("UPDATE devices SET android_v2_excluded = true WHERE id = $1", manual)
            excluded_at = NOW + 2 * DAY

            assert await expire_exclusions(db, excluded_at + 6 * DAY) == 0
            assert (await _state(db, auto))[1] is True
            assert await expire_exclusions(db, excluded_at + 7 * DAY + timedelta(minutes=1)) == 1
            assert await _state(db, auto) == (0, False, None)
            assert (await _state(db, manual))[1] is True  # 손으로 건 제외는 그대로

            # 돌아온 뒤 다시 3회 실패하면 다시 제외된다
            for k in range(3):
                await _miss(db, auto, NOW + (20 + k) * DAY)
            assert (await _state(db, auto))[:2] == (3, True)
    run(body)


def test_reset_all_clears_every_exclusion():
    async def body(database):
        from services.android_v2 import reset_all_exclusions
        async with database.get_pool().acquire() as db:
            _, a = await add_device(db, platform="android")
            _, b = await add_device(db, platform="android")
            for k in range(3):
                await _miss(db, a, NOW + k * DAY)
            await _miss(db, b, NOW)
            assert await reset_all_exclusions(db) == 2
            assert await _state(db, a) == (0, False, None)
            assert await _state(db, b) == (0, False, None)
            assert await reset_all_exclusions(db) == 0
    run(body)


def test_missed_check_window_is_60_minutes_and_2100_ends_at_midnight():
    async def body(database):
        from services.scheduler import MISSED_CHECK_WINDOW_MIN
        from services.schedule_claim import OFFSET_MISSED_CHECK
        assert MISSED_CHECK_WINDOW_MIN == 60
        async with database.get_pool().acquire() as db:
            _, six = await add_device(db, platform="android", hour=18)
            _, nine = await add_device(db, platform="android", hour=21)

            async def got(now):
                return [r["dev_pk"] for r in await claim(db, slot="missed_check_slot", offset=OFFSET_MISSED_CHECK,
                                                         window=MISSED_CHECK_WINDOW_MIN, now=now)]

            # NOW = 18:00 KST. 18:00 예약은 20:59:59까지 대상(예전 창이면 20:30에 끝났다)
            assert await got(NOW + timedelta(hours=2, minutes=59, seconds=59)) == [six]
            # 21:00 예약은 23:00~23:59:59 KST, 자정(15:00 UTC)에 창이 닫힌다
            assert await got(NOW + timedelta(hours=5, minutes=59, seconds=59)) == [nine]
            await db.execute("UPDATE devices SET missed_check_slot = NULL WHERE id = $1", nine)
            assert await got(NOW + timedelta(hours=6)) == []
    run(body)


def test_missed_check_repeats_batches_within_one_tick(monkeypatch):
    import services.scheduler as sch
    monkeypatch.setattr(sch, "MISSED_CHECK_BATCH", 3)
    processed: list = []

    async def fake_process(db, row):
        processed.append(row["user_id"])

    monkeypatch.setattr(sch, "_process_missed_heartbeat", fake_process)

    async def body(database):
        async with database.get_pool().acquire() as db:
            for _ in range(8):
                await add_device(db, platform="android")
        now = NOW + timedelta(hours=2, minutes=1)
        assert await sch._run_missed_check(now) == 8  # 3+3+2 — tick 한 번에 전부
        assert await sch._run_missed_check(now) == 0  # 같은 슬롯은 다시 처리하지 않는다
        assert len(processed) == len(set(processed)) == 8
    run(body)


def test_missed_check_stops_at_time_budget(monkeypatch):
    import services.scheduler as sch
    monkeypatch.setattr(sch, "MISSED_CHECK_BATCH", 3)

    async def fake_process(db, row):
        return None

    monkeypatch.setattr(sch, "_process_missed_heartbeat", fake_process)

    async def body(database):
        async with database.get_pool().acquire() as db:
            for _ in range(8):
                await add_device(db, platform="android")
        now = NOW + timedelta(hours=2, minutes=1)
        assert await sch._run_missed_check(now, budget_s=0) == 3  # 예산이 다하면 다음 tick으로 넘긴다
        assert await sch._run_missed_check(now) == 5
    run(body)


def test_missed_check_concurrency_fits_in_scheduler_pool():
    import services.scheduler as sch
    assert sch.MISSED_CHECK_CONCURRENCY <= sch._SCHED_POOL_MAX - 6
    assert sch.MISSED_CHECK_CONCURRENCY == 8 and sch._SCHED_POOL_MAX == 16
