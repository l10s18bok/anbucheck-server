"""DB 장애를 Discord에 "응답 없음 1건 + 복구 1건"으로 알린다.

스케줄러 잡 3개(미수신 체크·iOS 트리거·+60m 알림)는 매분 가장 먼저 `pg_try_advisory_lock`을
보낸다. 그 쿼리를 DB 상태 점검으로 쓴다 — 락 단계가 `DbUnreachableError`로 끝나면 `mark_down`,
정상 왕복하면 `mark_up`(database.try_advisory_lock / scheduler._singleton).

왜 따로 두는가 (2026-11-20): Railway 내부망이 3분 40초 끊긴 장애 하나에 Discord 알림이 6건 왔다
(잡 3개 × "tick 겹침" + "TimeoutError"). 정작 알고 싶은 "언제부터 언제까지 멈췄나"는 어디에도
없어 Railway 로그를 뒤져야 했다. 이제는:
  🔴 DB 응답 없음 — 첫 감지 시각 + 원인 예외          (장애 시작 1건)
  🔴 DB 응답 없음 지속 — N분째                          (30분마다, 길어질 때만)
  🟢 DB 복구 — 첫 감지 ~ 복구 시각 (지속 시간, 실패 횟수) (복구 1건)

· 상태는 프로세스 메모리다. 장애 중 재시작되면 새 프로세스가 장애를 다시 감지해 1건 더 보낸다.
· 상태를 바꾸는 mark_down/mark_up은 잡 래퍼(이벤트 루프)에서만 부른다 — 그래서 잠금이 없다.
  APScheduler 리스너는 루프 스레드에서 불린다는 보장이 없으므로 is_down() 읽기만 한다.
· 시각은 감지 기준이다 — 첫 실패는 락 타임아웃(SCHED_LOCK_TIMEOUT)만큼 실제 시작보다 늦게 찍힌다.
"""
from __future__ import annotations

import threading
import time
from datetime import datetime
from zoneinfo import ZoneInfo

_KST = ZoneInfo("Asia/Seoul")

# 장애가 길어질 때 "지속" 알림을 다시 보내는 간격(초)
REMIND_SECONDS = 1800

_down_since: float | None = None   # 첫 감지 시각(epoch 초). None이면 정상
_last_alert: float = 0.0           # 마지막 장애 알림 시각
_fail_count = 0                    # 장애 중 락 단계 실패 횟수(잡별 합계)


def is_down() -> bool:
    return _down_since is not None


def _fmt(ts: float) -> str:
    return datetime.fromtimestamp(ts, _KST).strftime("%H:%M:%S")


def _fmt_duration(seconds: float) -> str:
    s = int(round(seconds))
    if s < 60:
        return f"{s}초"
    m, s = divmod(s, 60)
    if m < 60:
        return f"{m}분 {s}초" if s else f"{m}분"
    h, m = divmod(m, 60)
    return f"{h}시간 {m}분" if m else f"{h}시간"


def _send_down(context: str, exc: BaseException) -> None:
    from services.notify import notify_error_sync
    threading.Thread(
        target=notify_error_sync,
        args=(context,),
        kwargs={"exc": exc, "throttle": False},
        daemon=True,
    ).start()


def _send_up(context: str, detail: str) -> None:
    from services.notify import notify_recovery_sync
    threading.Thread(target=notify_recovery_sync, args=(context, detail), daemon=True).start()


def mark_down(job_name: str, exc: BaseException, now: float | None = None) -> None:
    """락 단계 실패. 장애 시작이면 1건 알리고, 길어지면 REMIND_SECONDS마다 다시 알린다."""
    global _down_since, _last_alert, _fail_count
    now = time.time() if now is None else now
    _fail_count += 1
    if _down_since is None:
        _down_since = now
        _last_alert = now
        _send_down(f"DB 응답 없음 — 첫 감지 {_fmt(now)} KST (잡 '{job_name}')", exc)
    elif now - _last_alert >= REMIND_SECONDS:
        _last_alert = now
        _send_down(
            f"DB 응답 없음 지속 — {_fmt(_down_since)} KST부터 {_fmt_duration(now - _down_since)}째",
            exc,
        )


def mark_up(now: float | None = None) -> None:
    """락 쿼리가 정상 왕복했다. 장애 중이었으면 복구 1건을 알리고 상태를 지운다."""
    global _down_since, _last_alert, _fail_count
    if _down_since is None:
        return
    now = time.time() if now is None else now
    since, fails = _down_since, _fail_count
    _down_since, _last_alert, _fail_count = None, 0.0, 0
    _send_up(
        "DB 응답 복구",
        f"{_fmt(since)} ~ {_fmt(now)} KST · {_fmt_duration(now - since)} 동안 응답 없음 "
        f"(락 단계 실패 {fails}회). 창 방식이라 그동안 놓친 대상은 다음 tick이 이어서 처리한다.",
    )


def _reset_for_tests() -> None:
    global _down_since, _last_alert, _fail_count
    _down_since, _last_alert, _fail_count = None, 0.0, 0
