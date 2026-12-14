"""안부가 끊긴 동안 보호자 알림이 조용히 멈추지 않는지 — 여러 날을 이어서 돌려 본다(2026-12-14).

  ① 긴급 알림은 횟수 제한 없이 매일 간다(예전엔 8일째까지만).
  ② 마지막 안부의 배터리가 20% 미만이어도 둘째 날부터 주의 → 경고 → 긴급으로 오른다(예전엔 정보 알림에서 끝).

실행 방법·안전장치는 tests/test_schedule_claim_pg.py와 같다(TEST_DATABASE_URL 없으면 건너뜀, 로컬만).
"""
import os
from datetime import timedelta

import pytest

from services import push_service

pytestmark = pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="TEST_DATABASE_URL 미설정")

_PUSHES = {
    "push_battery_dead": "battery_dead", "push_caution": "caution", "push_warning": "warning",
    "push_urgent": "urgent", "push_urgent_secondary": "urgent",
}


async def _days(database, n, *, battery, expires="300 days", low_info=False, clear_on=None, expire_on=None):
    """n일 연속 안부가 없을 때 날마다 보호자에게 나간 (종류, 일수) 목록. 첫 원소가 첫 미수신일."""
    from services.alert_service import clear_all_alerts
    from services.schedule_claim import SLOT_MISSED_CHECK
    from services.scheduler import _process_missed_heartbeat
    from tests.test_schedule_claim_pg import NOW, add_device, claim

    sent, out = [], []
    originals = {name: getattr(push_service, name) for name in _PUSHES}

    def fake(kind):
        async def _push(token, user_id, *args, **kw):
            sent.append((kind, kw.get("days")))
            return True
        return _push

    for name, kind in _PUSHES.items():
        setattr(push_service, name, fake(kind))
    try:
        async with database.get_pool().acquire() as db:
            # 어제 저녁에 마지막 안부 → 오늘이 첫 미수신일
            uid, pk = await add_device(db, platform="android", token=None, last_seen=NOW - timedelta(days=1))
            await db.execute("UPDATE devices SET battery_level = $2 WHERE id = $1", pk, battery)
            g = await db.fetchval("INSERT INTO users (role, device_token) VALUES ('guardian','gc') RETURNING id")
            await db.execute("INSERT INTO devices (user_id, device_id, platform, fcm_token) VALUES ($1,'gcd','android','gt')", g)
            await db.execute(
                f"INSERT INTO subscriptions (user_id, plan, expires_at) VALUES ($1,'free_trial', now()+interval '{expires}')", g)
            await db.execute("INSERT INTO guardians (subject_user_id, guardian_user_id) VALUES ($1,$2)", uid, g)
            if low_info:  # 마지막 안부가 배터리 부족 알림을 이미 만들어 둔 상태(process_heartbeat)
                await db.execute(
                    "INSERT INTO alerts (subject_user_id, alert_level, status, last_seen_at) VALUES ($1,'info','active',now())", uid)
            for i in range(n):
                if clear_on == i + 1:
                    await clear_all_alerts(db, uid, g)
                if expire_on == i + 1:
                    await db.execute("UPDATE subscriptions SET expires_at = now() - interval '1 day' WHERE user_id = $1", g)
                t = NOW + timedelta(days=i, minutes=120)
                rows = await claim(db, slot=SLOT_MISSED_CHECK, offset=120, now=t, window=60)
                assert len(rows) == 1, f"{i + 1}일째 선점 실패"
                sent.clear()
                await _process_missed_heartbeat(db, dict(rows[0]))
                assert len(sent) <= 1, f"{i + 1}일째에 두 번 이상 나갔다: {sent}"
                out.append(sent[0] if sent else None)
    finally:
        for name, fn in originals.items():
            setattr(push_service, name, fn)
    return out


def _kinds(days):
    return [d[0] if d else None for d in days]


def test_urgent_push_never_stops_while_subscribed():
    from tests.test_schedule_claim_pg import run

    async def body(database):
        days = await _days(database, 40, battery=80)
        assert _kinds(days) == ["caution", "warning"] + ["urgent"] * 38
        assert [d[1] for d in days[2:]] == list(range(3, 41)), "본문의 일수가 실제와 같아야 한다"
    run(body)


def test_pushes_stop_when_subscription_ends():
    from tests.test_schedule_claim_pg import run

    async def body(database):
        days = await _days(database, 14, battery=80, expire_on=12)
        assert days[10] == ("urgent", 11) and days[11:] == [None] * 3
    run(body)


@pytest.mark.parametrize("low_info", [False, True])
def test_low_battery_is_told_first_then_escalates(low_info):
    from tests.test_schedule_claim_pg import run

    async def body(database):
        days = await _days(database, 12, battery=12, low_info=low_info)
        assert _kinds(days) == ["battery_dead", "caution", "warning"] + ["urgent"] * 9
        assert [d[1] for d in days[3:]] == list(range(4, 13)), "방전을 알린 첫날도 일수에 넣는다"
    run(body)


def test_guardian_clear_restarts_from_caution_even_with_low_battery():
    """보호자가 확인 완료를 누르면 다음 미수신은 주의부터 — 방전 알림을 되풀이하지 않는다."""
    from tests.test_schedule_claim_pg import run

    async def body(database):
        assert _kinds(await _days(database, 8, battery=12, clear_on=6))[5:] == ["caution", "warning", "urgent"]
    run(body)


def test_battery_boundary_20_percent_goes_straight_to_the_ladder():
    from tests.test_schedule_claim_pg import run

    async def body(database):
        assert _kinds(await _days(database, 3, battery=20)) == ["caution", "warning", "urgent"]
    run(body)
