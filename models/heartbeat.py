from pydantic import BaseModel, ConfigDict, Field
from typing import Any, Optional


class HeartbeatIn(BaseModel):
    # ── heartbeat 영구 하위호환 계약 ──
    # heartbeat 수신은 어떤 앱 버전이 보내도 절대 스키마 사유로 거부하지 않는다.
    # 이 불변식 덕분에 클라이언트는 "heartbeat 전송 유도 알림(subject_safety_net/
    # gs_deadman/send_failed)으로 런치되면 버전 체크를 skip"할 수 있다 — 구버전이
    # 보낸 안부 신호도 항상 수신되므로 "보낸 줄 알았는데 실패"하는 거짓 안심이 없다.
    #   · 모르는 필드(신버전이 추가) → extra="ignore"로 무시하고 수신 (서버 스키마
    #     마이그레이션 없이 클라가 진화 가능). ⚠️ 절대 extra="forbid"로 바꾸지 말 것.
    #   · 빠진 필드(구버전이 미전송) → device_id/timestamp만 필수(없으면 처리 불가),
    #     나머지는 기본값으로 흡수.
    model_config = ConfigDict(extra="ignore")

    device_id: str = Field(..., min_length=1, max_length=256)
    timestamp: str = Field(..., max_length=64)
    manual: bool = False
    # 걸음수는 음수가 될 수 없다(누적값). 비정상 음수는 차단.
    steps_delta: Optional[int] = Field(default=None, ge=0)  # 권한 거부 시 null
    # 빠지면 False(정상/활동확인)로 흡수 — 누락으로 400을 내지 않기 위한 안전 기본값.
    suspicious: bool = False
    battery_level: Optional[int] = Field(default=None, ge=0, le=100)
    # HTTP 재전송 중복 차단용 idempotency key.
    # 자동 heartbeat: "YYYY-MM-DD_HH:MM" (예약 시각 기준). 수동 보고는 미전송(None).
    # 서버는 (device_id, scheduled_key) 조합이 이미 heartbeat_logs에 있으면
    # 부수효과(알림/Push) 없이 200 OK만 반환해 retry가 중복 알림을 만들지 않게 한다.
    scheduled_key: Optional[str] = Field(default=None, max_length=64)
    # 전송 시점 기기의 현재 IANA 시간대(해외 여행·이주 대응). 저장값과 다르면 서버가
    # devices.timezone을 갱신한다(services/timezone_sync.py).
    # ⚠️ max_length를 걸지 말 것 — 초과 시 heartbeat 자체가 422로 거부된다(위 하위호환
    #    계약 위반). 길이·유효성 검사는 timezone_sync가 하고, 무효면 조용히 무시한다.
    timezone: Optional[str] = None
    # ── Android FCM v2 Phase C (앱 저장소 .ref/Android-FCM-v2-정시트리거-체크리스트.md) ──
    # ⚠️ 셋 다 `Any`로 받는다 — 타입·길이 제약을 걸면 형식이 어긋난 안부가 422로 거부된다(위 계약 위반).
    #    정리는 services/heartbeat_service.py `_clean_v2_fields`가 하고, 이상한 값은 버린다.
    # 이 안부를 보낸 경로(fcm_v2 / one-off / periodic / alarm / foreground / ...). 통계 전용.
    trigger: Optional[Any] = None
    # 오늘 v2 콜백이 이 기기에서 불렸는가(Kotlin이 기록한 수신 날짜 == 오늘). 기기별 자동 제외(③)의 입력.
    # 없으면(구버전·iOS) 판정하지 않는다.
    v2_received: Optional[Any] = None
    # 기기 상태 스냅샷(백그라운드 차단·대기 버킷·알림 허용 등). heartbeat_logs.diag에 그대로 보관, 판정에 쓰지 않는다.
    diag: Optional[Any] = None
    # v2 콜백을 가진 Android 앱(1.3.9 이후)이 **모든 안부에** 싣는다(true). 서버는 이걸 보고
    # `devices.supports_push_heartbeat`를 켠다 — 그 플래그는 원래 `PUT /devices/fcm-token`(앱 포그라운드
    # 진입)만 켰으므로, 업데이트 후 앱을 열지 않는 대상자는 영영 v2 대상이 되지 못했다. 끄는 것은
    # 여전히 fcm-token 경로(다운그레이드 자가 치유)다.
    v2_capable: Optional[Any] = None


class HeartbeatOut(BaseModel):
    status: str
    server_time: str
    heartbeat_hour: int
    heartbeat_minute: int
    # 2026-12-05부터 계산하지 않는다(항상 None). 예전에는 서버가 이 기기를 v2 대상으로 보는지 실었는데
    # (1.3.8+74 이전 시험 빌드가 알람 미루기에 썼다), 이제 어떤 앱도 읽지 않아 안부마다 조회 1회 낭비였다.
    # 필드는 응답 모양을 바꾸지 않으려고 남긴다. 진단은 관리자 엔드포인트(services/android_v2.is_active_for).
    android_v2_active: Optional[bool] = None
    # 지금 이 안부를 받을 사람이 없는가(services/no_receiver — 구독 중인 보호자 없음 + 나를 위한 안부 미이용).
    # 안부는 그대로 받아 기록했고, 앱은 **전송 성공으로 다루며** 보이는 알림만 바꾼다(iOS "오늘의 안부를
    # 기록했습니다", Android는 띄우지 않음).
    no_receiver: bool = False
