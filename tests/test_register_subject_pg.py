"""새로 대상자로 가입하는 길 막기 — 실제 Postgres(routers/user.py, 최종보고 §1-8, 2026-12-18).

처음 보는 기기의 role=subject만 막고, 이미 가입한 기기의 재가입(재설치·401 복구)은 그대로 통과시킨다.
실행 방법은 tests/test_schedule_claim_pg.py와 같다.
"""
import config  # noqa: F401
from tests.test_schedule_claim_pg import add_device, pytestmark, run  # noqa: F401
from tests.test_self_care_pg import call


def _body(role, device_id):
    return {"role": role, "device": {"device_id": device_id, "fcm_token": "f", "platform": "android",
                                      "os_version": "Android 15"}}


def test_new_device_cannot_register_as_subject():
    async def body(database):
        status, data = await call("POST", "/api/v1/users", "", _body("subject", "new-device-1"))
        assert status == 403, data
        async with database.get_pool().acquire() as db:
            assert await db.fetchval("SELECT count(*) FROM devices WHERE device_id = 'new-device-1'") == 0
    run(body)


def test_existing_subject_device_can_register_again():
    async def body(database):
        async with database.get_pool().acquire() as db:
            uid, _ = await add_device(db, role="subject", invite=True)
            device_id = await db.fetchval("SELECT device_id FROM devices WHERE user_id = $1", uid)
        status, data = await call("POST", "/api/v1/users", "", _body("subject", device_id))
        assert status == 201, data
        assert data["user_id"] == uid and data["existing_role"] is None
    run(body)


def test_guardian_registration_is_unchanged():
    async def body(database):
        status, data = await call("POST", "/api/v1/users", "", _body("guardian", "new-device-2"))
        assert status == 201, data
        assert data["subscription"]["plan"] == "free_trial"
    run(body)
