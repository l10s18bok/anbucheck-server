"""활동량 등급 — 걸음수 비공개 대상자의 정상 안부 Push 본문 "오늘 활동량 : 활동적"에 쓴다.

**입력은 그날 걸음수 하나다**(2026-12-11 사용자 결정 — 이전 2026-12-03판은 보호자 카드와 같은 7일 평균이었다).
매일 오는 알림은 그날 소식이어야 하고, 걸음수 공개 대상자 Push("오늘 N보를 걸으셨습니다")와 짝이 맞는다.
보호자 카드는 그대로 7일 평균이며 라벨이 "7일 활동량 : …"으로 기간을 밝힌다(앱 `guardian_activity_prefix_7d`) —
그래서 같은 날 푸시와 카드의 등급이 다를 수 있고, 그것은 의도다.

⚠️ **기준값(3000·6000)은 앱과 같아야 한다** — 앱 `activityTierFromSteps`
(kr.co.anbucheck `guardian_dashboard_controller.dart`)가 7일 평균에 같은 기준을 쓴다. 바꿀 땐 두 곳을 함께.

"그날 걸음수"는 정시 전송에 실린 `steps_delta` — 기기 로컬 자정부터 전송 시각까지의 누적이다.
7일 평균의 각 날도 같은 값(정시 전송분, 지난 걸음수 채우기는 값이 있는 날을 덮지 않는다)이라 척도가 같다.
"""

VERY_ACTIVE_STEPS = 6000     # 이상이면 아주 활동적
ACTIVE_STEPS = 3000          # 이상이면 활동적, 미만이면 운동 필요


def daily_activity_tier(steps: int | None) -> str | None:
    """그날 걸음수 → "very_active" | "active" | "needs_exercise".

    None(권한 거부)·0 이하는 None — 0보로 "운동 필요"를 보내면 걸음수 기록 없는 날을 판정하는 셈이라
    라벨 없이 정형 문구로 둔다(공개 대상자 Push의 `> 0` 가드와 같다).
    """
    if steps is None or steps <= 0:
        return None
    if steps >= VERY_ACTIVE_STEPS:
        return "very_active"
    if steps >= ACTIVE_STEPS:
        return "active"
    return "needs_exercise"
