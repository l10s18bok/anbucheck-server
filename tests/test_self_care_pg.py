"""셀프케어("나를 위한 안부") 등록·수정과 이메일 인증번호 — 실제 Postgres + 가짜 메일 업체.

앱이 부르는 주소와 본문 그대로 ASGI로 부른다(httpx가 없어 TestClient 대신 아래 call을 쓴다).
실행 방법·안전장치는 tests/test_schedule_claim_pg.py와 같다(TEST_DATABASE_URL 없으면 건너뜀, 로컬만).
⚠️ config가 .env를 읽어 실제 Resend 열쇠와 Discord 주소가 들어오므로, env fixture가 전부 가짜로 덮는다.
"""
import asyncio
import json
import re
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from cryptography.fernet import Fernet

import config  # noqa: F401 — .env를 먼저 읽게 해서 아래 fixture가 마지막에 덮도록 한다
from i18n.messages import MESSAGES
from tests.test_schedule_claim_pg import add_device, pytestmark, run  # noqa: F401

ME, HER = "gildong@example.com", "younghee@example.com"
BODY = {
    "contacts": [{"method": "email", "value": HER}], "my_email": ME, "nickname": "길동",
    "message": "영희야, 전화해 줘.", "contact_after_days": 5, "include_location": True,
    "locale": "ko_KR", "consent_version": 1,
}


class FakeResend(BaseHTTPRequestHandler):
    """Resend 흉내 — 받은 메일을 모으고, fail에 (코드, 이름)을 넣으면 그대로 거절한다."""
    mails: list = []
    fail = None
    accepted: dict = {}  # 실제 업체처럼 같은 열쇠는 한 번만 받는다(내용이 다르면 409)

    def do_POST(self):
        mail = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        key = self.headers["Idempotency-Key"]
        if key in self.accepted:
            same = self.accepted[key] == mail
            code, body = (200, {"id": "re_same"}) if same else (409, {"name": "invalid_idempotent_request"})
        elif self.fail:
            code, body = self.fail[0], {"name": self.fail[1], "message": f"bad {mail['to'][0]}"}
            if self.fail[1] == "lost":  # 받아 놓고 답이 끊긴 경우
                self.accepted[key] = mail
                self.mails.append({**mail, "key": key})
        else:
            self.accepted[key] = mail
            self.mails.append({**mail, "key": self.headers["Idempotency-Key"], "auth": self.headers["Authorization"]})
            code, body = 200, {"id": f"re_{len(self.mails)}"}
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


@pytest.fixture(autouse=True)
def env(monkeypatch):
    FakeResend.mails, FakeResend.fail, FakeResend.accepted = [], None, {}
    server = HTTPServer(("127.0.0.1", 0), FakeResend)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("SELF_CARE_ENABLED", "true")
    monkeypatch.setenv("SELF_CARE_ENC_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("MAIL_BACKEND", "resend")
    monkeypatch.setenv("RESEND_API_KEY", "test-key")
    monkeypatch.setenv("RESEND_API_URL", f"http://127.0.0.1:{server.server_port}/emails")
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://anbu.test/")
    monkeypatch.setattr("services.self_care_outbox._GAP_SECONDS", 0)
    yield
    server.shutdown()
    server.server_close()


async def call(method, path, token, body=None, headers=None):
    """앱 요청 1건 → (상태 코드, JSON)."""
    from main import app
    raw = b"" if body is None else json.dumps(body).encode()
    path, _, query = path.partition("?")
    sent = []

    async def receive():
        return {"type": "http.request", "body": raw, "more_body": False}

    async def send(message):
        sent.append(message)

    await app({
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "scheme": "http",
        "path": path, "raw_path": path.encode(), "query_string": query.encode(), "root_path": "",
        "headers": [(b"authorization", f"Bearer {token}".encode()), (b"content-type", b"application/json"),
                    *((k.encode(), v.encode()) for k, v in (headers or {}).items())],
        "client": ("127.0.0.1", 1), "server": ("test", 80),
    }, receive, send)
    data = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return sent[0]["status"], json.loads(data) if data else None


SC = "/api/v1/self-care"


async def add_me(db, *, days=90, plan="free_trial", platform=None, invite=True, role="guardian"):
    """구독 중인 G+S 사용자 → (user_id, 토큰)."""
    uid, _ = await add_device(db, role=role, invite=invite)
    if role == "guardian":
        await db.execute(
            """INSERT INTO subscriptions (user_id, plan, expires_at, platform)
               VALUES ($1, $2, NOW() + make_interval(days => $3), $4)""", uid, plan, days, platform)
    return uid, await db.fetchval("SELECT device_token FROM users WHERE id = $1", uid)


def last_code():
    return re.search(r"\d{6}", FakeResend.mails[-1]["subject"]).group()


async def verified(token, email=ME):
    assert (await call("POST", f"{SC}/verify-email", token, {"email": email, "locale": "ko_KR"}))[0] == 200
    status, body = await call("POST", f"{SC}/verify-email/confirm", token, {"email": email, "code": last_code()})
    assert status == 200
    return body["token"]


async def register(token, **kw):
    status, body = await call("PUT", SC, token, {**BODY, "email_token": await verified(token), **kw})
    assert status == 200, body
    return body


def with_db(fn):
    async def body(database):
        async with database.get_pool().acquire() as db:
            await fn(db)
    run(body)


# ─────────────────────────── 등록·수정 ───────────────────────────

def test_register_read_edit_and_encrypted_at_rest():
    async def body(db):
        uid, t = await add_me(db)
        assert await call("GET", f"{SC}?locale=ko_KR", t) == (
            200, {"status": "none", "options": {"methods": ["email"], "countries": []}})

        saved = await register(t)
        assert saved["status"] == "active" and saved["stopped_reason"] is None
        assert (saved["nickname"], saved["my_email"], saved["message"]) == ("길동", ME, BODY["message"])
        assert saved["contacts"] == [{"method": "email", "value": HER, "country": None, "status": "ok", "status_at": None}]
        assert (saved["contact_after_days"], saved["missed_days"], saved["level"]) == (5, 0, "normal")
        assert (saved["heartbeat_hour"], saved["heartbeat_minute"]) == (18, 0) and len(saved["weekly_steps"]) == 7
        assert saved["last_location"] is None and saved["include_location"] is True
        assert (await call("GET", SC, t))[1] == saved

        # DB 어디에도 평문이 없다
        for table in ("self_care", "self_care_contacts", "self_care_messages", "self_care_email_codes"):
            dump = str([tuple(r) for r in await db.fetch(f"SELECT * FROM {table}")])
            assert dump != "[]" and not any(s in dump for s in (ME, HER, "길동", "영희", last_code())), table

        # 수정 — 내 이메일이 그대로면(대소문자만 달라도) 확인표가 필요 없다. 동의 시각은 처음 것을 지킨다.
        before = await db.fetchrow("SELECT consent_at, email_verified_at, last_proof_at FROM self_care")
        status, edited = await call("PUT", SC, t, {
            **BODY, "my_email": ME.upper(), "contact_after_days": 48, "include_location": False,
            "contacts": [{"method": "email", "value": f"c{i}@example.com"} for i in range(5)]})
        assert status == 200 and edited["contact_after_days"] == 48 and edited["include_location"] is False
        assert [c["value"] for c in edited["contacts"]] == [f"c{i}@example.com" for i in range(5)]
        assert await db.fetchrow("SELECT consent_at, email_verified_at, last_proof_at FROM self_care") == before
    with_db(body)


def test_solo_needs_no_email_and_wipes_saved_text():
    async def body(db):
        _, t = await add_me(db)
        status, solo = await call("PUT", SC, t, {"contacts": [], "locale": "ko_KR"})
        assert status == 200 and solo["status"] == "active" and solo["contacts"] == []
        assert solo["contact_after_days"] is None and solo["my_email"] == ""

        await register(t)  # solo → 연락받을 분 추가
        assert (await call("PUT", SC, t, {"contacts": [], "locale": "ko_KR"}))[0] == 200
        r = await db.fetchrow("SELECT * FROM self_care")
        assert [r[k] for k in ("profile_enc", "contact_after_days", "consent_at", "email_verified_at")] == [None] * 4
        assert await db.fetchval("SELECT count(*) FROM self_care_contacts") == 0
        # 다시 추가하려면 이메일도 다시 인증한다
        assert (await call("PUT", SC, t, BODY))[0] == 410
    with_db(body)


@pytest.mark.parametrize("change", [
    {"contacts": [{"method": "email", "value": f"c{i}@example.com"} for i in range(6)]},
    {"contacts": [{"method": "email", "value": HER}, {"method": "email", "value": HER.upper()}]},
    {"contacts": [{"method": "email", "value": ME.upper()}]},
    {"contacts": [{"method": "sms", "value": "+82 10-1234-5678", "country": "KR"}]},
    {"contacts": [{"method": "email", "value": "a@b@example.com"}]},
    {"my_email": "길동@example.com"},
    {"nickname": " \n "},
    {"message": "여기로 와 줘 홈페이지naver.com"},
    {"message": "가" * 2501},
    {"message": ""},
    {"contact_after_days": 1}, {"contact_after_days": 91}, {"contact_after_days": None},
    {"consent_version": None},
])
def test_bad_input_is_rejected(change):
    async def body(db):
        _, t = await add_me(db)
        status, _ = await call("PUT", SC, t, {**BODY, "email_token": await verified(t), **change})
        assert status == 400
        assert await db.fetchval("SELECT count(*) FROM self_care") == 0
    with_db(body)


def test_text_the_app_accepts_is_accepted():
    async def body(db):
        _, t = await add_me(db)
        # 이메일 주소·날짜·소수점은 링크가 아니고, 이모지·결합 문자는 앱 기준 20자여도 코드포인트로는 더 길다
        saved = await register(t, nickname="👨‍👩‍👧‍👦" * 10 + " नमस्ते\n길동",
                               message="park@naver.com 으로 알려 줘. 12.25일, 3.5층")
        assert saved["nickname"].endswith("नमस्ते 길동")
    with_db(body)


def test_email_token_is_bound_to_person_address_and_time(monkeypatch):
    async def body(db):
        from services import self_care_crypto as crypto
        _, a = await add_me(db)
        _, b = await add_me(db)
        token = await verified(a)
        for who, change in ((a, {}), (b, {"email_token": token}), (a, {"email_token": "엉터리"}),
                            (a, {"email_token": token, "my_email": "other@example.com"})):
            assert (await call("PUT", SC, who, {**BODY, **change}))[0] == 410
        real = crypto.time.time
        monkeypatch.setattr(crypto.time, "time", lambda: real() + crypto.EMAIL_TOKEN_TTL_SECONDS + 1)
        assert (await call("PUT", SC, a, {**BODY, "email_token": token}))[0] == 410
        monkeypatch.setattr(crypto.time, "time", real)
        assert (await call("PUT", SC, a, {**BODY, "email_token": token}))[0] == 200
        # 저장된 암호문을 확인표로 쓸 수 없다
        enc = await db.fetchval("SELECT profile_enc FROM self_care")
        assert (await call("PUT", SC, b, {**BODY, "email_token": enc}))[0] == 410
    with_db(body)


def test_refused_contact_stays_refused_after_removing_and_reregistering():
    async def body(db):
        from services.self_care_crypto import keyed_hash
        from services.self_care_rules import contact_key
        uid, t = await add_me(db)
        _, other = await add_me(db)
        await register(t)
        await db.execute("INSERT INTO self_care_refusals VALUES ($1, $2)", uid, keyed_hash(contact_key("email", HER)))
        assert (await call("DELETE", SC, t))[0] == 204
        assert (await call("GET", SC, t))[1]["status"] == "none"
        for table in ("self_care", "self_care_contacts", "self_care_email_codes"):
            assert await db.fetchval(f"SELECT count(*) FROM {table}") == 0
        again = await register(t, contacts=[{"method": "email", "value": HER.upper()},
                                            {"method": "email", "value": "c@example.com"}])
        assert [c["status"] for c in again["contacts"]] == ["refused", "ok"]
        assert again["contacts"][0]["status_at"].endswith("Z")
        # 다른 사람이 같은 분을 등록한 것에는 영향이 없다
        assert (await register(other))["contacts"][0]["status"] == "ok"
    with_db(body)


def test_hash_and_text_survive_key_rotation(monkeypatch):
    async def body(db):
        import os
        from services.self_care_crypto import keyed_hash
        _, t = await add_me(db)
        saved = await register(t)
        before = keyed_hash("x")
        monkeypatch.setenv("SELF_CARE_ENC_KEY", f"{Fernet.generate_key().decode()},{os.environ['SELF_CARE_ENC_KEY']}")
        assert keyed_hash("x") == before
        assert (await call("GET", SC, t))[1] == saved
    with_db(body)


# ─────────────────────────── 구독·인원·스위치 ───────────────────────────

def test_expired_user_is_stopped_and_cannot_save_but_can_leave():
    async def body(db):
        _, t = await add_me(db)
        await register(t)
        for plan, platform, reason in (("free_trial", None, "trial"), ("expired", None, "trial"),
                                       ("expired", "ios", "subscription")):
            await db.execute("UPDATE subscriptions SET plan = $1, platform = $2, expires_at = NOW() - INTERVAL '1 minute'",
                             plan, platform)
            got = (await call("GET", SC, t))[1]
            assert (got["status"], got["stopped_reason"]) == ("stopped", reason)
        assert (await call("PUT", SC, t, BODY))[0] == 402
        assert (await call("DELETE", SC, t))[0] == 204
    with_db(body)


def test_me_counts_toward_the_five_people_limit():
    async def body(db):
        _, t = await add_me(db)
        codes = []
        for _ in range(5):
            uid, _ = await add_device(db)
            codes.append(await db.fetchval("SELECT invite_code FROM users WHERE id = $1", uid))

        async def link(code):
            return (await call("POST", "/api/v1/subjects/link", t, {"invite_code": code}))[0]

        for c in codes[:4]:
            assert await link(c) in (200, 201)
        assert (await call("GET", "/api/v1/subjects", t))[1]["can_add_more"] is True
        await register(t)
        assert (await call("GET", "/api/v1/subjects", t))[1]["can_add_more"] is False
        assert await link(codes[4]) == 400
        assert (await call("PUT", SC, t, BODY))[0] == 200  # 이미 등록한 사람의 수정은 인원과 무관
        await call("DELETE", SC, t)
        await db.execute("DELETE FROM rate_limits")  # 연결 요청 1분 5회 제한은 이 시험과 무관
        assert await link(codes[4]) in (200, 201)
        assert (await call("PUT", SC, t, {**BODY, "email_token": await verified(t, "x@example.com"),
                                          "my_email": "x@example.com"}))[0] == 409
    with_db(body)


def test_off_switch_missing_key_and_wrong_role(monkeypatch):
    async def body(db):
        _, t = await add_me(db)
        _, pure_guardian = await add_me(db, invite=False)
        _, subject = await add_me(db, role="subject")
        assert (await call("PUT", SC, pure_guardian, {"contacts": []}))[0] == 403
        assert (await call("GET", SC, pure_guardian))[1]["status"] == "none"
        assert (await call("GET", SC, subject))[0] == 403
        monkeypatch.setenv("SELF_CARE_ENC_KEY", "잘못된 열쇠")
        assert (await call("GET", SC, t))[0] == 404
        monkeypatch.setenv("SELF_CARE_ENC_KEY", Fernet.generate_key().decode())
        monkeypatch.setenv("SELF_CARE_ENABLED", "")
        for method, path in (("GET", SC), ("PUT", SC), ("POST", f"{SC}/verify-email")):
            assert (await call(method, path, t, {}))[0] == 404
    with_db(body)


def test_pause_keeps_settings_and_resume_starts_over():
    async def body(db):
        _, t = await add_me(db)
        assert (await call("POST", f"{SC}/pause", t))[0] == 404
        await register(t)
        await db.execute("UPDATE self_care SET missed_days = 3")
        assert (await call("POST", f"{SC}/resume", t))[0] == 200  # 쓰는 중에는 세던 날짜를 지우지 않는다
        got = (await call("GET", SC, t))[1]
        assert (got["missed_days"], got["level"]) == (3, "urgent")
        assert (await call("POST", f"{SC}/pause", t))[0] == 200
        assert (await call("PUT", SC, t, {**BODY, "contact_after_days": 10}))[1]["status"] == "paused"
        assert (await call("POST", f"{SC}/resume", t))[0] == 200
        got = (await call("GET", SC, t))[1]
        assert (got["status"], got["missed_days"], got["contact_after_days"]) == ("active", 0, 10)
    with_db(body)


def test_withdraw_and_disable_subject_remove_everything():
    async def body(db):
        _, a = await add_me(db)
        uid, b = await add_me(db)
        for t in (a, b):
            await register(t)
        await db.execute("INSERT INTO self_care_refusals VALUES ($1, 'h')", uid)
        assert (await call("DELETE", "/api/v1/users/disable-subject", a))[0] == 200
        assert (await call("GET", SC, a))[1]["status"] == "none"
        assert (await call("DELETE", "/api/v1/users/me", b))[0] == 204
        for table in ("self_care", "self_care_contacts", "self_care_email_codes", "self_care_refusals"):
            assert await db.fetchval(f"SELECT count(*) FROM {table}") == 0
        # 발송 횟수를 세는 기록만 이름표 없이 남았다가 이틀 뒤 지워진다
        assert await db.fetchval("SELECT count(*) FROM self_care_messages WHERE user_id IS NULL") == 1
        from services.scheduler import job_cleanup_old_logs
        await db.execute("UPDATE self_care_messages SET created_at = NOW() - INTERVAL '3 days'")
        await job_cleanup_old_logs()
        assert await db.fetchval("SELECT count(*) FROM self_care_messages") == 0
    with_db(body)


# ─────────────────────────── 이메일 인증번호 ───────────────────────────

def test_code_mail_contents():
    async def body(db):
        _, t = await add_me(db)
        assert await call("POST", f"{SC}/verify-email", t, {"email": f" {ME} ", "locale": "ko_KR"}) == (
            200, {"cooldown": 60, "expires": 600})
        mail = FakeResend.mails[-1]
        assert mail["to"] == [ME] and re.fullmatch(r"\[안부\] 인증번호 \d{6}", mail["subject"])
        assert mail["text"].startswith("'나를 위한 안부'") and f"\n\n{last_code()}\n\n" in mail["text"]
        assert mail["auth"] == "Bearer test-key" and mail["key"].startswith("verify:")
        assert tuple(await db.fetchrow("SELECT status, provider_id FROM self_care_messages")) == ("sent", "re_1")
    with_db(body)


def test_code_mail_is_translated_in_every_language():
    """get_message는 빠진 언어를 영어로 채우므로 표를 직접 본다."""
    assert len(MESSAGES) == 20
    for locale, messages in MESSAGES.items():
        body = messages["mail_self_care_code_body"]
        assert body.count("{code}") == 1, locale
        assert "://" not in body and "www" not in body, locale
        assert locale == "en_US" or body != MESSAGES["en_US"]["mail_self_care_code_body"], locale


def test_wrong_code_five_times_then_new_code_without_waiting():
    async def body(db):
        _, t = await add_me(db)
        await call("POST", f"{SC}/verify-email", t, {"email": ME})
        right = last_code()
        wrong = "000000" if right != "000000" else "111111"

        async def confirm(code, email=ME):
            return (await call("POST", f"{SC}/verify-email/confirm", t, {"email": email, "code": code}))[0]

        assert await confirm(right, "other@example.com") == 410  # 이 주소로는 받은 적이 없다
        assert [await confirm(wrong) for _ in range(5)] == [400] * 4 + [429]
        assert await confirm(right) == 429
        # 5번 틀리면 60초를 기다리지 않고 새 번호를 받는다
        assert (await call("POST", f"{SC}/verify-email", t, {"email": ME}))[0] == 200
        assert await confirm(last_code()) == 200
        assert await confirm(last_code()) == 200  # 응답이 끊겨 다시 넣어도 통과
        await db.execute("UPDATE self_care_email_codes SET expires_at = NOW() - INTERVAL '1 second'")
        assert await confirm(last_code()) == 410
    with_db(body)


def test_concurrent_guesses_cannot_pass_five():
    async def body(database):
        async with database.get_pool().acquire() as db:
            uid, t = await add_me(db)
        await call("POST", f"{SC}/verify-email", t, {"email": ME})
        wrong = "000000" if last_code() != "000000" else "111111"
        got = await asyncio.gather(*[
            call("POST", f"{SC}/verify-email/confirm", t, {"email": ME, "code": wrong}) for _ in range(8)])
        assert sorted(s for s, _ in got) == [400] * 4 + [429] * 4
    run(body)


def test_cooldown_is_per_address_and_daily_limit_is_per_person_and_address():
    async def body(db):
        from services.self_care_verify import DAILY_LIMIT, send_code
        uid, t = await add_me(db)

        async def send(email, token=t):
            return (await call("POST", f"{SC}/verify-email", token, {"email": email}))[0]

        assert await send("gildnog@example.com") == 200
        assert await send(ME) == 200  # 오타를 고치면 바로 받는다
        assert await send(ME) == 429
        now = datetime.now(timezone.utc)
        assert (await send_code(db, uid, ME, "ko_KR", now=now + timedelta(seconds=61)))["cooldown"] == 60
        for i in range(DAILY_LIMIT - 3):
            assert await send(f"a{i}@example.com") == 200
        assert await send("b@example.com") == 429
        # 다른 사람들이 한 주소로 몰아 보내는 것도 막는다(탈퇴해도 횟수는 남는다)
        for i in range(DAILY_LIMIT):
            _, other = await add_me(db)
            assert await send("victim@example.com", other) == 200
            assert (await call("DELETE", "/api/v1/users/me", other))[0] == 204
        _, other = await add_me(db)
        assert await send("victim@example.com", other) == 429
        assert (await send_code(db, uid, "b@example.com", None, now=now + timedelta(days=1, minutes=5)))["expires"] == 600
    with_db(body)


def test_mail_failure_is_reported_and_does_not_block_retry(monkeypatch, caplog):
    async def body(db):
        _, t = await add_me(db)
        for fail, expected in (((429, "daily_quota_exceeded"), 503), ((500, "x"), 503), ((422, "validation_error"), 400)):
            FakeResend.fail = fail
            assert (await call("POST", f"{SC}/verify-email", t, {"email": ME}))[0] == expected
        FakeResend.fail = None
        for name, value in (("RESEND_API_URL", "http://127.0.0.1:1/"), ("MAIL_BACKEND", "")):
            with monkeypatch.context() as m:
                m.setenv(name, value)
                assert (await call("POST", f"{SC}/verify-email", t, {"email": ME}))[0] == 503
        assert await db.fetchval("SELECT count(*) FROM self_care_email_codes") == 0
        assert await db.fetchval("SELECT count(*) FROM self_care_messages WHERE status = 'failed'") == 5
        assert (await call("POST", f"{SC}/verify-email", t, {"email": ME}))[0] == 200
        assert ME not in caplog.text and last_code() not in caplog.text
    caplog.set_level("DEBUG")
    with_db(body)
