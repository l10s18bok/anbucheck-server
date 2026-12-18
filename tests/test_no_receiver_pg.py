"""지금 안부를 받을 사람이 없는 경우 — 실제 Postgres(services/no_receiver, 최종보고 §1-9·§7, 2026-12-18).

실행 방법은 tests/test_schedule_claim_pg.py와 같다.
"""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

import config  # noqa: F401
from i18n.messages import MESSAGES
from services import no_receiver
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


async def self_care(db, uid, status="active"):
    await db.execute(
        """INSERT INTO self_care (user_id, status, locale, last_proof_at) VALUES ($1, $2, 'ko_KR', NOW())""",
        uid, status)


async def watch(db, guardian, subject):
    await db.execute(
        "INSERT INTO guardians (guardian_user_id, subject_user_id) VALUES ($1, $2)", guardian, subject)


@pytest.fixture
def sent(monkeypatch):
    """보낸 푸시를 모은다 — (토큰, 본문, type)."""
    box = []

    async def fake(token, title, body, data=None, **kw):
        box.append((token, body, (data or {}).get("type")))
        return True
    monkeypatch.setattr("services.push_service.send_push", fake)
    return box


# ─────────────────────────── 받을 사람 없음 판정 ───────────────────────────

def test_no_receiver_only_when_no_paying_guardian_and_no_self_care():
    async def body(database):
        async with database.get_pool().acquire() as db:
            alone_expired = await person(db, plan="expired", days=-1)
            # ⚠️ 옛 "멈춤"과 반대 — 본인이 구독 중이어도 보호자·나를 위한 안부가 없으면 받을 사람이 없다
            alone_paying = await person(db, plan="yearly", days=300)
            covered = await person(db, plan="expired", days=-1)
            await watch(db, await person(db, plan="yearly", days=300, invite=False), covered)
            covered_by_expired = await person(db, plan="expired", days=-1)
            await watch(db, await person(db, plan="expired", days=-5, invite=False), covered_by_expired)
            self_care_on = await person(db, plan="free_trial", days=10)
            await self_care(db, self_care_on)
            self_care_paused = await person(db, plan="free_trial", days=10)
            await self_care(db, self_care_paused, status="paused")
            self_care_sub_ended = await person(db, plan="free_trial", days=-1)  # 아직 expired로 안 바뀐 체험
            await self_care(db, self_care_sub_ended)
            no_code = await person(db, plan="expired", days=-1, invite=False)
            old_subject_alone = await person(db, role="subject", plan=None)
            old_subject_covered = await person(db, role="subject", plan=None)
            await watch(db, await person(db, plan="free_trial", days=30, invite=False), old_subject_covered)
            everyone = [alone_expired, alone_paying, covered, covered_by_expired, self_care_on, self_care_paused,
                        self_care_sub_ended, no_code, old_subject_alone, old_subject_covered]
            got = await no_receiver.no_receiver_user_ids(db, everyone)
            assert got == {alone_expired, alone_paying, covered_by_expired, self_care_paused,
                           self_care_sub_ended, old_subject_alone}
            assert await no_receiver.has_no_receiver(db, alone_paying)
            assert not await no_receiver.has_no_receiver(db, covered)
            assert not await no_receiver.has_no_receiver(db, no_code)
    run(body)


def test_heartbeat_is_kept_and_answer_says_no_receiver():
    """받을 사람이 없어도 안부를 받아 기록하고(last_seen), 응답에 no_receiver를 싣는다 — 다시 보낸 요청에도.
    /devices/me에도 같은 값이 실린다."""
    async def body(database):
        async with database.get_pool().acquire() as db:
            uid = await person(db, plan="yearly", days=100)
            token = await db.fetchval("SELECT device_token FROM users WHERE id = $1", uid)
            device_id = await db.fetchval("SELECT device_id FROM devices WHERE user_id = $1", uid)
            ok = await person(db, plan="expired", days=-1)
            await watch(db, await person(db, plan="yearly", days=300, invite=False), ok)
            ok_token = await db.fetchval("SELECT device_token FROM users WHERE id = $1", ok)
            ok_device = await db.fetchval("SELECT device_id FROM devices WHERE user_id = $1", ok)
        key = datetime.now(ZoneInfo("Asia/Seoul")).strftime("%Y-%m-%d") + "_18:00"
        beat = {"device_id": device_id, "timestamp": datetime.now(UTC).isoformat(),
                "suspicious": False, "scheduled_key": key}
        status, first = await call("POST", "/api/v1/heartbeat", token, beat)
        assert status == 200 and first["no_receiver"] is True
        status, again = await call("POST", "/api/v1/heartbeat", token, beat)  # 같은 키 — 중복 처리 경로
        assert status == 200 and again["no_receiver"] is True
        status, normal = await call("POST", "/api/v1/heartbeat", ok_token, {**beat, "device_id": ok_device})
        assert status == 200 and normal["no_receiver"] is False
        status, me = await call("GET", "/api/v1/devices/me", token)
        assert status == 200 and me["no_receiver"] is True
        status, me = await call("GET", "/api/v1/devices/me", ok_token)
        assert status == 200 and me["no_receiver"] is False
        async with database.get_pool().acquire() as db:
            assert await db.fetchval("SELECT count(*) FROM heartbeat_logs WHERE device_id = $1", device_id) == 1
            assert await db.fetchval("SELECT last_seen FROM devices WHERE user_id = $1", uid) > datetime.now(UTC) - timedelta(minutes=1)
    run(body)


# ─────────────────────────── 미전송 안내 ───────────────────────────

def test_missed_check_skips_own_reminder_when_no_receiver(monkeypatch):
    from services import scheduler
    pushed = []

    async def fake(token, locale="ko_KR"):
        pushed.append(token)
        return True
    monkeypatch.setattr("services.push_service.push_subject_safety_net", fake)

    async def body(database):
        async with database.get_pool().acquire() as db:
            nobody = await person(db, plan="yearly", days=100, platform="android")
            going = await person(db, plan="expired", days=-1, platform="android")
            await watch(db, await person(db, plan="yearly", days=300, invite=False), going)
            for uid in (nobody, going):
                row = await db.fetchrow(
                    """SELECT d.user_id, d.platform, d.fcm_token, d.locale, d.battery_level, d.last_seen
                         FROM devices d WHERE d.user_id = $1""", uid)
                await scheduler._process_missed_heartbeat(db, dict(row))
        assert pushed == [await _token(database, going)]
    run(body)


async def _token(database, uid):
    async with database.get_pool().acquire() as db:
        return await db.fetchval("SELECT fcm_token FROM devices WHERE user_id = $1", uid)


def test_early_safety_net_skips_no_receiver(monkeypatch):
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
            nobody = await person(db, plan="yearly", days=100, **kw)
            going = await person(db, plan="expired", days=-1, **kw)
            await watch(db, await person(db, plan="yearly", days=300, invite=False), going)
        await scheduler.job_early_safety_net()
        assert pushed == [await _token(database, going)]
        # 뺀 사람은 선점이 풀리지 않아 다음 tick에도 다시 잡히지 않는다
        pushed.clear()
        await scheduler.job_early_safety_net()
        assert pushed == []
        assert nobody
    run(body)


def test_triggers_still_go_to_no_receiver(monkeypatch):
    """iOS 정시 트리거·Android v2는 받을 사람이 없어도 보낸다 — 기록을 잇는다(services/no_receiver)."""
    import inspect
    from services import scheduler
    for job in (scheduler.job_ios_heartbeat_trigger, scheduler.job_android_v2_trigger):
        src = inspect.getsource(job)
        assert "no_receiver" not in src, job.__name__


# ─────────────────────────── 만료 당일 ───────────────────────────

def test_expiry_day_only_paid_people_who_lose_something(sent):
    """체험이 끝난 날은 아무에게도, 유료 구독이 끝난 날은 지켜보는 대상자·나를 위한 안부가 있는 사람에게만."""
    from services import scheduler

    async def body(database):
        async with database.get_pool().acquire() as db:
            # 무료 체험이 끝남 — 누구에게도 보내지 않는다(7일·1일 전에 알렸다)
            trial_watching = await person(db, plan="free_trial", days=-1, invite=False)
            await watch(db, trial_watching, await person(db, role="subject", plan=None))
            trial_self_care = await person(db, plan="free_trial", days=-1)
            await self_care(db, trial_self_care)
            # 유료 구독이 끝남
            paid_watching = await person(db, plan="yearly", days=-1, invite=False)
            await watch(db, paid_watching, await person(db, role="subject", plan=None))
            paid_self_care = await person(db, plan="yearly", days=-1)
            await self_care(db, paid_self_care, status="paused")  # 잠시 멈춘 사람도 잃는다
            paid_alone = await person(db, plan="yearly", days=-1)  # 안전 코드만 — 안부는 계속 간다
            paid_nothing = await person(db, plan="yearly", days=-1, invite=False)
            tokens = {u: await db.fetchval("SELECT fcm_token FROM devices WHERE user_id = $1", u)
                      for u in (trial_watching, trial_self_care, paid_watching, paid_self_care,
                                paid_alone, paid_nothing)}
        await scheduler.job_subscription_expire_check()
        got = {t: body for t, body, _ in sent}
        expired = KO["push_subscription_expired_body"]
        assert got == {tokens[paid_watching]: expired, tokens[paid_self_care]: expired}
        assert {t for _, _, t in sent} == {"subscription_expired"}
        async with database.get_pool().acquire() as db:
            assert await db.fetchval("SELECT count(*) FROM subscriptions WHERE plan = 'expired'") == 6
    run(body)


def test_store_expired_notice_uses_same_rule(sent):
    """스토어가 알린 유료 구독 만료도 같은 기준(잃는 것이 있는 사람에게만)."""
    async def body(database):
        async with database.get_pool().acquire() as db:
            watching = await person(db, plan="expired", days=-1, invite=False)
            await watch(db, watching, await person(db, role="subject", plan=None))
            alone = await person(db, plan="expired", days=-1)
            token = await db.fetchval("SELECT fcm_token FROM devices WHERE user_id = $1", watching)
            assert await no_receiver.notify_subscription_ended(db, watching, token, "ko_KR") == "expired"
            assert await no_receiver.notify_subscription_ended(db, alone, "t", "ko_KR") == "skip"
        assert [(t, b) for t, b, _ in sent] == [(token, KO["push_subscription_expired_body"])]
    run(body)


# ─────────────────────────── 7일·1일 전 ───────────────────────────

def test_trial_ending_notice_once_and_only_for_people_who_lose_something(sent):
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
            seven = await trial(db, 7, invite=False)  # 순수 보호자 — 지켜보는 대상자가 있다
            await watch(db, seven, await person(db, role="subject", plan=None))
            one = await trial(db, 1)  # 나를 위한 안부 이용
            await self_care(db, one)
            three = await trial(db, 3)
            await self_care(db, three)
            yearly = await trial(db, 7, plan="yearly")
            await self_care(db, yearly)
            code_only = await trial(db, 7)  # 안전 코드만 — 안부 보내기는 계속된다
            nothing = await trial(db, 1, invite=False)  # 아무도 지켜보지 않는 보호자
            tokens = {u: await db.fetchval("SELECT fcm_token FROM devices WHERE user_id = $1", u)
                      for u in (seven, one, three, yearly, code_only, nothing)}
        # 한밤중(서울 03시)에는 보내지 않는다
        assert await scheduler.job_trial_ending_notice(datetime(2026, 12, 18, 3, 0, tzinfo=seoul).astimezone(UTC)) == 0
        assert await scheduler.job_trial_ending_notice(now) == 2
        got = {t: body for t, body, _ in sent}
        assert got == {tokens[seven]: KO["push_trial_ending_7d_body"], tokens[one]: KO["push_trial_ending_1d_body"]}
        assert {t for _, _, t in sent} == {"trial_ending"}
        # 한 시간 뒤 다시 돌아도 같은 체험에는 두 번 보내지 않는다
        assert await scheduler.job_trial_ending_notice(now + timedelta(hours=1)) == 0
    run(body)


def test_messages_exist_in_every_language():
    keys = ["push_trial_ending_7d_body", "push_trial_ending_1d_body"]
    for locale, messages in MESSAGES.items():
        for k in keys:
            assert messages.get(k), (locale, k)
            assert "{" not in messages[k], (locale, k)
        assert "push_send_paused_trial_body" not in messages, locale
        assert "멈" not in messages[keys[0]] + messages[keys[1]], locale  # "안부 보내기가 멈춘다"는 이제 거짓
