from datetime import datetime

from pydantic import BaseModel, Field, field_validator


class LocationPayload(BaseModel):
    latitude: float = Field(..., ge=-90.0, le=90.0)
    longitude: float = Field(..., ge=-180.0, le=180.0)
    accuracy_meters: float | None = Field(default=None, ge=0)
    captured_at: datetime | None = None

    @field_validator("captured_at")
    @classmethod
    def _drop_naive(cls, v: datetime | None) -> datetime | None:
        # 1.3.8 이하 앱은 기기 로컬 시각을 오프셋 없이 보낸다("2026-12-08T13:10:46").
        # 그대로 두면 timestamptz 에 UTC 로 저장돼 보호자 지도의 수집 시각이 시간대만큼
        # 밀린다(KST +9시간). 시간대를 알 수 없으니 버린다 — 앱은 없으면 수신 시각을 보여 준다.
        if v is not None and v.tzinfo is None:
            return None
        return v


class EmergencyIn(BaseModel):
    device_id: str = Field(..., min_length=1, max_length=256)
    location: LocationPayload | None = None
    message: str | None = Field(default=None, max_length=100)
    # 나를 위한 안부도 쓰는 사람만 앱이 싣는다. 없으면 지금까지처럼 보호자 전원에게만.
    to_guardians: bool = True
    to_contact: bool = False


class EmergencyOut(BaseModel):
    status: str
    message: str
    sent_guardians: int = 0     # 긴급 푸시가 실제로 나간 보호자 수
    sent_contact: bool = False  # 연락받을 분께 메일이 한 통이라도 나갔는가
