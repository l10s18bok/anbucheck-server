"""지난 걸음수 채우기 — 안부를 보내지 못한 날의 걸음수를 나중에 기기 기록으로 채운다.

배경: heartbeat가 나가지 못한 날(망 두절·기기 꺼짐·백그라운드 차단)은 서버에 그날 기록이
없어 걸음수 차트가 0으로 남는다. 기기는 걸음수를 따로 보관하므로(Android Recording API 최대
10일, iOS CMPedometer 최대 7일) 앱이 포그라운드에 올라왔을 때 지난 일별 걸음수를 읽어 보내면
빈 날을 채울 수 있다. 앱은 하루 한 번 최근 일별 값을 통째로 보내고, **어느 날이 비었는지는
서버가 판정한다** — 앱 쪽 표시(lastHeartbeatDate 등)는 Dart·Kotlin v2·iOS 확장·보류 큐가
각자 보내 신뢰할 수 없기 때문이다. 같은 요청이 두 번 와도 결과가 같다.

⚠️ 불변 규칙
1. **차트 전용 기록이다.** `steps_<날짜>` 키로 heartbeat_logs에만 적재하고 last_seen·
   devices.steps_delta·suspicious_count·alerts·보호자 Push를 **건드리지 않는다.** 지난날
   안부 키(`<날짜>_HH:mm`)로 넣으면 heartbeat 경로의 "지난 기록 보정"이 활성 경고를 해소해
   버린다(어제 증거로 오늘 경고를 지우는 거짓 안심). 이 키는 "오늘 첫 안부" 판정에서
   제외되고(`NOT LIKE 'steps%'`) 미수신 체크는 last_seen만 보므로 안전 판정에 닿지 않는다.
2. **오늘은 절대 받지 않는다.** 오늘 칸은 정시 전송의 몫이다 — 2026-10-17에 [내 걸음수]의
   저장을 없앤 이유(정시 안부 전에 보호자 차트에 오늘 막대가 먼저 뜨는 혼란)와 같다.
   과거 날짜만 쓰므로 그 결정을 되살리는 것이 아니다.
3. **이미 값이 있는 날은 덮어쓰지 않는다.** "값이 있다" = 그날로 귀속되는 기록 중 걸음수가
   null이 아닌 것이 하나라도 있음(0 포함). 회복 전송(`recovery_`, 걸음수 null)만 있는 날은 빈 날이다.
4. 날짜 귀속은 차트(get_step_history)와 **같은 함수**(log_local_date)로 한다 — 두 판정이
   어긋나면 채웠는데 차트에 안 보이거나, 보이는데 또 채우는 일이 생긴다.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone

import asyncpg

from services.heartbeat_keys import log_local_date
from services.subject_service import _get_own_device_row, _resolve_tz

logger = logging.getLogger(__name__)

# 어제부터 거꾸로 며칠까지 받는가. Android Recording API 보관 기간(10일)보다 하루 적게 잡아
# 경계(보관 만료 직전 날의 부분 데이터)를 피한다. iOS(7일)는 앱이 6일만 보낸다.
MAX_BACKFILL_DAYS = 9

# 하루 걸음수로 도달 불가능한 상한 — StepsSnapshotIn과 같은 값.
MAX_DAILY_STEPS = 200000


def backfill_window(today: date, created_date: date, max_days: int = MAX_BACKFILL_DAYS) -> tuple[date, date] | None:
    """채울 수 있는 날짜 범위 [first, last]. 가입 전·오늘·보관 기간 밖은 제외. 없으면 None."""
    last = today - timedelta(days=1)
    first = max(today - timedelta(days=max_days), created_date)
    if first > last:
        return None
    return first, last


def plan_fill(
    requested: dict[date, int],
    filled_dates: set[date],
    window: tuple[date, date] | None,
) -> tuple[list[tuple[date, int]], list[date]]:
    """(넣을 날짜·걸음수 목록, 건너뛸 날짜 목록). 넣을 목록은 날짜순."""
    to_insert: list[tuple[date, int]] = []
    skipped: list[date] = []
    for d in sorted(requested):
        steps = requested[d]
        in_window = window is not None and window[0] <= d <= window[1]
        if not in_window or d in filled_dates or not (0 <= steps <= MAX_DAILY_STEPS):
            skipped.append(d)
        else:
            to_insert.append((d, steps))
    return to_insert, skipped


async def backfill_steps(
    db: asyncpg.Connection,
    user_id: int,
    days: list[tuple[date, int]],
    now: datetime | None = None,
) -> dict:
    """앱이 보낸 일별 걸음수 중 서버에 값이 없는 날만 채운다. {filled, skipped} (ISO 날짜)."""
    row = await _get_own_device_row(db, user_id)
    device_id = row["device_id"]
    if not device_id:
        return {"filled": [], "skipped": sorted({d.isoformat() for d, _ in days})}

    now = now or datetime.now(timezone.utc)
    tz = _resolve_tz(row["timezone"] or "Asia/Seoul")
    today = now.astimezone(tz).date()
    window = backfill_window(today, row["created_at"].astimezone(tz).date())

    # 같은 날짜가 두 번 오면 큰 값을 쓴다(일별 누적이라 큰 쪽이 더 완전하다).
    requested: dict[date, int] = {}
    for d, steps in days:
        requested[d] = max(requested.get(d, steps), steps)

    filled_dates: set[date] = set()
    if window is not None:
        # 조회 범위는 차트와 같은 이유로 창 시작보다 하루 앞에서 뜬다(늦게 도착한 기록·경계 오차).
        start_utc = datetime.combine(window[0] - timedelta(days=1), datetime.min.time(), tz)
        rows = await db.fetch(
            """SELECT server_ts, steps_delta, scheduled_key
               FROM heartbeat_logs
               WHERE device_id = $1 AND server_ts >= $2 AND steps_delta IS NOT NULL""",
            device_id,
            start_utc,
        )
        for r in rows:
            filled_dates.add(log_local_date(r["scheduled_key"], r["server_ts"], tz))

    to_insert, skipped = plan_fill(requested, filled_dates, window)

    filled: list[date] = []
    client_ts = now.isoformat()
    for d, steps in to_insert:
        # ⚠️ 충돌 대상 열을 적지 않는다(bare ON CONFLICT) — 유니크 인덱스가 부분 인덱스
        # (WHERE scheduled_key IS NOT NULL)라 `ON CONFLICT (device_id, scheduled_key)`는
        # 술어 없이는 Postgres가 인덱스를 찾지 못해 실패한다. 동시 요청 두 개가 같은 날을
        # 넣으려 하면 하나만 들어간다.
        inserted = await db.fetchval(
            """INSERT INTO heartbeat_logs
                   (device_id, steps_delta, suspicious, battery_level, client_ts, server_ts, scheduled_key)
               VALUES ($1, $2, 0, NULL, $3, $4, $5)
               ON CONFLICT DO NOTHING
               RETURNING id""",
            device_id,
            steps,
            client_ts,
            now,
            f"steps_{d.isoformat()}",
        )
        if inserted is None:
            skipped.append(d)
        else:
            filled.append(d)

    logger.info(
        f"[steps backfill] device_id={device_id[:8]} today={today} window={window} "
        f"requested={len(requested)} filled={[d.isoformat() for d in filled]} skipped={len(skipped)}"
    )
    return {
        "filled": [d.isoformat() for d in filled],
        "skipped": sorted({d.isoformat() for d in skipped}),
    }
