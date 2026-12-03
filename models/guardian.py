from pydantic import BaseModel, Field
from typing import Optional


class SubjectLinkIn(BaseModel):
    invite_code: str = Field(..., min_length=1, max_length=64)


class SubjectAliasSyncIn(BaseModel):
    """보호자가 대상자에게 붙인 별칭 동기화 (invite_code → 별칭).

    개별 저장(1개짜리 맵)과 앱 업데이트 후 1회 백필(맵 전체)이 같은 엔드포인트를
    쓴다. 요청한 보호자의 연결 행만 갱신하므로 멱등하다.
    max_subjects 상한이 5명이라 여유를 둔 20개로 제한한다.
    """
    aliases: dict[str, str] = Field(..., max_length=20)


class AlertSummary(BaseModel):
    id: int
    days_inactive: int


class SubjectOut(BaseModel):
    guardian_id: int
    user_id: int
    invite_code: str
    last_seen: Optional[str] = None
    status: str  # normal | warning
    alert: Optional[AlertSummary] = None
    device_id: Optional[str] = None
    heartbeat_hour: int = 18
    heartbeat_minute: int = 0
    battery_level: Optional[int] = None
    # 최근 7일 일별 걸음수. index 0 = 6일 전, index 6 = 오늘 (대상자 로컬 타임존 기준).
    # users.created_at 이전 날짜는 None, 이후인데 heartbeat 없으면 0.
    weekly_steps: list[Optional[int]] = []
    # 걸음수 날짜를 나눈 대상자 시간대의 지금 UTC 시차(분). 보호자 앱이 자기 시차와 다르면
    # 차트 라벨에 '현지 기준'을 붙인다. 구버전 앱은 이 필드를 무시한다.
    utc_offset_minutes: Optional[int] = None
    # 대상자의 걸음수 공개 여부(users.share_steps). false면 보호자 앱이 그래프·걸음수 알림 카드를 숨기고
    # 활동량 라벨+애니메이션만 그린다. ⚠️ weekly_steps는 그대로 싣는다(라벨 계산·다시 켰을 때 표시용) —
    # 표시만 바꾸는 기능이다. 구버전 보호자 앱은 이 필드를 무시해 그래프를 계속 그린다(사용자 결정, 2026-12-03).
    share_steps: bool = True


class SubjectLinkOut(BaseModel):
    guardian_id: int
    subject: SubjectOut


class SubjectListOut(BaseModel):
    subjects: list[SubjectOut]
    max_subjects: int
    can_add_more: bool
    subscription_active: bool = True


class StepHistoryOut(BaseModel):
    # 최근 30일 일별 걸음수. index 0 = 29일 전, index 29 = 오늘.
    step_history: list[Optional[int]]
