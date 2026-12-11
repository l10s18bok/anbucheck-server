""""정상 복귀" 푸시 본문에 걸음수를 싣는 규칙.

경고가 해소되는 날은 auto_report를 생략하므로(같은 초 중복 방지) 그날 걸음수가 담길 푸시가
사라진다. 몇 시간 늦었을 뿐인 **같은 날 정시 전송**이면 "정상 복귀" 푸시 본문을 걸음수 문장으로
바꾼다 — 제목은 "✅ 정상 복귀"로 고정이라 복귀 사실은 그대로 전달된다.

앞부분은 DB 없이, 뒷부분은 실제 Postgres(TEST_DATABASE_URL)로 heartbeat 전 구간을 검증한다.
"""
import asyncio
import os
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from i18n.messages import get_message
from services import push_service

UTC = timezone.utc
HAS_PG = bool(os.environ.get("TEST_DATABASE_URL"))


class _Capture:
    """send_push를 가로채 (type, title, body)를 기록한다."""

    def __init__(self):
        self.calls = []
        self._orig = None

    async def _fake(self, fcm_token, title, body, data=None, **kw):
        self.calls.append({"type": (data or {}).get("type"), "title": title, "body": body, "token": fcm_token})
        return True

    def __enter__(self):
        self._orig = push_service.send_push
        push_service.send_push = self._fake
        return self

    def __exit__(self, *a):
        push_service.send_push = self._orig


# ───────────────────────── 본문 선택 (DB 불필요) ─────────────────────────

def test_resolved_push_body_becomes_the_steps_sentence_when_steps_are_known():
    async def body():
        with _Capture() as cap:
            await push_service.push_resolved("tok", 1, steps=8390)
        c = cap.calls[0]
        assert c["title"] == "✅ 정상 복귀", "제목은 고정 — 복귀 사실은 제목이 말한다"
        assert c["body"] == "오늘 8,390보를 걸으셨습니다."
        assert "정상적으로 확인" not in c["body"]
    asyncio.run(body())


@pytest.mark.parametrize("steps", [None, 0])
def test_zero_or_missing_steps_fall_back_to_the_standard_sentence(steps):
    """0보·권한 거부(None)를 안심 문구로 내보내면 거짓 안심이다(auto_report와 같은 가드)."""
    async def body():
        with _Capture() as cap:
            await push_service.push_resolved("tok", 1, steps=steps)
        assert cap.calls[0]["body"] == get_message("ko_KR", "push_resolved_body")
    asyncio.run(body())


def test_alias_prefix_and_locale_are_preserved():
    async def body():
        with _Capture() as cap:
            await push_service.push_resolved("tok", 1, locale="en_US", alias="삼촌", steps=1200)
        c = cap.calls[0]
        assert c["title"] == "✅ Back to normal"
        assert c["body"] == "삼촌 · They walked 1,200 steps today."
    asyncio.run(body())


def test_default_call_without_steps_is_byte_identical_to_before():
    """다른 호출부(steps를 모르는 경로)의 동작이 한 글자도 바뀌지 않는다."""
    async def body():
        with _Capture() as cap:
            await push_service.push_resolved("tok", 1, alias="삼촌")
        assert cap.calls[0]["body"] == "삼촌 · " + get_message("ko_KR", "push_resolved_body")
    asyncio.run(body())


# ───────────────────── heartbeat 전 구간 (실제 Postgres) ─────────────────────

pg = pytest.mark.skipif(not HAS_PG, reason="TEST_DATABASE_URL 미설정")


async def _scenario(database, *, key_fn, steps, manual=False, suspicious=False,
                    share_steps=True, with_alert=True, out=None, past_steps=None):
    """활성 '주의' 경고가 있는 대상자 + 보호자 1명에게 heartbeat를 보내고 나간 푸시를 돌려준다.

    share_steps=False면 대상자를 걸음수 비공개로, with_alert=False면 경고 없는 평상시로 만든다.
    out(dict)을 주면 저장된 notification_events의 message_key 목록을 out["keys"]에 담는다."""
    from tests.test_schedule_claim_pg import add_device
    from services.heartbeat_service import process_heartbeat

    async with database.get_pool().acquire() as db:
        uid, _ = await add_device(db, platform="android", token=None)
        dev_id = await db.fetchval("SELECT device_id FROM devices WHERE user_id=$1", uid)
        g = await db.fetchval("INSERT INTO users (role, device_token) VALUES ('guardian','gx') RETURNING id")
        await db.execute("INSERT INTO devices (user_id, device_id, platform, fcm_token) VALUES ($1,'gxd','android','GTOKEN')", g)
        await db.execute("INSERT INTO subscriptions (user_id, plan, expires_at) VALUES ($1,'free_trial', now()+interval '9 days')", g)
        await db.execute("INSERT INTO guardians (subject_user_id, guardian_user_id) VALUES ($1,$2)", uid, g)
        await db.execute("UPDATE users SET share_steps = $1 WHERE id = $2", share_steps, uid)
        if past_steps is not None:
            # 지난 N일 정시 기록을 깔아 둔다(가입일도 그만큼 앞으로) — 활동량 7일 평균 계산용
            await db.execute("UPDATE users SET created_at = now() - interval '30 days' WHERE id = $1", uid)
            today0 = datetime.now(ZoneInfo("Asia/Seoul")).date()
            for i, v in enumerate(past_steps, start=1):
                d = today0 - timedelta(days=i)
                await db.execute(
                    "INSERT INTO heartbeat_logs (device_id, steps_delta, client_ts, server_ts, scheduled_key) "
                    "VALUES ($1, $2, 'x', $3, $4)",
                    dev_id, v,
                    datetime.combine(d, datetime.min.time(), ZoneInfo("Asia/Seoul")) + timedelta(hours=20),
                    f"{d}_20:00",
                )
        if with_alert:
            await db.execute(
                "INSERT INTO alerts (subject_user_id, alert_level, status, last_seen_at) VALUES ($1,'caution','active', now())", uid)

        today = datetime.now(ZoneInfo("Asia/Seoul")).date()
        payload = {
            "device_id": dev_id, "timestamp": datetime.now(UTC).isoformat(), "steps_delta": steps,
            "suspicious": suspicious, "battery_level": 80, "manual": manual,
            "scheduled_key": key_fn(today),
        }
        with _Capture() as cap:
            groups, tok = push_service.begin_deferred_pushes()
            try:
                await process_heartbeat(db, uid, payload)
            finally:
                push_service.end_deferred_pushes(tok)
            push_service.spawn_deferred_pushes(groups)
            await push_service.drain_background_pushes(5)
        if out is not None:
            out["keys"] = [r["message_key"] for r in await db.fetch(
                "SELECT message_key FROM notification_events WHERE subject_user_id=$1 ORDER BY id", uid)]
    return cap.calls


def _resolved(calls):
    r = [c for c in calls if c["type"] == "alert_resolved"]
    assert len(r) == 1, f"정상 복귀 푸시가 {len(r)}건 — {[c['type'] for c in calls]}"
    return r[0]


@pg
def test_same_day_late_regular_heartbeat_carries_steps_in_the_resolved_push():
    """이번 사건 그대로: 20:00 예약, +2h 경고 뒤 22:26 도착 → '정상 복귀' + 걸음수."""
    from tests.test_schedule_claim_pg import run

    async def body(database):
        calls = await _scenario(database, key_fn=lambda d: f"{d}_20:00", steps=8390)
        assert _resolved(calls)["body"] == "오늘 8,390보를 걸으셨습니다."
        # 같은 초 중복 방지로 auto_report는 계속 생략된다(걸음수는 위 푸시가 대신 전달)
        assert not [c for c in calls if c["type"] == "auto_report"]
    run(body)


@pg
def test_zero_steps_regular_heartbeat_keeps_the_standard_resolved_sentence():
    from tests.test_schedule_claim_pg import run

    async def body(database):
        calls = await _scenario(database, key_fn=lambda d: f"{d}_20:00", steps=0)
        assert _resolved(calls)["body"] == get_message("ko_KR", "push_resolved_body")
    run(body)


@pg
def test_recovery_heartbeat_never_carries_steps():
    from tests.test_schedule_claim_pg import run

    async def body(database):
        # 회복 전송은 걸음수를 싣지 않는다. 설령 값이 있어도 오늘 정시 전송이 아니므로 싣지 않는다.
        calls = await _scenario(database, key_fn=lambda d: f"recovery_{d}", steps=5000)
        assert _resolved(calls)["body"] == get_message("ko_KR", "push_resolved_body")
    run(body)


@pg
def test_yesterdays_backfill_never_shows_its_steps_as_todays():
    """어제 걸음수가 오늘 수치처럼 보이면 오정보다."""
    from tests.test_schedule_claim_pg import run

    async def body(database):
        calls = await _scenario(
            database, key_fn=lambda d: f"{d - timedelta(days=1)}_20:00", steps=7000)
        assert _resolved(calls)["body"] == get_message("ko_KR", "push_resolved_body")
    run(body)


@pg
def test_manual_report_keeps_its_own_push_and_a_standard_resolved_push():
    from tests.test_schedule_claim_pg import run

    async def body(database):
        calls = await _scenario(database, key_fn=lambda d: None, steps=3000, manual=True)
        assert _resolved(calls)["body"] == get_message("ko_KR", "push_resolved_body")
        assert [c for c in calls if c["type"] == "manual_report"], "수동 안부 확인 푸시는 그대로 나간다"
    run(body)


# ─────────────── 걸음수 비공개 대상자 (users.share_steps=false, 2026-12-03) ───────────────
#
# 표시만 바꾸는 기능이다: Push 본문에서만 걸음수를 빼고, steps 알림 카드는 계속 저장한다
# (보호자 앱이 숨기고, 다시 공개하면 지난 카드도 보인다).

@pg
def test_private_subject_resolved_push_has_no_steps():
    from tests.test_schedule_claim_pg import run

    async def body(database):
        calls = await _scenario(database, key_fn=lambda d: f"{d}_20:00", steps=8390, share_steps=False)
        assert _resolved(calls)["body"] == get_message("ko_KR", "push_resolved_body")
    run(body)


@pg
def test_private_subject_auto_report_has_no_steps_but_the_steps_card_is_still_saved():
    from tests.test_schedule_claim_pg import run

    async def body(database):
        out = {}
        calls = await _scenario(database, key_fn=lambda d: f"{d}_20:00", steps=4321,
                                share_steps=False, with_alert=False, out=out)
        auto = [c for c in calls if c["type"] == "auto_report"]
        assert len(auto) == 1
        assert auto[0]["body"] == get_message("ko_KR", "push_auto_report_body")
        assert "4,321" not in auto[0]["body"]
        assert "steps" in out["keys"], "카드는 저장한다 — 보호자 앱이 숨긴다(다시 공개 시 표시)"
    run(body)


@pg
def test_public_subject_auto_report_still_carries_steps():
    from tests.test_schedule_claim_pg import run

    async def body(database):
        out = {}
        calls = await _scenario(database, key_fn=lambda d: f"{d}_20:00", steps=4321,
                                share_steps=True, with_alert=False, out=out)
        auto = [c for c in calls if c["type"] == "auto_report"]
        assert len(auto) == 1 and auto[0]["body"] == "오늘 4,321보를 걸으셨습니다."
        assert "steps" in out["keys"]
    run(body)


@pg
def test_share_steps_default_and_register_only_applies_on_insert():
    """DB 기본값은 true(구버전 앱 신규 가입 = 공개). 새 앱이 보낸 false는 INSERT에만, 재가입은 유지."""
    from tests.test_schedule_claim_pg import run
    from services.user_service import register_user

    async def body(database):
        async with database.get_pool().acquire() as db:
            dev = lambda i: {"device_id": f"reg-{i}", "platform": "android"}
            old = await register_user(db, "subject", dev(1))                      # 구버전 앱(필드 없음)
            new = await register_user(db, "subject", dev(2), share_steps=False)   # 새 앱
            v = lambda uid: db.fetchval("SELECT share_steps FROM users WHERE id=$1", uid)
            assert await v(old["user_id"]) is True
            assert await v(new["user_id"]) is False
            # 사용자가 공개로 바꾼 뒤 같은 기기로 재가입해도(새 앱은 false를 보냄) 사용자 값 유지
            await db.execute("UPDATE users SET share_steps = true WHERE id=$1", new["user_id"])
            again = await register_user(db, "subject", dev(2), share_steps=False)
            assert again["user_id"] == new["user_id"]
            assert await v(new["user_id"]) is True
    run(body)


@pg
def test_subjects_list_carries_share_steps():
    from tests.test_schedule_claim_pg import run, add_device
    from services.subject_service import get_subjects

    async def body(database):
        async with database.get_pool().acquire() as db:
            uid, _ = await add_device(db, platform="android")
            await db.execute("UPDATE users SET share_steps = false WHERE id=$1", uid)
            g = await db.fetchval("INSERT INTO users (role, device_token) VALUES ('guardian','gs') RETURNING id")
            await db.execute("INSERT INTO guardians (subject_user_id, guardian_user_id) VALUES ($1,$2)", uid, g)
            res = await get_subjects(db, g)
            assert [s["share_steps"] for s in res["subjects"]] == [False]
            assert res["subjects"][0]["weekly_steps"] is not None, "숫자는 그대로 싣는다(표시만 바꿈)"
    run(body)


# ─────────────── 비공개 대상자 Push의 활동량 (그날 걸음수 기준, 2026-12-11) ───────────────

from services.activity_level import daily_activity_tier
from i18n.messages import MESSAGES, activity_body


@pytest.mark.parametrize("steps,tier", [
    (None, None),             # 권한 거부 — 라벨 없음
    (0, None),                # 0보 — 라벨 없음(공개 대상자 > 0 가드와 같음)
    (1, "needs_exercise"),
    (2999, "needs_exercise"),
    (3000, "active"),         # 경계 3000 포함(앱 카드와 같은 기준값)
    (5999, "active"),
    (6000, "very_active"),    # 경계 6000 포함
])
def test_daily_activity_tier_uses_the_app_thresholds(steps, tier):
    assert daily_activity_tier(steps) == tier


def test_every_locale_has_the_activity_labels():
    for loc, msgs in MESSAGES.items():
        for k in ("activity_today_prefix", "activity_very_active", "activity_active", "activity_needs_exercise"):
            assert msgs.get(k), f"{loc} {k} 누락"
        assert "activity_prefix" not in msgs, f"{loc} 옛 키 activity_prefix가 남아 있다"


@pytest.mark.parametrize("loc,expected", [
    ("ko_KR", "오늘 활동량 : 활동적"),
    ("en_US", "Today's activity: Active"),
    ("ja_JP", "今日の活動量：活発"),
    ("zh_TW", "今日活動量：活躍"),
    ("fr_FR", "Activité du jour\u00a0: Active"),
    ("ar_SA", "نشاط اليوم: مرتفع"),
])
def test_activity_body_follows_the_app_label_separator(loc, expected):
    assert activity_body(loc, "active") == expected


def test_no_tier_gives_no_activity_body():
    assert activity_body("ko_KR", None) is None
    assert activity_body("ko_KR", "unknown") is None


def test_private_subject_body_is_the_activity_line_with_alias():
    """비공개 대상자: 정형 문구를 빼고 본문 전체가 활동량 한 줄 — 별칭은 앞에 ` · `로."""
    async def body():
        with _Capture() as cap:
            await push_service.push_auto_report("tok", 1, steps=None, activity="active", alias="엄마")
            await push_service.push_resolved("tok", 1, steps=None, activity="needs_exercise")
        assert cap.calls[0]["body"] == "엄마 · 오늘 활동량 : 활동적"
        assert cap.calls[1]["body"] == "오늘 활동량 : 운동 필요"
    asyncio.run(body())


def test_steps_win_over_activity_for_public_subjects():
    """걸음수가 있으면(공개 대상자) 걸음수 문장 — activity는 무시된다."""
    async def body():
        with _Capture() as cap:
            await push_service.push_auto_report("tok", 1, steps=1200, activity="active")
        assert cap.calls[0]["body"] == "오늘 1,200보를 걸으셨습니다."
    asyncio.run(body())


@pg
def test_private_subject_auto_report_carries_todays_activity():
    from tests.test_schedule_claim_pg import run

    async def body(database):
        # 오늘 4321보 → 활동적. 7일 평균(≈6617, 아주 활동적)이 아니라 그날 값이다.
        calls = await _scenario(database, key_fn=lambda d: f"{d}_20:00", steps=4321,
                                share_steps=False, with_alert=False, past_steps=[7000] * 6)
        auto = [c for c in calls if c["type"] == "auto_report"]
        assert auto[0]["body"] == "오늘 활동량 : 활동적"
    run(body)


@pg
def test_private_subject_resolved_push_carries_the_activity_label():
    from tests.test_schedule_claim_pg import run

    async def body(database):
        # 오늘 6500보 → 아주 활동적. 7일 평균(≈1786, 운동 필요)이 아니라 그날 값이다.
        calls = await _scenario(database, key_fn=lambda d: f"{d}_20:00", steps=6500,
                                share_steps=False, past_steps=[1000] * 6)
        assert _resolved(calls)["body"] == "오늘 활동량 : 아주 활동적"
    run(body)


@pg
def test_private_subject_with_zero_steps_today_gets_no_label():
    """걸음수를 싣는 조건과 같다 — 오늘 0보(권한 거부·센서 없음 포함)면 라벨 없이 정형 문구."""
    from tests.test_schedule_claim_pg import run

    async def body(database):
        calls = await _scenario(database, key_fn=lambda d: f"{d}_20:00", steps=0,
                                share_steps=False, with_alert=False, past_steps=[7000] * 6)
        auto = [c for c in calls if c["type"] == "auto_report"]
        assert auto[0]["body"] == get_message("ko_KR", "push_auto_report_body")
    run(body)


@pg
def test_private_subject_recovery_gets_no_label():
    from tests.test_schedule_claim_pg import run

    async def body(database):
        calls = await _scenario(database, key_fn=lambda d: f"recovery_{d}", steps=5000,
                                share_steps=False, past_steps=[7000] * 6)
        assert _resolved(calls)["body"] == get_message("ko_KR", "push_resolved_body")
    run(body)


@pg
def test_public_subject_with_history_still_gets_the_steps_sentence():
    from tests.test_schedule_claim_pg import run

    async def body(database):
        calls = await _scenario(database, key_fn=lambda d: f"{d}_20:00", steps=4321,
                                share_steps=True, with_alert=False, past_steps=[7000] * 6)
        auto = [c for c in calls if c["type"] == "auto_report"]
        assert auto[0]["body"] == "오늘 4,321보를 걸으셨습니다."
    run(body)
