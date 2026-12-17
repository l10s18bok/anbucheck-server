"""연락받을 분 주소의 @ 뒤쪽 조회 — 가짜 DNS로 답의 종류별 판정을 본다."""
import asyncio
import logging

import dns.asyncresolver
import dns.name
import dns.resolver
import pytest

from services import self_care_domain as domain
from tests.test_schedule_claim_pg import pytestmark as needs_db, run
from tests.test_self_care_pg import SC, add_me, call, env  # noqa: F401

NONE, MISSING = dns.resolver.NoAnswer, dns.resolver.NXDOMAIN


class MX:
    def __init__(self, host):
        self.exchange = dns.name.from_text(host)


@pytest.fixture
def zone(monkeypatch):
    """{종류: 답 또는 던질 예외}. 물어본 (이름, 종류)를 asked에 남긴다."""
    z = type("Zone", (dict,), {"asked": None})()
    z.asked = []

    class Fake:
        async def resolve(self, name, kind):
            z.asked.append((name.to_text(), kind))
            got = z.get(kind, NONE)
            if callable(got) and not isinstance(got, type):
                return await got()
            if isinstance(got, type) and issubclass(got, BaseException):
                raise got
            return got
    monkeypatch.setattr(dns.asyncresolver, "Resolver", Fake)
    return z


def ask(email="her@example.com"):
    return asyncio.run(domain.can_receive(email))


@pytest.mark.parametrize("answers,expected", [
    ({"MX": [MX("mx.example.com.")]}, True),
    ({"MX": MISSING}, False),
    ({"MX": [MX(".")]}, False),                        # 메일을 받지 않는다는 선언
    ({"A": ["1.2.3.4"]}, True),                        # MX 없이 직접 받는 곳
    ({"AAAA": ["::1"]}, True),
    ({}, False),                                       # 이름은 있지만 메일도 서버도 없음
    ({"MX": dns.resolver.NoNameservers}, True),        # DNS 쪽 장애
    ({"MX": dns.resolver.LifetimeTimeout}, True),
    ({"A": dns.resolver.NoNameservers}, True),
    ({"MX": RuntimeError}, True),
])
def test_only_a_clear_no_is_a_no(zone, answers, expected):
    zone.update(answers)
    assert ask() is expected


def test_asks_only_about_what_is_after_the_at_sign(zone):
    zone["MX"] = [MX("mx.example.com.")]
    ask("young.hee@Example.com")
    assert zone.asked == [("Example.com.", "MX")]
    assert ask(f"a@{'x' * 64}.com") is False


def test_slow_dns_passes_and_does_not_pile_up(zone, monkeypatch, caplog):
    monkeypatch.setattr(domain, "TIMEOUT_SECONDS", 0.05)

    async def slow():
        await asyncio.sleep(5)
    zone["MX"] = slow

    async def many():
        return await asyncio.gather(*(domain.can_receive("her@example.com") for _ in range(10)))
    with caplog.at_level(logging.WARNING):
        assert asyncio.run(many()) == [True] * 10
    assert len(zone.asked) == 3 and domain._asking == 0
    assert "example.com" not in caplog.text and "TimeoutError" in caplog.text


@needs_db
def test_endpoint(zone, monkeypatch):
    import routers.self_care as router
    zone["MX"] = MISSING

    async def body(database):
        async with database.get_pool().acquire() as db:
            _, token = await add_me(db)
            _, subject = await add_me(db, role="subject")
            path = f"{SC}/check-email"
            assert await call("POST", path, token, {"email": " her@gmial.invalid "}) == (200, {"deliverable": False})
            zone["MX"] = [MX("mx.example.com.")]
            assert await call("POST", path, token, {"email": "her@example.com"}) == (200, {"deliverable": True})
            assert (await call("POST", path, token, {"email": "her@"}))[0] == 400
            assert (await call("POST", path, subject, {"email": "her@example.com"}))[0] == 403
            monkeypatch.setattr(router, "CHECK_EMAIL_RATE_LIMIT", 1)
            assert (await call("POST", path, token, {"email": "her@example.com"}))[0] == 429
            monkeypatch.setenv("SELF_CARE_ENABLED", "")
            assert (await call("POST", path, token, {"email": "her@example.com"}))[0] == 404
    run(body)
