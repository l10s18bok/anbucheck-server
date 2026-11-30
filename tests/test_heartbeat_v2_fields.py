"""heartbeat 영구 하위호환 계약 — Phase C 새 필드(trigger·v2_received·diag)가 어떤 형식이어도 안부를 거부하지 않는다."""
from models.heartbeat import HeartbeatIn, HeartbeatOut
from services.heartbeat_service import _clean_v2_fields


def test_any_shape_of_new_fields_is_accepted():
    for trigger, v2, diag in [(123, "yes", [1]), ({"a": 1}, 1, "x"), ("t" * 500, None, {"k" * 200: "v" * 500})]:
        m = HeartbeatIn(device_id="d", timestamp="t", trigger=trigger, v2_received=v2, diag=diag)
        _clean_v2_fields(m.model_dump())  # 예외 없음


def test_clean_drops_bad_values_and_truncates():
    assert _clean_v2_fields({"trigger": 123, "v2_received": "yes", "diag": "x"}) == (None, None, None)
    t, v2, d = _clean_v2_fields({"trigger": "fcm_v2", "v2_received": False,
                                 "diag": {"bucket": 40, "ok": True, "bad": [1], 5: "num-key"}})
    assert (t, v2) == ("fcm_v2", False)
    assert d == '{"bucket": 40, "ok": true}'
    assert len(_clean_v2_fields({"trigger": "x" * 100})[0]) == 32


def test_old_app_payload_has_no_v2_fields():
    m = HeartbeatIn(device_id="d", timestamp="t")
    assert _clean_v2_fields(m.model_dump()) == (None, None, None)


def test_response_signal_is_optional_for_old_clients():
    out = HeartbeatOut(status="ok", server_time="s", heartbeat_hour=18, heartbeat_minute=0)
    assert out.android_v2_active is None
