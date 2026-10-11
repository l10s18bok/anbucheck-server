""""정상 복귀" 푸시 본문에 걸음수를 싣는 규칙.

경고가 해소되는 날은 auto_report를 생략하므로(같은 초 중복 방지) 그날 걸음수가 담길 푸시가
사라진다. 몇 시간 늦었을 뿐인 **같은 날 정시 전송**이면 "정상 복귀" 푸시 본문을 걸음수 문장으로
바꾼다 — 제목은 "✅ 정상 복귀"로 고정이라 복귀 사실은 그대로 전달된다.

앞부분은 DB 없이, 뒷부분은 실제 Postgres(TEST_DATABASE_URL)로 heartbeat 전 구간을 검증한다.
"""
import asyncio
import os
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from i18n.messages import get_message
from services import push_service

UTC = timezone.utc
HAS_PG = bool(os.environ.get("TEST_DATABASE_URL"))


class _Capture:
    """send_push를 가로채 (type, title, body)를 기록한다."""

    def __init__(self):
        self.calls = []
        self._orig = None

    async def _fake(self, fcm_token, title, body, data=None, **kw):
        self.calls.append({"type": (data or {}).get("type"), "title": title, "body": body, "token": fcm_token})
        return True

    def __enter__(self):
        self._orig = push_service.send_push
        push_service.send_push = self._fake
        return self

    def __exit__(self, *a):
        push_service.send_push = self._orig


# ───────────────────────── 본문 선택 (DB 불필요) ─────────────────────────

def test_resolved_push_body_becomes_the_steps_sentence_when_steps_are_known():
    async def body():
        with _Capture() as cap:
            await push_service.push_resolved("tok", 1, steps=8390)
        c = cap.calls[0]
        assert c["title"] == "✅ 정상 복귀", "제목은 고정 — 복귀 사실은 제목이 말한다"
        assert c["body"] == "오늘 8,390보를 걸으셨습니다."
        assert "정상적으로 확인" not in c["body"]
    asyncio.run(body())


@pytest.mark.parametrize("steps", [None, 0])
def test_zero_or_missing_steps_fall_back_to_the_standard_sentence(steps):
    """0보·권한 거부(None)를 안심 문구로 내보내면 거짓 안심이다(auto_report와 같은 가드)."""
    async def body():
        with _Capture() as cap:
            await push_service.push_resolved("tok", 1, steps=steps)
        assert cap.calls[0]["body"] == get_message("ko_KR", "push_resolved_body")
    asyncio.run(body())


def test_alias_prefix_and_locale_are_preserved():
    async def body():
        with _Capture() as cap:
            await push_service.push_resolved("tok", 1, locale="en_US", alias="삼촌", steps=1200)
        c = cap.calls[0]
        assert c["title"] == "✅ Back to normal"
        assert c["body"] == "삼촌 · They walked 1,200 steps today."
    asyncio.run(body())


def test_default_call_without_steps_is_byte_identical_to_before():
    """다른 호출부(steps를 모르는 경로)의 동작이 한 글자도 바뀌지 않는다."""
    async def body():
        with _Capture() as cap:
            await push_service.push_resolved("tok", 1, alias="삼촌")
        assert cap.calls[0]["body"] == "삼촌 · " + get_message("ko_KR", "push_resolved_body")
    asyncio.run(body())


# ───────────────────── heartbeat 전 구간 (실제 Postgres) ─────────────────────

pg = pytest.mark.skipif(not HAS_PG, reason="TEST_DATABASE_URL 미설정")


async def _scenario(database, *, key_fn, steps, manual=False, suspicious=False):
    """활성 '주의' 경고가 있는 대상자 + 보호자 1명에게 heartbeat를 보내고 나간 푸시를 돌려준다."""
    from tests.test_schedule_claim_pg import add_device
    from services.heartbeat_service import process_heartbeat

    async with database.get_pool().acquire() as db:
        uid, _ = await add_device(db, platform="android", token=None)
        dev_id = await db.fetchval("SELECT device_id FROM devices WHERE user_id=$1", uid)
        g = await db.fetchval("INSERT INTO users (role, device_token) VALUES ('guardian','gx') RETURNING id")
        await db.execute("INSERT INTO devices (user_id, device_id, platform, fcm_token) VALUES ($1,'gxd','android','GTOKEN')", g)
        await db.execute("INSERT INTO subscriptions (user_id, plan, expires_at) VALUES ($1,'free_trial', now()+interval '9 days')", g)
        await db.execute("INSERT INTO guardians (subject_user_id, guardian_user_id) VALUES ($1,$2)", uid, g)
        await db.execute(
            "INSERT INTO alerts (subject_user_id, alert_level, status, last_seen_at) VALUES ($1,'caution','active', now())", uid)

        today = datetime.now(ZoneInfo("Asia/Seoul")).date()
        payload = {
            "device_id": dev_id, "timestamp": datetime.now(UTC).isoformat(), "steps_delta": steps,
            "suspicious": suspicious, "battery_level": 80, "manual": manual,
            "scheduled_key": key_fn(today),
        }
        with _Capture() as cap:
            groups, tok = push_service.begin_deferred_pushes()
            try:
                await process_heartbeat(db, uid, payload)
            finally:
                push_service.end_deferred_pushes(tok)
            push_service.spawn_deferred_pushes(groups)
            await push_service.drain_background_pushes(5)
    return cap.calls


def _resolved(calls):
    r = [c for c in calls if c["type"] == "alert_resolved"]
    assert len(r) == 1, f"정상 복귀 푸시가 {len(r)}건 — {[c['type'] for c in calls]}"
    return r[0]


@pg
def test_same_day_late_regular_heartbeat_carries_steps_in_the_resolved_push():
    """이번 사건 그대로: 20:00 예약, +2h 경고 뒤 22:26 도착 → '정상 복귀' + 걸음수."""
    from tests.test_schedule_claim_pg import run

    async def body(database):
        calls = await _scenario(database, key_fn=lambda d: f"{d}_20:00", steps=8390)
        assert _resolved(calls)["body"] == "오늘 8,390보를 걸으셨습니다."
        # 같은 초 중복 방지로 auto_report는 계속 생략된다(걸음수는 위 푸시가 대신 전달)
        assert not [c for c in calls if c["type"] == "auto_report"]
    run(body)


@pg
def test_zero_steps_regular_heartbeat_keeps_the_standard_resolved_sentence():
    from tests.test_schedule_claim_pg import run

    async def body(database):
        calls = await _scenario(database, key_fn=lambda d: f"{d}_20:00", steps=0)
        assert _resolved(calls)["body"] == get_message("ko_KR", "push_resolved_body")
    run(body)


@pg
def test_recovery_heartbeat_never_carries_steps():
    from tests.test_schedule_claim_pg import run

    async def body(database):
        # 회복 전송은 걸음수를 싣지 않는다. 설령 값이 있어도 오늘 정시 전송이 아니므로 싣지 않는다.
        calls = await _scenario(database, key_fn=lambda d: f"recovery_{d}", steps=5000)
        assert _resolved(calls)["body"] == get_message("ko_KR", "push_resolved_body")
    run(body)


@pg
def test_yesterdays_backfill_never_shows_its_steps_as_todays():
    """어제 걸음수가 오늘 수치처럼 보이면 오정보다."""
    from tests.test_schedule_claim_pg import run

    async def body(database):
        calls = await _scenario(
            database, key_fn=lambda d: f"{d - timedelta(days=1)}_20:00", steps=7000)
        assert _resolved(calls)["body"] == get_message("ko_KR", "push_resolved_body")
    run(body)


@pg
def test_manual_report_keeps_its_own_push_and_a_standard_resolved_push():
    from tests.test_schedule_claim_pg import run

    async def body(database):
        calls = await _scenario(database, key_fn=lambda d: None, steps=3000, manual=True)
        assert _resolved(calls)["body"] == get_message("ko_KR", "push_resolved_body")
        assert [c for c in calls if c["type"] == "manual_report"], "수동 안부 확인 푸시는 그대로 나간다"
    run(body)
