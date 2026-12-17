"""긴급 요청·위치 공유·기기 정보와 셀프케어의 연결 — 실제 Postgres + 가짜 메일 업체, 푸시는 가로챈다."""
from datetime import datetime, timedelta, timezone

import pytest

from services import push_service
from services import self_care_guard as guard
from services import self_care_message as message
from services import self_care_outbox as outbox
from services.mail_service import MailError
from services.self_care_crypto import decrypt_json
from services.self_care_location import forget_old_locations
from tests.test_schedule_claim_pg import add_device, pytestmark, run  # noqa: F401
from tests.test_self_care_daily_pg import row, start, with_db
from tests.test_self_care_mail_pg import HER, HIM, add_contact, link, mails, page
from tests.test_self_care_message_pg import refuse_for, soon
from tests.test_self_care_pg import SC, FakeResend, add_me, call, env  # noqa: F401

SOS, SHARE, ME = "/api/v1/emergency", "/api/v1/location-share", "/api/v1/devices/me"
HERE = {"latitude": 37.5, "longitude": 127.1, "accuracy_meters": 20, "captured_at": "2026-12-14T05:10:00Z"}
BOTH = {"device_id": "d", "location": HERE, "message": "넘어졌어", "to_guardians": True, "to_contact": True}
ONLY_CONTACT = {**BOTH, "to_guardians": False}


@pytest.fixture(autouse=True)
def pushed(monkeypatch):
    """보호자에게 나간 푸시. 토큰이 bad로 시작하면 실패한다."""
    box = []

    async def fake(token, title, body, data=None, **kw):
        box.append((token.split("-")[0], (data or {}).get("type"), body))
        return not token.startswith("bad")
    monkeypatch.setattr(push_service, "send_push", fake)
    return box


async def guard_me(db, uid, token="g", *, days=9, plan="yearly"):
    g, _ = await add_device(db, role="guardian", invite=False, token=token)
    await db.execute(
        "INSERT INTO subscriptions (user_id, plan, expires_at) VALUES ($1, $2, NOW() + make_interval(days => $3))", g, plan, days)
    await db.execute("INSERT INTO guardians (subject_user_id, guardian_user_id) VALUES ($1, $2)", uid, g)
    return g


async def counts(db):
    return tuple([await db.fetchval(f"SELECT count(*) FROM {t}") for t in ("alerts", "notification_events")])


async def sos_rows(db):
    return [r["status"] for r in await db.fetch("SELECT status FROM self_care_messages WHERE kind = 'sos' ORDER BY id")]


# ─────────────────────────── 보호자 수 ───────────────────────────

def test_reachable_guardians_leaves_out_the_expired():
    async def body(db):
        uid, token = await add_me(db)
        g = await guard_me(db, uid)
        await db.execute(  # 구독 기록이 여러 줄이어도 한 사람이다
            "INSERT INTO subscriptions (user_id, plan, expires_at) VALUES ($1, 'yearly', NOW() + interval '1 day')", g)
        await guard_me(db, uid, "g2", days=-1)
        await guard_me(db, uid, "g3", plan="expired")
        got = (await call("GET", ME, token))[1]
        assert (got["guardian_count"], got["reachable_guardian_count"]) == (3, 1)
    with_db(body)


# ─────────────────────────── 긴급 요청 ───────────────────────────

def test_old_app_still_reaches_guardians_only(pushed):
    async def body(db):
        uid, token = await start(db)
        await guard_me(db, uid, "g1")
        await guard_me(db, uid, "bad")
        status, got = await call("POST", SOS, token, {"device_id": "d", "location": HERE, "message": " 넘어졌어 "})
        assert status == 200 and got == {
            "status": "ok", "message": "긴급 알림이 발송되었습니다", "sent_guardians": 1, "sent_contact": False}
        assert sorted(pushed) == [("bad", "alert_emergency", "넘어졌어"), ("g1", "alert_emergency", "넘어졌어")]
        assert await counts(db) == (1, 1) and mails() == []
        assert decrypt_json((await row(db, uid))["last_location_enc"]) == {  # 마지막 위치로도 남는다
            "lat": 37.5, "lng": 127.1, "accuracy": 20, "captured_at": "2026-12-14T05:10:00Z"}
    with_db(body)


def test_both_get_it_and_the_rest_follow_even_if_paused_confirmed_or_stopped(pushed):
    async def body(db):
        uid, token = await start(db)
        await guard_me(db, uid, "g1")
        await add_contact(db, uid)
        await db.execute("UPDATE self_care SET include_location = FALSE")  # 지금 위치는 이 선택과 무관하다
        got = (await call("POST", SOS, token, BOTH))[1]
        assert (got["sent_guardians"], got["sent_contact"]) == (1, True) and len(pushed) == 1
        (m,) = mails()
        assert m["to"] == [HER] and m["subject"] == "[안부] 길동님이 도움을 요청했습니다"
        lines = m["text"].split("\n")
        assert lines[0].startswith("길동님이 ") and lines[0].endswith("에 도움을 요청했습니다.")
        assert lines[2:] == [
            "─────────", "넘어졌어", "─────────", "",
            "📍 현재 위치 확인 · 12월 14일 오후 2:10", "https://www.google.com/maps/search/?api=1&query=37.5,127.1", "",
            "아래는 길동님이 미리 저장해 둔 글입니다.", "", "─────────", "전화해 줘.", "─────────", "",
            "[더 이상 받지 않기]", "https://anbu.test" + link(m), ""]
        assert "마지막으로 저장한" not in m["text"] + m["html"]

        assert (await call("POST", f"{SC}/confirm", token, {}))[0] == 200
        assert (await call("POST", f"{SC}/pause", token))[0] == 200
        await guard.set_stop(db, True, datetime.now(timezone.utc))
        await outbox.send_waiting(soon())
        assert [x["to"] for x in mails()] == [[HER], [HIM]] and await sos_rows(db) == ["sent", "sent"]
        assert (await call("POST", SOS, token, BOTH))[1]["sent_contact"] is True  # 멈춘 동안에도
    with_db(body)


def test_contact_only_leaves_nothing_for_guardians(pushed):
    async def body(db):
        uid, token = await start(db)
        await guard_me(db, uid)
        got = (await call("POST", SOS, token, ONLY_CONTACT))[1]
        assert (got["sent_guardians"], got["sent_contact"]) == (0, True)
        assert pushed == [] and await counts(db) == (0, 0) and len(mails()) == 1
        assert (await call("POST", SOS, token, {**BOTH, "to_guardians": False, "to_contact": False}))[0] == 400
    with_db(body)


def test_bare_request_and_link_in_the_note(pushed):
    async def body(db):
        uid, token = await start(db)
        await guard_me(db, uid)
        assert (await call("POST", SOS, token, {**BOTH, "location": None, "message": None}))[1]["sent_contact"]
        assert (await call("POST", SOS, token, {**BOTH, "location": None, "message": "naver.com 봐"}))[1]["sent_contact"]
        for m in mails():
            assert m["text"].count("─────────") == 2 and "📍" not in m["text"] and "naver" not in m["text"] + m["html"]
        assert pushed[1][2] == "naver.com 봐"  # 보호자 푸시는 지금까지처럼 그대로
        assert (await row(db, uid))["last_location_enc"] is None
    with_db(body)


def test_mail_trouble_never_fails_the_request_and_is_retried_for_an_hour(pushed):
    async def body(db):
        uid, token = await start(db)
        await guard_me(db, uid)
        FakeResend.fail = (500, "x")
        status, got = await call("POST", SOS, token, BOTH)
        assert status == 200 and (got["sent_guardians"], got["sent_contact"]) == (1, False)
        assert len(pushed) == 1 and await counts(db) == (1, 1)
        FakeResend.fail = None
        await outbox.send_waiting(soon())
        assert len(mails()) == 1 and await sos_rows(db) == ["sent"]

        FakeResend.fail = (500, "x")
        assert (await call("POST", SOS, token, BOTH))[1]["sent_contact"] is False
        FakeResend.fail = None
        await outbox.send_waiting(soon(61))
        assert len(mails()) == 1 and await sos_rows(db) == ["sent", "failed"]  # 한참 지난 도움 요청은 보내지 않는다
    with_db(body)


def test_waits_in_line_when_too_many_are_sending(monkeypatch):
    async def body(db):
        _, token = await start(db)
        from services import mail_service
        monkeypatch.setattr(mail_service, "_in_request", mail_service._MAX_IN_REQUEST)
        assert (await call("POST", SOS, token, ONLY_CONTACT))[1]["sent_contact"] is False
        await outbox.send_waiting(soon())
        assert len(mails()) == 1
    with_db(body)


def test_first_address_refused_by_the_provider(monkeypatch):
    async def body(db):
        uid, token = await start(db)
        await add_contact(db, uid)
        refuse_for(monkeypatch, {HER: MailError("x", rejected=True)})
        assert (await call("POST", SOS, token, ONLY_CONTACT))[1]["sent_contact"] is True
        assert [m["to"] for m in mails()] == [[HIM]] and await sos_rows(db) == ["failed", "sent"]
    with_db(body)


def test_the_rest_also_stop_after_an_hour():
    async def body(db):
        uid, token = await start(db)
        await add_contact(db, uid)
        assert (await call("POST", SOS, token, ONLY_CONTACT))[1]["sent_contact"] is True
        await outbox.send_waiting(soon(61))
        assert len(mails()) == 1 and await sos_rows(db) == ["sent", "failed"]
    with_db(body)


def test_contact_part_is_false_when_it_cannot_be_used(monkeypatch, pushed):
    async def body(db):
        async def sent(token):
            status, got = await call("POST", SOS, token, BOTH)
            assert status == 200
            return got["sent_contact"]
        _, none = await add_me(db)
        _, solo = await start(db, after=None)
        _, refused = await start(db, contact="refused")
        _, late = await start(db, days=-1)
        assert [await sent(t) for t in (none, solo, refused, late)] == [False] * 4 and mails() == []
        assert await db.fetchval("SELECT count(*) FROM self_care WHERE last_location_enc IS NOT NULL") == 2  # 구독 끝난 사람은 빼고

        uid, token = await start(db)
        assert (await call("POST", f"{SC}/message", token, {}))[0] == 200  # 다른 메일의 횟수와 따로 센다
        await add_contact(db, uid)
        assert [await sent(token) for _ in range(6)] == [True] * 5 + [False]

        async def broken(*a, **kw):
            raise RuntimeError("x")
        monkeypatch.setattr(message, "_queue_sos", broken)
        assert await sent((await start(db))[1]) is False
        monkeypatch.setenv("SELF_CARE_ENABLED", "")
        assert await sent(token) is False
    with_db(body)


def test_refusing_from_the_sos_mail():
    async def body(db):
        _, token = await start(db)
        await call("POST", SOS, token, ONLY_CONTACT)
        assert (await page("POST", link(mails()[0])))[0] == 200
        assert (await call("POST", SOS, token, ONLY_CONTACT))[1]["sent_contact"] is False and len(mails()) == 1
    with_db(body)


def test_help_goes_out_before_other_waiting_mail():
    async def body(db):
        uid, token = await start(db)
        await add_contact(db, uid)
        await call("POST", f"{SC}/message", token, {})
        await call("POST", SOS, token, ONLY_CONTACT)
        await outbox.send_waiting(soon())
        assert ["도움" in m["subject"] for m in mails()] == [False, True, True, False]
    with_db(body)


# ─────────────────────────── 마지막 위치 ───────────────────────────

def test_share_is_kept_even_without_guardians(pushed, monkeypatch):
    async def body(db):
        ask = {"device_id": "d", "location": HERE}
        uid, token = await start(db)
        seen = await db.fetchval("SELECT last_seen FROM devices WHERE user_id = $1", uid)
        assert (await call("POST", SHARE, token, ask))[1] == {"status": "ok", "guardians": 0, "saved": True}
        assert await counts(db) == (0, 0) and pushed == []
        assert (await call("GET", f"{SC}?locale=ko_KR", token))[1]["last_location"] == {
            "lat": 37.5, "lng": 127.1, "accuracy": 20, "captured_at": "2026-12-14T05:10:00Z"}
        assert "37.5" not in (await row(db, uid))["last_location_enc"]
        assert await db.fetchval("SELECT last_seen FROM devices WHERE user_id = $1", uid) == seen

        await guard_me(db, uid)
        before = datetime.now(timezone.utc) - timedelta(seconds=2)
        new = {**HERE, "latitude": 35.1, "captured_at": "2099-01-01T00:00:00Z"}  # 시계가 앞선 휴대폰
        assert (await call("POST", SHARE, token, {**ask, "location": new}))[1] == {"status": "ok", "guardians": 1, "saved": True}
        r = await row(db, uid)
        assert decrypt_json(r["last_location_enc"])["lat"] == 35.1 and before < r["last_location_at"] < soon(0)
        assert len(pushed) == 1 and await counts(db) == (0, 1)
        new["captured_at"] = None
        assert (await call("POST", SHARE, token, {**ask, "location": new}))[1]["saved"] is True

        for t in ((await add_me(db))[1], (await start(db, days=-1))[1]):  # 등록 안 함, 구독 끝남
            assert (await call("POST", SHARE, t, ask))[1] == {"status": "ok", "guardians": 0, "saved": False}
        monkeypatch.setenv("SELF_CARE_ENABLED", "")
        assert (await call("POST", SHARE, token, ask))[1] == {"status": "ok", "guardians": 1, "saved": False}
    with_db(body)


def test_old_location_is_forgotten_unless_we_are_about_to_contact():
    async def body(db):
        now = datetime.now(timezone.utc)

        async def someone(days_ago=31, missed=3, **kw):
            sets = kw.pop("sets", "")
            uid, _ = await start(db, after=kw.pop("after", 48), **kw)
            await db.execute(
                f"UPDATE self_care SET last_location_enc = 'x', last_location_at = $2, missed_days = $3{sets} WHERE user_id = $1",
                uid, now - timedelta(days=days_ago), missed)
            return uid
        kept = [await someone(), await someone(days_ago=29, missed=0)]
        for kw in ({"missed": 0}, {"after": None}, {"contact": "refused"}, {"days": -1},
                   {"sets": ", status = 'paused'"}, {"sets": ", contact_sent_at = NOW()"}):
            await someone(**kw)
        await forget_old_locations(db, now)
        assert [r["user_id"] for r in await db.fetch(
            "SELECT user_id FROM self_care WHERE last_location_enc IS NOT NULL ORDER BY 1")] == kept
        assert await db.fetchval("SELECT count(last_location_at) FROM self_care") == 2
    with_db(body)
