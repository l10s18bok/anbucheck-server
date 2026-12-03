"""활동량 등급 — 걸음수 비공개 대상자의 정상 안부 Push에 "활동량: 활동적"을 붙일 때 쓴다(2026-12-03).

⚠️ **보호자 앱 카드와 같은 규칙이어야 한다** — 앱 `activityLabelFromSteps`
(kr.co.anbucheck `guardian_dashboard_controller.dart`)가 `/subjects`의 `weekly_steps`로 같은 판정을 한다.
기준을 한쪽만 바꾸면 같은 날 푸시는 "활동적", 카드는 "운동 필요"로 어긋난다 — 바꿀 땐 두 곳을 함께.

입력은 `subject_service.get_step_history(days=7)`의 결과 그대로다(`/subjects`와 같은 함수):
None = 가입 전 날(제외), 0 = 기록 없는 날(**포함** — 앱도 0을 유효값으로 센다).
"""

ACTIVITY_MIN_DAYS = 3        # 유효한 날이 이보다 적으면 "데이터 수집 중" → 등급 없음
VERY_ACTIVE_AVG = 6000       # 평균 이상이면 아주 활동적
ACTIVE_AVG = 3000            # 평균 이상이면 활동적, 미만이면 운동 필요


def activity_tier(steps: list[int | None]) -> str | None:
    """7일 걸음수 → "very_active" | "active" | "needs_exercise" | None(수집 중)."""
    valid = [s for s in steps if s is not None]
    if len(valid) < ACTIVITY_MIN_DAYS:
        return None
    avg = sum(valid) / len(valid)
    if avg >= VERY_ACTIVE_AVG:
        return "very_active"
    if avg >= ACTIVE_AVG:
        return "active"
    return "needs_exercise"
