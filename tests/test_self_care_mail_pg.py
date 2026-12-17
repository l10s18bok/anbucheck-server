"""셀프케어 메일 — 본인 메일·연락 메일·무사 메일·확인 페이지. 실제 Postgres + 가짜 메일 업체, 시각은 앞당겨 돌린다."""
import re
from datetime import datetime, timedelta

import pytest

from i18n.messages import MESSAGES
from services import self_care_daily as daily
from services import self_care_outbox as outbox
from services.self_care_crypto import decrypt_json, encrypt_json
from services.self_care_mail import contact_mail
from tests.test_schedule_claim_pg import pytestmark, run  # noqa: F401
from tests.test_self_care_daily_pg import (  # noqa: F401
    CHECK, D0, DAY, SEOUL, alive_server, beat, days_pass, pushes, row, start, with_db,
)
from tests.test_self_care_pg import BODY, SC, FakeResend, call, env  # noqa: F401

HER, HIM = "her@example.com", "him@example.com"


def nine(n):
    """첫째 날부터 n일 동안 확인되지 않았을 때 연락하는 시각."""
    return datetime(2026, 12, 14, 9, 0, tzinfo=SEOUL) + n * DAY


async def tick(db, now):
    await alive_server(db, now)
    await daily.run(now)


async def add_contact(db, uid, email=HIM, position=1):
    await db.execute(
        "INSERT INTO self_care_contacts (user_id, position, method, value_enc) VALUES ($1, $2, 'email', $3)",
        uid, position, encrypt_json({"value": email}))


def mails(to=None):
    return [m for m in FakeResend.mails if to is None or m["to"] == [to]]


def link(mail):
    return re.search(r"https://anbu\.test(/c/[\w-]+)", mail["text"])[1]


async def page(method, path):
    """확인 페이지 → (상태 코드, 글자만)."""
    from main import app
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)
    await app({
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "scheme": "http",
        "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "", "headers": [],
        "client": ("127.0.0.1", 1), "server": ("test", 80)}, receive, send)
    html = b"".join(m.get("body", b"") for m in sent).decode()
    return sent[0]["status"], " ".join(re.sub(r"<[^>]+>", " ", re.sub(r"<title>.*?</style>", "", html)).split())


async def contacted(db, n=2, extra=None):
    """n일 동안 소식이 없어 연락이 나간 사람. 앱·페이지 요청은 실제 시각을 쓰므로 날짜를 지금에 맞춰 둔다."""
    uid, token = await start(db, after=n)
    if extra:
        await add_contact(db, uid, extra)
    await days_pass(n)
    await tick(db, nine(n))
    return uid, token


# ─────────────────────────── 본인 메일 ───────────────────────────

def test_which_days_get_my_mail():
    def days(n):
        return [d for d in range(1, n + 3) if outbox.wants_self_mail(d, n)]
    assert [days(n) for n in (2, 5, 6)] == [[2], [5], [6]]
    assert days(7) == [1, 2, 3, 4, 5, 6, 7] and days(30) == [24, 25, 26, 27, 28, 29, 30]
    assert not outbox.wants_self_mail(3, None)


def test_five_days_from_first_silence_to_safe_news(pushes):
    async def body(db):
        uid, token = await start(db, after=5)
        await days_pass(4)
        assert mails() == []
        await days_pass(1, CHECK + 4 * DAY)
        await tick(db, CHECK + 4 * DAY + timedelta(minutes=5))  # 다시 돌아도 한 통
        (mine,) = mails()
        assert mine["to"] == [f"me{uid}@example.com"] and mine["subject"] == "길동님, 괜찮으세요?"
        assert mine["text"].startswith(
            "5일째 안부가 확인되지 않았습니다.\n\n괜찮으시면 아래를 눌러 주세요. "
            "내일 오전 9시까지 확인되지 않으면 미리 정한 분께 연락드립니다.\n\n[괜찮아요]\nhttps://anbu.test/c/")
        assert ">괜찮아요</a>" in mine["html"]

        await tick(db, nine(5) - timedelta(minutes=1))
        assert len(mails()) == 1  # 9시 전에는 연락하지 않는다
        count = len(pushes)
        for m in (0, 1, 30):
            await tick(db, nine(5) + timedelta(minutes=m))
        (hers,) = mails(HER)
        assert hers["subject"] == "[안부] 길동님의 안부가 5일째 확인되지 않았습니다"
        assert hers["text"].startswith(
            "길동님의 안부가 5일째 확인되지 않았습니다.\n아래는 길동님이 이런 경우 미리 작성한 글입니다.\n\n"
            "─────────\n전화해 줘.\n─────────\n\n길동님의 안부가 다시 확인되면 메일로 알려 드리겠습니다.\n\n"
            "[더 이상 받지 않기]\nhttps://anbu.test/c/")
        assert [p["title"] for p in pushes[count:]] == ["💗 걱정이 되어 연락을 드렸어요"]
        assert (await row(db, uid))["contact_sent_at"] == nine(5)

        await days_pass(3, CHECK + 5 * DAY)  # 그 뒤로는 매일 알림만, 메일은 더 없다
        assert len(mails()) == 2
        await beat(db, uid, CHECK + 8 * DAY - timedelta(hours=2, minutes=-12))
        await tick(db, CHECK + 8 * DAY)
        await tick(db, CHECK + 8 * DAY + timedelta(minutes=1))
        assert [m["subject"] for m in mails(HER)][1:] == ["[안부] 길동님의 안부가 확인되었습니다"]
        assert mails(HER)[1]["text"] == (
            "12월 22일 오후 6:12에 길동님의 안부가 다시 확인되었습니다.\n\n살펴 주셔서 감사합니다.\n")
        # 안부가 먼저 왔어도 앱을 열면 연락했던 일과 무사 소식을 함께 알린다
        res = (await call("POST", f"{SC}/confirm", token, {"locale": "ko_KR"}))[1]
        assert res["contact_sent_at"] and res["safe_sent"] is True
    with_db(body)


def test_thirty_days_gets_seven_mails_with_the_contact_date():
    async def body(db):
        await start(db, after=30)
        await days_pass(30)
        assert [m["text"][:4] for m in mails()] == ["24일째", "25일째", "26일째", "27일째", "28일째", "29일째", "30일째"]
        assert "1월 13일 오전 9시까지" in mails()[0]["text"] and "내일 오전 9시까지" in mails()[-1]["text"]
        assert len({m["key"] for m in mails()}) == 7
    with_db(body)


def test_no_mail_on_a_day_the_server_was_down():
    async def body(db):
        uid, _ = await start(db, after=7)
        await days_pass(1)
        await db.execute("UPDATE self_care_clock SET last_tick_at = $1", CHECK + DAY - timedelta(minutes=100))
        await daily.run(CHECK + DAY)
        assert (await row(db, uid))["missed_days"] == 1 and len(mails()) == 1
    with_db(body)


def test_nobody_to_contact_means_no_mail_to_me_either():
    async def body(db):
        await start(db, after=None)
        await start(db, after=2, contact="refused")
        await days_pass(3)
        await tick(db, nine(3))
        assert mails() == []
    with_db(body)


# ─────────────────────────── 연락 메일 ───────────────────────────

@pytest.mark.parametrize("how", ["app", "heartbeat", "pause", "expired", "refused"])
def test_not_contacted_if_something_changed_overnight(how):
    async def body(db):
        uid, token = await start(db, after=2)
        await days_pass(2)
        assert (await row(db, uid))["contact_due_at"] == nine(2)
        if how == "app":
            await call("POST", f"{SC}/confirm", token, {})
        elif how == "heartbeat":
            await beat(db, uid, nine(2) - timedelta(minutes=1), key="recovery_2026-12-16")
        elif how == "pause":
            await call("POST", f"{SC}/pause", token)
        elif how == "expired":
            await db.execute("UPDATE subscriptions SET expires_at = $2 WHERE user_id = $1", uid, CHECK)
        else:
            await db.execute("UPDATE self_care_contacts SET status = 'refused' WHERE user_id = $1", uid)
        await tick(db, nine(2))
        assert mails(HER) == []
        if how == "refused":
            assert (await row(db, uid))["contact_due_at"] is None
    with_db(body)


def test_confirmed_while_the_mail_was_waiting():
    """대기열에 들어간 뒤, 업체가 막혀 있는 사이에 확인되면 보내지 않는다."""
    async def body(db):
        uid, _ = await start(db, after=2)
        await days_pass(2)
        FakeResend.fail = (500, "internal_server_error")
        await tick(db, nine(2))
        r = await row(db, uid)
        assert r["contact_queued_at"] == nine(2) and r["contact_sent_at"] is None
        await beat(db, uid, nine(2) + timedelta(seconds=30), key="recovery_2026-12-16")
        FakeResend.fail = None
        await tick(db, nine(2) + timedelta(minutes=5))
        assert mails(HER) == []
        kept = await db.fetch("SELECT status, payload_enc FROM self_care_messages WHERE kind = 'contact'")
        assert [tuple(k) for k in kept] == [("canceled", None)]
    with_db(body)


def test_failed_mail_is_sent_again_with_the_same_key(pushes):
    async def body(db):
        uid, _ = await start(db, after=2)
        await add_contact(db, uid)
        await days_pass(2)
        FakeResend.fail = (500, "internal_server_error")
        count = len(pushes)
        await tick(db, nine(2))
        waiting = await db.fetch("SELECT dedupe_key, payload_enc FROM self_care_messages WHERE kind = 'contact'")
        assert len(waiting) == 2 and len(pushes) == count  # 나가지 않았으니 "연락드렸어요"도 없다
        FakeResend.fail = None
        await tick(db, nine(2) + timedelta(seconds=30))
        assert mails(HER) == []  # 다음 시도는 1분 뒤
        await tick(db, nine(2) + timedelta(minutes=1))
        assert len(mails(HER)) == len(mails(HIM)) == 1 and len(pushes) == count + 1
        assert {m["key"] for m in mails() if m["to"][0] in (HER, HIM)} == {w["dedupe_key"] for w in waiting}
        assert decrypt_json(waiting[0]["payload_enc"])["text"] in [m["text"] for m in mails()]
    with_db(body)


def test_still_retrying_in_the_evening_does_not_plan_a_second_contact():
    async def body(db):
        uid, _ = await start(db, after=2)
        await days_pass(2)
        FakeResend.fail = (500, "internal_server_error")
        await tick(db, nine(2))
        await days_pass(1, CHECK + 2 * DAY)
        r = await row(db, uid)
        assert r["missed_days"] == 3 and r["contact_queued_at"] and r["contact_due_at"] is None
        FakeResend.fail = None
        await tick(db, CHECK + 2 * DAY + timedelta(minutes=31))
        await tick(db, nine(3))
        assert len(mails(HER)) == 1
    with_db(body)


def test_daily_limit_stops_this_round_and_keeps_the_rest():
    async def body(db):
        for _ in range(3):
            await start(db, after=2)
        await days_pass(2)
        FakeResend.fail = (429, "daily_quota_exceeded")
        await tick(db, nine(2))
        tried = await db.fetchval("SELECT count(*) FROM self_care_messages WHERE kind = 'contact' AND attempts > 0")
        assert tried == 1
        FakeResend.fail = None
        await tick(db, nine(2) + timedelta(minutes=2))
        assert len(mails(HER)) == 3
    with_db(body)


def test_if_every_mail_fails_contact_is_tried_again_next_day():
    async def body(db):
        uid, _ = await start(db, after=2)
        await days_pass(2)
        FakeResend.fail = (422, "validation_error")
        await tick(db, nine(2))
        r = await row(db, uid)
        assert r["contact_queued_at"] is None and r["contact_sent_at"] is None
        FakeResend.fail = None
        await days_pass(1, CHECK + 2 * DAY)
        assert (await row(db, uid))["contact_due_at"] == nine(3)
        await tick(db, nine(3))
        (hers,) = mails(HER)
        assert "3일째" in hers["subject"] and (await row(db, uid))["contact_sent_at"] == nine(3)
    with_db(body)


def test_answer_lost_after_the_mail_was_accepted():
    """업체가 받았는데 답이 끊겼다 — 같은 열쇠와 같은 내용으로 다시 보내 한 통만 간다."""
    async def body(db):
        uid, _ = await start(db, after=2)
        await days_pass(2)
        FakeResend.fail = (500, "lost")
        await tick(db, nine(2))
        assert (await row(db, uid))["contact_sent_at"] is None
        FakeResend.fail = None
        await tick(db, nine(2) + timedelta(minutes=1))
        assert len(mails(HER)) == 1 and (await row(db, uid))["contact_sent_at"]
    with_db(body)


def test_a_mail_the_provider_never_took_is_not_called_sent():
    """첫날 받는 분의 메일이 끝내 실패했다면, 다음 날 것은 새 메일로 나가야 한다."""
    async def body(db):
        uid, _ = await start(db, after=2)
        await days_pass(2)
        FakeResend.fail = (500, "lost")
        await tick(db, nine(2))
        FakeResend.mails.clear()
        await tick(db, nine(2) + timedelta(hours=23))  # 포기
        FakeResend.fail = None
        await days_pass(1, CHECK + 3 * DAY)
        await tick(db, nine(4))
        assert len(mails(HER)) == 1 and "3일째" in mails(HER)[0]["subject"]
    with_db(body)


def test_giving_up_before_the_key_expires():
    async def body(db):
        uid, _ = await start(db, after=2)
        await days_pass(2)
        FakeResend.fail = (500, "internal_server_error")
        await tick(db, nine(2))
        await tick(db, nine(2) + timedelta(hours=23))
        assert await db.fetchval("SELECT status FROM self_care_messages WHERE kind = 'contact'") == "failed"
        assert (await row(db, uid))["contact_queued_at"] is None
    with_db(body)


def test_late_contact_is_rescheduled_not_sent_at_night():
    """서버가 하루 종일 멈췄거나 구독이 한참 뒤에 되살아났다 — 밤에 보내지 않고 다음 아침으로 다시 잡는다."""
    async def body(db):
        uid, _ = await start(db, after=2)
        await days_pass(2)
        await tick(db, nine(2) + timedelta(hours=12, minutes=1))  # 21:01 — 같은 날 판정도 여기서 한다
        assert mails(HER) == [] and (await row(db, uid))["missed_days"] == 3
        await days_pass(1, CHECK + 3 * DAY)
        assert (await row(db, uid))["contact_due_at"] == nine(4)
        await tick(db, nine(4))
        assert "4일째" in mails(HER)[0]["subject"]
    with_db(body)


def test_public_address_missing_sends_nothing(monkeypatch, pushes):
    async def body(db):
        uid, _ = await start(db, after=2)
        monkeypatch.delenv("PUBLIC_BASE_URL")
        await days_pass(2)
        assert (await row(db, uid))["missed_days"] == 2 and len(pushes) == 2  # 세기와 알림은 계속된다
        await tick(db, nine(2))
        assert mails() == [] and (await row(db, uid))["contact_due_at"] == nine(2)
        monkeypatch.setenv("PUBLIC_BASE_URL", "https://anbu.test")
        await tick(db, nine(2) + timedelta(minutes=1))
        assert len(mails(HER)) == 1
    with_db(body)


def test_one_broken_person_does_not_stop_others():
    async def body(db):
        bad, _ = await start(db, after=2)
        good, _ = await start(db, after=2)
        await db.execute("UPDATE self_care SET profile_enc = 'x' WHERE user_id = $1", bad)
        await days_pass(2)
        await tick(db, nine(2))
        assert len(mails(HER)) == 1 and len(mails(f"me{good}@example.com")) == 1
        assert (await row(db, bad))["missed_days"] == 2
    with_db(body)


def test_last_location_only_when_allowed():
    async def body(db):
        where = encrypt_json({"lat": 37.5, "lng": 127.1, "accuracy": 20, "captured_at": "2026-12-14T05:10:00Z"})
        a, _ = await start(db, after=2)
        b, _ = await start(db, after=2)
        await db.execute("UPDATE self_care SET last_location_enc = $1, include_location = user_id = $2", where, a)
        await days_pass(2)
        await tick(db, nine(2))
        with_place, without = sorted(mails(HER), key=lambda m: "📍" not in m["text"])
        assert ("─────────\n\n📍 마지막 위치 확인 · 12월 14일 오후 2:10\nhttps://www.google.com/maps/search/?api=1&query=37.5,127.1\n"
                "길동님이 마지막으로 저장한 위치입니다. 지금 계신 곳이 아닐 수 있습니다.\n\n길동님의") in with_place["text"]
        assert "📍" not in without["text"] and "위치" not in without["html"]
    with_db(body)


def test_what_people_wrote_cannot_become_html():
    mail = contact_mail("ko_KR", "<b>길동</b>", 5, "<script>x</script>\n둘째 줄 {days}", location=None, refuse_url="https://a/c/t")
    assert "<script>" not in mail.html and "<b>" not in mail.html and "&lt;script&gt;" in mail.html
    assert "둘째 줄 {days}" in mail.text


# ─────────────────────────── 무사 메일 ───────────────────────────

def test_safe_news_only_to_those_who_were_contacted():
    async def body(db):
        uid, token = await start(db, after=2)
        await add_contact(db, uid)
        await days_pass(2)
        real = outbox.send_mail

        async def only_her(**kw):
            if kw["to"] == HIM:
                raise outbox.MailError("Resend 422", rejected=True)
            return await real(**kw)
        outbox.send_mail = only_her
        try:
            await tick(db, nine(2))
        finally:
            outbox.send_mail = real
        assert (await row(db, uid))["contact_sent_at"]
        await beat(db, uid, nine(2) + timedelta(hours=1), key="recovery_2026-12-16")
        # 1분 안에 연락처를 지워도 소식은 간다
        await db.execute("DELETE FROM self_care_contacts WHERE user_id = $1", uid)
        await tick(db, nine(2) + timedelta(hours=1, minutes=1))
        await tick(db, nine(2) + timedelta(hours=1, minutes=2))
        assert len(mails(HER)) == 2 and mails(HIM) == []
        assert await db.fetchval("SELECT count(*) FROM self_care_messages WHERE payload_enc IS NOT NULL") == 0
    with_db(body)


def test_quitting_after_contact_still_tells_them_and_erases_the_rest():
    async def body(db):
        uid, token = await contacted(db)
        assert (await call("DELETE", SC, token))[0] == 204
        left = await db.fetch("SELECT kind FROM self_care_messages WHERE payload_enc IS NOT NULL")
        assert [r["kind"] for r in left] == ["safe"]
        assert await db.fetchval("SELECT count(*) FROM self_care_links WHERE kind = 'alive'") == 0
        await outbox.send_waiting(datetime.now(SEOUL) + timedelta(minutes=1))
        assert [m["subject"] for m in mails(HER)][1:] == ["[안부] 길동님의 안부가 확인되었습니다"]
    with_db(body)


def test_withdrawal_before_contact_sends_nothing():
    async def body(db):
        uid, token = await start(db, after=2)
        await days_pass(2)
        FakeResend.fail = (500, "x")
        await tick(db, nine(2))
        FakeResend.fail = None
        assert (await call("DELETE", "/api/v1/users/me", token))[0] in (200, 204)
        await tick(db, nine(2) + timedelta(minutes=10))
        assert mails(HER) == [] and await db.fetchval("SELECT count(payload_enc) FROM self_care_messages") == 0
    with_db(body)


def test_an_old_record_that_arrives_after_contact_also_counts_as_safe():
    """연락한 뒤 뒤늦게 도착한 지난 기록 — 무사 소식을 전하고, 다시 끊기면 또 연락할 수 있다."""
    async def body(db):
        uid, _ = await contacted(db)  # 12/16 09:00 연락
        await days_pass(2, CHECK + 2 * DAY)  # 16·17일도 소식 없음
        await beat(db, uid, CHECK + 4 * DAY - timedelta(hours=8), key="2026-12-16_18:00")  # 18일 낮에 16일 기록 도착
        assert (await row(db, uid))["missed_days"] == 1
        await tick(db, CHECK + 4 * DAY - timedelta(hours=7))
        assert len(mails(HER)) == 2
        assert mails(HER)[1]["text"].startswith("12월 18일 오후 1:00에 ")  # 기록의 날짜만 아는 값(23:59)을 적지 않는다
        await days_pass(1, CHECK + 4 * DAY)  # 18일 → 둘째 날
        assert (await row(db, uid))["contact_due_at"] == nine(5)
        await tick(db, nine(5))
        assert len(mails(HER)) == 3
    with_db(body)


# ─────────────────────────── 확인 페이지 ───────────────────────────

def test_opening_the_page_changes_nothing_pressing_confirms():
    async def body(db):
        uid, _ = await start(db, after=3)
        await days_pass(3)
        path = link(mails()[0])
        for method in ("GET", "HEAD", "GET"):
            assert (await page(method, path))[0] == 200
        assert (await page("GET", path))[1] == "안부 아래 버튼을 눌러야 안부가 확인됩니다. 괜찮아요"
        assert (await row(db, uid))["missed_days"] == 3
        for _ in range(2):  # 두 번 눌러도 같다
            assert await page("POST", path) == (200, "안부 안부가 확인되었습니다. 미리 정한 분께는 연락하지 않습니다.")
        r = await row(db, uid)
        assert r["missed_days"] == 0 and r["contact_due_at"] is None
        await tick(db, nine(3))
        assert mails(HER) == []
    with_db(body)


def test_pressing_after_contact_says_they_were_told():
    async def body(db):
        uid, token = await contacted(db)
        for _ in range(2):
            assert await page("POST", link(mails()[0])) == (200, "안부 안부가 확인되었습니다. 무사하다는 소식도 전했습니다.")
        assert await db.fetchval("SELECT count(*) FROM self_care_messages WHERE kind = 'safe'") == 1
        res = (await call("POST", f"{SC}/confirm", token, {}))[1]
        assert res["contact_sent_at"] and res["safe_sent"] is True  # 앱을 열면 연락한 일을 알린다
    with_db(body)


def test_page_does_not_say_we_will_not_contact_when_we_already_did():
    async def body(db):
        uid, _ = await contacted(db)
        await page("POST", link(mails(HER)[0]))  # 받은 분이 거절해 무사 소식을 보낼 곳이 없다
        assert await page("POST", link(mails()[0])) == (200, "안부 안부가 확인되었습니다.")
        assert await db.fetchval("SELECT count(*) FROM self_care_messages WHERE kind = 'safe'") == 0
    with_db(body)


def test_refusing_lasts_even_after_registering_again():
    async def body(db):
        uid, token = await contacted(db, extra=HIM)
        path = link(mails(HER)[0])
        assert await page("GET", path) == (200, "안부 더 이상 받지 않기")
        assert await db.fetchval("SELECT count(*) FROM self_care_refusals") == 0
        for _ in range(2):
            assert (await page("POST", path))[0] == 200
        assert (await row(db, uid))["missed_days"] == 2  # 받는 분이 눌러도 본인이 확인된 것은 아니다
        states = await db.fetch("SELECT status FROM self_care_contacts WHERE user_id = $1 ORDER BY position", uid)
        assert [s["status"] for s in states] == ["refused", "ok"]
        await call("POST", f"{SC}/confirm", token, {})
        await outbox.send_waiting(datetime.now(SEOUL) + timedelta(minutes=1))
        assert len(mails(HER)) == 1 and len(mails(HIM)) == 2  # 거절한 분께는 무사 소식도 보내지 않는다

        await call("DELETE", SC, token)
        assert (await page("POST", path))[0] == 200  # 그만둔 뒤에 눌러도 남는다
        await db.execute("UPDATE self_care_refusals SET refused_at = NOW()")
        code, _ = await call("PUT", SC, token, {**BODY, "contacts": []})
        assert code == 200
        from services.self_care_crypto import make_email_token
        code, saved = await call("PUT", SC, token, {
            **BODY, "contacts": [{"method": "email", "value": HER.upper()}],
            "email_token": make_email_token(uid, BODY["my_email"])})
        assert code == 200 and saved["contacts"][0]["status"] == "refused"
    with_db(body)


def test_unknown_or_expired_link(monkeypatch):
    async def body(db):
        await start(db, after=2)
        await days_pass(2)
        path = link(mails()[0])
        assert (await page("POST", "/c/nothing"))[0] == 410
        await db.execute("UPDATE self_care_links SET expires_at = NOW()")
        assert (await page("GET", path))[0] == (await page("POST", path))[0] == 410
        monkeypatch.setenv("SELF_CARE_ENABLED", "")
        assert (await page("GET", path))[0] == 404
    with_db(body)


def test_nothing_personal_is_readable_in_the_database():
    async def body(db):
        uid, _ = await start(db, after=2)
        await days_pass(2)
        FakeResend.fail = (500, "x")
        await tick(db, nine(2))
        dump = ""
        for t in ("self_care", "self_care_contacts", "self_care_messages", "self_care_links"):
            dump += str([dict(r) for r in await db.fetch(f"SELECT * FROM {t}")])
        for secret in (HER, "example.com", "길동", "전화해", link(mails()[0])[3:]):
            assert secret not in dump
    with_db(body)


def test_every_language_has_every_text():
    keys = [k for k in MESSAGES["ko_KR"] if k.startswith(("mail_self_care", "page_self_care"))]
    assert len(keys) >= 19
    for locale, texts in MESSAGES.items():
        for k in keys:
            assert k in texts, (locale, k)
            assert set(re.findall(r"{(\w+)}", texts[k])) == set(re.findall(r"{(\w+)}", MESSAGES["ko_KR"][k])), (locale, k)


def test_link_token_is_not_written_to_the_access_log():
    import logging

    import main  # noqa: F401 — 필터를 거는 곳
    rec = logging.LogRecord("uvicorn.access", 20, "", 0, '%s - "%s %s HTTP/%s" %d', ("1.1.1.1", "GET", "/c/SECRET", "1.1", 200), None)
    for f in logging.getLogger("uvicorn.access").filters:
        f.filter(rec)
    assert rec.getMessage() == '1.1.1.1 - "GET /c/… HTTP/1.1" 200'
