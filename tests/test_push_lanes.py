"""보호자 알림과 대량 트리거가 서로 다른 FCM 스레드풀(통로)로 나가는가 — 실제 구글 호출 없음.

2026-12-05: 정각에 iOS 트리거·+60분 미전송 알림이 몰려도 보호자 경고·긴급이 그 뒤에 줄서지 않게
`push_service._FCM_GUARDIAN_EXECUTOR`를 분리했다. 이 시험은 각 푸시 함수가 어느 풀의 스레드에서
`messaging.send`를 부르는지 스레드 이름 접두어로 확인한다(`fcm-guardian` / `fcm`).
"""
from __future__ import annotations

import asyncio
import os
import threading
import types

from firebase_admin import messaging as real_messaging

from services import push_service


def _fake_messaging(calls: list):
    def send(message):
        calls.append(threading.current_thread().name)
        return "projects/test/messages/1"

    names = ("Message", "Notification", "AndroidConfig", "AndroidNotification",
             "APNSConfig", "APNSPayload", "Aps")
    ns = types.SimpleNamespace(**{n: getattr(real_messaging, n) for n in names})
    ns.send = send
    return ns


def _run(monkeypatch, coro_fn):
    calls: list = []
    monkeypatch.setattr(push_service, "_get_messaging", lambda: _fake_messaging(calls))
    assert asyncio.run(coro_fn()) is True
    assert len(calls) == 1
    return calls[0]


def test_guardian_alerts_use_guardian_lane(monkeypatch):
    for fn in (
        lambda: push_service.push_caution("tok", 1, invite_code="AAA-BBBB"),
        lambda: push_service.push_auto_report("tok", 1, invite_code="AAA-BBBB", steps=1234),
        lambda: push_service.send_push("tok", title="t", body="b", data={"type": "alert_emergency"}),
    ):
        assert _run(monkeypatch, fn).startswith("fcm-guardian")


def test_bulk_triggers_use_bulk_lane(monkeypatch):
    for fn in (
        lambda: push_service.push_heartbeat_trigger("tok"),
        lambda: push_service.push_subject_safety_net("tok"),
    ):
        name = _run(monkeypatch, fn)
        assert name.startswith("fcm") and not name.startswith("fcm-guardian")


def test_lanes_are_separate_pools():
    assert push_service._FCM_GUARDIAN_EXECUTOR is not push_service._FCM_EXECUTOR
    # 보호자 통로 기본 크기는 기존 풀과 같다(정각 보호자 안부 푸시가 이 풀을 가득 쓴다 — 줄이지 말 것).
    if "FCM_GUARDIAN_THREADS" not in os.environ:
        assert push_service._FCM_GUARDIAN_THREADS == push_service._FCM_THREADS
