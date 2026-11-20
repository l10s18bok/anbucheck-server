"""DB 무응답 대비 — 락 단계 빠른 실패 + "응답 없음 1건 / 복구 1건" 알림 (2026-11-20 장애 재발 방지).

실제 Postgres 없이 asyncpg 커넥션·풀의 그날 동작을 흉내 낸다:
  · 락 쿼리는 응답이 없다가 timeout만큼 지나면 asyncio.TimeoutError를 던진다.
  · 타임아웃된 커넥션을 그대로 반납하면 취소가 끝날 때까지(= DB가 돌아올 때까지) 반납이 끝나지 않는다.
  · terminate()한 커넥션의 반납은 즉시 끝난다.
"""
import asyncio
from types import SimpleNamespace

import pytest

import database
from database import DbUnreachableError, try_advisory_lock
from services import db_outage
from services import scheduler as sched


class FakeConn:
    def __init__(self, *, hang=False, lock_result=True):
        self.hang = hang
        self.lock_result = lock_result
        self.queries = []
        self.terminated = False
        self.cancelling = False

    async def fetchval(self, query, *args, timeout=None):
        self.queries.append(query)
        if self.hang:
            await asyncio.sleep(timeout)
            self.cancelling = True  # asyncpg: 타임아웃 시 취소 요청을 보내고 끝날 때까지 '취소 중'
            raise asyncio.TimeoutError()
        return self.lock_result if "try_advisory_lock" in query else True

    def terminate(self):
        self.terminated = True


class FakePool:
    def __init__(self, conn, *, acquire_hang=False):
        self.conn = conn
        self.acquire_hang = acquire_hang
        self.released = False

    async def acquire(self, timeout=None):
        if self.acquire_hang:
            await asyncio.sleep(timeout)
            raise asyncio.TimeoutError()
        return self.conn

    async def release(self, conn, timeout=None):
        if conn.cancelling and not conn.terminated:
            await asyncio.sleep(3600)  # 그날의 버그: DB가 돌아올 때까지 반납이 끝나지 않는다
        self.released = True


@pytest.fixture
def fake_pool(monkeypatch):
    def install(conn, **kw):
        pool = FakePool(conn, **kw)
        monkeypatch.setattr(database, "get_sched_pool", lambda: pool)
        monkeypatch.setattr(database, "SCHED_LOCK_TIMEOUT", 0.05)
        return pool
    return install


@pytest.fixture(autouse=True)
def _clean_outage_state():
    db_outage._reset_for_tests()
    yield
    db_outage._reset_for_tests()


async def _enter_lock(key=1):
    async with try_advisory_lock(key) as acquired:
        return acquired


# ───────────────────────── 락 단계 ─────────────────────────

def test_hung_lock_query_fails_fast_and_does_not_wait_for_cancellation(fake_pool):
    conn = FakeConn(hang=True)
    pool = fake_pool(conn)

    async def run():
        # 반납이 취소를 기다리면 3600초 걸린다 — 1초 안에 끝나야 한다.
        return await asyncio.wait_for(_enter_lock(), timeout=1)

    with pytest.raises(DbUnreachableError) as ei:
        asyncio.run(run())
    assert isinstance(ei.value.__cause__, asyncio.TimeoutError)
    assert conn.terminated, "취소 대기를 피하려면 반납 전에 끊어야 한다"
    assert pool.released


def test_hung_pool_acquire_is_bounded_too(fake_pool):
    fake_pool(FakeConn(), acquire_hang=True)
    with pytest.raises(DbUnreachableError):
        asyncio.run(asyncio.wait_for(_enter_lock(), timeout=1))


def test_healthy_lock_unlocks_and_keeps_the_connection(fake_pool):
    conn = FakeConn()
    pool = fake_pool(conn)
    assert asyncio.run(_enter_lock()) is True
    assert any("pg_advisory_unlock" in q for q in conn.queries)
    assert not conn.terminated and pool.released


def test_job_body_error_still_unlocks_and_propagates_unchanged(fake_pool):
    conn = FakeConn()
    fake_pool(conn)

    async def run():
        async with try_advisory_lock(1):
            raise ValueError("본문 오류")

    with pytest.raises(ValueError):
        asyncio.run(run())
    assert any("pg_advisory_unlock" in q for q in conn.queries)
    assert not conn.terminated


def test_not_acquired_does_not_unlock(fake_pool):
    conn = FakeConn(lock_result=False)
    fake_pool(conn)
    assert asyncio.run(_enter_lock()) is False
    assert not any("pg_advisory_unlock" in q for q in conn.queries)


# ───────────────────────── 잡 래퍼 ─────────────────────────

def _capture_outage(monkeypatch):
    sent = {"down": [], "up": []}
    monkeypatch.setattr(db_outage, "_send_down", lambda ctx, exc: sent["down"].append(ctx))
    monkeypatch.setattr(db_outage, "_send_up", lambda ctx, detail: sent["up"].append(detail))
    return sent


def test_wrapper_turns_db_unreachable_into_outage_not_job_error(fake_pool, monkeypatch):
    sent = _capture_outage(monkeypatch)
    fake_pool(FakeConn(hang=True))
    ran = []

    async def job_x():
        ran.append(1)

    asyncio.run(asyncio.wait_for(sched._singleton(99)(job_x)(), timeout=1))  # 예외가 밖으로 나오면 EVENT_JOB_ERROR 알림이 따로 간다
    assert ran == [] and db_outage.is_down()
    assert len(sent["down"]) == 1 and "job_x" in sent["down"][0]


def test_wrapper_marks_recovery_on_first_healthy_lock(fake_pool, monkeypatch):
    sent = _capture_outage(monkeypatch)
    db_outage.mark_down("job_x", RuntimeError("x"))
    fake_pool(FakeConn())
    ran = []

    async def job_x():
        ran.append(1)

    asyncio.run(asyncio.wait_for(sched._singleton(99)(job_x)(), timeout=1))
    assert ran == [1] and not db_outage.is_down()
    assert len(sent["up"]) == 1


# ───────────────────────── 알림 묶기 ─────────────────────────

def test_one_outage_sends_one_down_and_one_up_with_duration(monkeypatch):
    sent = _capture_outage(monkeypatch)
    t0 = 1_763_617_150.0  # 임의 기준
    for i, job in enumerate(["job_heartbeat_check", "job_ios_heartbeat_trigger", "job_early_safety_net"] * 4):
        db_outage.mark_down(job, RuntimeError("x"), now=t0 + i * 20)
    db_outage.mark_up(now=t0 + 220)
    db_outage.mark_up(now=t0 + 230)  # 이미 복구 — 다시 보내지 않는다
    assert len(sent["down"]) == 1
    assert len(sent["up"]) == 1
    assert "3분 40초" in sent["up"][0] and "12회" in sent["up"][0]


def test_long_outage_reminds_every_30_minutes(monkeypatch):
    sent = _capture_outage(monkeypatch)
    t0 = 1_763_617_150.0
    for minute in range(0, 61):
        db_outage.mark_down("job_heartbeat_check", RuntimeError("x"), now=t0 + minute * 60)
    assert len(sent["down"]) == 3  # 시작 + 30분 + 60분
    assert "지속" in sent["down"][1] and "30분" in sent["down"][1]


def test_skip_alerts_are_suppressed_while_db_is_down(monkeypatch):
    from apscheduler.events import EVENT_JOB_MAX_INSTANCES
    calls = []
    monkeypatch.setattr(sched, "_notify_in_thread", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(db_outage, "_send_down", lambda ctx, exc: None)
    ev = SimpleNamespace(code=EVENT_JOB_MAX_INSTANCES, job_id="heartbeat_check", scheduled_run_times=[])

    db_outage.mark_down("job_heartbeat_check", RuntimeError("x"))
    sched._on_job_skipped(ev)
    assert calls == []

    monkeypatch.setattr(db_outage, "_send_up", lambda ctx, detail: None)
    db_outage.mark_up()
    sched._on_job_skipped(ev)
    assert len(calls) == 1  # 정상 상태의 겹침은 부하 경보라 그대로 알린다
