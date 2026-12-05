"""Android FCM v2 Phase C — 발송 대상과 앱 신호(`android_v2_active`)의 일치, 기기별 자동 제외(③)의 **실제 Postgres** 테스트.

실행 방법·안전장치는 tests/test_schedule_claim_pg.py와 같다(TEST_DATABASE_URL 없으면 건너뜀, 로컬만).
"""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from tests.test_schedule_claim_pg import NOW, UTC, TEST_URL, _payload, add_device, claim, run

pytestmark = pytest.mark.skipif(not TEST_URL, reason="TEST_DATABASE_URL 미설정")

SEOUL = ZoneInfo("Asia/Seoul")


async def _dev_id(db, uid):
    return await db.fetchval("SELECT device_id FROM devices WHERE user_id=$1", uid)


async def _v2_claim(db, now=None):
    """운영 잡과 같은 오프셋(+10분)·창(20분)으로 선점한다. 기본 now = 예약시각(18:00 KST = NOW) + 10분."""
    from services.schedule_claim import OFFSET_ANDROID_V2_TRIGGER
    from services.scheduler import ANDROID_V2_TRIGGER_WINDOW_MIN
    return await claim(db, slot="android_v2_trigger_slot", platform="android",
                       offset=OFFSET_ANDROID_V2_TRIGGER, window=ANDROID_V2_TRIGGER_WINDOW_MIN,
                       now=now or NOW + timedelta(minutes=OFFSET_ANDROID_V2_TRIGGER),
                       need_fcm_token=True, android_v2_targets=True)


def _set_flags(monkeypatch, *, enabled=True, all_devices=False):
    import services.android_v2 as v2
    import services.scheduler as sch
    monkeypatch.setattr(sch, "ENABLE_ANDROID_V2_TRIGGER", enabled)
    monkeypatch.setattr(v2, "ANDROID_V2_ALL_DEVICES", all_devices)


@pytest.mark.parametrize("all_devices", [False, True])
def test_send_targets_and_app_signal_are_the_same_set(monkeypatch, all_devices):
    """v2 잡이 고르는 기기 == 응답의 android_v2_active=true인 기기(진단 값이 실제 발송과 같아야 한다)."""
    _set_flags(monkeypatch, all_devices=all_devices)

    async def body(database):
        from services.android_v2 import is_active_for
        async with database.get_pool().acquire() as db:
            test_uid, test_pk = await add_device(db, platform="android", push_hb=True)
            sup_uid, sup_pk = await add_device(db, platform="android", push_hb=True)      # v2 지원, 시험 아님
            old_uid, old_pk = await add_device(db, platform="android", push_hb=False)     # 구버전
            exc_uid, exc_pk = await add_device(db, platform="android", push_hb=True)      # 시험 + 자동 제외
            grd_uid, grd_pk = await add_device(db, platform="android", invite=False, role="guardian")
            ios_uid, ios_pk = await add_device(db, platform="ios", push_hb=True)
            await db.execute("UPDATE devices SET android_v2_test = true WHERE id = ANY($1::int[])",
                             [test_pk, exc_pk, grd_pk, ios_pk])
            await db.execute("UPDATE devices SET android_v2_excluded = true WHERE id = $1", exc_pk)

            got = sorted(r["dev_pk"] for r in await _v2_claim(db))
            expected = sorted([test_pk, sup_pk] if all_devices else [test_pk])
            assert got == expected

            active = {}
            for uid, pk in [(test_uid, test_pk), (sup_uid, sup_pk), (old_uid, old_pk),
                            (exc_uid, exc_pk), (grd_uid, grd_pk), (ios_uid, ios_pk)]:
                active[pk] = await is_active_for(db, uid, await _dev_id(db, uid))
            assert sorted(pk for pk, a in active.items() if a) == expected
    run(body)


def test_v2_is_a_rescue_from_plus_10_to_plus_30_minutes(monkeypatch):
    """v2는 예약시각 +10분부터 +30분 전까지, **그때까지 안부가 없는 기기에만** 간다(2026-11-30 결정).

    알람·워커가 정각에 보낸 기기는 선점 조건(last_seen)에서 빠진다 — v2 발송량이 "못 보낸 기기"로 줄어드는 근거.
    """
    _set_flags(monkeypatch)

    async def body(database):
        async with database.get_pool().acquire() as db:
            _, waiting = await add_device(db, platform="android", push_hb=True)
            _, sent = await add_device(db, platform="android", push_hb=True,
                                       last_seen=NOW + timedelta(minutes=2))  # 정각 알람이 18:02에 보냄
            _, late = await add_device(db, platform="android", push_hb=True)
            await db.execute("UPDATE devices SET android_v2_test = true WHERE id = ANY($1::int[])",
                             [waiting, sent, late])

            assert await _v2_claim(db, now=NOW) == []                          # 정각: 아직 아니다
            assert await _v2_claim(db, now=NOW + timedelta(minutes=9, seconds=59)) == []
            got = [r["dev_pk"] for r in await _v2_claim(db, now=NOW + timedelta(minutes=10))]
            assert sorted(got) == sorted([waiting, late])                      # 보낸 기기는 빠진다
            assert await _v2_claim(db, now=NOW + timedelta(minutes=11)) == []  # 같은 슬롯은 한 번만

            await db.execute("UPDATE devices SET android_v2_trigger_slot = NULL WHERE id = $1", late)
            assert await _v2_claim(db, now=NOW + timedelta(minutes=30)) == []  # +30분이면 창이 닫혔다
            got = [r["dev_pk"] for r in await _v2_claim(db, now=NOW + timedelta(minutes=29, seconds=59))]
            assert got == [late]
    run(body)


def test_kill_switch_off_turns_every_app_signal_off(monkeypatch):
    _set_flags(monkeypatch, enabled=False)

    async def body(database):
        from services.android_v2 import is_active_for
        async with database.get_pool().acquire() as db:
            uid, pk = await add_device(db, platform="android")
            await db.execute("UPDATE devices SET android_v2_test = true WHERE id = $1", pk)
            assert await is_active_for(db, uid, await _dev_id(db, uid)) is False
    run(body)


async def _today_slot_heartbeat(database, uid, key_suffix, v2_received, *, slot_today=True, trigger="one-off"):
    """오늘 v2 슬롯을 표시하고(=오늘 v2를 보냈다) 당일 안부 1건을 처리한다."""
    from services.heartbeat_service import process_heartbeat
    async with database.get_pool().acquire() as db:
        dev = await _dev_id(db, uid)
        slot = datetime.now(UTC) - timedelta(minutes=1) if slot_today else datetime.now(UTC) - timedelta(days=2)
        await db.execute("UPDATE devices SET android_v2_trigger_slot = $2 WHERE user_id = $1", uid, slot)
        today = datetime.now(SEOUL).date().isoformat()
        p = _payload(f"{today}_{key_suffix}", steps=10)
        p.update(device_id=dev, trigger=trigger, v2_received=v2_received)
        return await process_heartbeat(db, uid, p)


async def _v2_state(database, uid):
    async with database.get_pool().acquire() as db:
        r = await db.fetchrow(
            "SELECT android_v2_miss_streak s, android_v2_excluded e FROM devices WHERE user_id=$1", uid)
        return r["s"], r["e"]


def test_three_missed_callbacks_exclude_the_device(monkeypatch):
    _set_flags(monkeypatch)

    async def body(database):
        from services.android_v2 import is_active_for
        async with database.get_pool().acquire() as db:
            uid, pk = await add_device(db, platform="android", token=None)
            await db.execute("UPDATE devices SET android_v2_test = true, fcm_token = 'tok-x' WHERE id = $1", pk)
        for i, suffix in enumerate(["10:00", "10:01", "10:02"], start=1):
            await _today_slot_heartbeat(database, uid, suffix, v2_received=False)
            s, e = await _v2_state(database, uid)
            assert s == i
            assert e is (i >= 3)
        async with database.get_pool().acquire() as db:
            assert await is_active_for(db, uid, await _dev_id(db, uid)) is False
            assert await _v2_claim(db) == []
    run(body)


def test_callback_seen_resets_and_unknown_or_early_reports_do_not_count(monkeypatch):
    _set_flags(monkeypatch)

    async def body(database):
        async with database.get_pool().acquire() as db:
            uid, pk = await add_device(db, platform="android", token=None)
            await db.execute("UPDATE devices SET android_v2_test = true, fcm_token = 'tok-y' WHERE id = $1", pk)
        await _today_slot_heartbeat(database, uid, "10:00", v2_received=False)
        await _today_slot_heartbeat(database, uid, "10:01", v2_received=False)
        assert await _v2_state(database, uid) == (2, False)
        # 구버전(필드 없음)은 판정하지 않는다 — 설치된 1.3.8+73 시험폰이 이 경우다
        await _today_slot_heartbeat(database, uid, "10:02", v2_received=None, trigger=None)
        assert await _v2_state(database, uid) == (2, False)
        # 오늘 v2를 보내기 전에 온 안부는 세지 않는다
        await _today_slot_heartbeat(database, uid, "10:03", v2_received=False, slot_today=False)
        assert await _v2_state(database, uid) == (2, False)
        # 콜백이 불렸으면(전송은 워커가 했어도) 0으로
        await _today_slot_heartbeat(database, uid, "10:04", v2_received=True, trigger="one-off")
        assert await _v2_state(database, uid) == (0, False)
        # 같은 키 중복(재전송)은 다시 세지 않는다
        await _today_slot_heartbeat(database, uid, "10:05", v2_received=False)
        await _today_slot_heartbeat(database, uid, "10:05", v2_received=False)
        assert await _v2_state(database, uid) == (1, False)
    run(body)


def test_trigger_and_diag_are_stored_and_bad_types_are_dropped(monkeypatch):
    _set_flags(monkeypatch)

    async def body(database):
        from services.heartbeat_service import process_heartbeat
        async with database.get_pool().acquire() as db:
            uid, _ = await add_device(db, platform="android", token=None)
            dev = await _dev_id(db, uid)
            today = datetime.now(SEOUL).date().isoformat()
            p = _payload(f"{today}_18:00"); p.update(device_id=dev, trigger="fcm_v2", v2_received=True,
                                                    diag={"bg_restricted": True, "bucket": 40, "x": [1]})
            await process_heartbeat(db, uid, p)
            p = _payload(f"{today}_18:01"); p.update(device_id=dev, trigger=123, v2_received="yes", diag="nope")
            await process_heartbeat(db, uid, p)
            rows = await db.fetch(
                "SELECT trigger, diag FROM heartbeat_logs WHERE device_id=$1 ORDER BY id", dev)
            import json
            assert rows[0]["trigger"] == "fcm_v2"
            assert json.loads(rows[0]["diag"]) == {"bg_restricted": True, "bucket": 40}
            assert rows[1]["trigger"] is None and rows[1]["diag"] is None
    run(body)


def test_new_fcm_token_lifts_the_exclusion_but_same_token_does_not(monkeypatch):
    _set_flags(monkeypatch)

    async def body(database):
        from models.device import FcmTokenIn
        from routers.device import update_fcm_token
        async with database.get_pool().acquire() as db:
            uid, pk = await add_device(db, platform="android")
            tok = await db.fetchval("SELECT fcm_token FROM devices WHERE id=$1", pk)
            await db.execute(
                "UPDATE devices SET android_v2_excluded = true, android_v2_miss_streak = 3 WHERE id=$1", pk)
            await update_fcm_token(FcmTokenIn(fcm_token=tok, supports_push_heartbeat=True), {"user_id": uid}, db)
            r = await db.fetchrow("SELECT android_v2_excluded e, android_v2_miss_streak s FROM devices WHERE id=$1", pk)
            assert (r["e"], r["s"]) == (True, 3)
            await update_fcm_token(FcmTokenIn(fcm_token="new-token", supports_push_heartbeat=True), {"user_id": uid}, db)
            r = await db.fetchrow("SELECT android_v2_excluded e, android_v2_miss_streak s, fcm_token t FROM devices WHERE id=$1", pk)
            assert (r["e"], r["s"], r["t"]) == (False, 0, "new-token")
    run(body)


def test_v2_capable_heartbeat_turns_on_support_without_opening_the_app(monkeypatch):
    """업데이트 후 앱을 열지 않은 대상자도 안부 한 번으로 v2 대상이 된다(전체 확대 스위치 켜진 경우)."""
    _set_flags(monkeypatch, all_devices=True)

    async def body(database):
        from models.heartbeat import HeartbeatIn
        from routers.heartbeat import heartbeat
        from services.android_v2 import is_active_for
        async with database.get_pool().acquire() as db:
            uid, pk = await add_device(db, platform="android", push_hb=False)
            ios_uid, ios_pk = await add_device(db, platform="ios", push_hb=False)
            dev = await _dev_id(db, uid)
            today = datetime.now(SEOUL).date().isoformat()
            # 구버전 payload — 바뀌지 않는다
            p = _payload(f"{today}_18:00"); p["device_id"] = dev
            out = await heartbeat(HeartbeatIn(**p), {"user_id": uid}, db)
            assert out.android_v2_active is None  # 2026-12-05부터 계산하지 않는다
            assert await db.fetchval("SELECT supports_push_heartbeat FROM devices WHERE id=$1", pk) is False
            assert await is_active_for(db, uid, dev) is False
            # 새 앱 payload — 켜지고, 곧바로 v2 대상
            p = _payload(f"{today}_18:01"); p.update(device_id=dev, v2_capable=True)
            out = await heartbeat(HeartbeatIn(**p), {"user_id": uid}, db)
            assert await db.fetchval("SELECT supports_push_heartbeat FROM devices WHERE id=$1", pk) is True
            assert out.android_v2_active is None
            assert await is_active_for(db, uid, dev) is True
            # iOS는 이 경로로 켜지 않는다(iOS 플래그는 확장 보유 여부 — fcm-token이 관리)
            ios_dev = await _dev_id(db, ios_uid)
            p = _payload(f"{today}_18:00"); p.update(device_id=ios_dev, v2_capable=True)
            await heartbeat(HeartbeatIn(**p), {"user_id": ios_uid}, db)
            assert await db.fetchval("SELECT supports_push_heartbeat FROM devices WHERE id=$1", ios_pk) is False
    run(body)
