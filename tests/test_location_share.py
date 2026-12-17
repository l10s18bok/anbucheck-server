"""위치 공유(POST /location-share) — 안부 알림을 탭한 대상자가 현재 위치만 보호자에게 보낸다.

핵심 계약: **안부 보고가 아니다.** devices(last_seen 등)를 건드리지 않고, 알림 기록 1건 저장 + 보호자 Push만.
"""
import asyncio

from i18n.messages import MESSAGES, get_message
from models.emergency import LocationPayload
from services import location_share_service as svc
from services import push_service


class _FakeDb:
    def __init__(self, linked: int):
        self.linked = linked
        self.executed: list[str] = []

    async def fetchval(self, sql, *args):
        assert "FROM guardians" in sql
        return self.linked

    async def execute(self, sql, *args):
        self.executed.append(sql)


def _patch(monkeypatch, guardians):
    saved = []
    pushed = []

    async def fake_invite(db, uid):
        return "ABC-123"

    async def fake_save(db, uid, invite, level, title, body, **kw):
        saved.append({"level": level, **kw})

    async def fake_guardians(db, uid):
        return guardians

    async def fake_push(db, gs, level, fn):
        for g in gs:
            pushed.append((level, await fn(g["fcm_token"], "ko_KR", None)))

    monkeypatch.setattr(svc, "_get_invite_code", fake_invite)
    monkeypatch.setattr(svc, "_save_notification_event", fake_save)
    monkeypatch.setattr(svc, "_get_active_guardians", fake_guardians)
    monkeypatch.setattr(svc, "_push_to_guardians", fake_push)
    return saved, pushed


LOC = LocationPayload(latitude=37.5, longitude=127.0, accuracy_meters=12.5)


def test_no_linked_guardian_saves_and_pushes_nothing(monkeypatch):
    saved, pushed = _patch(monkeypatch, guardians=[])
    db = _FakeDb(linked=0)
    out = asyncio.run(svc.process_location_share(db, 1, "dev", LOC))
    assert out == {"status": "ok", "guardians": 0, "saved": False}
    assert saved == [] and pushed == []


def test_saves_location_event_and_pushes_without_touching_devices(monkeypatch):
    calls = []

    async def fake_push_fn(token, uid, **kw):
        calls.append((token, kw))
        return True

    monkeypatch.setattr(push_service, "push_location_share", fake_push_fn)
    saved, pushed = _patch(monkeypatch, guardians=[{"fcm_token": "tok1"}])
    db = _FakeDb(linked=2)
    out = asyncio.run(svc.process_location_share(db, 1, "dev", LOC))

    assert out == {"status": "ok", "guardians": 2, "saved": False}, "연결 보호자 수(구독 무관)를 돌려준다"
    assert saved[0]["message_key"] == "location_share"
    assert saved[0]["level"] == "info", "긴급 아님 — 보호자 '정보' 스위치·DND를 따른다"
    assert saved[0]["location_lat"] == 37.5 and saved[0]["location_lng"] == 127.0
    assert calls[0][0] == "tok1" and calls[0][1]["lat"] == 37.5
    assert not any("devices" in sql for sql in db.executed), "last_seen 등 devices를 갱신하면 정시 트리거가 사라진다"


def test_push_payload_and_text(monkeypatch):
    sent = {}

    async def fake_send(fcm_token, title, body, data=None, **kw):
        sent.update(title=title, body=body, data=data)
        return True

    monkeypatch.setattr(push_service, "send_push", fake_send)
    asyncio.run(push_service.push_location_share(
        "tok", 7, invite_code="ABC", locale="ko_KR", alias="엄마", lat=37.123456789, lng=127.0, accuracy=5.0))
    assert sent["title"] == "📍 현재 위치 공유"
    assert sent["body"] == "엄마 · 보호 대상자가 현재 위치를 보냈습니다.", "별칭은 본문 앞에만"
    assert sent["data"]["type"] == "location_share"
    assert sent["data"]["lat"] == "37.123457"


def test_all_locales_have_location_share_text():
    for loc, msgs in MESSAGES.items():
        assert msgs.get("push_location_share_title"), loc
        assert msgs.get("push_location_share_body"), loc
    assert get_message("en_US", "push_location_share_body") == "Your loved one shared their current location."
