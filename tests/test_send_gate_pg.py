"""구독이 끝나 안부 보내기가 멈추는 경우 — 실제 Postgres(services/send_gate, 최종보고 §1-9·§7).

실행 방법은 tests/test_schedule_claim_pg.py와 같다.
"""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

import config  # noqa: F401
from i18n.messages import MESSAGES
from services import send_gate
from tests.test_schedule_claim_pg import add_device, pytestmark, run  # noqa: F401
from tests.test_self_care_pg import call, env  # noqa: F401

UTC = timezone.utc
KO = MESSAGES["ko_KR"]


async def person(db, *, plan="free_trial", days=90, invite=True, role="guardian", **device):
    """사용자 1명(구독 포함) → user_id. days가 음수면 이미 끝난 구독."""
    uid, _ = await add_device(db, role=role, invite=invite, **device)
    if role == "guardian" and plan is not None:
        await db.execute(
            """INSERT INTO subscriptions (user_id, plan, expires_at)
               VALUES ($1, $2, NOW() + make_interval(days => $3))""", uid, plan, days)
    return uid


async def watch(db, guardian, subject):
    await db.execute(
        "INSERT INTO guardians (guardian_user_id, subject_user_id) VALUES ($1, $2)", guardian, subject)


@pytest.fixture
def sent(monkeypatch):
    """보낸 푸시를 모은다 — (토큰, 본문, type, send_paused)."""
    box = []

    async def fake(token, title, body, data=None, **kw):
        box.append((token, body, (data or {}).get("type"), (data or {}).get("send_paused")))
        return True
    monkeypatch.setattr("services.push_service.send_push", fake)
    return box


# ─────────────────────────── 멈춤 조건 ───────────────────────────

def test_blocked_only_when_nobody_pays():
    async def body(database):
        async with database.get_pool().acquire() as db:
            alone = await person(db, plan="expired", days=-1)
            covered = await person(db, plan="expired", days=-1)
            await watch(db, await person(db, plan="yearly", days=300, invite=False), covered)
            covered_by_expired = await person(db, plan="expired", days=-1)
            await watch(db, await person(db, plan="expired", days=-5, invite=False), covered_by_expired)
            own_active = await person(db, plan="free_trial", days=10)
            trial_passed = await person(db, plan="free_trial", days=-1)  # 아직 expired로 안 바뀐 체험
            no_code = await person(db, plan="expired", days=-1, invite=False)
            old_subject = await person(db, role="subject", plan=None)
            blocked = await send_gate.blocked_user_ids(
                db, [alone, covered, covered_by_expired, own_active, trial_passed, no_code, old_subject])
            assert blocked == {alone, covered_by_expired, trial_passed}
            assert await send_gate.is_blocked(db, alone)
            assert not await send_gate.is_blocked(db, old_subject)
    run(body)


def test_heartbeat_is_kept_and_answer_says_blocked():
    """멈춘 사람의 안부도 받아 기록하고(last_seen), 응답에 blocked를 싣는다 — 다시 보낸 요청에도."""
    async def body(database):
        async with database.get_pool().acquire() as db:
            uid = await person(db, plan="expired", days=-1)
            token = await db.fetchval("SELECT device_token FROM users WHERE id = $1", uid)
            device_id = await db.fetchval("SELECT device_id FROM devices WHERE user_id = $1", uid)
            ok = await person(db, plan="yearly", days=100)
            ok_token = await db.fetchval("SELECT device_token FROM users WHERE id = $1", ok)
            ok_device = await db.fetchval("SELECT device_id FROM devices WHERE user_id = $1", ok)
        key = datetime.now(ZoneInfo("Asia/Seoul")).strftime("%Y-%m-%d") + "_18:00"
        beat = {"device_id": device_id, "timestamp": datetime.now(UTC).isoformat(),
                "suspicious": False, "scheduled_key": key}
        status, first = await call("POST", "/api/v1/heartbeat", token, beat)
        assert status == 200 and first["blocked"] is True
        status, again = await call("POST", "/api/v1/heartbeat", token, beat)  # 같은 키 — 중복 처리 경로
        assert status == 200 and again["blocked"] is True
        status, normal = await call("POST", "/api/v1/heartbeat", ok_token, {**beat, "device_id": ok_device})
        assert status == 200 and normal["blocked"] is False
        async with database.get_pool().acquire() as db:
            assert await db.fetchval("SELECT count(*) FROM heartbeat_logs WHERE device_id = $1", device_id) == 1
            assert await db.fetchval("SELECT last_seen FROM devices WHERE user_id = $1", uid) > datetime.now(UTC) - timedelta(minutes=1)
            # 기기마다 멈춤 응답을 받았다고 적는다(정시·v2를 끊는 기준) — 풀린 사람은 false
            assert await db.fetchval("SELECT send_blocked_ack FROM devices WHERE user_id = $1", uid) is True
            assert await db.fetchval("SELECT send_blocked_ack FROM devices WHERE user_id = $1", ok) is False
            await db.execute("UPDATE subscriptions SET plan = 'yearly', expires_at = NOW() + interval '9 days' WHERE user_id = $1", uid)
        status, back = await call("POST", "/api/v1/heartbeat", token, {**beat, "scheduled_key": key + "x"})
        assert status == 200 and back["blocked"] is False
        async with database.get_pool().acquire() as db:
            assert await db.fetchval("SELECT send_blocked_ack FROM devices WHERE user_id = $1", uid) is False
    run(body)


# ─────────────────────────── 미전송 안내 ───────────────────────────

def test_missed_check_skips_own_reminder_when_blocked(monkeypatch):
    from services import scheduler
    pushed = []

    async def fake(token, locale="ko_KR"):
        pushed.append(token)
        return True
    monkeypatch.setattr("services.push_service.push_subject_safety_net", fake)

    async def body(database):
        async with database.get_pool().acquire() as db:
            stopped = await person(db, plan="expired", days=-1, platform="android")
            going = await person(db, plan="yearly", days=100, platform="android")
            for uid in (stopped, going):
                row = await db.fetchrow(
                    """SELECT d.user_id, d.platform, d.fcm_token, d.locale, d.battery_level, d.last_seen
                         FROM devices d WHERE d.user_id = $1""", uid)
                await scheduler._process_missed_heartbeat(db, dict(row))
            tokens = {await db.fetchval("SELECT fcm_token FROM devices WHERE user_id = $1", u) for u in (stopped, going)}
        assert len(pushed) == 1 and pushed[0] in tokens
        assert pushed[0] == await _token(database, going)
    run(body)


async def _token(database, uid):
    async with database.get_pool().acquire() as db:
        return await db.fetchval("SELECT fcm_token FROM devices WHERE user_id = $1", uid)


def test_early_safety_net_skips_blocked(monkeypatch):
    from services import scheduler
    pushed = []

    async def fake(token, locale="ko_KR"):
        pushed.append(token)
        return True
    monkeypatch.setattr("services.push_service.push_subject_safety_net", fake)
    now = datetime.now(UTC)
    due = now - timedelta(minutes=65)  # +60분 창 안
    yesterday = now - timedelta(days=2)

    async def body(database):
        async with database.get_pool().acquire() as db:
            kw = dict(platform="android", tz="UTC", hour=due.hour, minute=due.minute, last_seen=yesterday)
            stopped = await person(db, plan="expired", days=-1, **kw)
            going = await person(db, plan="yearly", days=100, **kw)
        await scheduler.job_early_safety_net()
        assert pushed == [await _token(database, going)]
        # 뺀 사람은 선점이 풀리지 않아 다음 tick에도 다시 잡히지 않는다
        pushed.clear()
        await scheduler.job_early_safety_net()
        assert pushed == []
        assert stopped
    run(body)


@pytest.mark.parametrize("job", ["ios", "android_v2"])
def test_trigger_pushes_skip_blocked_and_come_back_after_paying(monkeypatch, job):
    """iOS 정시 푸시·Android v2도 멈춘 사람에게는 보내지 않는다(2026-12-18). 다시 결제하면 다음 슬롯부터 그냥 다시 간다."""
    from services import scheduler
    import services.android_v2 as v2
    pushed = []

    async def fake(token, locale="ko_KR", **kw):
        pushed.append(token)
        return True
    if job == "ios":
        monkeypatch.setattr("services.push_service.push_heartbeat_trigger", fake)
        run_job, offset, platform = scheduler.job_ios_heartbeat_trigger, scheduler.OFFSET_IOS_TRIGGER, "ios"
    else:
        monkeypatch.setattr("services.push_service.push_android_v2_trigger", fake)
        monkeypatch.setattr(scheduler, "ENABLE_ANDROID_V2_TRIGGER", True)
        monkeypatch.setattr(v2, "ANDROID_V2_ALL_DEVICES", True)
        run_job, offset, platform = scheduler.job_android_v2_trigger, scheduler.OFFSET_ANDROID_V2_TRIGGER, "android"
    now = datetime.now(UTC)
    due = now - timedelta(minutes=offset + 1)  # 창 안
    yesterday = now - timedelta(days=2)

    async def body(database):
        async with database.get_pool().acquire() as db:
            kw = dict(platform=platform, tz="UTC", hour=due.hour, minute=due.minute, last_seen=yesterday)
            stopped = await person(db, plan="expired", days=-1, **kw)
            going = await person(db, plan="yearly", days=100, **kw)
            # 본인은 끝났지만 지켜보는 보호자가 결제 중 — 막히지 않는다
            covered = await person(db, plan="expired", days=-1, **kw)
            await watch(db, await person(db, plan="yearly", days=300, invite=False), covered)
        # 멈춤 응답을 아직 못 받은 기기에는 한 번 더 간다 — 앱이 멈춤을 알고 예약(iOS 미전송 예약)을 지우게
        await run_job()
        assert sorted(pushed) == sorted(
            [await _token(database, going), await _token(database, covered), await _token(database, stopped)])
        # 그 푸시로 앱이 안부를 보내 blocked=true를 받았다 → 다음 날부터는 보내지 않는다
        async with database.get_pool().acquire() as db:
            device_id = await db.fetchval("SELECT device_id FROM devices WHERE user_id = $1", stopped)
            await send_gate.record_ack(db, stopped, device_id, True)
            await db.execute("UPDATE devices SET ios_trigger_slot = NULL, android_v2_trigger_slot = NULL")
        pushed.clear()
        await run_job()
        assert sorted(pushed) == sorted([await _token(database, going), await _token(database, covered)])
        pushed.clear()
        await run_job()
        assert pushed == []  # 뺀 사람은 선점이 풀리지 않는다
        # 다시 결제하면 다음 슬롯(내일)부터 간다 — 여기서는 슬롯을 비워 다음 날을 흉내 낸다
        async with database.get_pool().acquire() as db:
            await db.execute("UPDATE subscriptions SET plan = 'yearly', expires_at = NOW() + interval '100 days' WHERE user_id = $1", stopped)
            await db.execute("UPDATE devices SET ios_trigger_slot = NULL, android_v2_trigger_slot = NULL WHERE user_id = $1", stopped)
        await run_job()
        assert pushed == [await _token(database, stopped)]
    run(body)


def test_devices_me_says_whether_sending_is_paused():
    """앱이 열릴 때 멈춤을 알 수 있게 `/devices/me`에 send_blocked를 싣는다."""
    async def body(database):
        async with database.get_pool().acquire() as db:
            stopped = await person(db, plan="expired", days=-1)
            ok = await person(db, plan="yearly", days=100)
            tokens = {u: await db.fetchval("SELECT device_token FROM users WHERE id = $1", u) for u in (stopped, ok)}
        status, a = await call("GET", "/api/v1/devices/me", tokens[stopped])
        assert status == 200 and a["send_blocked"] is True
        status, b = await call("GET", "/api/v1/devices/me", tokens[ok])
        assert status == 200 and b["send_blocked"] is False
    run(body)


# ─────────────────────────── 만료 당일 ───────────────────────────

def test_expiry_day_message_depends_on_who(sent):
    from services import scheduler

    async def body(database):
        async with database.get_pool().acquire() as db:
            trial_alone = await person(db, plan="free_trial", days=-1)
            paid_alone = await person(db, plan="yearly", days=-1)
            covered = await person(db, plan="free_trial", days=-1)  # 자녀가 결제 — 본인은 아무도 안 지켜봄
            await watch(db, await person(db, plan="yearly", days=300, invite=False), covered)
            covered_watching = await person(db, plan="free_trial", days=-1)  # 자녀가 결제 + 본인도 누군가를 지켜봄
            await watch(db, await person(db, plan="yearly", days=300, invite=False), covered_watching)
            await watch(db, covered_watching, await person(db, role="subject", plan=None))
            guardian_only = await person(db, plan="free_trial", days=-1, invite=False)
            # 같은 날 끝난 두 사람이 서로를 지켜본다 — 둘 다 멈춘 것으로 본다
            a = await person(db, plan="free_trial", days=-1)
            b = await person(db, plan="free_trial", days=-1)
            await watch(db, a, b)
            await watch(db, b, a)
            tokens = {u: await db.fetchval("SELECT fcm_token FROM devices WHERE user_id = $1", u)
                      for u in (trial_alone, paid_alone, covered, covered_watching, guardian_only, a, b)}
        await scheduler.job_subscription_expire_check()
        got = {t: body for t, body, _, _ in sent}
        paused = {t: p for t, _, _, p in sent}
        assert got[tokens[trial_alone]] == KO["push_send_paused_trial_body"]
        assert got[tokens[paid_alone]] == KO["push_send_paused_subscription_body"]
        assert tokens[covered] not in got
        assert got[tokens[covered_watching]] == KO["push_subscription_expired_body"]
        assert got[tokens[guardian_only]] == KO["push_subscription_expired_body"]
        assert got[tokens[a]] == got[tokens[b]] == KO["push_send_paused_trial_body"]
        assert {t for _, _, t, _ in sent} == {"subscription_expired"}
        # 멈춘 사람에게 가는 것만 iOS 확장이 미전송 예약을 지우는 표시를 단다
        assert paused[tokens[trial_alone]] == paused[tokens[paid_alone]] == "1"
        assert paused[tokens[covered_watching]] is None and paused[tokens[guardian_only]] is None
        async with database.get_pool().acquire() as db:
            assert await db.fetchval("SELECT count(*) FROM subscriptions WHERE plan = 'expired'") == 7
    run(body)


# ─────────────────────────── 7일·1일 전 ───────────────────────────

def test_trial_ending_notice_once_and_only_for_people_who_would_stop(sent):
    from services import scheduler
    seoul = ZoneInfo("Asia/Seoul")
    now = datetime(2026, 12, 18, 12, 0, tzinfo=seoul).astimezone(UTC)

    async def trial(db, days_after, **kw):
        uid = await person(db, plan=kw.pop("plan", "free_trial"), **kw)
        await db.execute("UPDATE subscriptions SET expires_at = $2 WHERE user_id = $1",
                         uid, datetime(2026, 12, 18, 15, 0, tzinfo=seoul) + timedelta(days=days_after))
        return uid

    async def body(database):
        async with database.get_pool().acquire() as db:
            seven = await trial(db, 7)
            one = await trial(db, 1)
            three = await trial(db, 3)
            yearly = await trial(db, 7, plan="yearly")
            no_code = await trial(db, 7, invite=False)
            covered = await trial(db, 1)
            await watch(db, await person(db, plan="yearly", days=300, invite=False), covered)
            tokens = {u: await db.fetchval("SELECT fcm_token FROM devices WHERE user_id = $1", u)
                      for u in (seven, one, three, yearly, no_code, covered)}
        # 한밤중(서울 03시)에는 보내지 않는다
        assert await scheduler.job_trial_ending_notice(datetime(2026, 12, 18, 3, 0, tzinfo=seoul).astimezone(UTC)) == 0
        assert await scheduler.job_trial_ending_notice(now) == 2
        got = {t: body for t, body, _, _ in sent}
        assert got == {tokens[seven]: KO["push_trial_ending_7d_body"], tokens[one]: KO["push_trial_ending_1d_body"]}
        assert {t for _, _, t, _ in sent} == {"trial_ending"}
        # 한 시간 뒤 다시 돌아도 같은 체험에는 두 번 보내지 않는다
        assert await scheduler.job_trial_ending_notice(now + timedelta(hours=1)) == 0
    run(body)


def test_new_messages_exist_in_every_language():
    keys = ["push_trial_ending_7d_body", "push_trial_ending_1d_body",
            "push_send_paused_trial_body", "push_send_paused_subscription_body"]
    for locale, messages in MESSAGES.items():
        for k in keys:
            assert messages.get(k), (locale, k)
            assert "{" not in messages[k], (locale, k)
