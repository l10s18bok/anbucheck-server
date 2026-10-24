#!/usr/bin/env python3
"""앱 심사용 가상 대상자 — 심사자가 근무하는 시간대(미국 서부)에 heartbeat를 자동 전송한다.

심사자가 테스트 안전 코드를 연결하면 대시보드(걸음수 그래프·마지막 확인)와 알림 목록이
채워진 상태로 보이게 하는 것이 목적이다. 앱이 쓰는 공개 API만 호출하며 DB를 직접 건드리지 않는다.

  setup     가상 대상자 등록 + 예약시각 설정 + 지난 29일 걸음수 채우기
  tick      launchd가 10분마다 호출. 시간대 안이면 오늘 정시 안부 / 수동 안부를 보낸다
  status    안전 코드·오늘 전송 기록·서버 상태 출력
  teardown  심사 통과 후 가상 대상자 계정 삭제(심사자 연결도 함께 사라진다)

상태 파일(기기 토큰 포함)은 저장소 밖 ~/.anbu-review-demo/state.json 에 둔다. 커밋하지 말 것.

설계 메모:
  · 대상자 시간대를 America/Los_Angeles로 등록한다. 알림 목록 정리 잡(00:00 KST)은 대상자 시간대
    자정 이전 알림만 지우므로, PT 오전에 생긴 알림이 그날 PT 근무 시간 내내 목록에 남는다.
  · 정시 안부(scheduled_key = 날짜_09:00)는 하루 1회. 서버가 '오늘 안부 확인 완료'와 '오늘 N보'를 만든다.
  · 수동 안부(scheduled_key 없음)는 MANUAL_INTERVAL마다 추가로 보내 알림 목록과 푸시를 계속 새로 채운다.
    걸음수는 하루 안에서 줄지 않게 조금씩 늘린다(같은 날 기록이 여러 건이어도 그래프가 뒤집히지 않게).
  · 지난 날짜 키는 서버가 '지난 기록 보정'으로 받아 그래프에만 넣는다(당일 알림 없음).
"""

import argparse
import json
import os
import random
import secrets
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

BASE_URL = "https://web-production-43beb.up.railway.app"
TZ_NAME = "America/Los_Angeles"
TZ = ZoneInfo(TZ_NAME)

SCHEDULE_HOUR, SCHEDULE_MINUTE = 9, 0       # 대상자 예약시각(PT). 미수신 체크는 +2h = 11:00 PT
WINDOW_START_HOUR, WINDOW_END_HOUR = 9, 17  # 전송하는 시간대(PT)
MANUAL_INTERVAL = timedelta(hours=3)        # 정시 안부 이후 수동 안부 간격. 0이면 수동 안부 안 보냄
STEPS_MIN, STEPS_MAX = 2000, 20000
BACKFILL_DAYS = 29

STATE_DIR = Path.home() / ".anbu-review-demo"
STATE_FILE = STATE_DIR / "state.json"


def log(msg: str) -> None:
    now = datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S %Z")
    print(f"[{now}] {msg}", flush=True)


def load_state() -> dict:
    if not STATE_FILE.exists():
        return {}
    return json.loads(STATE_FILE.read_text())


def save_state(state: dict) -> None:
    STATE_DIR.mkdir(mode=0o700, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2))
    os.chmod(tmp, 0o600)
    tmp.replace(STATE_FILE)


def api(method: str, path: str, body: dict | None = None, token: str | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE_URL + path, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=20) as res:
            raw = res.read().decode()
            return res.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        raw = e.read().decode(errors="replace")
        raise RuntimeError(f"{method} {path} → HTTP {e.code}: {raw[:300]}") from None


def send_heartbeat(state: dict, *, steps: int, at: datetime, scheduled_key: str | None, manual: bool) -> None:
    payload = {
        "device_id": state["device_id"],
        "timestamp": at.isoformat(),
        "manual": manual,
        "steps_delta": steps,
        "suspicious": False,
        "battery_level": random.randint(55, 100),
        "timezone": TZ_NAME,
    }
    if scheduled_key:
        payload["scheduled_key"] = scheduled_key
    api("POST", "/api/v1/heartbeat", payload, token=state["device_token"])


def cmd_setup(args) -> None:
    if load_state() and not args.force:
        sys.exit(f"이미 설정돼 있습니다: {STATE_FILE} (다시 만들려면 teardown 후 실행)")

    device_id = "review-demo-" + secrets.token_hex(8)
    _, reg = api("POST", "/api/v1/users", {
        "role": "subject",
        "device": {
            "device_id": device_id,
            "fcm_token": None,
            "platform": "android",
            "os_version": "Android 15",
            "timezone": TZ_NAME,
            "locale": "en_US",
        },
    })
    state = {
        "device_id": device_id,
        "device_token": reg["device_token"],
        "invite_code": reg["invite_code"],
        "user_id": reg["user_id"],
        "created_at": datetime.now(TZ).isoformat(),
        "day": None,
    }
    save_state(state)
    log(f"등록 완료 — 안전 코드 {state['invite_code']} (user_id {state['user_id']})")

    api("PATCH", f"/api/v1/devices/{device_id}/heartbeat-schedule",
        {"heartbeat_hour": SCHEDULE_HOUR, "heartbeat_minute": SCHEDULE_MINUTE},
        token=state["device_token"])
    log(f"예약시각 {SCHEDULE_HOUR:02d}:{SCHEDULE_MINUTE:02d} PT 설정")

    today = datetime.now(TZ).date()
    for i in range(BACKFILL_DAYS, 0, -1):
        d = today - timedelta(days=i)
        at = datetime(d.year, d.month, d.day, SCHEDULE_HOUR, SCHEDULE_MINUTE + 5, tzinfo=TZ)
        key = f"{d.isoformat()}_{SCHEDULE_HOUR:02d}:{SCHEDULE_MINUTE:02d}"
        send_heartbeat(state, steps=random.randint(STEPS_MIN, STEPS_MAX), at=at, scheduled_key=key, manual=False)
        time.sleep(0.3)
    log(f"지난 {BACKFILL_DAYS}일 걸음수 채움")

    # 오늘 막대도 비지 않게, 시간대 밖이어도 오늘 정시 안부는 바로 보낸다(예약시각이 지났을 때만).
    now = datetime.now(TZ)
    cmd_tick(args, ignore_window=now.hour * 60 + now.minute >= SCHEDULE_HOUR * 60 + SCHEDULE_MINUTE)


def cmd_tick(args, ignore_window: bool = False) -> None:
    state = load_state()
    if not state:
        log("상태 파일 없음 — setup을 먼저 실행하세요")
        return
    now = datetime.now(TZ)
    if not ignore_window and not (WINDOW_START_HOUR <= now.hour < WINDOW_END_HOUR):
        return

    today = now.date().isoformat()
    day = state.get("day")
    if not day or day.get("date") != today:
        day = {"date": today, "steps": random.randint(STEPS_MIN, STEPS_MAX),
               "scheduled_sent": False, "last_sent": None}

    if not day["scheduled_sent"]:
        key = f"{today}_{SCHEDULE_HOUR:02d}:{SCHEDULE_MINUTE:02d}"
        send_heartbeat(state, steps=day["steps"], at=now, scheduled_key=key, manual=False)
        day["scheduled_sent"] = True
        day["last_sent"] = now.isoformat()
        log(f"정시 안부 전송 — {key}, {day['steps']}보")
    elif MANUAL_INTERVAL and now - datetime.fromisoformat(day["last_sent"]) >= MANUAL_INTERVAL:
        day["steps"] = min(STEPS_MAX, day["steps"] + random.randint(100, 1500))
        send_heartbeat(state, steps=day["steps"], at=now, scheduled_key=None, manual=True)
        day["last_sent"] = now.isoformat()
        log(f"수동 안부 전송 — {day['steps']}보")

    state["day"] = day
    save_state(state)


def cmd_status(args) -> None:
    state = load_state()
    if not state:
        sys.exit("설정되지 않았습니다")
    print(f"안전 코드 : {state['invite_code']}")
    print(f"device_id : {state['device_id']}")
    print(f"오늘 기록 : {json.dumps(state.get('day'), ensure_ascii=False)}")
    _, me = api("GET", "/api/v1/devices/me", token=state["device_token"])
    print(f"서버      : last_seen={me.get('last_seen')} guardian_count={me.get('guardian_count')} "
          f"schedule={me.get('heartbeat_hour')}:{me.get('heartbeat_minute'):02d}")


def cmd_teardown(args) -> None:
    state = load_state()
    if not state:
        sys.exit("설정되지 않았습니다")
    api("DELETE", "/api/v1/users/me", token=state["device_token"])
    STATE_FILE.rename(STATE_FILE.with_name(f"state.deleted-{int(time.time())}.json"))
    log(f"가상 대상자 삭제 완료 — {state['invite_code']}")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("setup")
    s.add_argument("--force", action="store_true")
    sub.add_parser("tick")
    sub.add_parser("status")
    sub.add_parser("teardown")
    args = p.parse_args()
    try:
        {"setup": cmd_setup, "tick": cmd_tick, "status": cmd_status, "teardown": cmd_teardown}[args.cmd](args)
    except RuntimeError as e:
        log(f"실패: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
