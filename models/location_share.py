from pydantic import BaseModel, Field

from models.emergency import LocationPayload


class LocationShareIn(BaseModel):
    """대상자가 안부 알림을 탭해 현재 위치만 보호자에게 보내는 요청.

    위치가 없으면 보낼 것이 없으므로 필수다(긴급 요청과 달리 위치가 이 요청의 전부다).
    """
    device_id: str = Field(..., min_length=1, max_length=256)
    location: LocationPayload


class LocationShareOut(BaseModel):
    status: str
    # 연결된 보호자 수(구독 상태 무관). 0이면 앱이 "보낼 보호자가 없다"고 안내한다 —
    # 만료 보호자만 있는 경우를 대상자에게 드러내지 않으려고 구독 상태로 거르지 않는다.
    guardians: int
    # 나를 위한 안부의 "마지막 위치"로 저장했는가.
    saved: bool = False
