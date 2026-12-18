import asyncio
import logging
import os
from contextlib import asynccontextmanager

import asyncpg
from fastapi import HTTPException

# ⚠️ DATABASE_URL은 import 시점이 아니라 init_pool 호출 시점에 읽는다 — 테스트가 환경변수를
# 바꿔 실제 Postgres에 붙을 수 있어야 한다(tests/test_schedule_claim_pg.py).
_pool: asyncpg.Pool | None = None          # API 요청 전용
_sched_pool: asyncpg.Pool | None = None    # 스케줄러 전용 (아래 주석 참조)

# ─────────────────────────────────────────────────────────────
# 커넥션 풀 두 개 — API와 스케줄러가 서로를 굶기지 않게 분리한다.
#
# 이전에는 풀 하나(최대 10)를 같이 썼다. 18:00 폭주로 API가 풀을 다 쥐면 스케줄러 잡의
# acquire가 대기하다가 쿼리가 **다음 분**에 실행되어 그 분 집단이 통째로 누락될 수 있었고,
# 반대로 잡 하나가 락 커넥션 + 본문 커넥션을 오래 쥐면 API가 줄어들었다.
#
# ⚠️ 인스턴스당 총 커넥션 = DB_POOL_MAX + SCHED_POOL_MAX (기본 10 + 16).
#    (인스턴스 수 × 워커 수 × 이 값)이 Postgres max_connections를 넘지 않게 운영에서 조정할 것.
#    넘으면 기동 시 "too many connections"로 죽는다.
#
# 스케줄러 풀 크기 근거: 매분 도는 잡 5개(미수신 체크·iOS 트리거·+60m·v2·셀프케어)가 실행 내내 락 커넥션을
# 1개씩 쥔다(5) + 미수신 체크 병렬도(MISSED_CHECK_CONCURRENCY, 기본 8) + 푸시 잡의 선점·해제 쿼리 여유 3 = 16.
# ⚠️ 모자라면 다른 잡의 락 획득이 SCHED_LOCK_TIMEOUT을 넘겨 **"DB 응답 없음" 거짓 경보**가 난다 — 병렬도를
# 올리려면 이 값부터 올린다(scheduler.py가 병렬도를 `SCHED_POOL_MAX - 7` 이하로 묶는다).
# ─────────────────────────────────────────────────────────────

# API 요청이 풀 커넥션을 기다리는 최대 시간(초). 넘으면 503으로 거절한다.
# 무한 대기하면 폭주 중에 요청이 쌓이고, 클라이언트는 이미 포기하고 재시도하는데 서버는
# 포기된 요청을 끝까지 처리해 부하가 증폭된다. 빨리 거절해야 클라이언트 백오프가 작동한다.
DB_ACQUIRE_TIMEOUT: float = float(os.environ.get("DB_ACQUIRE_TIMEOUT", "10"))

# ─────────────────────────────────────────────────────────────
# Postgres advisory lock 키 (멀티 인스턴스 단일 실행 보장용)
#
# 앱을 N개 인스턴스(Railway 레플리카 또는 uvicorn --workers)로 띄워도
# 스케줄러 잡과 startup DDL이 단 하나의 인스턴스에서만 실행되도록 직렬화한다.
# 각 잡/작업마다 프로세스 전역에서 유일한 고정 정수 키를 부여한다.
# ─────────────────────────────────────────────────────────────
logger = logging.getLogger(__name__)

LOCK_DDL = 100               # startup CREATE TABLE / 마이그레이션
LOCK_HEARTBEAT_CHECK = 1     # 매 분 미수신 경고 체크
LOCK_CLEANUP_NOTI = 2        # 알림 정리(15분마다, 대상자·보호자 모두 자정 지난 것)
LOCK_SUB_EXPIRE = 3          # 구독 만료 체크
LOCK_CLEANUP_SUBJECTS = 4    # 미연결 대상자 정리
LOCK_CLEANUP_LOGS = 5        # heartbeat_logs 30일 초과 삭제
LOCK_IOS_HB_TRIGGER = 6      # iOS 예약시각 heartbeat 트리거 푸시
LOCK_EARLY_SAFETY_NET = 7    # Android 예약시각 +60m 조기 미전송 알림
LOCK_ANDROID_V2_TRIGGER = 8  # Android FCM v2 구제 트리거(예약시각 +10m, 미전송 기기만)
LOCK_SELF_CARE = 9           # 셀프케어 날짜 세기와 매일 묻는 알림(예약시각 +2h)
LOCK_TRIAL_NOTICE = 10       # 무료 체험 끝나기 7일·1일 전 알림(매시)

# 스케줄러 락 단계(커넥션 획득 + pg_try_advisory_lock)의 시간 상한(초).
# 락 쿼리는 가장 가벼운 쿼리라 정상이면 수 ms다. 이 상한을 넘으면 DB(또는 그 사이 내부망)가
# 응답하지 않는 것으로 보고 잡을 즉시 끝낸다 — 60초(DB_COMMAND_TIMEOUT)까지 기다리면 다음
# tick이 "겹침"으로 버려진다.
SCHED_LOCK_TIMEOUT: float = float(os.environ.get("SCHED_LOCK_TIMEOUT", "10"))

# 락 단계에서 "DB에 닿지 못함"으로 보는 예외. asyncio.TimeoutError는 3.11+에서 TimeoutError(OSError 하위).
_DB_UNREACHABLE: tuple[type[BaseException], ...] = (
    asyncio.TimeoutError,
    OSError,
    asyncpg.PostgresConnectionError,
    asyncpg.InterfaceError,
    asyncpg.CannotConnectNowError,
    asyncpg.TooManyConnectionsError,
)


class DbUnreachableError(Exception):
    """스케줄러 락 단계에서 DB가 응답하지 않았다. 원래 예외는 __cause__에 있다.

    잡 본문의 오류와 구분하기 위한 전용 타입이다 — 스케줄러는 이 예외를 잡 오류로 알리지 않고
    "DB 응답 없음 / 복구" 두 건으로 묶어 알린다(services/db_outage.py).
    """


async def get_db():
    """FastAPI 의존성 — 풀에서 연결 획득 후 요청 완료 시 반환.

    풀이 DB_ACQUIRE_TIMEOUT초 안에 비지 않으면 503(+Retry-After)으로 즉시 거절한다.
    """
    try:
        conn = await _pool.acquire(timeout=DB_ACQUIRE_TIMEOUT)
    except asyncio.TimeoutError:
        raise HTTPException(
            status_code=503,
            detail="서버가 일시적으로 혼잡합니다. 잠시 후 다시 시도해 주세요.",
            headers={"Retry-After": "5"},
        )
    try:
        yield conn
    finally:
        await _pool.release(conn)


def get_pool() -> asyncpg.Pool:
    return _pool


def get_sched_pool() -> asyncpg.Pool:
    """스케줄러 전용 풀. 기동 전·테스트에서 별도 풀이 없으면 API 풀로 폴백한다."""
    return _sched_pool or _pool


@asynccontextmanager
async def try_advisory_lock(key: int):
    """세션 레벨 pg_try_advisory_lock을 전용 커넥션에 건다 (non-blocking).

    획득 성공 시 acquired=True를 yield하고, 실패하면 False를 yield해 호출부가
    즉시 양보(잡 스킵)하도록 한다. 멀티 인스턴스에서 같은 분에 여러 스케줄러가
    동시에 잡을 fire해도 락을 잡은 하나만 실행된다.

    ⚠️ 이 락은 **겹쳐서 도는 실행만** 막는다. "분당 1회"는 보장하지 않는다 — 첫 실행이
    끝난 뒤 다른 인스턴스의 tick이 늦게 도착하면 같은 분에 다시 실행될 수 있다. 그래서
    각 잡은 devices의 슬롯 표시(services.schedule_claim)로 대상을 원자적으로 선점한다.

    asyncpg 함정 대응:
    - advisory lock은 세션(커넥션) 레벨이므로 잡는 커넥션과 푸는 커넥션이 같아야 한다.
      전용 커넥션 1개를 직접 acquire/release하고, 잡 본문은 별도 커넥션을 쓴다.
    - try/finally로 반드시 unlock + 커넥션 반납 → 풀로 돌아간 커넥션에 락이 남는
      누수를 차단. (커넥션을 그냥 닫아도 세션 종료로 락은 풀리지만, 풀 재사용을
      위해 명시적으로 unlock 후 release 한다.)

    ⚠️ DB 무응답 대비 (2026-11-20 실측 — 내부망이 3분 40초 끊겼다):
    - 커넥션 획득과 락 쿼리에 `SCHED_LOCK_TIMEOUT` 상한을 둔다. 넘으면 `DbUnreachableError`를
      던져 잡이 그 자리에서 끝나고, 다음 tick이 매분 다시 시도한다.
    - 락 쿼리가 실패한 커넥션은 반납 전에 **`terminate()`로 끊는다.** asyncpg는 타임아웃된
      쿼리의 취소가 끝날 때까지 `pool.release`가 **제한 없이** 기다리는데, 그 취소도 같은 DB에
      접속해야 끝나서 DB가 돌아올 때까지 잡이 붙잡힌다(그날 60초 타임아웃이 3분 40초 뒤에야
      올라왔고 그 사이 tick 3개가 "겹침"으로 버려졌다). 끊으면 세션 종료로 락도 함께 풀린다.
    """
    pool = get_sched_pool()
    try:
        conn = await pool.acquire(timeout=SCHED_LOCK_TIMEOUT)
    except _DB_UNREACHABLE as e:
        raise DbUnreachableError(f"스케줄러 커넥션 획득 실패 ({type(e).__name__})") from e
    acquired = False
    healthy = False  # 락 쿼리까지 정상 왕복했는가 — False면 반납 전에 끊는다
    try:
        try:
            acquired = await conn.fetchval(
                "SELECT pg_try_advisory_lock($1)", key, timeout=SCHED_LOCK_TIMEOUT
            )
        except _DB_UNREACHABLE as e:
            raise DbUnreachableError(f"락 쿼리 무응답 ({type(e).__name__})") from e
        healthy = True
        yield acquired
    finally:
        if healthy and acquired:
            try:
                await conn.fetchval(
                    "SELECT pg_advisory_unlock($1)", key, timeout=SCHED_LOCK_TIMEOUT
                )
            except Exception:
                # unlock이 실패하면 끊는다 — 세션 종료로 락이 풀리고, 반납이 취소 대기에 걸리지 않는다.
                healthy = False
        if not healthy:
            conn.terminate()
        try:
            await pool.release(conn, timeout=SCHED_LOCK_TIMEOUT)
        except Exception as e:  # noqa: BLE001 — 반납 실패가 잡 결과를 덮어쓰지 않게 한다
            # asyncpg는 반납(reset) 실패 시 커넥션을 스스로 끊는다. 풀은 다음 acquire에서 새로 연다.
            logger.warning("스케줄러 락 커넥션 반납 실패: %s", e)


async def init_pool() -> None:
    global _pool, _sched_pool
    url = os.environ.get("DATABASE_URL", "")
    # 풀 크기는 env로 외부화 — 위 주석의 총량 규칙을 지켜 운영에서 조정한다.
    min_size = int(os.environ.get("DB_POOL_MIN", "2"))
    max_size = int(os.environ.get("DB_POOL_MAX", "10"))
    # 단일 statement가 비정상적으로 오래 걸려 커넥션을 영구히 쥐는 것을 막는 안전망.
    # (startup 마이그레이션의 백필도 이 한도 안에서 끝난다.)
    cmd_timeout = float(os.environ.get("DB_COMMAND_TIMEOUT", "60"))
    _pool = await asyncpg.create_pool(
        url, min_size=min_size, max_size=max_size, command_timeout=cmd_timeout
    )
    _sched_pool = await asyncpg.create_pool(
        url,
        min_size=1,
        max_size=int(os.environ.get("SCHED_POOL_MAX", "16")),
        command_timeout=cmd_timeout,
    )

    # startup DDL을 advisory lock으로 직렬화 — 멀티 인스턴스 동시 기동 시
    # CREATE INDEX / ALTER TABLE 동시 실행 레이스를 차단한다. blocking lock이라
    # 후발 인스턴스는 선행 인스턴스의 DDL 완료를 기다린 뒤 IF NOT EXISTS no-op만 수행.
    async with _pool.acquire() as conn:
        await conn.execute("SELECT pg_advisory_lock($1)", LOCK_DDL)
        try:
            await _create_tables(conn)
        finally:
            await conn.execute("SELECT pg_advisory_unlock($1)", LOCK_DDL)


async def _migrate_slot_columns(conn: asyncpg.Connection) -> None:
    """스케줄러 잡의 "슬롯 선점 표시" 컬럼 3개 추가 + **최초 1회** 배포 안전 백필.

    각 컬럼은 해당 잡이 마지막으로 처리한 **발화 슬롯의 UTC 시각**이다
    (설계 근거와 불변 규칙은 services/schedule_claim.py 상단 주석).

    ⚠️ 백필이 없으면 첫 배포가 사고가 된다. 표시가 전부 NULL인 채로 새 코드가 뜨면, 예를 들어
    20:30에 배포했을 때 20:00 미수신 체크를 **이미 받은 사람 전원**이 "아직 처리 안 됨"으로
    창(+30분) 안에 다시 잡혀 주의→경고로 한 번에 오른다(iOS·+60m 잡은 푸시가 중복 발송된다).
    그래서 컬럼을 **처음 만드는 그 트랜잭션 안에서만** "오늘 발화 시각이 이미 지난 기기"의 표시를
    오늘 슬롯으로 채운다 — 구 코드가 이미 처리했거나 처리했어야 할 슬롯이므로 새 코드가 다시
    건드리지 않는다. 이후 기동에서는 컬럼이 있으므로 실행되지 않는다(매번 돌면 안 된다: 정상
    선점 표시를 덮어쓰고 창 안의 미처리 대상을 지워 버린다).

    ⚠️ 그래도 **발화 창(+0~+30분) 안에서의 배포는 피한다.** Railway 롤링 배포 중에는 구 인스턴스
    (정확일치 방식)와 신 인스턴스가 잠시 겹치고, 그 1분의 중복은 이 백필로도 막지 못한다.
    """
    exists = await conn.fetchval(
        """SELECT 1 FROM information_schema.columns
            WHERE table_name = 'devices' AND column_name = 'missed_check_slot'"""
    )
    if exists:
        return

    from services.schedule_claim import (
        OFFSET_EARLY_NET, OFFSET_IOS_TRIGGER, OFFSET_MISSED_CHECK, fire_time_sql,
    )

    async with conn.transaction():
        await conn.execute(
            """ALTER TABLE devices
                 ADD COLUMN IF NOT EXISTS ios_trigger_slot  TIMESTAMPTZ,
                 ADD COLUMN IF NOT EXISTS early_net_slot    TIMESTAMPTZ,
                 ADD COLUMN IF NOT EXISTS missed_check_slot TIMESTAMPTZ"""
        )
        now_p = "now()"
        await conn.execute(
            f"""UPDATE devices d SET
                    ios_trigger_slot  = CASE WHEN s.f0   <= now() THEN s.f0   END,
                    early_net_slot    = CASE WHEN s.f60  <= now() THEN s.f60  END,
                    missed_check_slot = CASE WHEN s.f120 <= now() THEN s.f120 END
                  FROM (
                    SELECT d2.id,
                           {fire_time_sql(now_p, str(OFFSET_IOS_TRIGGER), "d2")}    AS f0,
                           {fire_time_sql(now_p, str(OFFSET_EARLY_NET), "d2")}      AS f60,
                           {fire_time_sql(now_p, str(OFFSET_MISSED_CHECK), "d2")}   AS f120
                      FROM devices d2
                      LEFT JOIN pg_timezone_names z ON z.name = d2.timezone
                      CROSS JOIN LATERAL (SELECT COALESCE(z.name, 'Asia/Seoul') AS tz) zz
                  ) s
                 WHERE d.id = s.id"""
        )
    logger.info("[migration] devices 슬롯 선점 컬럼 3개 추가 + 오늘 지난 슬롯 백필 완료")


async def _migrate_android_v2_slot(conn: asyncpg.Connection) -> None:
    """Android FCM v2 정각 트리거의 슬롯 선점 컬럼 + **최초 1회** 오늘 지난 슬롯 백필.

    `_migrate_slot_columns`와 같은 이유다 — 표시가 NULL인 채 새 잡이 뜨면, 오늘 예약시각이 이미
    지났고(창 +30분 안) 아직 안부가 없는 기기가 배포 직후 트리거를 받는다. 시험 기간에는 대상이
    `android_v2_test` 기기뿐이라 영향이 작지만, 프로덕션 확대 때 같은 코드가 돌므로 처음부터 넣는다.
    """
    exists = await conn.fetchval(
        """SELECT 1 FROM information_schema.columns
            WHERE table_name = 'devices' AND column_name = 'android_v2_trigger_slot'"""
    )
    if exists:
        return

    from services.schedule_claim import OFFSET_ANDROID_V2_TRIGGER, fire_time_sql

    async with conn.transaction():
        await conn.execute(
            "ALTER TABLE devices ADD COLUMN IF NOT EXISTS android_v2_trigger_slot TIMESTAMPTZ"
        )
        await conn.execute(
            f"""UPDATE devices d SET
                    android_v2_trigger_slot = CASE WHEN s.f0 <= now() THEN s.f0 END
                  FROM (
                    SELECT d2.id,
                           {fire_time_sql("now()", str(OFFSET_ANDROID_V2_TRIGGER), "d2")} AS f0
                      FROM devices d2
                      LEFT JOIN pg_timezone_names z ON z.name = d2.timezone
                      CROSS JOIN LATERAL (SELECT COALESCE(z.name, 'Asia/Seoul') AS tz) zz
                  ) s
                 WHERE d.id = s.id"""
        )
    logger.info("[migration] devices.android_v2_trigger_slot 추가 + 오늘 지난 슬롯 백필 완료")


async def _create_tables(conn: asyncpg.Connection) -> None:
    await conn.execute("""
CREATE TABLE IF NOT EXISTS users (
    id              SERIAL PRIMARY KEY,
    role            TEXT NOT NULL DEFAULT 'subject',
    invite_code     TEXT UNIQUE,
    device_token    TEXT NOT NULL UNIQUE,
    max_subjects    INTEGER NOT NULL DEFAULT 5,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
)
""")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_users_role ON users (role)")

    # max_subjects 컬럼 마이그레이션 (기존 DB 대응) — 보호자별 최대 대상자 등록 인원.
    # 기본 5명, 유료 결제로 상향 가능(향후). MAX_SUBJECTS 전역 상수를 대체.
    await conn.execute("""
ALTER TABLE users ADD COLUMN IF NOT EXISTS max_subjects INTEGER NOT NULL DEFAULT 5
""")

    # 걸음수 공개 여부 (대상자가 안부 시각 설정 창의 스위치로 정한다, 2026-12-03).
    # false면 보호자 Push 본문에 걸음수를 싣지 않고, 보호자 앱이 그래프 대신 활동량 라벨+애니메이션을 그린다.
    # ⚠️ **표시만 바꾼다** — 걸음수 수집·저장·weekly_steps/step-history 응답은 그대로다(활동량 라벨이 걸음수로
    # 계산되고, 다시 켜면 지난 기간도 보여야 하므로). 서버에서 숫자를 지우는 "개선"을 하지 말 것.
    # ⚠️ DB 기본값은 **true(공개)로 고정**한다. "신규 대상자 기본 비공개"는 **새 앱이** 가입(register의
    # share_steps)·G+S 활성화(enable-subject의 share_steps)에 false를 실어 정한다(supports_push_heartbeat와
    # 같은 클라 주도 방식). DB 기본값을 false로 바꾸면 서버 배포 뒤 **구버전 앱으로 새로 설치한 대상자**가
    # 스위치 없이 비공개로 묶이고, 심사 데모 대상자(tools/review_demo)도 그래프를 잃는다.
    await conn.execute(
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS share_steps BOOLEAN NOT NULL DEFAULT true"
    )

    await conn.execute("""
CREATE TABLE IF NOT EXISTS devices (
    id               SERIAL PRIMARY KEY,
    user_id          INTEGER NOT NULL REFERENCES users(id),
    device_id        TEXT NOT NULL UNIQUE,
    platform         TEXT NOT NULL,
    os_version       TEXT,
    fcm_token        TEXT,
    steps_delta      INTEGER,
    last_steps       INTEGER,
    battery_level    INTEGER,
    suspicious_count INTEGER DEFAULT 0,
    heartbeat_hour   INTEGER NOT NULL DEFAULT 18,
    heartbeat_minute INTEGER NOT NULL DEFAULT 0,
    timezone         TEXT NOT NULL DEFAULT 'Asia/Seoul',
    locale           TEXT NOT NULL DEFAULT 'ko_KR',
    last_seen        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
)
""")
    # iOS Notification Service Extension 지원 여부 (능력 플래그).
    # ⚠️ **이 게이팅은 선택이 아니라 전제조건이다.** 확장이 없는 구버전 iOS 앱에
    # 예약시각 트리거 푸시를 보내면, 그 기기는 기존 gs_deadman 로컬 알림도 함께
    # 갖고 있어 같은 시각에 알림이 2개 뜬다. 대상이 고령 사용자라 그 혼란은
    # 이 앱이 없애려는 바로 그 문제다. 새 클라만 true를 올리므로 구버전은
    # 영영 false로 남아 푸시를 받지 않는다 → 구버전 사용자는 변화 0.
    # 앱 버전 문자열(semver) 비교보다 정확하고, 훗날 확장을 뺀 버전이 나와도
    # 플래그만 내리면 된다.
    await conn.execute(
        "ALTER TABLE devices ADD COLUMN IF NOT EXISTS "
        "supports_push_heartbeat BOOLEAN NOT NULL DEFAULT false"
    )
    # Android FCM v2 **실기기 시험 모드** — 관리자가 기기별로 켠다(POST /api/v1/admin/android-v2-test-mode).
    # 지금 의미는 "전체 확대 스위치 없이도 이 기기를 v2 대상으로"뿐이다(services/android_v2.target_condition_sql).
    # ⚠️ 1.3.7+72·1.3.8+73 시험 빌드는 /devices/me의 이 값을 보고 알람·one-off를 +5분 미뤘지만, 그 미루기는
    # 2026-11-30 폐기됐다(1.3.8+74부터 앱은 읽지 않는다) — 되살리지 말 것. 시험이 끝나면 제거.
    await conn.execute(
        "ALTER TABLE devices ADD COLUMN IF NOT EXISTS "
        "android_v2_test BOOLEAN NOT NULL DEFAULT false"
    )
    # Android FCM v2 기기별 자동 제외(체크리스트 Phase C ③, services/android_v2.py) —
    # v2를 보낸 날 앱이 "오늘 v2 콜백이 불리지 않았다"(`v2_received=false`)고 보고한 연속 일수와,
    # 3일 연속이면 켜지는 제외 표시. 제외된 기기는 정각 v2를 받지 않고 앱도 정각 동작으로 돌아간다.
    # FCM 토큰이 바뀌면(재설치) 둘 다 초기화된다(routers/device.py).
    await conn.execute(
        "ALTER TABLE devices ADD COLUMN IF NOT EXISTS "
        "android_v2_miss_streak INTEGER NOT NULL DEFAULT 0"
    )
    await conn.execute(
        "ALTER TABLE devices ADD COLUMN IF NOT EXISTS "
        "android_v2_excluded BOOLEAN NOT NULL DEFAULT false"
    )
    # ③ 만료(2026-11-30): 자동 제외된 시각(7일 뒤 다시 v2 대상 — services/android_v2.expire_exclusions)과
    # 이번 미수신 횟수의 첫 실패 시각("3회"는 첫 실패부터 7일 안의 실패만 센다). 관리자가 손으로 건 제외는
    # excluded_at이 NULL이라 만료되지 않는다.
    await conn.execute(
        "ALTER TABLE devices ADD COLUMN IF NOT EXISTS android_v2_excluded_at TIMESTAMPTZ"
    )
    await conn.execute(
        "ALTER TABLE devices ADD COLUMN IF NOT EXISTS android_v2_miss_since TIMESTAMPTZ"
    )

    await conn.execute("CREATE INDEX IF NOT EXISTS idx_devices_user ON devices (user_id)")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_devices_last_seen ON devices (last_seen)")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_devices_platform ON devices (platform)")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_devices_heartbeat_time ON devices (heartbeat_hour, heartbeat_minute)")
    await _migrate_slot_columns(conn)
    await _migrate_android_v2_slot(conn)

    await conn.execute("""
CREATE TABLE IF NOT EXISTS guardians (
    id                  SERIAL PRIMARY KEY,
    subject_user_id     INTEGER NOT NULL REFERENCES users(id),
    guardian_user_id    INTEGER NOT NULL REFERENCES users(id),
    alias               TEXT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE(subject_user_id, guardian_user_id)
)
""")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_guardians_subject ON guardians (subject_user_id)")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_guardians_guardian ON guardians (guardian_user_id)")

    # alias 컬럼 마이그레이션 (기존 DB 대응) — 보호자가 대상자에게 붙인 별칭.
    # 보호자별로 다른 값이며(같은 대상자를 A는 "삼촌", B는 "아버지"로 부름),
    # 보호자 Push 본문에 "누구의 알림인지"를 표시하는 용도로만 쓴다.
    # NULL이면 기존과 동일하게 정형 문구만 표시되므로 미동기화 기기도 무해하다.
    await conn.execute("""
ALTER TABLE guardians ADD COLUMN IF NOT EXISTS alias TEXT
""")

    await conn.execute("""
CREATE TABLE IF NOT EXISTS subscriptions (
    id           SERIAL PRIMARY KEY,
    user_id      INTEGER NOT NULL REFERENCES users(id),
    plan         TEXT NOT NULL DEFAULT 'free_trial',
    started_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at   TIMESTAMPTZ NOT NULL,
    receipt_data TEXT,
    platform     TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
)
""")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_subscriptions_user ON subscriptions (user_id)")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_subscriptions_expires ON subscriptions (expires_at)")
    # 무료 체험 끝나기 7일·1일 전 알림을 **어느 만료 시각에 대해** 보냈는가(scheduler.job_trial_ending_notice).
    # 만료 시각을 적어 두어 같은 체험에 두 번 보내지 않고, 만료 시각이 바뀌면(재가입 등) 다시 보낼 수 있다.
    await conn.execute("ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS notice_7d_for TIMESTAMPTZ")
    await conn.execute("ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS notice_1d_for TIMESTAMPTZ")
    # 이 기기가 "안부 보내기 멈춤"(blocked=true) 응답을 받았는가(services/send_gate, 2026-12-18). 받은 기기에만 정시·v2
    # 푸시를 끊는다 — 아직 못 받은 기기에는 한 번 더 보내 앱이 멈춤을 알고 예약(iOS 미전송 예약 포함)을 지우게 한다.
    await conn.execute(
        "ALTER TABLE devices ADD COLUMN IF NOT EXISTS send_blocked_ack BOOLEAN NOT NULL DEFAULT FALSE"
    )

    await conn.execute("""
CREATE TABLE IF NOT EXISTS alerts (
    id              SERIAL PRIMARY KEY,
    subject_user_id INTEGER NOT NULL REFERENCES users(id),
    alert_level     TEXT NOT NULL DEFAULT 'warning',
    status          TEXT NOT NULL DEFAULT 'active',
    days_inactive   INTEGER NOT NULL DEFAULT 1,
    last_seen_at    TIMESTAMPTZ NOT NULL,
    push_count      INTEGER NOT NULL DEFAULT 0,
    last_push_at    TIMESTAMPTZ,
    resolved_at     TIMESTAMPTZ,
    note            TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
)
""")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_alerts_status ON alerts (status)")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_alerts_subject ON alerts (subject_user_id, created_at DESC)")

    await conn.execute("""
CREATE TABLE IF NOT EXISTS heartbeat_logs (
    id            SERIAL PRIMARY KEY,
    device_id     TEXT NOT NULL,
    steps_delta   INTEGER,
    suspicious    INTEGER DEFAULT 0,
    battery_level INTEGER,
    client_ts     TEXT NOT NULL,
    server_ts     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    scheduled_key TEXT
)
""")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_heartbeat_device_ts ON heartbeat_logs (device_id, server_ts DESC)")

    # scheduled_key 마이그레이션 (기존 DB 대응) — HTTP 재전송 중복 차단용 idempotency key.
    # 자동 heartbeat: "YYYY-MM-DD_HH:MM" 형식, 수동 보고(manual=true)는 NULL.
    # NULL은 partial unique index에서 제외되므로 수동 보고 여러 건은 여전히 허용.
    await conn.execute("""
ALTER TABLE heartbeat_logs ADD COLUMN IF NOT EXISTS scheduled_key TEXT
""")
    # 어느 경로가 이 안부를 보냈나 + 진단값(Android FCM v2 Phase C — 앱 1.3.9 이후만 싣는다, 구버전은 NULL).
    # trigger: fcm_v2 / one-off / periodic / alarm / foreground / manual / recovery 등 앱이 정한 문자열.
    # diag: 기기 상태 스냅샷(백그라운드 차단·대기 버킷·알림 허용·v2 수신 여부 등) — 통계·진단 전용, 판정에 쓰지 않는다.
    await conn.execute("ALTER TABLE heartbeat_logs ADD COLUMN IF NOT EXISTS trigger TEXT")
    await conn.execute("ALTER TABLE heartbeat_logs ADD COLUMN IF NOT EXISTS diag JSONB")
    await conn.execute("""
CREATE UNIQUE INDEX IF NOT EXISTS idx_heartbeat_device_schedkey
ON heartbeat_logs (device_id, scheduled_key)
WHERE scheduled_key IS NOT NULL
""")

    await conn.execute("""
CREATE TABLE IF NOT EXISTS app_versions (
    platform       TEXT PRIMARY KEY,
    latest_version TEXT NOT NULL,
    min_version    TEXT NOT NULL,
    store_url      TEXT NOT NULL,
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
)
""")
    await conn.execute("""
INSERT INTO app_versions (platform, latest_version, min_version, store_url)
VALUES
  ('android', '1.0.0', '1.0.0', 'https://play.google.com/store/apps/details?id=kr.co.anbucheck.live'),
  ('ios', '1.0.0', '1.0.0', 'https://apps.apple.com/app/id000000000')
ON CONFLICT DO NOTHING
""")

    await conn.execute("""
CREATE TABLE IF NOT EXISTS notification_events (
    id                  SERIAL PRIMARY KEY,
    subject_user_id     INTEGER NOT NULL,
    invite_code         TEXT,
    alert_level         TEXT NOT NULL,
    message_key         TEXT,
    message_params      TEXT,
    title               TEXT NOT NULL,
    body                TEXT NOT NULL,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
)
""")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_ne_subject_created ON notification_events (subject_user_id, created_at DESC)")

    # notification_events message_key/message_params 마이그레이션
    await conn.execute("""
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name='notification_events' AND column_name='message_key'
    ) THEN
        ALTER TABLE notification_events ADD COLUMN message_key TEXT;
        ALTER TABLE notification_events ADD COLUMN message_params TEXT;
    END IF;
END$$;
""")

    # notification_events 위치 컬럼 마이그레이션 (긴급 요청 시 위치 전달)
    await conn.execute("""
ALTER TABLE notification_events
    ADD COLUMN IF NOT EXISTS location_lat DOUBLE PRECISION,
    ADD COLUMN IF NOT EXISTS location_lng DOUBLE PRECISION,
    ADD COLUMN IF NOT EXISTS location_accuracy DOUBLE PRECISION,
    ADD COLUMN IF NOT EXISTS location_captured_at TIMESTAMPTZ
""")

    # locale 컬럼 마이그레이션 (기존 DB 대응)
    await conn.execute("""
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name='devices' AND column_name='locale'
    ) THEN
        ALTER TABLE devices ADD COLUMN locale TEXT NOT NULL DEFAULT 'ko_KR';
    END IF;
END$$;
""")

    # last_steps 컬럼 마이그레이션 (기존 DB 대응)
    await conn.execute("""
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name='devices' AND column_name='last_steps'
    ) THEN
        ALTER TABLE devices ADD COLUMN last_steps INTEGER;
    END IF;
END$$;
""")

    # push_pending → push_count 컬럼 마이그레이션 (기존 DB 대응)
    await conn.execute("""
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name='alerts' AND column_name='push_pending'
    ) THEN
        ALTER TABLE alerts RENAME COLUMN push_pending TO push_count;
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name='alerts' AND column_name='push_count'
    ) THEN
        ALTER TABLE alerts ADD COLUMN push_count INTEGER NOT NULL DEFAULT 0;
    END IF;
END$$;
""")

    await conn.execute("""
CREATE TABLE IF NOT EXISTS dismissed_notifications (
    id                  SERIAL PRIMARY KEY,
    guardian_user_id    INTEGER NOT NULL REFERENCES users(id),
    event_id            INTEGER NOT NULL REFERENCES notification_events(id) ON DELETE CASCADE,
    dismissed_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE(guardian_user_id, event_id)
)
""")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_dn_guardian ON dismissed_notifications (guardian_user_id)")

    # 전역 일관 rate limiting — 인메모리 대신 Postgres에 저장해 멀티 인스턴스에서
    # 카운터가 공유된다 (인메모리면 인스턴스별이라 한도가 N배로 샌다).
    # 고정 윈도우(60s): UPSERT 원자 증가로 cross-instance 동시 요청을 직렬화.
    await conn.execute("""
CREATE TABLE IF NOT EXISTS rate_limits (
    bucket       TEXT NOT NULL,
    window_start TIMESTAMPTZ NOT NULL,
    count        INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (bucket, window_start)
)
""")

    await conn.execute("""
CREATE TABLE IF NOT EXISTS guardian_notification_settings (
    guardian_user_id  INTEGER PRIMARY KEY REFERENCES users(id),
    all_enabled       BOOLEAN NOT NULL DEFAULT TRUE,
    urgent_enabled    BOOLEAN NOT NULL DEFAULT TRUE,
    warning_enabled   BOOLEAN NOT NULL DEFAULT TRUE,
    caution_enabled   BOOLEAN NOT NULL DEFAULT TRUE,
    info_enabled      BOOLEAN NOT NULL DEFAULT TRUE,
    dnd_enabled       BOOLEAN NOT NULL DEFAULT FALSE,
    dnd_start         TEXT,
    dnd_end           TEXT,
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
)
""")

    # 무료 체험 부여 이력 — **계정 삭제와 무관하게 남는다.**
    # 탈퇴(DELETE /users/me)가 users/devices/subscriptions를 하드 삭제하므로,
    # 체험 소진 여부를 기억할 수 있는 키는 user_id가 아니라 device_id뿐이다.
    # 이 테이블이 없으면 "탈퇴 → 재등록"으로 90일 체험을 무제한 반복할 수 있다.
    # ⚠️ delete_me의 DELETE 목록에 절대 추가하지 말 것 — 추가하는 순간 구멍이 다시 열린다.
    #
    # device_id 원본을 남기지 않기 위해 sha256 해시만 저장한다(pepper 없음 —
    # services/trial_service.py의 주석 참조).
    await conn.execute("""
CREATE TABLE IF NOT EXISTS trial_grants (
    device_id_hash    TEXT PRIMARY KEY,
    first_expires_at  TIMESTAMPTZ NOT NULL,
    granted_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    source            TEXT NOT NULL DEFAULT 'grant'
)
""")
    # source: 'grant'(정상 부여 시 기록) / 'backfill'(아래 1회성 이관).
    # 판단이 바뀌면 DELETE FROM trial_grants WHERE source='backfill' 한 줄로 원복된다.

    # ── 기존 사용자 이관 (idempotent) ────────────────────────────────
    # 이 테이블 도입 전부터 체험을 쓰고 있던 기기를 등록해 둔다. 없으면 기존
    # 사용자 전원이 "탈퇴 → 재등록"을 한 번은 공짜로 쓸 수 있다.
    # · plan='yearly'(결제 중)는 제외 — expires_at이 결제 만료일이라 체험 만료일로
    #   기록하면 잘못된 baseline이 박힌다.
    # · ON CONFLICT DO NOTHING이라 매 기동마다 돌아도 정상 부여분을 덮어쓰지 않는다.
    # · 진행 중인 체험을 깎지 않는다 — 재등록 시 자기 원래 만료일을 그대로 돌려받는다.
    # 해시는 Python에서 계산한다 — SQL의 digest()는 pgcrypto 확장에 의존하고,
    # 무엇보다 해시 규칙이 trial_service 한 곳에만 있어야 조회와 어긋나지 않는다.
    from services.trial_service import hash_device_id

    rows = await conn.fetch(
        """SELECT d.device_id, s.expires_at
             FROM subscriptions s
             JOIN devices d ON d.user_id = s.user_id
            WHERE s.plan IN ('free_trial', 'expired')"""
    )
    if rows:
        await conn.executemany(
            """INSERT INTO trial_grants (device_id_hash, first_expires_at, source)
               VALUES ($1, $2, 'backfill')
               ON CONFLICT (device_id_hash) DO NOTHING""",
            [(hash_device_id(r["device_id"]), r["expires_at"]) for r in rows],
        )

    # ⚠️ 로그는 **조건 없이** 남긴다. `if rows:` 안에 두면 후보가 0건일 때 아무것도
    # 찍히지 않아, "이관 대상이 없었다"와 "JOIN이 잘못돼 아무것도 못 찾았다"가
    # 구분되지 않는다. ON CONFLICT DO NOTHING이라 실패해도 예외가 안 나므로
    # 이 로그가 유일한 관측 수단이다.
    # 후보 수(fetch)와 실제 보관 상태(source별 집계)를 함께 남긴다 — 전자는 쿼리가
    # 뭘 찾았는지, 후자는 테이블에 실제로 뭐가 들어 있는지를 말해준다.
    counts = await conn.fetch(
        "SELECT source, COUNT(*) AS n FROM trial_grants GROUP BY source ORDER BY source"
    )
    stored = ", ".join(f"{r['source']}={r['n']}" for r in counts) or "없음"
    logger.info(f"[trial_grants] 이관 후보 {len(rows)}건 / 현재 보관 {stored}")

    await _create_self_care_tables(conn)


async def _create_self_care_tables(conn: asyncpg.Connection) -> None:
    """나를 위한 안부(셀프케어) 표. 기능이 꺼져 있어도 만든다(탈퇴·인원 세기가 읽는다).

    ⚠️ users를 가리키는 표는 모두 ON DELETE CASCADE(메일 기록만 SET NULL)다. 빼면 등록한 사람의 탈퇴가 500이 된다.
    *_enc 칸은 services/self_care_crypto.py의 암호문이다 — 이메일·닉네임·글·위치를 평문으로 넣지 말 것.
    """
    await conn.execute("""
CREATE TABLE IF NOT EXISTS self_care (
    user_id            INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    status             TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'paused')),
    profile_enc        TEXT,
    locale             TEXT NOT NULL,
    email_verified_at  TIMESTAMPTZ,
    last_location_enc  TEXT,
    last_location_at   TIMESTAMPTZ, -- 그 위치를 얻은 시각(30일 정리용 — 암호문을 풀지 않고 찾으려고)
    include_location   BOOLEAN NOT NULL DEFAULT TRUE,
    contact_after_days SMALLINT CHECK (contact_after_days BETWEEN 2 AND 90),
    last_proof_at      TIMESTAMPTZ NOT NULL,
    missed_days        SMALLINT NOT NULL DEFAULT 0,
    last_counted_date  DATE,        -- 마지막으로 센(또는 장애로 건너뛴) 기기 현지 날짜
    counted_at         TIMESTAMPTZ,
    push_day           DATE,        -- 매일 묻는 알림을 끝낸 현지 날짜
    contact_due_at     TIMESTAMPTZ, -- 연락할 시각. 메일을 대기열에 넣으면 비우고 contact_queued_at을 적는다
    contact_queued_at  TIMESTAMPTZ,
    contact_sent_at    TIMESTAMPTZ, -- 한 통이라도 실제로 나간 시각
    contact_pushed_at  TIMESTAMPTZ, -- "연락을 드렸어요" 알림을 보낸 시각
    consent_version    INTEGER,
    consent_at         TIMESTAMPTZ,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT NOW()
)
""")
    # 연락받을 분(한 사람이 최대 5줄). 0줄이면 다른 사람에게 연락하지 않는 사람(solo)이고 profile_enc·날짜도 NULL이다.
    await conn.execute("""
CREATE TABLE IF NOT EXISTS self_care_contacts (
    id         SERIAL PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES self_care(user_id) ON DELETE CASCADE,
    position   SMALLINT NOT NULL,
    method     TEXT NOT NULL,
    value_enc  TEXT NOT NULL,
    country    TEXT,
    status     TEXT NOT NULL DEFAULT 'ok' CHECK (status IN ('ok', 'refused')),
    status_at  TIMESTAMPTZ
)
""")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_self_care_contacts_user ON self_care_contacts (user_id)")
    # 받지 않겠다고 한 곳 — self_care가 아니라 users를 가리킨다. 그만뒀다가 다시 등록해도 보내지 않으려고 따로 둔다.
    await conn.execute("""
CREATE TABLE IF NOT EXISTS self_care_refusals (
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    value_hash TEXT NOT NULL,
    refused_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (user_id, value_hash)
)
""")
    # 메일 대기열이자 보낸 기록. dedupe_key가 같은 메일은 한 번만 보낸다.
    # payload_enc: 보내기 전에는 받는 주소·제목·본문(다시 보낼 때 글자까지 같아야 업체가 중복을 막아 준다), 보낸 뒤에는
    #   비운다.
    # 인증번호(verify)는 요청 안에서 바로 보내므로 payload_enc를 쓰지 않는다. 탈퇴해도 남기는 이유는 하루 발송 횟수다 —
    # 탈퇴와 가입을 되풀이해 남의 주소로 인증번호를 계속 보내는 것을 to_hash로 막는다(이틀 뒤 정리).
    await conn.execute("""
CREATE TABLE IF NOT EXISTS self_care_messages (
    id           SERIAL PRIMARY KEY,
    user_id      INTEGER REFERENCES users(id) ON DELETE SET NULL,
    kind         TEXT NOT NULL,
    channel      TEXT NOT NULL,
    to_hash      TEXT,
    dedupe_key   TEXT NOT NULL UNIQUE,
    provider_id  TEXT,
    status       TEXT NOT NULL CHECK (status IN ('sending', 'sent', 'failed', 'canceled')),
    payload_enc  TEXT,
    attempts     SMALLINT NOT NULL DEFAULT 0,
    next_try_at  TIMESTAMPTZ,
    expires_at   TIMESTAMPTZ,
    sent_at      TIMESTAMPTZ,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
)
""")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_self_care_messages_user ON self_care_messages (user_id, created_at)")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_self_care_messages_to ON self_care_messages (to_hash, created_at)")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_self_care_messages_created ON self_care_messages (created_at)")
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_self_care_messages_waiting ON self_care_messages (next_try_at) WHERE payload_enc IS NOT NULL")
    # 메일 속 링크(/c/<토큰>). 토큰은 해시로만 둔다. users를 가리키는 이유는 그만둔 뒤에 누른 거절도 남겨야 해서다.
    await conn.execute("""
CREATE TABLE IF NOT EXISTS self_care_links (
    token_hash TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind       TEXT NOT NULL CHECK (kind IN ('alive', 'refuse')),
    value_hash TEXT,        -- refuse: 어느 주소의 거절인지(연락처 행 번호는 저장할 때마다 바뀌어 쓸 수 없다)
    locale     TEXT NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL
)
""")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_self_care_links_user ON self_care_links (user_id)")
    # 날짜 세기가 마지막으로 돈 시각과, 30분 넘게 멈췄던 구간. 우리가 안부를 받지 못한 날을 본인 탓으로 세지 않으려고 쓴다.
    await conn.execute("""
CREATE TABLE IF NOT EXISTS self_care_clock (
    id           SMALLINT PRIMARY KEY CHECK (id = 1),
    last_tick_at TIMESTAMPTZ NOT NULL
)
""")
    await conn.execute("""
CREATE TABLE IF NOT EXISTS self_care_outages (
    started_at TIMESTAMPTZ PRIMARY KEY,
    ended_at   TIMESTAMPTZ NOT NULL
)
""")
    # 발송 차단 상태(services/self_care_guard.py). 항상 한 줄이 있다.
    await conn.execute("""
CREATE TABLE IF NOT EXISTS self_care_control (
    id          SMALLINT PRIMARY KEY CHECK (id = 1),
    held_at     TIMESTAMPTZ,  -- 연락 메일 멈춤
    hold_reason TEXT,
    quiet_until TIMESTAMPTZ,  -- 이때까지는 저절로 멈추지 않는다
    stopped_at  TIMESTAMPTZ,  -- 푸시·메일 전체 정지
    notified_at TIMESTAMPTZ,  -- 마지막으로 Discord에 알린 시각
    mail_alerted_on DATE      -- 하루 메일 수가 많다고 알린 날(UTC)
)
""")
    await conn.execute("INSERT INTO self_care_control (id) VALUES (1) ON CONFLICT DO NOTHING")
    # 내 이메일 인증번호 — 한 사람에 마지막 1건. 주소와 번호는 해시로만 둔다.
    await conn.execute("""
CREATE TABLE IF NOT EXISTS self_care_email_codes (
    user_id    INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    email_hash TEXT NOT NULL,
    code_hash  TEXT NOT NULL,
    attempts   SMALLINT NOT NULL DEFAULT 0,
    sent_at    TIMESTAMPTZ NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL
)
""")


async def close_pool() -> None:
    global _pool, _sched_pool
    if _sched_pool is not None:
        await _sched_pool.close()
        _sched_pool = None
    if _pool is not None:
        await _pool.close()
        _pool = None
