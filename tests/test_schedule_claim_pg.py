"""창 + 슬롯 선점(services/schedule_claim.py)과 heartbeat 중복 선점의 **실제 Postgres** 테스트.

가짜 커넥션으로는 이 SQL을 검증할 수 없다 — 시간대·DST·자정 경계, `FOR UPDATE SKIP LOCKED`,
UNIQUE 충돌 시 대기 후 `RETURNING` 비어 돌아오기 같은 동작은 전부 Postgres 자체의 의미론이다.

실행 (로컬 Docker):
    docker run -d --name anbu-pg-test -e POSTGRES_PASSWORD=test -e POSTGRES_DB=anbu -p 55432:5432 postgres:16
    TEST_DATABASE_URL=postgresql://postgres:test@localhost:55432/anbu venv/bin/python -m pytest tests/test_schedule_claim_pg.py

TEST_DATABASE_URL이 없으면 건너뛴다. ⚠️ 매 테스트가 public 스키마를 **통째로 지우므로**
localhost/127.0.0.1이 아닌 주소에는 절대 실행되지 않게 막아 둔다(운영 DB 보호).
"""
import asyncio
import os
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import asyncpg
import pytest

TEST_URL = os.environ.get("TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(not TEST_URL, reason="TEST_DATABASE_URL 미설정")

if TEST_URL:
    _host = urlparse(TEST_URL).hostname
    assert _host in ("localhost", "127.0.0.1"), f"테스트 DB는 로컬이어야 한다: {_host}"

UTC = timezone.utc
# 2026-10-12 09:00:00Z = 서울 18:00 (월요일). 모든 claim 테스트의 기준 now.
NOW = datetime(2026, 10, 12, 9, 0, 0, tzinfo=UTC)


def run(coro_fn):
    """테스트 본문을 새 이벤트 루프 + 깨끗한 스키마 + 초기화된 풀로 실행한다."""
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


async def add_device(db, *, tz="Asia/Seoul", hour=18, minute=0, platform="ios",
                     invite=True, token="tok", push_hb=True,
                     last_seen=datetime(2026, 10, 10, 0, 0, tzinfo=UTC), role="subject"):
    """대상자(user + device) 1건을 만들고 (user_id, device pk)를 돌려준다."""
    global _seq
    _seq += 1
    n = _seq
    user_id = await db.fetchval(
        "INSERT INTO users (role, invite_code, device_token) VALUES ($1, $2, $3) RETURNING id",
        role, f"INV-{n:04d}" if invite else None, f"dt-{n}",
    )
    pk = await db.fetchval(
        """INSERT INTO devices (user_id, device_id, platform, fcm_token, heartbeat_hour,
                                heartbeat_minute, timezone, last_seen, supports_push_heartbeat)
           VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9) RETURNING id""",
        user_id, f"dev-{n}", platform, f"{token}-{n}" if token else None,
        hour, minute, tz, last_seen, push_hb,
    )
    return user_id, pk


async def claim(db, slot="ios_trigger_slot", offset=0, window=30, now=NOW, limit=1000, **kw):
    from services.schedule_claim import claim_due_devices
    return await claim_due_devices(
        db, slot_column=slot, offset_minutes=offset, window_minutes=window,
        now=now, limit=limit, **kw,
    )


# ─────────────────────────── 대상 선택(창) ───────────────────────────

def test_due_at_fire_time_and_claimed_only_once():
    async def body(database):
        async with database.get_pool().acquire() as db:
            _, pk = await add_device(db)
            first = await claim(db)
            assert [r["dev_pk"] for r in first] == [pk]
            # 같은 슬롯은 다시 선점되지 않는다 — 두 번째 인스턴스/다음 tick의 중복 방지
            assert await claim(db) == []
            assert await claim(db, now=NOW + timedelta(minutes=5)) == []
    run(body)


def test_never_before_fire_time_and_window_is_half_open():
    async def body(database):
        async with database.get_pool().acquire() as db:
            await add_device(db)
            # 정각 1초 전: 절대 나가면 안 된다(iOS 확장이 예약시각 전 트리거를 무시한다)
            assert await claim(db, now=NOW - timedelta(seconds=1)) == []
            # 창 끝(+30분) 직전은 나가고
            assert len(await claim(db, now=NOW + timedelta(minutes=29, seconds=59))) == 1
        async with database.get_pool().acquire() as db:
            await add_device(db)
            # 정확히 +30분은 창 밖
            assert await claim(db, now=NOW + timedelta(minutes=30)) == []
    run(body)


def test_late_tick_still_recovers_inside_window():
    """tick을 놓친 날의 회복 — 예전(정확일치)에는 영구 누락이던 경우."""
    async def body(database):
        async with database.get_pool().acquire() as db:
            _, pk = await add_device(db)
            got = await claim(db, now=NOW + timedelta(minutes=7))
            assert [r["dev_pk"] for r in got] == [pk]
    run(body)


def test_already_reported_today_is_excluded_at_local_midnight_boundary():
    async def body(database):
        async with database.get_pool().acquire() as db:
            # 서울 로컬 자정 = 2026-10-11T15:00:00Z
            await add_device(db, last_seen=datetime(2026, 10, 11, 15, 0, 0, tzinfo=UTC))   # 자정 정각 = 오늘
            _, pk_yesterday = await add_device(db, last_seen=datetime(2026, 10, 11, 14, 59, 59, tzinfo=UTC))
            got = await claim(db)
            assert [r["dev_pk"] for r in got] == [pk_yesterday]
    run(body)


def test_platform_token_invite_and_push_capability_filters():
    async def body(database):
        async with database.get_pool().acquire() as db:
            _, ok = await add_device(db)
            await add_device(db, platform="android")          # 플랫폼 불일치
            await add_device(db, token=None)                  # 토큰 없음
            await add_device(db, invite=False, role="guardian")  # 순수 보호자(invite_code 없음)
            await add_device(db, push_hb=False)               # 확장 미지원 구버전
            got = await claim(db, platform="ios", need_fcm_token=True, need_push_heartbeat=True)
            assert [r["dev_pk"] for r in got] == [ok]
    run(body)


def test_android_v2_test_mode_filters_and_tz_column():
    """FCM v2 시험 모드 — 정각 v2 잡은 시험 기기만, +60분 잡은 시험 기기 제외. tz 컬럼도 돌려준다."""
    async def body(database):
        async with database.get_pool().acquire() as db:
            _, t2 = await add_device(db, platform="android")
            _, n2 = await add_device(db, platform="android")
            await db.execute("UPDATE devices SET android_v2_test = true WHERE id = $1", t2)
            got = await claim(db, slot="android_v2_trigger_slot", platform="android",
                              need_fcm_token=True, only_android_v2_test=True)
            assert [r["dev_pk"] for r in got] == [t2]
            assert got[0]["tz"] == "Asia/Seoul"
            excl = await claim(db, slot="early_net_slot", offset=60, now=NOW + timedelta(minutes=60),
                               platform="android", need_fcm_token=True, exclude_android_v2_test=True)
            assert t2 not in [r["dev_pk"] for r in excl]
            assert n2 in [r["dev_pk"] for r in excl]
    run(body)


# ─────────────────────────── 시간대·DST·자정 ───────────────────────────

def test_timezones_each_use_their_own_local_schedule():
    async def body(database):
        async with database.get_pool().acquire() as db:
            _, seoul = await add_device(db, tz="Asia/Seoul")
            _, la = await add_device(db, tz="America/Los_Angeles")
            # 09:00Z = 서울 18:00 → 서울만. LA는 02:00 PDT라 아직 아니다.
            assert [r["dev_pk"] for r in await claim(db)] == [seoul]
            # 다음 날 01:00Z = LA 18:00 PDT → LA
            la_now = datetime(2026, 10, 13, 1, 0, 0, tzinfo=UTC)
            assert [r["dev_pk"] for r in await claim(db, now=la_now)] == [la]
    run(body)


def test_invalid_timezone_falls_back_to_seoul_instead_of_breaking_the_query():
    async def body(database):
        async with database.get_pool().acquire() as db:
            _, bad = await add_device(db, tz="Not/AZone")
            _, good = await add_device(db, tz="Asia/Seoul")
            got = await claim(db)
            assert sorted(r["dev_pk"] for r in got) == sorted([bad, good])
    run(body)


def test_dst_fall_back_day_in_london():
    """2026-10-25: 런던이 BST→GMT로 바뀌는 날. 18:00 로컬 = 18:00Z(전날은 17:00Z)."""
    async def body(database):
        async with database.get_pool().acquire() as db:
            _, pk = await add_device(db, tz="Europe/London")
            ls = datetime(2026, 10, 24, 0, 0, tzinfo=UTC)
            assert await claim(db, now=datetime(2026, 10, 25, 17, 0, 0, tzinfo=UTC)) == []
            got = await claim(db, now=datetime(2026, 10, 25, 18, 0, 0, tzinfo=UTC))
            assert [r["dev_pk"] for r in got] == [pk]
    run(body)


def test_window_is_cut_at_local_midnight_for_21_59_schedule():
    """예약 21:59의 +2h 미수신 체크는 23:59 — 창이 자정을 넘으려 해도 새 날에는 아무도 안 잡힌다."""
    async def body(database):
        async with database.get_pool().acquire() as db:
            _, pk = await add_device(db, hour=21, minute=59)
            # 서울 23:59 = 14:59Z. 이 시각부터 +30분 창이지만 자정(15:00Z)에서 잘린다.
            at_fire = datetime(2026, 10, 12, 14, 59, 0, tzinfo=UTC)
            after_midnight = datetime(2026, 10, 12, 15, 10, 0, tzinfo=UTC)
            assert await claim(db, slot="missed_check_slot", offset=120, now=after_midnight) == []
            got = await claim(db, slot="missed_check_slot", offset=120, now=at_fire)
            assert [r["dev_pk"] for r in got] == [pk]
    run(body)


# ─────────────────────────── 선점·동시성·해제 ───────────────────────────

def test_concurrent_claims_partition_the_targets_with_no_overlap():
    async def body(database):
        async with database.get_pool().acquire() as db:
            pks = [(await add_device(db))[1] for _ in range(30)]
        async def one():
            async with database.get_pool().acquire() as db:
                return await claim(db, limit=20)
        a, b = await asyncio.gather(one(), one())
        got_a = {r["dev_pk"] for r in a}
        got_b = {r["dev_pk"] for r in b}
        assert got_a.isdisjoint(got_b), "같은 대상이 두 인스턴스에 동시에 선점됐다"
        # 한 번에 최대 limit건. 못 잡은 나머지는 다음 tick이 이어받는다.
        async with database.get_pool().acquire() as db:
            rest = {r["dev_pk"] for r in await claim(db, limit=20)}
        assert got_a | got_b | rest == set(pks)
    run(body)


def test_batch_limit_leaves_the_rest_for_the_next_tick():
    async def body(database):
        async with database.get_pool().acquire() as db:
            for _ in range(50):
                await add_device(db)
            sizes = [len(await claim(db, limit=20)) for _ in range(4)]
            assert sizes == [20, 20, 10, 0]
    run(body)


def test_changing_the_schedule_creates_a_new_slot_that_still_fires():
    """18:00 슬롯을 처리한 날 21:00으로 바꾸면 21:00에 다시 나가야 한다(날짜 표시였다면 안 나간다)."""
    async def body(database):
        async with database.get_pool().acquire() as db:
            _, pk = await add_device(db, hour=18)
            assert len(await claim(db)) == 1
            await db.execute("UPDATE devices SET heartbeat_hour = 21 WHERE id = $1", pk)
            nine_pm_kst = datetime(2026, 10, 12, 12, 0, 0, tzinfo=UTC)
            got = await claim(db, now=nine_pm_kst)
            assert [r["dev_pk"] for r in got] == [pk]
    run(body)


def test_release_makes_a_failed_target_claimable_again_but_not_a_newer_slot():
    async def body(database):
        from services.schedule_claim import release_claims
        async with database.get_pool().acquire() as db:
            _, pk = await add_device(db)
            row = (await claim(db))[0]
            assert await claim(db) == []
            # 다른 슬롯 시각으로 해제를 시도하면 무시된다(그 사이 더 새로운 슬롯이 선점된 경우의 보호)
            wrong = row["fire_utc"] + timedelta(days=1)
            assert await release_claims(db, slot_column="ios_trigger_slot", claims=[(pk, wrong)]) == 0
            assert await claim(db) == []
            assert await release_claims(db, slot_column="ios_trigger_slot", claims=[(pk, row["fire_utc"])]) == 1
            assert len(await claim(db)) == 1
    run(body)


def test_row_locked_by_an_in_flight_heartbeat_is_skipped_not_claimed():
    """heartbeat 처리 중(행 잠금)인 기기는 안부가 막 도착하는 중이므로 이번 tick에서 건너뛴다."""
    async def body(database):
        async with database.get_pool().acquire() as db:
            _, pk = await add_device(db)
        async with database.get_pool().acquire() as hb, database.get_pool().acquire() as sched:
            tx = hb.transaction()
            await tx.start()
            await hb.execute("UPDATE devices SET last_seen = $2 WHERE id = $1", pk, NOW)
            assert await claim(sched) == []
            await tx.commit()
            # 안부가 도착했으므로 다음 tick에도 대상이 아니다
            assert await claim(sched) == []
    run(body)


def test_each_job_has_its_own_slot_column():
    async def body(database):
        async with database.get_pool().acquire() as db:
            await add_device(db, platform="android")
            # +60m 슬롯 선점이 iOS 트리거/미수신 슬롯을 소비하지 않는다
            t = NOW + timedelta(minutes=60)
            assert len(await claim(db, slot="early_net_slot", offset=60, now=t, platform="android")) == 1
            assert len(await claim(db, slot="missed_check_slot", offset=120, now=NOW + timedelta(minutes=120))) == 1
    run(body)


# ─────────────────────────── 마이그레이션 ───────────────────────────

def test_migration_adds_columns_and_backfills_passed_slots_exactly_once():
    async def body(database):
        async with database.get_pool().acquire() as db:
            # Etc/GMT-N은 UTC+N. 로컬 시각이 정오 부근이 되는 시간대를 골라 자정 경계 flakiness를 피한다.
            utc_h = datetime.now(UTC).hour
            off = (12 - utc_h + 12) % 24 - 12            # -12..11
            tz = f"Etc/GMT{-off:+d}" if off else "UTC"
            local_hour = (utc_h + off) % 24              # ≈ 12
            # 발화 시각이 "지금 −30분": 0분 슬롯은 지났고 60/120분 슬롯은 아직이다.
            total = local_hour * 60 + datetime.now(UTC).minute - 30
            h, m = divmod(total, 60)
            _, pk = await add_device(db, tz=tz, hour=h, minute=m)

            # 구 스키마로 되돌린 뒤 마이그레이션을 다시 돌린다
            await db.execute(
                "ALTER TABLE devices DROP COLUMN ios_trigger_slot, DROP COLUMN early_net_slot, DROP COLUMN missed_check_slot"
            )
            await database._migrate_slot_columns(db)
            row = await db.fetchrow(
                "SELECT ios_trigger_slot, early_net_slot, missed_check_slot FROM devices WHERE id = $1", pk
            )
            assert row["ios_trigger_slot"] is not None, "지난 슬롯은 백필돼야 한다(배포 직후 재처리 방지)"
            assert row["early_net_slot"] is None and row["missed_check_slot"] is None

            # 두 번째 실행은 아무것도 덮어쓰지 않는다(컬럼이 이미 있으므로 no-op)
            await db.execute("UPDATE devices SET ios_trigger_slot = NULL WHERE id = $1", pk)
            await database._migrate_slot_columns(db)
            assert await db.fetchval("SELECT ios_trigger_slot FROM devices WHERE id = $1", pk) is None
    run(body)


# ─────────────────────────── 미수신 체크 ───────────────────────────

def test_missed_check_rechecks_and_escalates_exactly_once_per_slot():
    async def body(database):
        from services.scheduler import _process_missed_heartbeat
        from services.schedule_claim import SLOT_MISSED_CHECK
        t = NOW + timedelta(minutes=120)
        async with database.get_pool().acquire() as db:
            uid, pk = await add_device(db, platform="android", token=None)
            # 보호자 1명 연결(구독 활성, 토큰 있음) — 푸시는 FCM 미설정이라 False로 끝난다
            g = await db.fetchval(
                "INSERT INTO users (role, device_token) VALUES ('guardian', 'g-tok') RETURNING id")
            await db.execute(
                "INSERT INTO devices (user_id, device_id, platform, fcm_token) VALUES ($1,'g-dev','android','gtok')", g)
            await db.execute(
                "INSERT INTO subscriptions (user_id, plan, expires_at) VALUES ($1,'free_trial', now() + interval '30 days')", g)
            await db.execute("INSERT INTO guardians (subject_user_id, guardian_user_id) VALUES ($1,$2)", uid, g)

            rows = await claim(db, slot=SLOT_MISSED_CHECK, offset=120, now=t, window=30)
            assert len(rows) == 1
            await _process_missed_heartbeat(db, dict(rows[0]))
            # 같은 슬롯을 두 번째로 선점하려 해도 비어 있다 → 주의→경고 이중 상승이 불가능하다
            assert await claim(db, slot=SLOT_MISSED_CHECK, offset=120, now=t, window=30) == []
            levels = [r["alert_level"] for r in await db.fetch("SELECT alert_level FROM alerts WHERE subject_user_id=$1", uid)]
            assert levels == ["caution"]
    run(body)


def test_missed_check_skips_when_heartbeat_arrived_after_claim():
    async def body(database):
        from services.scheduler import _process_missed_heartbeat
        from services.schedule_claim import SLOT_MISSED_CHECK
        t = NOW + timedelta(minutes=120)
        async with database.get_pool().acquire() as db:
            uid, pk = await add_device(db, platform="android", token=None)
            g = await db.fetchval("INSERT INTO users (role, device_token) VALUES ('guardian','g2') RETURNING id")
            await db.execute("INSERT INTO devices (user_id, device_id, platform, fcm_token) VALUES ($1,'g2d','android','x')", g)
            await db.execute("INSERT INTO subscriptions (user_id, plan, expires_at) VALUES ($1,'free_trial', now()+interval '9 days')", g)
            await db.execute("INSERT INTO guardians (subject_user_id, guardian_user_id) VALUES ($1,$2)", uid, g)
            rows = await claim(db, slot=SLOT_MISSED_CHECK, offset=120, now=t, window=30)
            # 선점과 처리 사이에 안부가 도착했다
            await db.execute("UPDATE devices SET last_seen = $2 WHERE id = $1", pk, t)
            await _process_missed_heartbeat(db, dict(rows[0]))
            assert await db.fetchval("SELECT count(*) FROM alerts WHERE subject_user_id=$1", uid) == 0
    run(body)


# ─────────────────────────── heartbeat ───────────────────────────

def _payload(key, steps=0, suspicious=False, manual=False):
    return {
        "device_id": None, "timestamp": datetime.now(UTC).isoformat(), "steps_delta": steps,
        "suspicious": suspicious, "battery_level": 80, "manual": manual, "scheduled_key": key,
    }


def test_concurrent_duplicate_heartbeats_run_side_effects_once():
    """과부하 재시도로 같은 (device_id, scheduled_key)가 동시에 두 번 도착해도 부수효과는 한 번이다."""
    async def body(database):
        from services.heartbeat_service import process_heartbeat
        async with database.get_pool().acquire() as db:
            uid, _ = await add_device(db, platform="android", token=None)
            dev_id = await db.fetchval("SELECT device_id FROM devices WHERE user_id=$1", uid)
        today = datetime.now(ZoneInfo("Asia/Seoul")).date().isoformat()
        key = f"{today}_18:00"

        async def one():
            async with database.get_pool().acquire() as db:
                p = _payload(key, steps=1200)
                p["device_id"] = dev_id
                return await process_heartbeat(db, uid, p)

        results = await asyncio.gather(*(one() for _ in range(6)))
        assert all(r["status"] == "ok" for r in results)
        async with database.get_pool().acquire() as db:
            assert await db.fetchval("SELECT count(*) FROM heartbeat_logs WHERE device_id=$1", dev_id) == 1
            n = await db.fetchval(
                "SELECT count(*) FROM notification_events WHERE subject_user_id=$1 AND message_key='auto_report'", uid)
            assert n == 1, f"auto_report가 {n}번 저장됐다(중복 부수효과)"
            steps_n = await db.fetchval(
                "SELECT count(*) FROM notification_events WHERE subject_user_id=$1 AND message_key='steps'", uid)
            assert steps_n == 1
            # 첫 요청이 devices를 정상 갱신했는지(트랜잭션 묶음 확인)
            ls = await db.fetchval("SELECT last_seen FROM devices WHERE user_id=$1", uid)
            assert ls > datetime.now(UTC) - timedelta(minutes=1)
    run(body)


def test_second_heartbeat_of_the_day_does_not_repeat_steps_notification():
    """is_first_today를 파이썬이 계산한 자정/날짜 파라미터로 바꾼 뒤에도 의미가 같아야 한다."""
    async def body(database):
        from services.heartbeat_service import process_heartbeat
        async with database.get_pool().acquire() as db:
            uid, _ = await add_device(db, platform="android", token=None)
            dev_id = await db.fetchval("SELECT device_id FROM devices WHERE user_id=$1", uid)
            today = datetime.now(ZoneInfo("Asia/Seoul")).date().isoformat()
            for k in (f"{today}_18:00", f"{today}_18:30"):
                p = _payload(k, steps=500); p["device_id"] = dev_id
                await process_heartbeat(db, uid, p)
            assert await db.fetchval(
                "SELECT count(*) FROM notification_events WHERE subject_user_id=$1 AND message_key='steps'", uid) == 1
            # steps_ 스냅샷과 recovery_ 는 "오늘의 안부"로 세지 않는다(예전과 동일한 규칙)
    run(body)


def test_guardian_pushes_are_deferred_until_after_the_db_work():
    """heartbeat 경로에서는 보호자 푸시가 즉시 나가지 않고 수집돼 응답 뒤에 발송된다."""
    async def body(database):
        from services import push_service
        from services.heartbeat_service import process_heartbeat
        sent = []

        async def fake_push(token, user_id, **kw):
            sent.append(token)
            return True
        orig = push_service.push_auto_report
        push_service.push_auto_report = fake_push
        try:
            async with database.get_pool().acquire() as db:
                uid, _ = await add_device(db, platform="android", token=None)
                dev_id = await db.fetchval("SELECT device_id FROM devices WHERE user_id=$1", uid)
                g = await db.fetchval("INSERT INTO users (role, device_token) VALUES ('guardian','g3') RETURNING id")
                await db.execute("INSERT INTO devices (user_id, device_id, platform, fcm_token) VALUES ($1,'g3d','android','GTOKEN')", g)
                await db.execute("INSERT INTO subscriptions (user_id, plan, expires_at) VALUES ($1,'free_trial', now()+interval '9 days')", g)
                await db.execute("INSERT INTO guardians (subject_user_id, guardian_user_id) VALUES ($1,$2)", uid, g)

                today = datetime.now(ZoneInfo("Asia/Seoul")).date().isoformat()
                p = _payload(f"{today}_18:00"); p["device_id"] = dev_id
                groups, tok = push_service.begin_deferred_pushes()
                try:
                    await process_heartbeat(db, uid, p)
                finally:
                    push_service.end_deferred_pushes(tok)
                assert sent == [], "응답 전에 푸시가 나갔다 — DB 커넥션을 쥔 채 FCM을 기다리게 된다"
                assert len(groups) == 1 and len(groups[0]) == 1
            # 커넥션을 반납한 뒤에 발송한다
            push_service.spawn_deferred_pushes(groups)
            await push_service.drain_background_pushes(5)
            assert sent == ["GTOKEN"]
        finally:
            push_service.push_auto_report = orig
    run(body)


def test_pool_exhaustion_returns_503_instead_of_queueing_forever():
    async def body(database):
        from fastapi import HTTPException
        small = await asyncpg.create_pool(TEST_URL, min_size=1, max_size=1)
        orig_pool, orig_to = database._pool, database.DB_ACQUIRE_TIMEOUT
        database._pool, database.DB_ACQUIRE_TIMEOUT = small, 0.2
        try:
            held = await small.acquire()
            gen = database.get_db()
            with pytest.raises(HTTPException) as ei:
                await gen.__anext__()
            assert ei.value.status_code == 503
            assert ei.value.headers.get("Retry-After") == "5"
            await small.release(held)
        finally:
            database._pool, database.DB_ACQUIRE_TIMEOUT = orig_pool, orig_to
            await small.close()
    run(body)
