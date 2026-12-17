"""[저장된 메시지 보내기]와 하루 메일 수 알림 — 실제 Postgres + 가짜 메일 업체."""
from datetime import datetime, timedelta, timezone

import pytest

import config
from services import mail_service
from services import self_care_guard as guard
from services import self_care_message as message
from services import self_care_outbox as outbox
from services.self_care_crypto import decrypt_json, encrypt_json
from tests.test_schedule_claim_pg import pytestmark, run  # noqa: F401
from tests.test_self_care_daily_pg import SEOUL, beat, pushes, row, start, with_db  # noqa: F401
from tests.test_self_care_mail_pg import HER, HIM, add_contact, link, mails, page
from tests.test_self_care_pg import BODY, SC, FakeResend, add_me, call, env  # noqa: F401

PATH = f"{SC}/message"


def soon(minutes=1):
    return datetime.now(timezone.utc) + timedelta(minutes=minutes)


def refuse_for(monkeypatch, errors):
    """주소별로 실패하게 한다. errors의 값은 던질 MailError."""
    real = message.send_mail

    async def fake(**kw):
        if kw["to"] in errors:
            raise errors[kw["to"]]
        return await real(**kw)
    monkeypatch.setattr(message, "send_mail", fake)


async def statuses(db):
    return [r["status"] for r in await db.fetch("SELECT status FROM self_care_messages WHERE kind = 'message' ORDER BY id")]


def test_saved_text_goes_out_before_we_say_it_was_sent():
    async def body(db):
        uid, token = await start(db, proof=datetime.now(SEOUL))
        before = await row(db, uid)
        assert await call("POST", PATH, token, {}) == (200, {"sent": True})
        (m,) = mails()
        assert m["to"] == [HER] and m["subject"] == "[안부] 길동님이 보낸 메시지입니다"
        assert m["text"].startswith(
            "길동님이 직접 보낸 메시지입니다.\n아래는 길동님이 미리 저장해 둔 글입니다.\n\n─────────\n전화해 줘.\n─────────\n\n"
            "[더 이상 받지 않기]\nhttps://anbu.test/c/")
        assert dict(await row(db, uid)) == dict(before)  # 본인 확인도 연락 기록도 아니다
        assert await db.fetchval("SELECT count(payload_enc) FROM self_care_messages") == 0
        await page("POST", link(m))
        assert (await call("POST", PATH, token, {"message": "다른 글"}))[0] == 400  # 받을 분이 모두 거절했다
        assert len(mails()) == 1
    with_db(body)


def test_text_changed_just_for_this_time():
    async def body(db):
        uid, token = await start(db)
        where = encrypt_json({"lat": 37.5, "lng": 127.1, "accuracy": 20, "captured_at": "2026-12-14T05:10:00Z"})
        await db.execute("UPDATE self_care SET last_location_enc = $1", where)
        assert (await call("POST", PATH, token, {"message": " 지금 병원이야. "}))[0] == 200
        text = mails()[0]["text"]
        assert text.startswith("길동님이 직접 보낸 메시지입니다.\n\n─────────\n지금 병원이야.\n─────────\n\n📍 마지막 위치 확인 · 12월 14일 오후 2:10\n")
        assert "지금 계신 곳이 아닐 수 있습니다." in text
        assert decrypt_json((await row(db, uid))["profile_enc"])["message"] == "전화해 줘."
        for bad in ("", "  ", "www.naver.com 봐", "가" * 2501):
            assert (await call("POST", PATH, token, {"message": bad}))[0] == 400
        assert len(mails()) == 1
    with_db(body)


def test_others_get_it_from_the_queue_even_after_the_person_is_confirmed(monkeypatch, pushes):
    async def body(db):
        uid, token = await start(db)
        await add_contact(db, uid)
        monkeypatch.setattr(outbox, "send_mail", message.send_mail)
        assert (await call("POST", PATH, token, {}))[0] == 200
        assert len(mails()) == 1 and await statuses(db) == ["sent", "sending"]
        assert (await call("POST", f"{SC}/confirm", token, {}))[0] == 200
        await call("POST", f"{SC}/pause", token)
        await guard.set_hold(db, True, soon(0))
        await guard.set_stop(db, True, soon(0))
        await outbox.send_waiting(soon())
        assert len(mails(HER)) == len(mails(HIM)) == 1 and await statuses(db) == ["sent", "sent"]
    with_db(body)


def test_a_rejected_address_does_not_stop_the_next_one(monkeypatch):
    async def body(db):
        uid, token = await start(db)
        await add_contact(db, uid)
        refuse_for(monkeypatch, {HER: mail_service.MailError("422", rejected=True)})
        assert (await call("POST", PATH, token, {}))[0] == 200
        assert mails(HIM) and await statuses(db) == ["failed", "sent"]
    with_db(body)


@pytest.mark.parametrize("rejected,code", [(True, 400), (False, 503)])
def test_nothing_goes_out_later_when_we_said_it_failed(monkeypatch, rejected, code):
    async def body(db):
        uid, token = await start(db)
        await add_contact(db, uid)
        error = mail_service.MailError("x", rejected=rejected)
        with monkeypatch.context() as m:
            refuse_for(m, {HER: error, HIM: error})
            assert (await call("POST", PATH, token, {}))[0] == code
        await outbox.send_waiting(soon(60))
        assert mails() == [] and set(await statuses(db)) == {"failed" if rejected else "canceled"}
        assert await db.fetchval("SELECT count(payload_enc) FROM self_care_messages") == 0
        assert (await call("POST", PATH, token, {}))[0] == 200  # 다시 누르면 간다
    with_db(body)


def test_waits_once_when_the_provider_says_slow_down(monkeypatch):
    async def body(db):
        _, token = await start(db)
        real, errors = message.send_mail, [mail_service.MailError("429", limited=True)]

        async def fake(**kw):
            if errors:
                raise errors.pop()
            return await real(**kw)
        monkeypatch.setattr(message, "send_mail", fake)
        assert (await call("POST", PATH, token, {}))[0] == 200 and len(mails()) == 1
    with_db(body)


def test_pressing_again_without_an_answer_sends_only_once_and_five_times_a_day():
    async def body(db):
        _, token = await start(db)
        for _ in range(3):
            assert (await call("POST", PATH, token, {}))[0] == 200
        assert len(mails()) == 1
        for i in range(4):
            assert (await call("POST", PATH, token, {"message": f"글 {i}"}))[0] == 200
        assert (await call("POST", PATH, token, {"message": "여섯 번째"}))[0] == 409
        assert len(mails()) == 5
        await db.execute("UPDATE self_care_messages SET created_at = created_at - INTERVAL '3 minutes'")
        assert (await call("POST", PATH, token, {}))[0] == 409
        await db.execute("UPDATE self_care_messages SET created_at = created_at - INTERVAL '1 day'")
        assert (await call("POST", PATH, token, {}))[0] == 200 and len(mails()) == 6
    with_db(body)


def test_who_cannot_send(monkeypatch):
    async def body(db):
        _, token = await start(db, days=-1)
        assert (await call("POST", PATH, token, {}))[0] == 402
        _, solo = await start(db, after=None)
        assert (await call("POST", PATH, solo, {}))[0] == 400
        _, gone = await start(db)
        await call("DELETE", SC, gone)
        assert (await call("POST", PATH, gone, {}))[0] == 404
        _, busy = await start(db)
        monkeypatch.setattr(mail_service, "_in_request", mail_service._MAX_IN_REQUEST)
        assert (await call("POST", PATH, busy, {}))[0] == 503
        assert (await call("POST", f"{SC}/verify-email", busy, {"email": "new@example.com"}))[0] == 503
        assert mails() == [] and mail_service._in_request == mail_service._MAX_IN_REQUEST
    with_db(body)


# ─────────────────────────── 하루 메일 수 ───────────────────────────

def test_seventy_mails_a_day_is_told_once(monkeypatch):
    alerts = []

    async def fake(text):
        alerts.append(text)
    monkeypatch.setattr(guard, "notify_attention", fake)
    monkeypatch.setattr(config, "MAIL_DAILY_ALERT", 2)
    day = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)

    async def add(db, n, sent_at, status="sent"):
        await db.execute(
            """INSERT INTO self_care_messages (kind, channel, dedupe_key, status, sent_at, created_at)
               SELECT 'self', 'email', gen_random_uuid()::text, $2, $3, $3::timestamptz - INTERVAL '1 hour' FROM generate_series(1, $1)""",
            n, status, sent_at)

    async def body(db):
        _, token = await start(db)
        await add(db, 5, day - timedelta(seconds=1))      # 어제 나간 것
        await add(db, 5, day, "failed")
        await add(db, 1, day)
        assert (await call("POST", f"{SC}/verify-email", token, {"email": "new@example.com"}))[0] == 200
        now = day + timedelta(hours=23, minutes=59)
        await guard.check_daily_mail(now)
        assert alerts == []
        await add(db, 1, day)
        for _ in range(3):
            await guard.check_daily_mail(now)
        assert len(alerts) == 1 and "2통을 넘음 (3통)" in alerts[0]
        await guard.check_daily_mail(now + timedelta(minutes=1))  # 다음 날은 다시 센다
        assert len(alerts) == 1
        await add(db, 3, day + timedelta(days=1))
        await guard.check_daily_mail(day + timedelta(days=1, hours=1))
        assert len(alerts) == 2
        monkeypatch.setattr(config, "MAIL_DAILY_ALERT", 0)
        await add(db, 9, day + timedelta(days=2))
        await guard.check_daily_mail(day + timedelta(days=2, hours=1))
        assert len(alerts) == 2
    with_db(body)


# ─────────────────────────── 시험 메일·미리 보기 ───────────────────────────

WHERE = {"lat": 37.5, "lng": 127.1, "accuracy": 20, "captured_at": "2026-12-14T05:10:00Z"}


def test_test_mail_shows_me_what_they_would_get_and_cannot_refuse(monkeypatch):
    async def body(db):
        uid, token = await start(db)
        await db.execute("UPDATE self_care SET last_location_enc = $1", encrypt_json(WHERE))
        before = await row(db, uid)
        assert await call("POST", f"{SC}/test-email", token) == (200, {"sent": True})
        (m,) = mails()
        assert m["to"] == [f"me{uid}@example.com"]
        assert m["subject"] == "[시험] [안부] 길동님의 안부가 5일째 확인되지 않았습니다"
        assert m["text"].startswith("시험 메일입니다. 연락받을 분께는 이렇게 전달됩니다.\n\n길동님의 안부가 5일째 확인되지 않았습니다.\n")
        assert "maps/search" in m["text"] and m["text"].endswith("\n\n더 이상 받지 않기\n")
        assert "/c/" not in m["text"] + m["html"] and await db.fetchval("SELECT count(*) FROM self_care_links") == 0
        assert dict(await row(db, uid)) == dict(before)
        assert (await call("POST", PATH, token, {"message": "하나"}))[0] == 200  # 메시지 횟수와 서로 따로 센다
        for _ in range(4):
            assert (await call("POST", f"{SC}/test-email", token))[0] == 200
        assert (await call("POST", f"{SC}/test-email", token))[0] == 409 and len(mails()) == 6
        assert (await call("POST", PATH, token, {}))[0] == 200

        _, solo = await start(db, after=None)
        assert (await call("POST", f"{SC}/test-email", solo))[0] == 400
        _, late = await start(db, days=-1)
        assert (await call("POST", f"{SC}/test-email", late))[0] == 402
        _, down = await start(db)
        FakeResend.fail = (500, "x")
        assert (await call("POST", f"{SC}/test-email", down))[0] == 503
        FakeResend.fail = None
        await outbox.send_waiting(soon(60))
        assert len(mails()) == 7  # 실패했다고 답한 것은 나중에도 나가지 않는다
    with_db(body)


def test_preview_is_the_contact_mail_without_addresses_and_saves_nothing():
    async def body(db):
        _, new = await add_me(db)
        ask = {**BODY, "contact_after_days": 7, "email_token": None, "consent_version": None}
        code, got = await call("POST", f"{SC}/preview", new, ask)
        assert code == 200 and got == {
            "subject": "[안부] 길동님의 안부가 7일째 확인되지 않았습니다",
            "body": "길동님의 안부가 7일째 확인되지 않았습니다.\n아래는 길동님이 이런 경우 미리 작성한 글입니다.\n\n"
                    "─────────\n영희야, 전화해 줘.\n─────────\n\n더 이상 받지 않기"}
        assert await db.fetchval("SELECT count(*) FROM self_care") == await db.fetchval("SELECT count(*) FROM self_care_links") == 0

        uid, token = await start(db)
        await db.execute("UPDATE self_care SET last_location_enc = $1", encrypt_json(WHERE))
        got = (await call("POST", f"{SC}/preview", token, {**ask, "message": "고치는 중"}))[1]
        assert "고치는 중" in got["body"] and "http" not in got["body"]
        assert "📍 마지막 위치 확인 · 12월 14일 오후 2:10\n길동님이 마지막으로" in got["body"]
        assert "📍" not in (await call("POST", f"{SC}/preview", token, {**ask, "include_location": False}))[1]["body"]
        await db.execute("UPDATE self_care SET include_location = FALSE")  # 저장된 값이 아니라 화면의 체크를 따른다
        assert "📍" in (await call("POST", f"{SC}/preview", token, ask))[1]["body"]
        assert decrypt_json((await row(db, uid))["profile_enc"])["message"] == "전화해 줘."
        for bad in ({"message": "naver.com"}, {"nickname": " "}, {"contact_after_days": 1}, {"contacts": []}):
            assert (await call("POST", f"{SC}/preview", token, {**ask, **bad}))[0] == 400
        assert mails() == []
    with_db(body)
