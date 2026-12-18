from datetime import date

from pydantic import BaseModel, Field

from config import HEARTBEAT_HOUR_MIN, HEARTBEAT_HOUR_MAX


class FcmTokenIn(BaseModel):
    fcm_token: str = Field(..., max_length=4096)
    locale: str | None = Field(default=None, max_length=32)  # 기기 로케일
    # 미지정(구버전 클라)이면 False로 기록한다 — 플래그가 **현재 실행 중인 클라**를
    # 반영해야 하므로, 신버전→구버전 다운그레이드 시 자가 치유되도록 항상 덮어쓴다.
    supports_push_heartbeat: bool = False
    # 기기의 현재 IANA 시간대 — 앱 포그라운드 진입 때 실린다. 보호자 기기도 보낸다
    # (보호자 방해금지 시간 판정이 보호자 기기 시간대를 쓰므로). 무효하면 무시한다.
    # 길이 제한은 timezone_sync에서 한다(여기서 걸면 토큰 갱신까지 422로 실패한다).
    timezone: str | None = None


class HeartbeatScheduleIn(BaseModel):
    # 상한이 23이 아니라 21인 이유는 config.HEARTBEAT_HOUR_MAX 주석 참조
    # (22시 이상은 서버 미수신 체크가 영원히 발화하지 않는다).
    heartbeat_hour: int = Field(..., ge=HEARTBEAT_HOUR_MIN, le=HEARTBEAT_HOUR_MAX)
    heartbeat_minute: int = Field(..., ge=0, le=59)


class ShareStepsIn(BaseModel):
    """대상자의 걸음수 공개 여부(안부 시각 설정 창의 스위치). 표시만 바꾼다 — database.py share_steps 주석."""
    share_steps: bool


class ShareStepsOut(BaseModel):
    share_steps: bool


class HeartbeatScheduleOut(BaseModel):
    device_id: str
    heartbeat_hour: int
    heartbeat_minute: int
    message: str


class StepsSnapshotIn(BaseModel):
    """[내 걸음수] 버튼이 올리는 그 시점까지의 당일 누적 걸음수.

    상한 200000은 하루 걸음수로 도달 불가능한 값이라 오염된 센서값·조작을 거른다
    (기네스 기록 수준의 하루 걸음도 이보다 훨씬 작다).
    """
    steps_delta: int = Field(..., ge=0, le=200000)
    days: int = Field(default=30, ge=7, le=30)


class StepsBackfillDayIn(BaseModel):
    date: date
    steps: int = Field(..., ge=0, le=200000)


class StepsBackfillIn(BaseModel):
    """지난 걸음수 채우기 — 앱이 기기에 남은 최근 일별 걸음수를 보낸다(services.step_backfill).

    기기에 기록이 없는 날(폰 꺼짐 등)은 앱이 빼고 보낸다. 받을 날짜 범위·빈 날 판정은 서버가 한다.
    """
    days: list[StepsBackfillDayIn] = Field(..., max_length=10)


class StepsBackfillOut(BaseModel):
    filled: list[str]   # 이번에 채운 날짜(ISO)
    skipped: list[str]  # 이미 값이 있음·범위 밖·충돌로 건너뛴 날짜(ISO)


class DeviceInfoOut(BaseModel):
    device_id: str
    heartbeat_hour: int
    heartbeat_minute: int
    last_seen: str | None = None
    subscription_active: bool = False
    subscription_plan: str | None = None
    guardian_count: int = 0
    # 무료 체험·구독이 끝나지 않은 보호자 수 — 앱이 긴급·보고 버튼을 켤지 정한다.
    reachable_guardian_count: int = 0
    # 구독이 끝나 안부 보내기가 멈췄는가(services/send_gate) — 앱이 알람·워커·미전송 예약을 멈추거나 되살린다.
    send_blocked: bool = False
    is_also_subject: bool = False
    invite_code: str | None = None
    # Android FCM v2 실기기 시험 모드(시험 전용) — 앱이 알람 끔·one-off +5분을 적용한다.
    android_v2_test: bool = False
    # ⚠️ 위 android_v2_test는 설치된 1.3.7+72·1.3.8+73이 읽으므로 그 빌드가 사라질 때까지 함께 둔다.
    # android_v2_active는 2026-12-05부터 계산하지 않는다(항상 null) — 어떤 앱도 읽지 않는 진단 값이었다.
    # 필드는 응답 모양을 바꾸지 않으려고 남긴다. 진단은 관리자 엔드포인트(services/android_v2.is_active_for).
    android_v2_active: bool | None = None
    # 걸음수 공개 여부(users.share_steps). 대상자 기능이 있는 기기만 의미가 있다.
    share_steps: bool = True
