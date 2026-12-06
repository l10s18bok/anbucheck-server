"""DB 없이 검증 가능한 부분 — 건너뛴 tick 경보, 지연 푸시 인프라, 잡 기본값.

(SQL 의미론은 tests/test_schedule_claim_pg.py가 실제 Postgres로 검증한다.)
"""
import asyncio
import time
from types import SimpleNamespace

from apscheduler.events import EVENT_JOB_MAX_INSTANCES, EVENT_JOB_MISSED

from services import push_service
from services import scheduler as sched


# ───────────────────────── 건너뛴 tick 경보 ─────────────────────────

def _capture(monkeypatch):
    calls = []
    import services.notify as notify

    def fake(context, exc=None, *, tb_text=None, throttle=True):
        calls.append((context, str(exc) if exc else None))
    monkeypatch.setattr(notify, "notify_error_sync", fake)
    return calls


def _join_notifier_threads():
    import threading
    for t in threading.enumerate():
        if t is not threading.current_thread() and t.daemon and t.is_alive():
            t.join(timeout=2)


def test_max_instances_skip_is_reported_with_job_and_reason(monkeypatch):
    calls = _capture(monkeypatch)
    ev = SimpleNamespace(code=EVENT_JOB_MAX_INSTANCES, job_id="ios_hb_trigger", scheduled_run_times=["t"])
    sched._on_job_skipped(ev)
    _join_notifier_threads()
    assert len(calls) == 1
    ctx, msg = calls[0]
    assert "ios_hb_trigger" in ctx and "겹침" in ctx
    assert "1분보다 오래" in msg


def test_missed_tick_is_reported_separately_from_overlap(monkeypatch):
    calls = _capture(monkeypatch)
    sched._on_job_skipped(SimpleNamespace(code=EVENT_JOB_MISSED, job_id="heartbeat_check", scheduled_run_time="t"))
    _join_notifier_threads()
    assert "지연" in calls[0][0] and "heartbeat_check" in calls[0][0]


def test_notifier_never_blocks_the_event_loop_thread(monkeypatch):
    """Discord 전송은 블로킹 urllib이다. 리스너가 직접 부르면 그 동안 루프가 멈춘다."""
    import services.notify as notify
    monkeypatch.setattr(notify, "notify_error_sync", lambda *a, **k: time.sleep(0.5))
    t = time.perf_counter()
    sched._on_job_skipped(SimpleNamespace(code=EVENT_JOB_MAX_INSTANCES, job_id="x", scheduled_run_times=[]))
    assert time.perf_counter() - t < 0.1


def test_scheduler_is_registered_with_the_skip_listener_and_safe_defaults():
    s = sched.setup_scheduler()
    assert s._job_defaults["misfire_grace_time"] == 30   # 기본 1초면 루프가 잠깐만 바빠도 tick이 버려진다
    assert s._job_defaults["max_instances"] == 1 and s._job_defaults["coalesce"] is True
    masks = [mask for _, mask in s._listeners]
    assert any(m & EVENT_JOB_MAX_INSTANCES and m & EVENT_JOB_MISSED for m in masks)
    assert {j.id for j in s.get_jobs()} >= {"heartbeat_check", "ios_hb_trigger", "early_safety_net"}
    # iOS 트리거는 매분 15초 — 0초면 시계가 몇 초 늦은 아이폰의 확장이 before-schedule로 버린다(2026-12-06)
    ios = s.get_job("ios_hb_trigger")
    assert str(ios.trigger.fields[ios.trigger.FIELD_NAMES.index("second")]) == "15"


# ───────────────────────── 지연 푸시 인프라 ─────────────────────────

def test_without_a_collector_pushes_are_awaited_inline():
    async def body():
        done = []

        async def push():
            await asyncio.sleep(0.01)
            done.append(1)
        await push_service.dispatch_or_defer([push, push])
        assert done == [1, 1]          # 스케줄러·긴급 경로: 호출이 돌아올 때 이미 발송이 끝나 있다
    asyncio.run(body())


def test_with_a_collector_pushes_wait_and_groups_keep_their_order():
    async def body():
        log = []

        def make(name, delay):
            async def push():
                log.append(f"start {name}")
                await asyncio.sleep(delay)
                log.append(f"end {name}")
            return push
        groups, tok = push_service.begin_deferred_pushes()
        try:
            await push_service.dispatch_or_defer([make("resolved-1", 0.05), make("resolved-2", 0.01)])
            await push_service.dispatch_or_defer([make("auto_report", 0.0)])
        finally:
            push_service.end_deferred_pushes(tok)
        assert log == [], "수집 중에는 아무것도 발송되면 안 된다"
        assert push_service.current_deferred_groups() is None, "요청이 끝나면 통은 닫힌다(다른 요청에 새지 않는다)"
        push_service.spawn_deferred_pushes(groups)
        await push_service.drain_background_pushes(5)
        # 같은 그룹 안은 병렬, 그룹 사이 순서(정상 복귀 → 오늘 안부 확인)는 보존
        assert log.index("end resolved-1") < log.index("start auto_report")
        assert log.index("end resolved-2") < log.index("start auto_report")
        assert log.index("start resolved-2") < log.index("end resolved-1")
    asyncio.run(body())


def test_one_failing_push_does_not_cancel_its_group_or_later_groups():
    async def body():
        ok = []

        async def boom():
            raise RuntimeError("fcm down")

        async def fine():
            ok.append(1)
        groups, tok = push_service.begin_deferred_pushes()
        try:
            await push_service.dispatch_or_defer([boom, fine])
            await push_service.dispatch_or_defer([fine])
        finally:
            push_service.end_deferred_pushes(tok)
        push_service.spawn_deferred_pushes(groups)
        await push_service.drain_background_pushes(5)
        assert ok == [1, 1]
    asyncio.run(body())


def test_drain_waits_for_in_flight_pushes_so_a_redeploy_does_not_drop_them():
    async def body():
        finished = []

        async def slow():
            await asyncio.sleep(0.2)
            finished.append(1)
        groups, tok = push_service.begin_deferred_pushes()
        try:
            await push_service.dispatch_or_defer([slow])
        finally:
            push_service.end_deferred_pushes(tok)
        push_service.spawn_deferred_pushes(groups)
        assert finished == []
        await push_service.drain_background_pushes(5)   # lifespan 종료 시 DB 풀을 닫기 전에 호출된다
        assert finished == [1]
        assert not push_service._background_tasks        # 완료된 태스크는 전역 set에서 빠진다(누수 없음)
    asyncio.run(body())


def test_concurrent_requests_do_not_see_each_others_collectors():
    async def body():
        async def request(name, sink):
            groups, tok = push_service.begin_deferred_pushes()
            try:
                await asyncio.sleep(0.01)
                await push_service.dispatch_or_defer([lambda: asyncio.sleep(0)])
                sink[name] = len(groups)
            finally:
                push_service.end_deferred_pushes(tok)
        sink = {}
        await asyncio.gather(*(request(i, sink) for i in range(20)))
        assert set(sink.values()) == {1}, "ContextVar가 요청 간에 섞이면 푸시가 엉뚱한 요청으로 샌다"
    asyncio.run(body())
