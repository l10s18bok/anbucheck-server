"""알림 정리의 시간대별 '오늘 0시' 계산(DB 없이). 대상자·보호자 최솟값 규칙은 test_notification_cleanup_pg.py."""
from datetime import datetime, timezone

from services.scheduler import local_midnight_utc


def _utc(*a):
    return datetime(*a, tzinfo=timezone.utc)


# 2026-12-08 01:00 UTC = 서울 10:00(12-08) = 뉴욕 20:00(12-07, EST -5)
NOW = _utc(2026, 12, 8, 1, 0)


def test_seoul_and_new_york():
    assert local_midnight_utc("Asia/Seoul", NOW) == _utc(2026, 12, 7, 15, 0)
    assert local_midnight_utc("America/New_York", NOW) == _utc(2026, 12, 7, 5, 0)


def test_half_hour_zone():
    # 인도 +5:30 — 12-08 00:00 IST = 12-07 18:30 UTC
    assert local_midnight_utc("Asia/Kolkata", NOW) == _utc(2026, 12, 7, 18, 30)


def test_invalid_or_missing_timezone_falls_back_to_seoul():
    seoul = _utc(2026, 12, 7, 15, 0)
    for bad in (None, "", "Not/AZone", "../etc"):
        assert local_midnight_utc(bad, NOW) == seoul


def test_retention_never_exceeds_24h_plus_one_run():
    """대상자·보호자 최솟값 규칙이어도 보관은 최대 24시간(+정리 주기 15분) — 처리방침 '최대 24시간'의 근거.

    각자의 '다음 자정'은 24시간 안에 오고, 알림은 그중 가장 늦은 자정 뒤 첫 실행에 지워진다.
    (서머타임 바뀌는 날은 하루가 25시간이라 이 시험은 그날을 피한 1월로 한다.)
    """
    from datetime import timedelta
    import itertools
    zones = ["Asia/Seoul", "America/New_York", "Pacific/Honolulu", "Pacific/Kiritimati",
             "Asia/Kolkata", "Asia/Kathmandu", "Pacific/Chatham"]
    base = _utc(2026, 1, 10, 0, 0)
    for combo in itertools.combinations(zones, 3):
        for minutes in range(0, 24 * 60, 37):
            t = base + timedelta(minutes=minutes)
            run_at = t.replace(second=40) + timedelta(minutes=15 - t.minute % 15)
            while min(local_midnight_utc(z, run_at) for z in combo) <= t:
                run_at += timedelta(minutes=15)
            assert run_at - t <= timedelta(hours=24, minutes=15), (combo, t)
