from pydantic import BaseModel, Field
from typing import Literal, Optional


class DeviceIn(BaseModel):
    device_id: str = Field(..., min_length=1, max_length=256)
    fcm_token: Optional[str] = Field(default=None, max_length=4096)
    platform: Literal["android", "ios"]
    os_version: Optional[str] = Field(default=None, max_length=128)
    timezone: Optional[str] = Field(default="Asia/Seoul", max_length=64)  # IANA timezone
    locale: Optional[str] = Field(default="ko_KR", max_length=32)  # 기기 로케일
    # iOS Notification Service Extension 탑재 여부. 구버전 클라는 이 필드를 보내지
    # 않으므로 False가 되고, 서버는 그 기기에 예약시각 트리거 푸시를 보내지 않는다.
    supports_push_heartbeat: bool = False


class UserRegisterIn(BaseModel):
    role: Literal["subject", "guardian"]
    device: DeviceIn
    # 걸음수 공개 여부 — **신규 가입(INSERT)에만** 쓴다. 새 앱은 false(신규 대상자 기본 비공개)를 보내고,
    # 구버전 앱은 보내지 않으므로 None → DB 기본값 true. 같은 기기 재가입(기존 행)은 이 값을 무시하고
    # 사용자가 정한 값을 유지한다(database.py share_steps 주석 참조).
    share_steps: Optional[bool] = None


class EnableSubjectIn(BaseModel):
    """G+S 활성화 요청 본문(선택). 구버전 앱은 본문을 보내지 않는다."""
    share_steps: Optional[bool] = None


class SubscriptionOut(BaseModel):
    plan: str
    expires_at: str
    is_active: bool


class UserRegisterOut(BaseModel):
    user_id: int
    device_token: str
    invite_code: Optional[str] = None
    subscription: Optional[SubscriptionOut] = None
    existing_role: Optional[str] = None  # 재가입 시 기존 role (요청 role과 다를 때만 포함)
