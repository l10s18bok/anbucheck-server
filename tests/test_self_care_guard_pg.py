"""셀프케어 발송 차단 — 한꺼번에 끊김·연락 대상 과다·전체 정지. 실제 Postgres, 시각은 앞당겨 돌린다."""
from datetime import timedelta

import pytest

from services import self_care_daily as daily
from services import self_care_guard as guard
from services import self_care_outbox as outbox
from tests.test_schedule_claim_pg import pytestmark, run  # noqa: F401
from tests.test_self_care_daily_pg import CHECK, D0, DAY, beat, days_pass, pushes, row, start, with_db  # noqa: F401
from tests.test_self_care_mail_pg import HER, mails, nine, tick
from tests.test_self_care_pg import FakeResend, call, env  # noqa: F401

ADMIN = "/api/v1/admin/self-care"


@pytest.fixture(autouse=True)
def alerts(monkeypatch):
    """Discord로 나간 "확인 필요" 글."""
    import routers.admin_self_care as admin
    box = []

    async def fake(text):
        box.append(text)
    monkeypatch.setattr(guard, "notify_attention", fake)
    monkeypatch.setattr(admin, "notify_attention", fake)
    return box


async def control(db):
    return await db.fetchrow("SELECT * FROM self_care_control")


async def many(db, n, **kw):
    return [(await start(db, **kw))[0] for _ in range(n)]


def state(**kw):
    return {"newly_lost": 0, "until_yesterday": 0, "to_contact": 0, "contacted_today": 0, "contact_limit": 5, **kw}


def test_where_the_lines_are():
    assert guard.why_hold(state(newly_lost=4, until_yesterday=4)) is None  # 사람이 적으면 우연과 구별할 수 없다
    assert guard.why_hold(state(newly_lost=5, until_yesterday=17)) is None
    assert guard.why_hold(state(newly_lost=5, until_yesterday=16))
    assert guard.why_hold(state(to_contact=3, contacted_today=2)) is None
    assert guard.why_hold(state(to_contact=3, contacted_today=3))


def test_everyone_lost_at_once_holds_contact_on_the_first_day(alerts, pushes):
    async def body(db):
        waiting = await start(db, after=2)  # 장애와 무관하게 어제부터 끊긴 사람
        await db.execute("UPDATE self_care SET missed_days = 1, last_counted_date = '2026-12-13', counted_at = $1",
                         CHECK - DAY)
        await many(db, 5, after=30)
        await days_pass(1)
        c = await control(db)
        assert c["held_at"] == CHECK and c["hold_reason"] == "어제까지 확인되던 5명 중 5명이 한꺼번에 확인되지 않음"
        assert len(alerts) == 1 and "연락 예정 1명" in alerts[0]
        assert len(pushes) == 6 and len(mails()) == 1  # 본인에게 묻는 것은 계속한다

        await tick(db, nine(1) - timedelta(minutes=1))
        assert len(alerts) == 1
        for m in (0, 1, 59, 60):  # 밀린 사람이 생기면 바로, 그 뒤로는 1시간마다
            await tick(db, nine(1) + timedelta(minutes=m))
        assert mails(HER) == [] and len(alerts) == 3
        assert "그중 이미 시각이 지난 사람 1명" in alerts[-1]

        await guard.set_hold(db, False, nine(1) + timedelta(minutes=90))
        await tick(db, nine(1) + timedelta(minutes=91))
        assert len(mails(HER)) == 1 and (await row(db, waiting[0]))["contact_sent_at"]
        assert len(alerts) == 3
    with_db(body)


def test_people_gone_for_long_do_not_look_like_an_outage(alerts):
    async def body(db):
        await many(db, 8, after=30)
        await days_pass(1)
        await guard.set_hold(db, False, CHECK)  # 첫날은 이 시험과 무관
        alerts.clear()
        await many(db, 20, after=30, proof=CHECK + 30 * DAY)
        await days_pass(3, CHECK + DAY)  # 오래 끊긴 8명은 계속 늘지만 새로 끊긴 사람은 없다
        assert (await control(db))["held_at"] is None and alerts == []
    with_db(body)


async def too_many(db, n=6, others=40):
    """조금씩 끊겨 '한꺼번에'에는 걸리지 않고 같은 날 연락할 사람만 많다."""
    uids = await many(db, n, after=3)
    await db.execute("UPDATE self_care SET missed_days = 2, last_counted_date = '2026-12-13', counted_at = $1", CHECK - DAY)
    await many(db, others, after=30, proof=CHECK + 30 * DAY)
    return uids


def test_too_many_contacts_are_held_the_evening_before_and_go_after_release(alerts):
    async def body(db):
        uids = await too_many(db)
        await tick(db, CHECK)
        assert (await control(db))["hold_reason"] == "하루에 연락할 사람이 6명(기준 5명)"
        await tick(db, nine(1))
        assert mails(HER) == [] and (await row(db, uids[0]))["contact_due_at"] == nine(1)

        await beat(db, uids[0], nine(1) + timedelta(minutes=5))  # 고친 뒤 확인된 사람에게는 연락하지 않는다
        await guard.set_hold(db, False, nine(1) + timedelta(minutes=10))
        for m in (11, 12, 60):
            await tick(db, nine(1) + timedelta(minutes=m))
        assert len(mails(HER)) == 5 and (await control(db))["held_at"] is None
        assert (await row(db, uids[0]))["contact_sent_at"] is None
    with_db(body)


def test_released_in_the_evening_goes_out_in_the_morning_and_is_not_held_again(alerts):
    async def body(db):
        await too_many(db)
        await tick(db, CHECK)
        await guard.set_hold(db, False, CHECK + timedelta(minutes=10))
        await tick(db, nine(1))
        assert len(mails(HER)) == 6
        await tick(db, CHECK + DAY + timedelta(minutes=11))  # 저절로 걸리지 않는 24시간이 끝난 뒤
        assert (await control(db))["held_at"] is None and len(alerts) == 1
    with_db(body)


def test_five_contacts_a_day_pass_and_the_sixth_is_held():
    async def body(db):
        await too_many(db, n=5)
        await tick(db, CHECK)
        await tick(db, nine(1))
        assert len(mails(HER)) == 5
        (late,) = await many(db, 1, after=2, proof=D0 - 8 * timedelta(hours=1), tz="Europe/London")
        await db.execute("UPDATE self_care SET contact_due_at = $2, missed_days = 2 WHERE user_id = $1", late, nine(1) + timedelta(hours=9))
        await tick(db, nine(1) + timedelta(hours=9))  # 시간대가 달라 나중에 온 사람도 하루치에 함께 센다
        assert len(mails(HER)) == 5 and (await control(db))["held_at"]
    with_db(body)


def test_hold_cancels_what_is_already_waiting_and_it_is_planned_again():
    async def body(db):
        uid, _ = await start(db, after=2)
        await days_pass(2)
        FakeResend.fail = (500, "x")
        await tick(db, nine(2))
        FakeResend.fail = None
        assert (await row(db, uid))["contact_queued_at"]
        await guard.set_hold(db, True, nine(2))
        await tick(db, nine(2) + timedelta(minutes=5))
        assert mails(HER) == [] and (await row(db, uid))["contact_queued_at"] is None
        await guard.set_hold(db, False, nine(2) + timedelta(hours=1))
        await days_pass(1, CHECK + 2 * DAY)
        assert (await row(db, uid))["contact_due_at"] == nine(3)
        await tick(db, nine(3))
        assert len(mails(HER)) == 1
    with_db(body)


def test_when_the_check_itself_fails_nothing_is_sent(monkeypatch):
    async def body(db):
        await start(db, after=2)
        await days_pass(2)
        monkeypatch.setattr(guard, "_STATE_SQL", "SELECT 1/0")
        with pytest.raises(Exception):
            await tick(db, nine(2))
        assert mails(HER) == []
    with_db(body)


def test_stop_silences_everything_but_keeps_counting(alerts, pushes):
    async def body(db):
        uid, _ = await start(db, after=2)
        await days_pass(1)
        await guard.set_stop(db, True, CHECK + timedelta(hours=1))
        before = len(pushes)
        midnight = CHECK.replace(hour=0) + DAY
        assert not await daily.will_ask(db, uid, now=CHECK + DAY, local_midnight=midnight)  # 기존 미전송 알림은 간다
        await days_pass(1, CHECK + DAY)
        await tick(db, nine(2))
        assert len(pushes) == before and mails() == [] and (await row(db, uid))["missed_days"] == 2
        assert "모두 멈춘 상태" in alerts[0]

        # 다시 시작 — "내일 연락드립니다"를 받지 못한 사람이므로 바로 연락하지 않고 한 번 더 묻는다
        await guard.set_stop(db, False, nine(2) + timedelta(hours=1))
        assert await daily.will_ask(db, uid, now=CHECK + DAY, local_midnight=midnight)
        await tick(db, nine(2) + timedelta(hours=1, minutes=1))
        assert mails() == []
        await days_pass(1, CHECK + 2 * DAY)
        assert len(pushes) == before + 1
        assert "내일 오전 9시까지 소식이 없으면" in pushes[-1]["body"]
        assert [m["text"][:4] for m in mails()] == ["3일째 "] and "내일 오전 9시까지" in mails()[0]["text"]
        await tick(db, nine(3))
        assert len(mails(HER)) == 1
    with_db(body)


def test_stop_cancels_waiting_mail_and_a_short_stop_keeps_the_plan():
    async def body(db):
        uid, _ = await start(db, after=2)
        await days_pass(1)
        FakeResend.fail = (500, "x")
        await days_pass(1, CHECK + DAY)
        FakeResend.fail = None
        await guard.set_stop(db, True, CHECK + DAY + timedelta(minutes=1))
        await outbox.send_waiting(CHECK + DAY + timedelta(minutes=5))
        await guard.set_stop(db, False, CHECK + DAY + timedelta(minutes=6))
        assert mails() == [] and (await row(db, uid))["contact_due_at"] == nine(2)
    with_db(body)


def test_admin_switches(monkeypatch, alerts):
    import routers.admin_diag as diag
    monkeypatch.setattr(diag, "ADMIN_SECRET_KEY", "k")

    async def body(db):
        key = {"x-admin-key": "k"}
        assert (await call("GET", ADMIN, None, headers={"x-admin-key": "wrong"}))[0] == 403
        assert (await call("POST", f"{ADMIN}/stop?on=true", None, headers={"x-admin-key": "wrong"}))[0] == 403
        code, s = await call("GET", ADMIN, None, headers=key)
        assert code == 200 and s["held_at"] is s["stopped_at"] is None and s["contact_limit"] == 5
        assert (await call("POST", f"{ADMIN}/stop?on=true", None, headers=key))[1]["stopped_at"]
        s = (await call("POST", f"{ADMIN}/contact-hold?on=true", None, headers=key))[1]
        assert s["hold_reason"] == "관리자가 멈춤"
        s = (await call("POST", f"{ADMIN}/stop?on=false", None, headers=key))[1]
        assert s["stopped_at"] is None and s["held_at"]  # 하나를 풀어도 다른 하나는 남는다
        s = (await call("POST", f"{ADMIN}/contact-hold?on=false", None, headers=key))[1]
        assert s["held_at"] is None and s["quiet_until"] and len(alerts) == 2
    with_db(body)
