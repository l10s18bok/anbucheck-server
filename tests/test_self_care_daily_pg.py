"""셀프케어 날짜 세기·매일 묻는 알림·본인 확인 — 실제 Postgres, 시각은 앞당겨 돌린다.

시험 목록은 앱 저장소 `.ref/나를-위한-안부-화면과-문구.md` §4 「꼭 볼 경우」. 실행 방법은 tests/test_schedule_claim_pg.py와 같다.
"""
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

import config  # noqa: F401
from i18n.dates import month_day
from i18n.messages import MESSAGES
from services import self_care_daily as daily
from services.self_care_crypto import encrypt_json
from services.self_care_daily import build_message, pick_message
from tests.test_schedule_claim_pg import UTC, pytestmark, run  # noqa: F401
from tests.test_self_care_pg import SC, add_me, call, env  # noqa: F401

SEOUL = ZoneInfo("Asia/Seoul")
DAY = timedelta(days=1)
D0 = datetime(2026, 12, 13, 18, 1, tzinfo=SEOUL)   # 마지막으로 확인된 때. 예약시각은 18:00
CHECK = datetime(2026, 12, 14, 20, 0, tzinfo=SEOUL)  # 첫째 날의 판정 시각


@pytest.fixture(autouse=True)
def pushes(monkeypatch):
    """보낸 알림을 모은다. fail이 True면 FCM이 받지 않은 것처럼 False."""
    box = type("Box", (list,), {"fail": False})()

    async def fake(token, platform, title, body, *, ttl_seconds):
        if box.fail:
            return False
        box.append({"token": token, "platform": platform, "title": title, "body": body, "ttl": ttl_seconds})
        return True
    monkeypatch.setattr(daily, "push_self_care_check", fake)
    return box


async def start(db, *, after=5, tz="Asia/Seoul", proof=D0, days=400, contact="ok", **device):
    """등록을 마친 사용자 → (user_id, 토큰). after=None이면 solo."""
    uid, token = await add_me(db, days=days)
    await db.execute(
        """INSERT INTO self_care (user_id, locale, contact_after_days, last_proof_at, profile_enc)
           VALUES ($1, 'ko_KR', $2, $3, $4)""",
        uid, after, proof,
        encrypt_json({"my_email": f"me{uid}@example.com", "nickname": "길동", "message": "전화해 줘."}) if after else None)
    if after:
        await db.execute(
            """INSERT INTO self_care_contacts (user_id, position, method, value_enc, status)
               VALUES ($1, 0, 'email', $2, $3)""", uid, encrypt_json({"value": "her@example.com"}), contact)
    await db.execute(
        "UPDATE devices SET timezone = $2, last_seen = $3, locale = 'ko_KR', platform = $4, fcm_token = $5 WHERE user_id = $1",
        uid, tz, proof, device.get("platform", "android"), device.get("fcm", f"tok-{uid}"))
    return uid, token


async def row(db, uid):
    return await db.fetchrow("SELECT * FROM self_care WHERE user_id = $1", uid)


async def beat(db, uid, at, *, suspicious=False, key=None, battery=None):
    """안부 1건. key를 주지 않으면 그날의 정시 전송이다. 서버 시각을 at으로 바꿔 처리한다."""
    import services.heartbeat_service as hs

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return at.astimezone(tz or timezone.utc)
    real, hs.datetime = hs.datetime, Clock
    try:
        device_id = await db.fetchval("SELECT device_id FROM devices WHERE user_id = $1", uid)
        return await hs.process_heartbeat(db, uid, {
            "device_id": device_id, "timestamp": at.isoformat(), "suspicious": suspicious, "battery_level": battery,
            "scheduled_key": key or f"{at.astimezone(SEOUL):%Y-%m-%d}_18:00"})
    finally:
        hs.datetime = real


async def days_pass(n, first=CHECK):
    """첫째 날부터 n일 동안 매일 판정 시각에 돈다. 그사이의 매분 실행은 '장애 아님'으로 표시만 한다."""
    import database
    for i in range(n):
        now = first + i * DAY
        async with database.get_pool().acquire() as db:
            await alive_server(db, now)
        await daily.run(now)


async def alive_server(db, now):
    await db.execute(
        """INSERT INTO self_care_clock VALUES (1, $1) ON CONFLICT (id) DO UPDATE SET last_tick_at = $1""",
        now - timedelta(minutes=1))


def with_db(fn):
    async def body(database):
        async with database.get_pool().acquire() as db:
            await fn(db)
    run(body)


# ─────────────────────────── 문구 ───────────────────────────

def stages(n, upto):
    short = {"first": "첫", "mid1": "①", "mid2": "②", "notice": "예고", "last": "끝"}
    return [short[pick_message(d, n, contacted=False, heartbeat_came=False)[0].split("_")[3]] for d in range(1, upto + 1)]


def test_order_of_messages_for_each_number_of_days():
    assert stages(2, 2) == ["첫", "끝"]
    assert stages(3, 3) == ["첫", "①", "끝"]
    assert stages(4, 4) == ["첫", "①", "②", "끝"]
    assert stages(5, 5) == ["첫", "①", "예고", "②", "끝"]
    assert stages(7, 7) == ["첫", "①", "②", "①", "예고", "②", "끝"]
    for n in (30, 48, 90):
        s = stages(n, n)
        assert s[0] == "첫" and s[-1] == "끝" and s[n - 3] == "예고" and s.count("예고") == 1
        middle = [x for x in s if x in "①②"]
        assert all(a != b for a, b in zip(middle, middle[1:])), n  # 번갈아
    # 연락할 곳이 없으면 연락을 예고하지 않는다
    assert set(stages(None, 40)) == {"첫", "①", "②"}


def test_korean_text_matches_the_approved_table():
    def text(missed, n=30, today=date(2027, 1, 11), contacted=False, came=False):
        return build_message("ko_KR", missed, n, today, contacted=contacted, heartbeat_came=came)
    assert text(1) == ("💗 오늘 괜찮으세요?", "오늘은 아직 안부가 확인되지 않았어요.")
    assert text(1, came=True)[1] == "오늘은 활동 기록이 없어 마음이 쓰여요."
    assert text(2) == ("💗 이틀째 소식이 없어 걱정이 돼요", "별일 없으신 거죠?")
    assert text(3) == ("💗 3일째 소식을 기다리고 있어요", "잘 지내시는지 궁금해요.")
    assert text(4)[0] == "💗 4일째 소식이 없어 걱정이 돼요"
    assert text(28) == ("💗 28일째 소식이 없어 많이 걱정돼요", "1월 13일까지 소식이 없으면 미리 정해 두신 분께 연락드릴게요.")
    assert text(30) == ("💗 아직 소식이 없어 정말 걱정돼요", "내일 오전 9시까지 소식이 없으면 미리 정해 두신 분께 연락드릴게요.")
    assert text(31, contacted=True)[0] == "💗 오늘도 소식을 기다리고 있어요"


def test_every_language_has_every_message_and_no_leftover_placeholder():
    keys = [k for k in MESSAGES["ko_KR"] if k.startswith(("push_self_care_", "self_care_confirm_")) and not k.endswith("_two")]
    assert len(keys) == 17
    for locale, messages in MESSAGES.items():
        for k in keys:
            assert k in messages, (locale, k)
        for missed in (1, 2, 3, 28, 30, 31):
            for contacted in (False, True):
                title, body = build_message(locale, missed, 30, date(2027, 1, 11), contacted=contacted, heartbeat_came=False)
                assert title.startswith("💗 ") and "{" not in title + body, (locale, missed)
                assert contacted or missed in (1, 30, 31) or (str(missed) in title or locale == "ko_KR"), (locale, missed)
        # 본문 속 버튼 글자가 이모지까지 들어 있다(글자는 앱 self_care_ok_action과 같다)
        for k in ("push_self_care_contacted_body", "push_self_care_after_body"):
            assert any(b in messages[k] for b in ("[👌 ", "[👍 ", "[😊 ")), (locale, k)


def test_month_day_is_written_like_the_app():
    d = date(2027, 1, 13)
    assert [month_day(x, d) for x in ("ko_KR", "en_US", "ja_JP", "de_DE", "pt_BR", "vi_VN", "fr_FR", "xx")] == [
        "1월 13일", "Jan 13", "1月13日", "13. Jan.", "13 de jan.", "13 thg 1", "13 janv.", "Jan 13"]
    for locale in MESSAGES:
        assert all(month_day(locale, date(2027, m, 1)) for m in range(1, 13)), locale


# ─────────────────────────── 날짜 세기 ───────────────────────────

def test_counts_once_a_day_and_sets_contact_at_next_morning_9(pushes):
    async def body(db):
        uid, _ = await start(db, after=5)
        await alive_server(db, CHECK - timedelta(minutes=1))
        await daily.run(CHECK - timedelta(minutes=1))
        assert (await row(db, uid))["missed_days"] == 0 and pushes == []  # 아직 2시간이 안 됐다
        for m in (0, 1, 2, 200):  # 매분 돌아도, 서버를 껐다 켜도 한 번
            await alive_server(db, CHECK + timedelta(minutes=m))
            await daily.run(CHECK + timedelta(minutes=m))
        assert (await row(db, uid))["missed_days"] == 1 and len(pushes) == 1
        await days_pass(4, CHECK + DAY)
        r = await row(db, uid)
        assert r["missed_days"] == 5 and r["contact_sent_at"] is None
        assert r["contact_due_at"] == datetime(2026, 12, 19, 9, 0, tzinfo=SEOUL)
        assert [p["title"].split(" ", 1)[1][:8] for p in pushes] == [
            "오늘 괜찮으세요", "이틀째 소식이 ", "3일째 소식이 ", "4일째 소식을 ", "아직 소식이 없"]
        assert "12월 18일까지" in pushes[2]["body"]
        assert pushes[0]["ttl"] == 23 * 3600 and pushes[4]["ttl"] == 13 * 3600  # 마지막 날 것은 다음 날 9시까지
        await days_pass(1, CHECK + 5 * DAY)  # 연락이 늦어져 예정 시각이 지난 날에도 잠든 폰에 닿을 만큼 보관한다
        assert pushes[5]["ttl"] == 23 * 3600
    with_db(body)


@pytest.mark.parametrize("n", [2, 3, 4, 5, 30, 48, 90])
def test_contact_day_for_each_setting(n, pushes):
    async def body(db):
        uid, _ = await start(db, after=n)
        await days_pass(n - 1)
        assert (await row(db, uid))["contact_due_at"] is None
        await days_pass(1, CHECK + (n - 1) * DAY)
        assert (await row(db, uid))["contact_due_at"] == datetime(2026, 12, 14, 9, 0, tzinfo=SEOUL) + n * DAY
        assert len(pushes) == n
    with_db(body)


def test_silent_days_and_missing_days_are_counted_together(pushes):
    async def body(db):
        uid, _ = await start(db)
        await days_pass(1)
        await beat(db, uid, CHECK + DAY - timedelta(hours=2), suspicious=True)
        await days_pass(2, CHECK + DAY)
        assert (await row(db, uid))["missed_days"] == 3
        # 첫날이 "안부는 왔지만 흔적 없음"이면 문구가 다르다
        other, _ = await start(db, proof=D0 + 3 * DAY)
        await beat(db, other, CHECK + 3 * DAY - timedelta(hours=2), suspicious=True)
        await days_pass(1, CHECK + 3 * DAY)
        assert (await row(db, other))["missed_days"] == 1
        assert [p["body"] for p in pushes if p["token"] == f"tok-{other}"] == ["오늘은 활동 기록이 없어 마음이 쓰여요."]
    with_db(body)


def test_low_battery_does_not_stop_counting():
    async def body(db):
        uid, _ = await start(db, after=3)
        await db.execute("UPDATE devices SET battery_level = 3 WHERE user_id = $1", uid)
        await days_pass(3)
        assert (await row(db, uid))["missed_days"] == 3 and (await row(db, uid))["contact_due_at"]
    with_db(body)


def test_local_time_of_the_phone_is_used(pushes):
    async def body(db):
        la = ZoneInfo("America/Los_Angeles")
        uid, _ = await start(db, after=2, tz="America/Los_Angeles", proof=datetime(2026, 12, 13, 18, 1, tzinfo=la))
        bad, _ = await start(db, after=2, tz="Mars/Base")  # 잘못된 시간대 1건이 전체를 멈추지 않는다(서울로 본다)
        await days_pass(1)
        assert (await row(db, bad))["missed_days"] == 1 and (await row(db, uid))["missed_days"] == 0
        first = datetime(2026, 12, 14, 20, 0, tzinfo=la)
        await alive_server(db, first - timedelta(minutes=1))
        await daily.run(first - timedelta(minutes=1))
        assert (await row(db, uid))["missed_days"] == 0
        await days_pass(2, first)
        assert (await row(db, uid))["contact_due_at"] == datetime(2026, 12, 16, 9, 0, tzinfo=la)
    with_db(body)


def test_who_is_not_counted(pushes):
    async def body(db):
        paused, _ = await start(db)
        await db.execute("UPDATE self_care SET status = 'paused' WHERE user_id = $1", paused)
        expired, _ = await start(db)
        await db.execute("UPDATE subscriptions SET expires_at = $2 WHERE user_id = $1", expired, CHECK + DAY)
        off, _ = await start(db)
        await db.execute("UPDATE users SET invite_code = NULL WHERE id = $1", off)
        seen_today, _ = await start(db, proof=datetime(2026, 12, 14, 0, 5, tzinfo=SEOUL))
        await days_pass(1)
        counted = {u: (await row(db, u))["missed_days"] for u in (paused, expired, off, seen_today)}
        assert counted == {paused: 0, expired: 1, off: 0, seen_today: 0}
        # 세는 도중 구독이 끝나면 멈춘다
        await days_pass(3, CHECK + DAY)
        assert (await row(db, expired))["missed_days"] == 1
        assert sum(p["token"] == f"tok-{expired}" for p in pushes) == 1
    with_db(body)


def test_solo_and_all_refused_never_hear_about_contacting(pushes):
    async def body(db):
        solo, _ = await start(db, after=None)
        refused, _ = await start(db, after=3, contact="refused")
        await days_pass(6)
        for uid in (solo, refused):
            r = await row(db, uid)
            assert r["missed_days"] == 6 and r["contact_due_at"] is None
        assert len(pushes) == 12 and not any("연락드릴게요" in p["body"] for p in pushes)
    with_db(body)


def test_a_day_the_server_was_down_is_not_counted(pushes):
    async def body(db):
        uid, _ = await start(db)
        await days_pass(1)
        # 둘째 날 17:50~19:30 멈춤 — 예약시각 트리거가 나가지 못했다
        day2 = CHECK + DAY
        await db.execute("UPDATE self_care_clock SET last_tick_at = $1", day2 - timedelta(minutes=130))
        await daily.run(day2 - timedelta(minutes=30))
        await daily.run(day2)
        assert (await row(db, uid))["missed_days"] == 1 and len(pushes) == 1
        # 셋째 날은 하루 종일 멈춤, 넷째 날 아침에 켜짐 → 셋째 날도 세지 않고 넷째 날은 센다
        morning = day2 + DAY + timedelta(hours=12)
        await db.execute("UPDATE self_care_clock SET last_tick_at = $1", day2 + timedelta(hours=1))
        await daily.run(morning)
        assert (await row(db, uid))["missed_days"] == 1
        await days_pass(1, day2 + 2 * DAY)
        assert (await row(db, uid))["missed_days"] == 2
    with_db(body)


def test_short_restart_near_check_time_still_counts():
    async def body(db):
        uid, _ = await start(db)
        await db.execute("INSERT INTO self_care_clock VALUES (1, $1)", CHECK - timedelta(minutes=10))
        await daily.run(CHECK + timedelta(minutes=40))  # 50분 멈췄지만 판정 전 10분뿐이다
        assert (await row(db, uid))["missed_days"] == 1
    with_db(body)


def test_push_is_retried_without_counting_again(pushes):
    async def body(db):
        uid, _ = await start(db)
        pushes.fail = True
        await days_pass(1)
        assert (await row(db, uid))["missed_days"] == 1 and pushes == []
        pushes.fail = False
        await daily.run(CHECK + timedelta(minutes=1))
        await daily.run(CHECK + timedelta(minutes=2))
        assert len(pushes) == 1 and (await row(db, uid))["missed_days"] == 1
    with_db(body)


def test_phone_without_push_token_is_still_counted(pushes):
    async def body(db):
        uid, _ = await start(db, after=2, fcm=None)
        await days_pass(2)
        assert (await row(db, uid))["contact_due_at"] and pushes == []
    with_db(body)


def test_push_on_the_evening_of_the_contact_day_too(pushes):
    """연락한 날 저녁에도 묻는다 — 아침 알림은 그날 안부 전송 성공 때 지워질 수 있다(2026-12-30)."""
    async def body(db):
        uid, _ = await start(db, after=2)
        await days_pass(2)
        # 셋째 날 09:00에 연락이 나갔다
        await db.execute("UPDATE self_care SET contact_sent_at = $2, contact_due_at = NULL WHERE user_id = $1",
                         uid, datetime(2026, 12, 16, 9, 0, tzinfo=SEOUL))
        await days_pass(1, CHECK + 2 * DAY)
        assert len(pushes) == 3 and pushes[2]["title"] == "💗 오늘도 소식을 기다리고 있어요"
        await days_pass(1, CHECK + 3 * DAY)
        assert len(pushes) == 4 and pushes[3]["title"] == "💗 오늘도 소식을 기다리고 있어요"
        r = await row(db, uid)
        assert r["missed_days"] == 4 and r["contact_due_at"] is None  # 연락은 한 번만
    with_db(body)


# ─────────────────────────── 본인 확인 ───────────────────────────

def test_confirm_from_the_app_and_button():
    async def body(db):
        uid, t = await start(db, after=3)
        assert (await call("POST", f"{SC}/confirm", (await add_me(db))[1], {}))[0] == 404
        assert await call("POST", f"{SC}/confirm", t, {"locale": "ko_KR"}) == (
            200, {"missed_days": 0, "message": "", "contact_sent_at": None})
        for missed, message in ((2, "다행이에요. 소식 들으니 마음이 놓여요."), (3, "정말 다행이에요. 많이 기다렸어요.")):
            await db.execute("UPDATE self_care SET missed_days = $2, contact_due_at = NOW() WHERE user_id = $1", uid, missed)
            status, res = await call("POST", f"{SC}/confirm", t, {})  # iPhone 버튼은 언어 없이 보낼 수 있다
            assert (status, res["missed_days"], res["message"]) == (200, missed, message)
            r = await row(db, uid)
            assert r["missed_days"] == 0 and r["contact_due_at"] is None
            assert datetime.now(UTC) - r["last_proof_at"] < timedelta(minutes=1)
        assert (await call("GET", SC, t))[1]["missed_days"] == 0
    with_db(body)


def test_confirm_does_not_resume_a_paused_user():
    async def body(db):
        uid, t = await start(db)
        await db.execute("UPDATE self_care SET status = 'paused' WHERE user_id = $1", uid)
        assert (await call("POST", f"{SC}/confirm", t, {}))[0] == 200
        assert (await row(db, uid))["status"] == "paused"
    with_db(body)


def test_confirming_the_night_before_cancels_contact_and_counting_restarts(pushes):
    async def body(db):
        uid, _ = await start(db, after=2)
        await days_pass(2)
        assert (await row(db, uid))["contact_due_at"]
        await beat(db, uid, CHECK + DAY + timedelta(hours=3))  # 마지막 날 밤 11시
        r = await row(db, uid)
        assert r["missed_days"] == 0 and r["contact_due_at"] is None
        await daily.run(CHECK + DAY + timedelta(hours=3, minutes=1))
        assert (await row(db, uid))["missed_days"] == 0
        await days_pass(1, CHECK + 2 * DAY)
        assert (await row(db, uid))["missed_days"] == 1 and pushes[-1]["title"] == "💗 오늘 괜찮으세요?"
    with_db(body)


def test_which_heartbeats_confirm():
    async def body(db):
        uid, _ = await start(db)
        await days_pass(2)
        await beat(db, uid, CHECK + DAY + timedelta(minutes=5), suspicious=True)
        assert (await row(db, uid))["missed_days"] == 2
        at = CHECK + 2 * DAY - timedelta(hours=10)
        await beat(db, uid, at, key=f"recovery_{at:%Y-%m-%d}")
        assert (await row(db, uid))["missed_days"] == 0
    with_db(body)


def test_a_late_record_confirms_only_up_to_its_own_day():
    async def body(db):
        uid, _ = await start(db, after=3)
        await days_pass(3)  # 14·15·16일
        assert (await row(db, uid))["contact_due_at"]
        await beat(db, uid, CHECK + 2 * DAY + timedelta(hours=12), key="2026-12-15_18:00")  # 17일 아침에 온 15일 기록
        r = await row(db, uid)
        assert r["missed_days"] == 1 and r["contact_due_at"] is None  # 16일만 남는다
        assert r["last_proof_at"].astimezone(SEOUL).date() == date(2026, 12, 15)
        await days_pass(1, CHECK + 3 * DAY)
        assert (await row(db, uid))["missed_days"] == 2  # 어제 기록이 오늘 확인으로 바뀌지 않는다
    with_db(body)


def test_after_contact_the_app_hears_about_it_even_if_a_heartbeat_came_first():
    async def body(db):
        uid, t = await start(db, after=2)
        await days_pass(2)
        sent = datetime(2026, 12, 16, 0, 0, tzinfo=UTC)
        await db.execute("UPDATE self_care SET contact_sent_at = $2, contact_due_at = NULL WHERE user_id = $1", uid, sent)
        await beat(db, uid, CHECK + 2 * DAY - timedelta(hours=1))
        res = (await call("POST", f"{SC}/confirm", t, {"locale": "ko_KR"}))[1]
        assert res["contact_sent_at"] == "2026-12-16T00:00:00Z" and res["message"] == "정말 다행이에요. 많이 기다렸어요."
        assert (await call("POST", f"{SC}/confirm", t, {}))[1]["contact_sent_at"] is None  # 한 번만 알린다
    with_db(body)


def test_next_silence_can_contact_again():
    """연락한 뒤 안부로만 확인되고 앱을 열지 않아도, 다음에 또 끊기면 다시 연락할 수 있어야 한다."""
    async def body(db):
        uid, _ = await start(db, after=2)
        await days_pass(2)
        await db.execute("UPDATE self_care SET contact_sent_at = NOW(), contact_due_at = NULL WHERE user_id = $1", uid)
        await beat(db, uid, CHECK + 2 * DAY - timedelta(hours=2))
        await days_pass(2, CHECK + 3 * DAY)
        r = await row(db, uid)
        assert r["contact_sent_at"] is None and r["contact_due_at"] == datetime(2026, 12, 19, 9, 0, tzinfo=SEOUL)
    with_db(body)


def test_heartbeat_is_saved_even_if_self_care_breaks(monkeypatch):
    import services.self_care_alive as alive

    async def boom(*a):
        raise RuntimeError("깨짐")
    monkeypatch.setattr(alive, "confirm_alive", boom)

    async def body(db):
        uid, _ = await start(db)
        assert (await beat(db, uid, CHECK))["status"] == "ok"
        assert await db.fetchval("SELECT count(*) FROM heartbeat_logs") == 1
        assert await db.fetchval("SELECT last_seen FROM devices WHERE user_id = $1", uid) == CHECK
    with_db(body)


# ─────────────────────────── 기존 알림과의 관계 ───────────────────────────

def test_replaces_the_plus_2h_notice_only_when_it_will_ask(monkeypatch):
    import services.push_service as ps
    import services.scheduler as sch
    sent = []

    async def fake(token, locale="ko_KR"):
        sent.append(token)
        return True
    monkeypatch.setattr(ps, "push_subject_safety_net", fake)

    async def body(db):
        async def missed(uid):
            sent.clear()
            await sch._process_missed_heartbeat(db, {
                "user_id": uid, "platform": "android", "fcm_token": "t", "locale": "ko_KR", "battery_level": None,
                "last_seen": D0, "local_midnight": datetime(2026, 12, 14, tzinfo=SEOUL)})
            return len(sent)
        uid, _ = await start(db)
        assert await missed(uid) == 0
        await db.execute("UPDATE self_care SET status = 'paused' WHERE user_id = $1", uid)
        # 멈췄고 구독 중인 보호자도 없다 — 받을 사람이 없어 안내도 보내지 않는다(services/no_receiver)
        assert await missed(uid) == 0
        await db.execute("UPDATE self_care SET status = 'active', last_proof_at = $2 WHERE user_id = $1", uid, CHECK)
        assert await missed(uid) == 1  # 앱으로는 확인됐지만 오늘 안부는 안 갔다
        await db.execute("UPDATE self_care SET last_proof_at = $2 WHERE user_id = $1", uid, D0)
        await db.execute("UPDATE subscriptions SET plan = 'expired' WHERE user_id = $1", uid)
        # 구독이 끝나 나를 위한 안부가 멈췄다(지켜보는 보호자도 없음) — 받을 사람이 없어 안내도 보내지 않는다(no_receiver)
        assert await missed(uid) == 0
        await db.execute("UPDATE subscriptions SET plan = 'yearly' WHERE user_id = $1", uid)
        monkeypatch.setenv("SELF_CARE_ENABLED", "")
        assert await missed(uid) == 1
    with_db(body)


def test_job_is_registered_only_when_switched_on(monkeypatch):
    import services.scheduler as sch
    monkeypatch.setattr(sch, "scheduler", sch.AsyncIOScheduler(timezone="Asia/Seoul"))
    monkeypatch.setenv("SELF_CARE_ENABLED", "")
    assert "self_care" not in {j.id for j in sch.setup_scheduler().get_jobs()}
    monkeypatch.setenv("SELF_CARE_ENABLED", "true")
    assert "self_care" in {j.id for j in sch.setup_scheduler().get_jobs()}


def test_push_payloads(monkeypatch):
    """Android는 앱이 버튼을 붙일 수 있는 v2로, iPhone은 정시 트리거와 겹치지 않는 자리로 보낸다."""
    import asyncio
    from firebase_admin import messaging
    import services.push_service as ps
    out = []
    monkeypatch.setattr(ps, "_get_messaging", lambda: messaging)
    monkeypatch.setattr(ps, "_send_android_v2_blocking", lambda m: (out.append(m), (200, ""))[1])
    monkeypatch.setattr(messaging, "send", lambda m: out.append(m))

    async def go():
        assert await ps.push_self_care_check("a" * 20, "android", "제목", "본문", ttl_seconds=100)
        assert await ps.push_self_care_check("i" * 20, "ios", "제목", "본문", ttl_seconds=100)
        assert await ps.push_android_v2_trigger("a" * 20, "ko_KR", fire_date="2026-12-14")
    asyncio.run(go())
    android, ios, trigger = out
    note = android["android_v2"]["remote_notification"]
    assert android["data"]["type"] == "self_care_check" and android["android_v2"]["ttl"] == "100s"
    assert note["mutable_content"] and note["notification"] == {
        "title": "제목", "body": "본문", "tag": "anbu_safety_net", "channel_id": "anbu_alerts", "sound": "default"}
    assert ios.data["type"] == "self_care_check" and ios.apns.payload.aps.mutable_content
    assert ios.apns.headers["apns-collapse-id"] == "anbu_self_care" and int(ios.apns.headers["apns-expiration"]) > 0
    # 기존 구제 트리거의 내용은 그대로다
    assert trigger["data"]["type"] == "heartbeat_push_v2" and trigger["data"]["fire_date"] == "2026-12-14"
    assert trigger["android_v2"]["ttl"] == "7200s"
    assert trigger["android_v2"]["remote_notification"]["notification"]["title"] == "💗 안부 확인이 필요합니다"
