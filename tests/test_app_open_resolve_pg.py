"""대상자가 앱을 열면 보호자 경고가 이유와 상관없이 풀리는지, 풀면 안 되는 것은 남는지(2026-12-23).

실행 방법·안전장치는 tests/test_schedule_claim_pg.py와 같다(TEST_DATABASE_URL 없으면 건너뜀, 로컬만).
"""
import asyncio
import os
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from fastapi import HTTPException

from services import push_service

pytestmark = pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="TEST_DATABASE_URL 미설정")

UTC = timezone.utc
SEOUL = ZoneInfo("Asia/Seoul")


class _World:
    """대상자 1명 + 구독 중인 보호자 1명. 나간 푸시 종류를 [sent]에 모은다."""

    def __init__(self, database, uid, pk, dev_id):
        self.pool, self.uid, self.pk, self.dev_id = database.get_pool(), uid, pk, dev_id
        self.sent = []

    async def alert(self, level, note=None):
        async with self.pool.acquire() as db:
            await db.execute(
                "INSERT INTO alerts (subject_user_id, alert_level, last_seen_at, note) VALUES ($1, $2, now(), $3)",
                self.uid, level, note)

    async def count(self, n):
        async with self.pool.acquire() as db:
            await db.execute("UPDATE devices SET suspicious_count = $2 WHERE id = $1", self.pk, n)

    async def levels(self):
        async with self.pool.acquire() as db:
            rows = await db.fetch(
                "SELECT alert_level FROM alerts WHERE subject_user_id = $1 AND status = 'active' ORDER BY id", self.uid)
        return [r["alert_level"] for r in rows]

    async def device(self):
        async with self.pool.acquire() as db:
            return await db.fetchrow("SELECT * FROM devices WHERE id = $1", self.pk)

    async def open_app(self):
        """실제 라우터를 부른다 — 트랜잭션·커밋 뒤 발송까지 포함."""
        from routers.device import app_opened
        async with self.pool.acquire() as db:
            return (await app_opened(user={"user_id": self.uid, "role": "subject"}, db=db))["resolved"]

    async def heartbeat(self, *, suspicious, steps=0):
        from services.heartbeat_service import process_heartbeat
        async with self.pool.acquire() as db:
            await process_heartbeat(db, self.uid, {
                "device_id": self.dev_id, "timestamp": datetime.now(UTC).isoformat(), "steps_delta": steps,
                "suspicious": suspicious, "battery_level": 80, "manual": False,
                "scheduled_key": f"{datetime.now(SEOUL).date()}_18:00",
            })

    async def miss(self):
        """예약시각 +2시간까지 안부가 오지 않았다."""
        from services.scheduler import _process_missed_heartbeat
        async with self.pool.acquire() as db:
            row = await db.fetchrow(
                "SELECT id AS dev_pk, user_id, platform, fcm_token, last_seen, battery_level FROM devices WHERE id = $1", self.pk)
            midnight = datetime.now(SEOUL).replace(hour=0, minute=0, second=0, microsecond=0)
            await _process_missed_heartbeat(db, {**dict(row), "local_midnight": midnight})

    async def pushes(self):
        await push_service.drain_background_pushes(5)
        return self.sent


def scenario(body):
    from tests.test_schedule_claim_pg import add_device, run

    async def _main(database):
        yesterday = datetime.now(UTC) - timedelta(days=1)
        async with database.get_pool().acquire() as db:
            uid, pk = await add_device(db, platform="android", token=None, last_seen=yesterday)
            dev_id = await db.fetchval("SELECT device_id FROM devices WHERE id = $1", pk)
            g = await db.fetchval("INSERT INTO users (role, device_token) VALUES ('guardian','gx') RETURNING id")
            await db.execute("INSERT INTO devices (user_id, device_id, platform, fcm_token) VALUES ($1,'gxd','ios','GT')", g)
            await db.execute(
                "INSERT INTO subscriptions (user_id, plan, expires_at) VALUES ($1,'free_trial', now()+interval '9 days')", g)
            await db.execute("INSERT INTO guardians (subject_user_id, guardian_user_id) VALUES ($1,$2)", uid, g)
        w = _World(database, uid, pk, dev_id)

        async def fake(token, title, body, data=None, **kw):
            w.sent.append((data or {}).get("type"))
            return True

        original, push_service.send_push = push_service.send_push, fake
        try:
            await body(w)
        finally:
            push_service.send_push = original
    run(_main)


@pytest.mark.parametrize("levels", [["caution"], ["warning"], ["urgent"], ["caution", "warning"], ["caution", "info"]])
def test_opening_the_app_clears_every_alert_with_one_push(levels):
    async def body(w):
        for level in levels:
            await w.alert(level)
        await w.count(2)
        before = await w.device()
        assert await w.open_app() is True
        assert await w.levels() == []
        assert await w.pushes() == ["alert_resolved"]
        after = await w.device()
        assert after["suspicious_count"] == 0
        assert after["last_seen"] == before["last_seen"], "안부 보고가 아니다"
        # 다시 열어도 또 보내지 않는다
        assert await w.open_app() is False
        assert await w.pushes() == ["alert_resolved"]
    scenario(body)


def test_simultaneous_opens_send_one_push():
    async def body(w):
        await w.alert("caution")
        await w.alert("warning")
        results = await asyncio.gather(*(w.open_app() for _ in range(6)))
        assert sorted(results) == [False] * 5 + [True]
        assert await w.pushes() == ["alert_resolved"]
    scenario(body)


@pytest.mark.parametrize("others", [[], ["caution"], ["warning", "info"]])
def test_an_open_help_request_blocks_everything(others):
    """긴급 요청이 떠 있으면 다른 경고도 풀지 않고 "정상"을 보내지 않는다."""
    async def body(w):
        for level in others:
            await w.alert(level)
        await w.alert("urgent", note="emergency_request")
        await w.count(2)
        assert await w.open_app() is False
        assert await w.levels() == [*others, "urgent"]
        assert (await w.device())["suspicious_count"] == 2
        assert await w.pushes() == []
    scenario(body)


def test_battery_notice_alone_is_left_as_is():
    async def body(w):
        await w.alert("info")
        assert await w.open_app() is False
        assert await w.levels() == ["info"]
        assert await w.pushes() == []
    scenario(body)


def test_missed_alert_still_fires_after_opening_the_app():
    """앱을 연 것은 오늘 안부가 아니다 — 그 뒤 안부가 안 오면 주의부터 다시 뜬다."""
    async def body(w):
        await w.alert("warning")
        await w.open_app()
        await w.miss()
        assert await w.levels() == ["caution"]
        assert await w.pushes() == ["alert_resolved", "alert_caution"]
    scenario(body)


def test_todays_report_without_activity_starts_over_from_caution():
    async def body(w):
        await w.alert("warning")
        await w.count(2)
        await w.open_app()
        await w.heartbeat(suspicious=True)
        assert await w.levels() == ["caution"]
        assert (await w.device())["suspicious_count"] == 1
    scenario(body)


def test_todays_normal_report_goes_out_as_usual_after_opening_the_app():
    async def body(w):
        await w.alert("caution")
        await w.open_app()
        before = (await w.device())["last_seen"]
        await w.heartbeat(suspicious=False, steps=1200)
        assert await w.pushes() == ["alert_resolved", "auto_report"]
        assert (await w.device())["last_seen"] > before
    scenario(body)


def test_opening_after_a_report_without_activity_clears_it():
    """이번 사건 그대로: 어제·오늘 "활동 기록 없음"으로 경고가 뜬 뒤 앱을 열었다."""
    async def body(w):
        await w.alert("caution")
        await w.count(1)
        await w.heartbeat(suspicious=True)
        assert "warning" in await w.levels()
        assert await w.open_app() is True
        assert await w.levels() == []
        assert (await w.pushes())[-1] == "alert_resolved"
    scenario(body)


def test_guardian_without_a_safety_code_is_refused():
    from tests.test_schedule_claim_pg import add_device, run

    async def body(database):
        from middleware.auth import require_subject_feature
        async with database.get_pool().acquire() as db:
            pure, _ = await add_device(db, invite=False, role="guardian")
            both, _ = await add_device(db, role="guardian")
            with pytest.raises(HTTPException) as e:
                await require_subject_feature(user={"user_id": pure, "role": "guardian"}, db=db)
            assert e.value.status_code == 403
            assert await require_subject_feature(user={"user_id": both, "role": "guardian"}, db=db)
    run(body)
