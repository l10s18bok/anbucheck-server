# 안부 확인 앱 - BackEnd PRD


## 1. 개요


### 1.1 프로젝트명
**Anbu** (안부)

| 항목 | 값 |
|------|-----|
| 도메인 | `anbucheck.co.kr` |
| Android 패키지명 | `kr.co.anbucheck.app` |
| iOS Bundle ID | `kr.co.anbucheck.app` |
| 인앱 결제 상품 ID | `anbu_yearly` |


### 1.2 목적
스마트폰 사용 패턴을 기반으로 사용자의 안녕을 자동으로 확인하는 크로스 플랫폼(Android/iOS) 시스템의 서버 측 설계.
클라이언트로부터 heartbeat를 수신하고, 매일 고정 시각(기본 18:00) + 2시간 내 미수신 시 보호자에게 FCM Push 경고를 발송하는 역할을 담당한다. Heartbeat 트리거는 클라이언트 자체 스케줄링(WorkManager/BGTaskScheduler)으로 동작하며, 서버는 Silent Push를 발송하지 않는다.

**기술 스택:** Python + FastAPI + PostgreSQL (asyncpg) + Railway

**이 앱은 응급상황 알림 앱이 아니다.** 사용자의 일상적 안부 확인만을 목적으로 한다.


### 1.3 핵심 가치
- **제로 인터랙션**: 사용자가 별도 조작 없이 자동으로 안부 신호를 보고
- **최소 배터리 소모**: 상시 백그라운드 실행 없이, OS 네이티브 메커니즘으로 매일 1회 확인
- **신뢰성**: 거짓 경고(false alarm) 최소화
- **크로스 플랫폼**: Android/iOS 동시 지원, 앱 심사 통과 용이한 설계
- **단순함**: 대상 사용자(독거노인 등)가 설치 후 신경 쓸 것 없는 앱
- **개인정보 미수집**: 이름, 전화번호 등 개인정보를 서버에 저장하지 않음


### 1.4 개인정보 보호 원칙
- 서버에 **이름, 전화번호 등 개인정보를 일절 저장하지 않음** — 예외는 본인이 직접 등록하는 나를 위한 안부(§4.7.2)의 이메일·닉네임·전할 글이며, 암호화해 저장하고 그만두면 바로 지운다
- 대상자-보호자 연결은 서버가 발급한 **고유 코드(invite_code)**로 매칭
- DB가 유출되어도 개인 식별 불가 (device_id, invite_code, 보호자가 붙인 별칭만 존재)
- 보호자가 대상자를 식별하기 위한 별칭은 **클라이언트 로컬이 원본**이며, 서버에는 **Push 렌더링용 사본**을 보관한다(`guardians.alias`, §4.4.1). 알림 트레이에 "삼촌 · …"처럼 누구의 알림인지 표시하려면 앱이 꺼져 있어도 OS가 그리는 알림에 이름이 들어가야 하고, 그 문구는 서버만 만들 수 있기 때문이다. 이는 **대상자의 실명이 아니라 보호자가 스스로 붙인 호칭**이고, 저장한 그 보호자에게만 되돌려 보내진다(다른 보호자·대상자에게 노출되지 않음)
- **위치정보는 정기 heartbeat에서 수집하지 않음.** 대상자가 `POST /api/v1/emergency` 호출 시, 또는 안부 알림을 탭해 `POST /api/v1/location-share`를 보낼 때(§4.7.1) lat/lng/accuracy를 1회 첨부하며, 서버는 `notification_events` 테이블에만 저장하고 알림 정리 스케줄러가 대상자·연결된 보호자 모두의 자정이 지나면 다른 알림과 함께 삭제 (§4.7 / §6.4 참조). 긴급 요청 시 대상자가 다이얼로그에 직접 입력한 선택 메시지(`message`, 최대 100자)도 동일 정책 — `notification_events.message_params.note`에만 저장, 자정 정리 시 삭제, 미입력 시 없음 (자유 입력이므로 대상자 본인의 자발적 자기 진술)


### 1.5 수익 모델
- **보호자가 결제**: 3개월 무료 체험 → 이후 연 $9.99 자동 갱신 구독
- **대상자 앱은 완전 무료** (결제 기능 없음, heartbeat 전송만 담당)
- **대상자 최대 5명** (현재 단일 요금·티어 구분 없음 — 단, 한도는 보호자별 `users.max_subjects`(기본 5)로 관리되며 향후 유료 결제로 상향 가능하도록 동적화됨. `get_max_subjects()` 헬퍼가 단일 출처)
- **하단 고정 배너 광고** (유료 구독 보호자는 광고 제거)


### 1.6 플랫폼별 모드 제한

| 플랫폼 | 대상자 모드 | 보호자 모드 | 비고 |
|--------|------------|------------|------|
| **Android** | ✅ 지원 | ✅ 지원 | heartbeat 전송 + 모니터링 모두 가능 |
| **iOS** | ❌ 미지원 | ✅ 전용 | 보호자 모니터링만 가능 (heartbeat 전송 안 함) |

- iOS는 BGTaskScheduler의 불안정성(앱 스와이프 종료 시 미실행)으로 대상자 heartbeat 전송 신뢰성을 보장할 수 없어 보호자 모드만 지원
- 서버 관점에서 iOS 기기의 role은 항상 `guardian` — heartbeat 수신 대상이 아님
- 대상자 등록은 Android 기기에서만 발생


---


## 2. 안부 확인 아키텍처 (서버 관점)

> 📊 **전체 플로우차트**: [heartbeat_flowchart.md](../../kr.co.anbucheck/.claude/docs/heartbeat_flowchart.md) 참조
> — 정본은 **앱 repo**(`kr.co.anbucheck/.claude/docs/`)에 있다. 서버 repo에 있던 사본은 2026-04-19 이후 갱신이 끊겨 폐기된 Silent Push 아키텍처를 설명하고 있었으므로 삭제했다. 사본을 다시 만들지 말 것 — 드리프트가 반복된다.
> - 차트 2: 서버 Heartbeat 수신 후 판정 플로우 (suspicious 판정, 경고 해소/하향)
> - 차트 3: Heartbeat 미수신 시 경고 플로우 (배터리 정보/주의/경고/긴급 등급)
> - 차트 4: 경고 등급 상태도 (정상/주의/경고/긴급)
> - 차트 5: 경고 등급 최종 확정 테이블


### 2.1 서버의 역할

```
┌─────────────────────────────────────────────────────────────┐
│                   서버 (Python FastAPI)                       │
│                      Railway 배포                            │
│                                                             │
│  ┌─────────────┐  ┌──────────────┐  ┌────────────────────┐  │
│  │ API Router   │  │  Scheduler   │  │   Push Service     │  │
│  │             │  │ (APScheduler)│  │ (firebase-admin)   │  │
│  │ · 사용자 등록│  │              │  │                    │  │
│  │ · heartbeat │  │ · 미수신     │  │ · 일반 Push 발송   │  │
│  │ · 대상자    │  │   경고 체크  │  │   (보호자 알림)    │  │
│  │   연결 관리 │  │   (매 1분)   │  │                    │  │
│  │ · 구독 관리  │  │ · 경고 생성  │  │                    │  │
│  │ · FCM 토큰  │  │   (미수신 시) │  │                    │  │
│  │ · 알림 설정 │  │ · 구독 만료  │  │                    │  │
│  │   갱신      │  │   체크       │  │                    │  │
│  └──────┬──────┘  └──────┬───────┘  └─────────┬──────────┘  │
│         │               │                    │              │
│         └───────────────┼────────────────────┘              │
│                         │                                   │
│                  ┌──────▼───────┐                           │
│                  │  PostgreSQL   │                           │
│                  │  (Railway)   │                           │
│                  └──────────────┘                           │
└─────────────────────────────────────────────────────────────┘
```


### 2.2 OS별 서버 동작 차이

| | Android 기기 | iOS 기기 |
|--|-------------|----------|
| heartbeat 트리거 | **클라이언트 WorkManager** (OS 네이티브 스케줄링) | **클라이언트 BGTaskScheduler** (OS 네이티브 스케줄링) |
| 서버 역할 | heartbeat 수신 + 미수신 시 경고 생성 | heartbeat 수신 + 미수신 시 경고 생성 |
| 확인 주기 | 매일 고정 시각 (기본 18:00) | 매일 고정 시각 (기본 18:00) |
| 미수신 체크 | 기기별 heartbeat 시각 + 2시간 경과 시 서버가 매 1분 체크 | 동일 |
| 시각 변경 | 대상자가 변경 → 서버 DB 갱신 → 클라이언트 WorkManager 재예약 | 대상자가 변경 → 서버 DB 갱신 → 클라이언트 BGTask 재예약 |


### 2.3 대상자-보호자 연결 메커니즘

```
[1단계: 대상자 등록]
대상자 앱 → POST /api/v1/users { role: "subject", device: {...} }
서버:
  · users 레코드 생성
  · invite_code 생성: "K7M-4PXR" (7자리 영숫자, UNIQUE 보장)
  · device_token 발급
  · 응답에 invite_code 포함

[2단계: 보호자 등록]
보호자 앱 → POST /api/v1/users { role: "guardian", device: {...} }
서버:
  · users 레코드 생성
  · device_token 발급
  · 아직 연결된 대상자 없음

[3단계: 보호자가 대상자 연결]
보호자 앱 → POST /api/v1/subjects/link { invite_code: "K7M-4PXR" }
서버:
  · invite_code로 대상자 조회
  · guardians 테이블에 매핑 생성
  · 연결 완료

[서버 DB 상태]
users:     { id:1, role:"subject", invite_code:"K7M-4PXR" }
users:     { id:2, role:"guardian", invite_code: NULL }
devices:   { user_id:1, fcm_token:"토큰A" }
devices:   { user_id:2, fcm_token:"토큰B" }
guardians: { subject_user_id:1, guardian_user_id:2 }
```

**고유 코드(invite_code) 생성 규칙:**
- 7자리 영숫자 (대문자 A-Z + 숫자 0-9)
- 포맷: XXX-XXXX (3자리-4자리, 하이픈 구분)
- DB에 UNIQUE 제약조건 → 생성 시 중복 체크 후 발급
- 충돌 시 재생성 (36^7 = 약 783억 조합, 충돌 확률 극히 낮음)


### 2.4 경고 발생 흐름

> 📊 상세 플로우차트: [heartbeat_flowchart.md](../../kr.co.anbucheck/.claude/docs/heartbeat_flowchart.md) — 차트 2, 3, 5 참조

**경고 등급 최종 확정 테이블 (4단계):**

| 등급 | 조건 | 발송 |
|------|------|------|
| 🚨 긴급 | 미수신 3회+ OR suspicious 3회+ | 매일 반복, 보호자 확인까지 종료 없음 |
| ⚠ 경고 | 미수신 2회 OR suspicious 2회 | 1~2회 다음날 재발송 |
| ⚠ 주의 | 미수신 1회 OR suspicious 1회 | 1회 발송 |
| 🔵 정보 | 배터리 ≤ 10% / 자동 heartbeat 정상 수신 / 정상복귀 / 수동 heartbeat | DND 적용 (시간 외 소리, 시간 내 조용) |

```
[heartbeat 수신 시]
heartbeat 수신 → last_seen 갱신
  ├─ is_first_today 판정 (기기 로컬 타임존 자정 이후 수신 이력)
  │   · heartbeat_logs INSERT **전**에 조회해야 정확 (INSERT 이후엔 항상 false)
  │   · auto_report/steps 알림 **중복 방지에만** 사용. heartbeat_logs INSERT는 매번 수행 (이력·차트용)
  ├─ 오늘(기기 로컬 타임존) 이미 heartbeat 수신한 경우 → suspicious 강제 false (하루 첫 heartbeat만 판정)
  ├─ battery_level < 20% + 기존 info 경고 없음 → 정보 등급 1회 발송 (DND 적용)
  └─ suspicious 판정:
      ├─ false → 활성 경고 해소 (resolve_active_alerts → resolved_levels 반환)
      │   ├─ caution/warning/urgent 중 **하나라도** 해소 → 보호자 Push "정상 복귀" (정보 등급 DND 적용)
      │   │                                              auto_report는 중복이라 스킵
      │   ├─ info(배터리)만 해소 또는 해소 없음
      │   │   ├─ manual = true  → 보호자 Push "수동 안부 확인" (사용자 의도적 액션이므로 매번 발송, is_first_today 가드 없음)
      │   │   └─ manual = false AND is_first_today → 보호자 Push "오늘 안부 확인 완료" (당일 1회)
      │   │                                          + steps_delta > 0이면 활동 정보 알림 동시 생성 (당일 1회)
      └─ true  → warning/urgent → caution 하향 (정상 복귀 알림 없음)
               ※ SOS(note='emergency_request')도 하향 대상 — 의도된 현행 동작
               → suspicious_count 기반 보호자 경고 에스컬레이션 (suspicious 전용 문구 사용):
                 ├─ 1회 (suspicious_count=1) → 주의(caution) 등급 + `caution_suspicious` + 보호자 Push (중복 방지)
                 ├─ 2회 (suspicious_count=2) → 경고(warning) 등급 + `warning_suspicious` + 보호자 Push (warning/urgent 없을 때만)
                 ├─ 3회+ (suspicious_count≥3) → 긴급(urgent) 등급 + `urgent_suspicious` + 보호자 Push (매일 반복)
                 └─ 보호자 경고 클리어 시 suspicious_count 리셋 → 다음 suspicious부터 1차 재시작
               ※ suspicious 경로는 heartbeat는 수신되었으나 활동 기록(걸음 + 발화 시점
                  기기 사용)이 없는 경우이므로 scheduler의 미수신 경로(`warning`/`urgent`)와
                  별도 문구로 분기됨

[heartbeat 미수신 시 (기기별 고정 시각 + 2시간 경과 시 체크)]
지정 시각 + 2시간 내 미수신 대상자 감지 (기본: 18:00 → 20:00 체크)
  ├─ 보호자 구독 만료 → 알림 미발송 (heartbeat는 계속 수신)
  ├─ battery_level < 20% → 첫 미수신일만 정보 등급(방전 추정) 발송, 둘째 날부터 아래 등급으로 상향 (2026-12-14)
  │   ※ battery_level이 NULL(모름)이면 이 분기를 건너뛰고 아래 미수신 판정으로 간다
  └─ 누적 미수신 횟수 기반 (기존 활성 경고 상태로 결정):
      ├─ 활성 경고 없음   → 1회 미수신 → 주의 등급
      ├─ caution 활성    → 2회 미수신 → 경고 등급
      ├─ warning 활성    → 3회 이상   → 긴급 등급
      └─ urgent 활성     → 긴급 지속 (days_inactive++, 반복 발송)

[보호자가 경고 클리어 시]
활성 경고 전부 삭제 + suspicious_count 리셋
이후 heartbeat가 여전히 없으면 → 다음 날 같은 시각에 1차 경고부터 재시작

[대상자 긴급 도움 요청 (POST /api/v1/emergency)]
대상자가 앱에서 직접 긴급 버튼 탭 → 확인 다이얼로그 → 전송
  ├─ 기존 경고 에스컬레이션(suspicious_count, days_inactive)과 완전히 독립
  ├─ 즉시 urgent 등급 경고 생성 (caution→warning→urgent 단계 생략)
  │   · alerts 테이블: alert_level='urgent', note='emergency_request'
  │   · notification_events 테이블: message_key='emergency'
  │     (message 있으면 message_params.note에 원문 저장 — optional, max 100)
  ├─ 구독 활성 보호자 전원에게 긴급 Push 발송 (DND 무시, 구독 만료 보호자는 제외 — 의도)
  │   (message 있으면 Push 본문을 대상자 원문으로 치환, 제목은 로케일별 정형 유지)
  └─ 기존 카운터(suspicious_count, days_inactive) 변경하지 않음

[대상자 위치 공유 (POST /api/v1/location-share) — 2026-12-07]
대상자가 자기 안부 알림(전달 완료 → 바로 / 미전송 → 앱 다이얼로그 확인 후)을 탭 → 앱이 현재 위치 1회 획득 → 전송
  ├─ ⚠️ 안부 보고가 아니다 — devices(last_seen·steps_delta·suspicious_count)·alerts를 건드리지 않음
  │   (last_seen을 밀면 iOS 정각 트리거·Android v2 구제·+2h 미수신 체크가 그날 그 기기를 건너뛴다)
  ├─ 연결 보호자 0명이면 저장·발송 없이 guardians=0 응답
  ├─ notification_events: alert_level='info', message_key='location_share', location_* 저장(자정 삭제)
  └─ 구독 활성 보호자에게 Push type='location_share'(정보 스위치·DND 따름, 만료 보호자 제외)
```

- 경고는 **서버에서 직접 보호자 기기에 FCM Push**로 발송
- SMS, 카카오톡 등 외부 메시징 서비스는 사용하지 않음
- 보호자 구독 만료 시 해당 보호자에게 경고를 발송하지 않음

**경고 판정 및 발송:**
- 서버는 각 기기의 `heartbeat_hour` + 2시간 경과 시점에 미수신 여부를 체크
- **야간 억제는 보호자별 DND 하나로만 한다 (서버 전역 야간 발송 제한은 없음):**
  - 구현: `guardian_notification_settings`(`dnd_enabled`/`dnd_start`/`dnd_end`, 기본 **OFF**) → `alert_service.is_in_dnd` → `should_push`. 보호자 자기 타임존(`guardian_timezone`) 기준이며 자정을 넘기는 구간(예: `22:00~07:00`)도 처리한다.
  - **긴급(urgent)은 DND와 무관하게 항상 발송한다.**
  - DND에 걸리면 **푸시만 생략**되고 알림 자체는 사라지지 않는다 — `_save_notification_event`가 푸시 게이트보다 **먼저** 실행되므로 `notification_events`에 그대로 남아 보호자가 앱을 열면 in-app 알림 목록에서 확인할 수 있다.
  - ⚠️ **과거 스펙에 있던 "22:00~09:00 판정 경고를 익일 09:00으로 지연 발송"은 삭제됐다. 다시 넣지 말 것.** 최초 커밋부터 DND와 함께 존재했으나 한 번도 구현되지 않았고(`QUIET_HOUR_START/END` 상수는 정의만 되고 참조 0회 — 이번에 제거), 구현했다면 오히려 해로웠다:
    1. **긴급 등급까지 지연 대상이었다** — 새벽 02:00 판정 긴급 경고가 09:00에 도착하면 최대 11시간 지연이다. 독거 고령자 안부 확인 서비스에서 용납되지 않는다. DND가 urgent를 예외로 두는 현재 동작이 옳다.
    2. **고정 `22:00~09:00`의 기준 타임존이 정의 불가**다(보호자? 대상자?). 20개 언어 글로벌 서비스에서 의미가 없으며, DND는 `guardian_timezone`으로 이미 해결했다.
    3. **둘이 공존하면 상호작용이 정의 불가**다 — "익일 09:00 발송" 시점이 그 보호자의 DND 구간 안이면 어느 쪽이 이기는지 정할 방법이 없다.
  - 남은 한계(별건): DND 기본값이 OFF라 설정하지 않은 보호자는 늦은 시각(예약시각 상한 21:59 → 판정 최대 23:59) 푸시를 받을 수 있다. 해결한다면 DND 기본값/온보딩 쪽에서 다룰 문제이지, 두 번째 억제 메커니즘을 추가할 일이 아니다.
- 보호자가 heartbeat 시각을 변경하면 경고 발송 시각도 자동으로 조정됨

**경고 Push 메시지 (개인정보 미포함):**

> **모든 푸시 `data`에 `sent_at`(발송 시각, UTC epoch 초 문자열)이 붙는다** (2026-09-16, `push_service.send_push` 한 곳). 아래 예시에서는 생략했다. iOS 확장이 "APNs에 보관됐다가 **뒤늦게** 배달된 경고"를 가려내 그때만 안부를 얹어 보내는 데 쓴다(PRD-FrontEnd §2.2.1). 구버전 앱은 무시하며, 필드가 없으면 확장은 현행 동작(즉시 통과)으로 떨어진다. ⚠️ 이 키를 빼거나 형식(초 단위 정수)을 바꾸면 보호 대상자가 있는 G+S 아이폰이 오프라인 뒤 복구 전송을 못 하게 된다.
```json
// 정보 등급 — 배터리 방전 추정
{
  "notification": { "title": "🔋 배터리 방전 추정", "body": "대상자의 폰이 배터리 방전으로 꺼진 것 같습니다. 충전 후 자동으로 정상 복귀됩니다." },
  "data": { "type": "alert_info", "reason": "battery_dead", "subject_user_id": "1", "invite_code": "K7M-4PXR" }
}

// 주의 등급 — 예정 시각+2시간 초과 1회 미수신
{
  "notification": { "title": "⚠ 안부 확인 필요", "body": "오늘 대상자의 안부 확인이 아직 없습니다. 직접 안부를 확인해 보시기 바랍니다." },
  "data": { "type": "alert_caution", "subject_user_id": "1", "invite_code": "K7M-4PXR" }
}

// 경고 등급 — heartbeat 미수신
{
  "notification": { "title": "⚠ 안부 확인", "body": "대상자의 오늘 안부 확인이 없습니다. 통신 불가 상태일 수 있습니다." },
  "data": { "type": "alert_warning", "subject_user_id": "1", "invite_code": "K7M-4PXR" }
}

// 긴급 등급 — 즉시 확인 필요
{
  "notification": { "title": "🚨 긴급: 대상자 확인 필요", "body": "N일 연속 활동 기록이 감지되지 않습니다. 즉시 확인이 필요합니다." },
  "data": { "type": "alert_urgent", "subject_user_id": "1", "invite_code": "K7M-4PXR" }
}

// 긴급 등급 — 대상자 직접 긴급 도움 요청
{
  "notification": { "title": "🚨 긴급 도움 요청", "body": "보호 대상자가 직접 도움을 요청했습니다. 즉시 확인해 주세요." },
  "data": { "type": "alert_emergency", "subject_user_id": "1", "invite_code": "K7M-4PXR" }
}

// 정보 등급 — 자동 heartbeat 정상 수신 (본문은 걸음수가 있으면 그것으로 대체, 아래 참조)
{
  "notification": { "title": "✅ 오늘 안부 확인 완료", "body": "삼촌 · 오늘 1,234보를 걸으셨습니다." },
  "data": { "type": "auto_report", "subject_user_id": "1", "invite_code": "K7M-4PXR" }
}

// 정보 등급 — 수동 안부 확인
{
  "notification": { "title": "✅ 수동 안부 확인", "body": "대상자께서 직접 안부 확인을 보냈습니다." },
  "data": { "type": "manual_report", "subject_user_id": "1", "invite_code": "K7M-4PXR" }
}

// 정보 등급 — 경고 자동 해소 (heartbeat 복구 시)
{
  "notification": { "title": "✅ 정상 복귀", "body": "보호 대상자의 안부가 정상적으로 확인되었습니다." },
  "data": { "type": "alert_resolved", "subject_user_id": "1", "invite_code": "K7M-4PXR" }
}
```
- 서버에 실명이 없으므로 Push **본문**은 "대상자"로 표시
- Push **본문** 앞에는 보호자가 붙인 별칭이 붙는다 — `"오늘 안부 확인이…" → "삼촌 · 오늘 안부 확인이…"` (`push_service.decorate_body`, §6.7). 별칭이 없으면(미동기화·구버전 앱) 본문도 정형 문구 그대로라 하위호환이 유지된다
- 앱 내 화면(대시보드·알림 목록)은 여전히 **로컬 별칭**으로 표시한다 — 서버 사본은 Push 렌더링 전용이며 `/subjects` 응답에는 포함되지 않는다


---


## 3. 프로젝트 구조

```
server/
├── main.py                         # 엔트리포인트 (FastAPI 앱 생성 + uvicorn 실행)
├── config.py                       # 환경변수 기반 설정
├── database.py                     # PostgreSQL 연결 풀 (asyncpg) + 테이블 초기화
├── routers/
│   ├── user.py                     # POST /api/v1/users, DELETE /api/v1/users/me
│   ├── heartbeat.py                # POST /api/v1/heartbeat
│   ├── subject.py                  # POST /api/v1/subjects/link, GET /api/v1/subjects, DELETE unlink
│   ├── alert.py                    # GET /api/v1/alerts, PUT clear, PUT clear-all
│   ├── device.py                   # GET /api/v1/devices/me, POST me/steps, PUT fcm-token, PATCH/PUT heartbeat-schedule
│   ├── app_version.py              # GET /api/v1/app/version-check, PUT/GET /api/v1/admin/app-version
│   ├── subscription.py             # GET/POST /api/v1/subscription
│   ├── guardian_notification_settings.py  # GET/PUT /api/v1/guardian/notification-settings
│   ├── notifications.py            # GET/DELETE /api/v1/notifications
│   ├── emergency.py                # POST /api/v1/emergency (긴급 도움 요청)
│   ├── location_share.py           # POST /api/v1/location-share (안부 알림 탭 위치 공유, 안부 보고 아님)
│   └── iap_notification.py         # POST /api/v1/iap/google-notifications, /apple-notifications (RTDN 수신)
├── services/
│   ├── user_service.py             # 사용자 등록, invite_code 생성
│   ├── heartbeat_service.py        # heartbeat 비즈니스 로직
│   ├── alert_service.py            # 경고 생성/클리어/보호자 Push 발송, DND 판정
│   ├── emergency_service.py        # 긴급 도움 요청 처리 (즉시 urgent 경고 생성 + Push)
│   ├── location_share_service.py   # 위치 공유 처리 (notification_events 저장 + info Push, devices 미변경)
│   ├── subject_service.py          # 대상자-보호자 연결 관리
│   ├── push_service.py             # 일반 Push 발송 (보호자 경고 알림)
│   ├── subscription_service.py     # 구독 상태 관리 (영수증 검증 + DB 반영)
│   ├── iap_verify_service.py       # Apple/Google IAP API 호출 (verify + acknowledge)
│   ├── iap_notification_service.py # RTDN 페이로드 분기 + DB UPDATE (Google + Apple 공용)
│   ├── scheduler.py                # APScheduler 미수신 경고 체크 + 구독 만료 + 정리 작업 + 잡 오류 Discord 알림 리스너
│   └── notify.py                   # Discord 에러 웹훅 알림 + 최근 로그 링버퍼 (§10.5 운영 모니터링)
├── models/
│   ├── user.py                     # Pydantic 모델 (요청/응답 스키마)
│   ├── device.py
│   ├── guardian.py
│   ├── alert.py
│   ├── heartbeat.py
│   ├── subscription.py
│   ├── app_version.py
│   └── notification_settings.py
├── middleware/
│   └── auth.py                     # device_token 기반 인증 (FastAPI Depends)
├── requirements.txt                # Python 패키지 목록
└── Dockerfile                      # Railway 배포용 (python main.py)
```


---


## 4. API 설계


### 4.1 사용자 등록 (대상자)
> ⚠️ **2026-12-18부터 처음 보는 기기의 `role=subject`는 403으로 거부한다**(새로 대상자로 가입하는 길 없음 — 새 앱은 모두
> 보호자로 가입하고 [내 안전 코드 생성]으로 G+S가 된다). 이미 등록된 device_id의 재등록(재설치·401 복구)은 아래 그대로
> 통과한다 — 막으면 앱이 로그인 정보를 지워 옛 대상자의 안부가 멈춘다. 옛 앱은 이 거부를 "서버에 연결할 수 없습니다"로
> 보여 주므로 **Android 새 버전이 스토어에 나온 뒤에** 배포한다. 앱 최소 버전은 올리지 않는다(사용자 결정).

```
POST /api/v1/users
Body:
{
  "role": "subject",
  "device": {
    "device_id": "uuid-v4",
    "fcm_token": "fcm-token-string",
    "platform": "android",
    "os_version": "Android 14",
    "timezone": "Asia/Seoul"
  }
}
Response: 201 Created
{
  "user_id": 1,
  "invite_code": "K7M-4PXR",
  "device_token": "generated-bearer-token",
  "existing_role": null
}
```

- 기기 정보와 역할만 전송
- `invite_code`��� 서버가 생성 (7자리 영숫자, UNIQUE 보장)
- `device_token`은 **만료 없이 무제한** ��효
- `timezone`: IANA 타임존 문자열 (기본값 `Asia/Seoul`)
- `existing_role`: 동일 device_id로 재등록 시 기존 역할 반환 (요청 role과 다를 때만 포함, 동일하면 `null`)
- 대��자는 구독(subscription) 없음 — 결제는 보���자가 담당
- 서버는 `users`, `devices` 테이블에 각각 레코드 생성


### 4.2 사용자 등록 (보호자)
```
POST /api/v1/users
Body:
{
  "role": "guardian",
  "device": {
    "device_id": "uuid-v4",
    "fcm_token": "fcm-token-string",
    "platform": "ios",
    "os_version": "iOS 18"
  }
}
Response: 201 Created
{
  "user_id": 2,
  "device_token": "generated-bearer-token",
  "subscription": {
    "plan": "free_trial",
    "expires_at": "2026-06-18T00:00:00+09:00",
    "is_active": true
  }
}
```

- 보호자는 `invite_code` 불필요 (대상자만 보유)
- 등록 시점에 3개월 무료 체험 구독 자동 생성 — **단 기기당 1회**(§4.2.1)
- 등록 시점에는 연결된 대상자 없음 → 이후 `/api/v1/subjects/link`로 연결
- 서버는 `users`, `devices`, `subscriptions` 테이블에 각각 레코드 생성

#### 4.2.1 무료 체험은 기기 단위로 1회만 부여된다

탈퇴(`DELETE /api/v1/users/me`)가 `users`·`devices`·`subscriptions`를 하드 삭제하므로,
체험 소진 여부를 기억할 수 있는 키는 `user_id`가 아니라 **기기 식별자뿐**이다.
`trial_grants(device_id_hash, first_expires_at, granted_at, source)`가 그 이력을
계정 삭제와 무관하게 보관한다.

⚠️ **`delete_me`의 DELETE 목록에 `trial_grants`를 절대 추가하지 말 것.** 추가하는 순간
"탈퇴 → 재등록"으로 90일 체험을 무제한 반복하는 경로가 그대로 다시 열린다.

**부여 지점은 정확히 2곳이고 둘 다 `services/trial_service.resolve_trial`을 경유한다:**

| # | 위치 | 비고 |
|---|---|---|
| ① | `services/user_service.register_user` | 신규 가입 + `role=guardian` |
| ② | `routers/user.switch_to_guardian` | 대상자 → 보호자 전환 |

②를 빠뜨리면 `subject로 가입 → switch-to-guardian → 탈퇴` 루프로 ①이 그대로 우회된다.
(`services/subscription_service`의 INSERT는 `yearly`(유료)라 대상이 아니다.)
새 부여 경로를 추가할 때는 반드시 `resolve_trial`을 통할 것.

**판정 규칙:**

| 이력 | 부여 결과 |
|---|---|
| 없음 | 신규 90일(`free_trial`) + 이력 기록 — 기존 동작과 동일 |
| 있음 · 만료일이 미래 | `plan='free_trial'`, 최초 만료일 그대로 복원(잔여 기간 보존) |
| 있음 · 만료일이 과거 | **`plan='expired'`**, 최초 만료일 그대로 |
| `device_id` 없음(이론상) | 차단하지 않고 90일 부여 — 정상 사용자를 깨는 방향으로 실패하지 않는다 |

⚠️ 만료된 경우 `plan='free_trial'` + 과거 만료일로 넣으면 안 된다 —
`scheduler.job_subscription_expire_check`가 다음 00:00 KST에 그 행을 집어
"구독 만료" Push를 **한 번 더** 쏜다.

**해시에 pepper를 쓰지 않는다(의도).** 원본 `device_id`를 남기지 않는 것이 해싱의
목적이고 순수 sha256으로 달성된다. pepper는 "DB 유출자가 특정 기기의 체험 사용
여부를 역산"하는 좁은 위협에만 더해지는 반면, **값을 잃거나 로테이션하면 이력
전체가 무효화되어 farming이 조용히 재개된다**(로테이션 = 전원 사면). env 미설정 시
빈 문자열 폴백이면 나중에 값을 넣는 것만으로 같은 일이 아무 로그 없이 벌어진다.

**기존 사용자 이관(backfill).** 테이블 도입 시 `database.py`가 1회성으로
`plan IN ('free_trial','expired')`인 구독의 기기를 `source='backfill'`로 등록한다.
이 이관이 없으면 기존 사용자 전원이 재등록 1회를 공짜로 쓸 수 있다.
`plan='yearly'`(결제 중)는 제외 — `expires_at`이 결제 만료일이라 체험 만료일로
기록하면 잘못된 baseline이 박힌다. `ON CONFLICT DO NOTHING`이라 매 기동마다 돌아도
정상 부여분을 덮어쓰지 않으며, 판단이 바뀌면
`DELETE FROM trial_grants WHERE source='backfill'` 한 줄로 원복된다.


### 4.3 대상자 연결 (보호자 → 고유 코드 입력)
```
POST /api/v1/subjects/link
Headers:
  Authorization: Bearer <device_token>
Body:
{
  "invite_code": "K7M-4PXR"
}
Response: 200 OK
{
  "guardian_id": 1,
  "subject": {
    "user_id": 1,
    "invite_code": "K7M-4PXR",
    "last_seen": "2026-03-18T14:32:00+09:00",
    "status": "normal"
  }
}
```

- invite_code가 존재하지 않으면 404 에러
- 이미 연결된 대상자이면 409 에러
- **자기 자신(보호자 본인의 invite_code)을 연결하려 하면 400 에러** (`"자기 자신을 대상자로 연결할 수 없습니다"`). G+S(Guardian+Subject) 보호자만 invite_code를 가지므로 이 경우에만 발생. 클라이언트는 본인 코드를 사전 비교해 API 호출 전에 차단하고(`add_subject_error_self`), 이 400은 백스톱
- 연결된 대상자가 **보호자별 최대 인원(`users.max_subjects`, 기본 5)** 이상이면 400 에러 (`"대상자는 최대 {max_subjects}명까지 등록 가능합니다"` — 메시지의 숫자도 보호자별 값으로 동적). 클라이언트는 `can_add_more`로 사전 차단(`add_subject_error_limit`, `@max`=서버 `max_subjects`)하고, 이 400은 stale 캐시 race용 백스톱
- 보호자의 구독이 만료된 경우에도 연결은 가능 (구독 복구 시 즉시 서비스 시작)


### 4.4 연결된 대상자 목록 조회 (보호자용)
```
GET /api/v1/subjects
Headers:
  Authorization: Bearer <device_token>
Response: 200 OK
{
  "subjects": [
    {
      "guardian_id": 1,
      "user_id": 1,
      "invite_code": "K7M-4PXR",
      "last_seen": "2026-03-18T14:32:00+09:00",
      "status": "normal",
      "alert": null,
      "device_id": "uuid-v4",
      "heartbeat_hour": 18,
      "heartbeat_minute": 0,
      "battery_level": 85,
      "weekly_steps": [5200, 6100, null, 0, 7300, 8100, 4200],
      "utc_offset_minutes": 540
    }
  ],
  "max_subjects": 5,
  "can_add_more": true
}
```

- `max_subjects`: 보호자별 최대 대상자 등록 인원. `users.max_subjects` 컬럼(기본 5)에서 조회한 동적 값 — 과거 전역 상수 `MAX_SUBJECTS`는 폐지되고 `subject_service.get_max_subjects(db, guardian_user_id)` 헬퍼로 일원화됨(한도 체크·에러 문구·이 응답 4곳 공통). 유료 결제로 한도를 상향하는 기획 시 결제 검증 시점에 `UPDATE users SET max_subjects` 만으로 반영
- `can_add_more`: `len(subjects) < max_subjects`
- `status`: `normal`(활성 경고 없음) 또는 활성 경고의 `alert_level`(`info`/`caution`/`warning`/`urgent`). **활성 경고가 여럿이면 가장 심각한 등급**을 반환한다(`subject_service._get_active_alert`, 동률이면 최신). ⚠️ 최신순으로 되돌리지 말 것 — heartbeat 한 건이 suspicious 경고와 배터리 부족 `info`를 같은 `created_at`으로 함께 만들 수 있어, 최신순이면 `info`가 뽑혀 경고 중인 대상자 카드가 '정상'으로 표시된다(2026-09-24 실측). `alert` 필드도 같은 행이다
- `alert`: 활성 경고가 있으면 `{ "id": 10, "days_inactive": 2 }`, 없으면 `null`
- `device_id`: 대상자 기기 고유 ID
- `heartbeat_hour`, `heartbeat_minute`: 대상자의 heartbeat 예약 시각
- `battery_level`: 마지막으로 수신한 배터리 잔량 (0~100, 한 번도 받지 못했으면 `null`). 배터리 값을 싣지 않은 heartbeat는 이 값을 덮어쓰지 않는다(§4.6)
- `weekly_steps`: 대상자 로컬 타임존 기준 최근 7일 일별 최대 걸음수 배열 (index 0 = 6일 전, 마지막 = 오늘). `users.created_at` 이전 날짜는 `null`(등록 전), 이후 heartbeat 없는 날은 `0`
- `utc_offset_minutes`: `weekly_steps`·30일 이력의 날짜를 나눈 대상자 시간대(`_resolve_tz` — 없거나 알 수 없으면 서울)의 **지금** UTC 시차(분, 서머타임 반영. 예: 서울 `540`, 미국 서부 여름 `-420`). 보호자 앱이 자기 기기 시차와 비교해 다르면 차트 하단 라벨을 "지난 7일 · 대상자의 현지 시각 기준"으로 바꾼다 — 막대 날짜가 보호자 날짜와 어긋나기 때문이다(2026-10-30). 이름이 아니라 시차인 이유: `Asia/Seoul`과 `Asia/Tokyo`처럼 이름이 달라도 날짜 경계가 같으면 표시가 필요 없다
- 이름 없음 — 클라이언트가 로컬 별칭과 `invite_code`를 매칭하여 표시. **`guardians.alias`(§4.4.1)를 응답에 포함하지 않는 것은 의도**다 — 별칭의 원본은 클라 로컬이고 서버 사본은 Push 렌더링 전용이라, 응답에 내려주면 "어느 쪽이 원본인가"가 모호해진다. 재설치 시 별칭 복원 기능이 필요해지면 그때 별도 설계로 열 것

**`weekly_steps` / 30일 걸음수 이력 타임존 처리 (`subject_service.get_step_history`)**:
- `devices.timezone`(IANA 문자열)을 Python `ZoneInfo`로 파싱해 대상자 현지 자정을 기준으로 날짜 경계(`start_utc`, `end_utc`)를 계산한다.
- SQL은 `SELECT server_ts, steps_delta FROM heartbeat_logs WHERE device_id=$1 AND server_ts >= $2 AND server_ts < $3`만 수행하며 `AT TIME ZONE`을 사용하지 않는다. 날짜 버킷팅은 Python에서 `row["server_ts"].astimezone(tz).date()`로 처리 — SQL `AT TIME ZONE`과 Python `ZoneInfo` 사이 불일치(아래 주의사항) 원천 차단.
- **legacy alias 처리**: Android `flutter_timezone`은 "US/Pacific", "Japan", "ROK", "PRC", "Brazil/East" 등 legacy IANA alias를 반환할 수 있다. `python:3.12-slim`에 `tzdata` 패키지를 설치(`requirements.txt`)해 `ZoneInfo(alias)` 호출이 성공하도록 한다. 파싱 실패 시 `except Exception`으로 `ZoneInfo("Asia/Seoul")` 폴백.
- ⚠️ `AT TIME ZONE`과 Python `ZoneInfo`를 혼용하면 안 된다: Railway PostgreSQL의 pg_timezone_names에는 legacy alias가 없어 SQL은 폴백(Seoul)으로, Python은 tzdata로 정확한 alias를 인식하면 날짜 키가 달라져 걸음수 차트가 하루 밀린다. 버킷팅은 반드시 Python 단독으로 처리할 것.


### 4.4.1 대상자 별칭 동기화 (보호자용)
```
PUT /api/v1/subjects/aliases
Headers:
  Authorization: Bearer <device_token>
Body:
{
  "aliases": { "K7M-4PXR": "삼촌", "A2B-9XYZ": "어머니" }
}
Response: 200 OK
{ "updated": 2 }
```

보호자 Push에 **"누구의 알림인지"**를 표시하기 위해 서버가 별칭을 알아야 한다. 별칭의 **원본은 보호자 앱 로컬**이고 서버는 렌더링용 사본만 보관한다.

- **개별 저장(1개짜리 맵)과 앱 업데이트 후 백필(맵 전체)이 같은 경로**를 쓴다. 요청한 보호자 본인의 `guardians` 행만 갱신하므로 남의 별칭을 덮어쓸 수 없고, 같은 요청을 반복해도 결과가 같다(멱등).
- 모르는 `invite_code`나 이미 연결이 끊긴 항목은 **조용히 무시**한다 — 백필은 클라의 로컬 맵을 통째로 올리므로 해제된 대상자가 섞여 있을 수 있고, 그것 때문에 전체 동기화가 실패하면 안 된다.
- 맵 크기는 20개로 제한(`max_subjects` 기본 5의 여유분).
- 저장 시 `sanitize_alias`로 제어문자·개행 제거 + 연속 공백 축약 + **20자 절단**. 빈 값이 되면 NULL로 저장 → 정형 문구 폴백.
- 클라이언트는 **fire-and-forget**으로 호출한다. 실패해도 Push가 기존 정형 문구로 나갈 뿐 앱 기능에는 영향이 없다.

### 4.5 대상자 연결 해제 (보호자용)
```
DELETE /api/v1/subjects/{guardian_id}/unlink
Headers:
  Authorization: Bearer <device_token>
Response: 200 OK
{
  "message": "대상자 연결이 해제되었습니다"
}
```

**연결 해제 시 서버 삭제 정책:**

| 테이블 | 처리 | 이유 |
| ----------------------- | ------ | ------------------------------------------------- |
| `guardians` | 삭제 | 보호자-대상자 연결 레코드 자체 |
| `notification_events` | **유지** | `subject_user_id` 기준 공유 데이터. 다른 보호자가 같은 대상자를 볼 수 있으므로 삭제 금지 |
| `alerts` | **유지** | `subject_user_id` 기준 공유 데이터. 다른 보호자가 같은 대상자를 볼 수 있으므로 삭제 금지 |
| `heartbeat_logs` | **유지** | 대상자 활동 로그. 연결 해제와 무관 |

**재연결 시 동작:**
- 동일 `invite_code`로 재연결 가능 (`users` 테이블의 대상자 계정은 유지됨)
- 재연결 시 새 `guardian_id`가 발급되며, 대상자의 당일 알림 이벤트는 즉시 조회 가능


### 4.6 Heartbeat 수신
```
POST /api/v1/heartbeat
Headers:
  Authorization: Bearer <device_token>
Body:
{
  "device_id": "uuid-v4",
  "timestamp": "2026-03-18T14:32:00+09:00",
  "manual": false,
  "steps_delta": 342,
  "suspicious": false,
  "battery_level": 85,
  "timezone": "Europe/Paris"
}
// timezone: 전송 시점 기기의 현재 IANA 시간대(선택). 저장값과 다르면 서버가 devices.timezone을
//           갱신한다 — 아래 "기기 시간대 동기화" 참조. 구버전 앱은 보내지 않는다.
// manual: 사용자가 직접 "안부 보고하기" 버튼을 눌렀을 때 true (기본값 false)
//         ※ 클라이언트가 동일 날짜 재시도를 lastManualReportDate로 차단하므로, 서버에 도달한 manual=true는 당일 첫 수동 보고
// steps_delta:
//   - 자동/수동 공통 → 오늘 자정 ~ 현재 시각 누적 걸음수 (권한 거부 시 null)
//   - 활동 정보 알림은 서버가 `manual=false AND steps_delta > 0` 조건일 때만 생성하므로
//     수동 보고가 걸음수를 실어 와도 "수동 안부 확인" 알림 외 추가 알림은 발생하지 않는다.
//   - 일별 걸음수 이력(`heartbeat_logs`)은 자동/수동 모두 집계 대상이라, 자동 heartbeat이 실패한 날에도
//     수동 보고로 당일 걸음수 기록을 확보할 수 있다.
Response: 200 OK
{
  "status": "ok",
  "server_time": "2026-03-18T14:32:01+09:00",
  "heartbeat_hour": 18,
  "heartbeat_minute": 0,
  "android_v2_active": null,
  "no_receiver": false
}
// no_receiver: 지금 이 안부를 받을 사람이 없는가(2026-12-18, services/no_receiver.py — 아래 「받을 사람이 없을 때」).
//              중복 재전송(dedup) 응답에도 싣는다. 앱은 true여도 **전송 성공으로 다루고** 보이는 알림만 바꾼다
//              (iOS "오늘의 안부를 기록했습니다", Android는 띄우지 않음). GET /devices/me에도 같은 값이 있다.
// android_v2_active: 2026-12-05부터 계산하지 않는다(항상 null). 예전에는 서버가 이 기기를 FCM v2 대상으로 보는지 실었다 —
//                    1.3.8+74부터 어떤 앱도 읽지 않아 안부마다 조회 1회 낭비였다. 필드는 응답 모양 유지를 위해 남긴다.
```

#### Android FCM v2 필드 (2026-11-30, 앱 저장소 `.ref/Android-FCM-v2-정시트리거-체크리스트.md` Phase C)

요청에 선택 필드 4개가 추가됐다 — 셋 다 **`Any`로 받고**(형식이 틀려도 422 없음) `_clean_v2_fields`가 걸러낸다.

| 필드 | 뜻 | 저장 |
|---|---|---|
| `trigger` | 이 안부를 보낸 경로(`fcm_v2`·`one-off`·`periodic`·`foreground`·`manual`·`recovery` 등) | `heartbeat_logs.trigger` (32자) |
| `v2_received` | 오늘 이 기기에서 v2 콜백이 불렸는가 | 저장 안 함 — 자동 제외(③) 판정 입력 |
| `diag` | 기기 상태 스냅샷(백그라운드 차단·대기 버킷·알림 허용 등, 평면 dict) | `heartbeat_logs.diag` JSONB (20키, 문자열 64자) |
| `v2_capable` | v2 콜백을 가진 Android 앱이 모든 안부에 싣는 `true` | `devices.supports_push_heartbeat`를 켠다(Android만). 원래 이 플래그는 `PUT /devices/fcm-token`(앱 포그라운드)만 켰으므로, 업데이트 후 앱을 열지 않는 대상자가 v2 대상에 못 들어왔다. 끄는 것은 여전히 fcm-token 경로 |

- **v2는 구제 트리거다(2026-11-30 결정)** — `job_android_v2_trigger`는 예약시각 **+10분 ~ +30분** 창에서 **그때까지 오늘 안부가 없는 기기에만** 보낸다(`OFFSET_ANDROID_V2_TRIGGER=10`, 창 20분). 앱의 알람·워커는 정각에 먼저 보내고, 보낸 기기는 선점 조건(`last_seen < 로컬자정`)에서 빠진다. 그래서 발송량이 "그 시각 전체"가 아니라 "+10분까지 못 보낸 기기"이고, 서버와 앱이 시각을 맞출 필요가 없다(예전 정각 v2 + 앱 +5분 미루기는 폐기). +60분 미전송 알림은 v2 기기도 받는다 — v2로도 못 보낸 기기의 다음 단계다.
- **v2 대상 판정은 `services/android_v2.py` 한 곳**이다 — 발송 대상과 관리자 진단(`is_active_for` — `POST /admin/android-v2-exclude` 응답)이 같은 SQL 조각(`target_condition_sql`)을 쓴다. 조건: 스위치 `ENABLE_ANDROID_V2_TRIGGER` · Android · FCM 토큰 · `invite_code` · `android_v2_excluded = false` · (`android_v2_test` 또는 `ANDROID_V2_ALL_DEVICES` + `supports_push_heartbeat`).
- **v2 REST 발송은 토큰·연결을 재사용한다**(`push_service._v2_session` — `AuthorizedSession` + 스레드 수만큼의 연결 풀). firebase-admin의 `get_access_token()`은 부를 때마다 토큰을 새로 받으므로 건마다 부르지 말 것.
- **기기별 자동 제외(③)**: 그날 v2를 보낸 뒤(`android_v2_trigger_slot`이 오늘 자정 이후 ~ 지금) 도착한 **새 당일 자동 안부**가 `v2_received=false`면 `devices.android_v2_miss_streak` +1, `true`면 0. **3회면 `android_v2_excluded = true`** → 발송 대상에서 빠진다(앱 동작은 그대로 — 정각 알람·워커). ⚠️ 2026-11-30부터 **첫 실패부터 7일(`V2_EXCLUDE_DAYS`) 안의 실패만** 센다(`android_v2_miss_since` = 이번 횟수의 첫 실패 시각, 7일이 지나면 1부터 다시 — 구제 방식에서는 대부분의 날 관찰이 없어 띄엄띄엄 실패가 쌓였다). `v2_received`가 없으면(구버전·iOS) 판정하지 않는다. 해제: **자동 제외는 7일 뒤 자동으로 풀린다**(`android_v2_excluded_at`, 매일 04:00 정리 잡의 `expire_exclusions` — 다시 3회면 다시 제외), FCM 토큰 변경(`PUT /devices/fcm-token`, 재설치), `POST /admin/android-v2-exclude`(손으로 건 제외는 `excluded_at`이 NULL이라 만료되지 않는다), 전체 즉시 해제 `POST /admin/android-v2-exclude-reset-all`(푸시 없음).
- `GET /devices/me`의 `android_v2_active`도 2026-12-05부터 항상 null이다. `android_v2_test`는 설치된 1.3.7+72·1.3.8+73이 읽으므로 그 빌드가 사라질 때까지 함께 둔다.

#### 받을 사람이 없을 때 (`services/no_receiver.py`, 2026-12-18 — 앱 저장소 최종보고 §1-9·§7)

- **안부 보내기는 구독과 무관하게 멈추지 않는다.** 본인 구독은 나를 위한 안부에만 쓰인다. (같은 날 오후의 "구독이 끝나면 안부 보내기가 멈춘다" 설계는 폐기했다 — 백그라운드가 막힌 Android는 v2가 유일한 트리거라, 막으면 기록이 끊겨 보호자가 결제·연결한 날 "며칠째 소식 없음" 거짓 경고가 난다.)
- **받을 사람 없음**: 안전 코드가 있는 사람(G+S·옛 순수 대상자 모두)인데 ① 무료 체험·구독 중인 보호자가 없고(연결된 보호자가 아직 없어도 해당 — `reachable_guardian_count`와 같은 정의, 토큰 유무는 보지 않는다) ② 나를 위한 안부도 이용 중이 아니다(`self_care.status='active'` + **본인** 구독 살아 있음). ⚠️ 본인이 구독 중이어도 ①②가 아니면 받을 사람이 없다. 관리자의 셀프케어 전체 정지(`self_care_control`)는 보지 않는다.
- **안부는 그대로 받아 기록하고**(`heartbeat_logs`·`last_seen`) iOS 정시 트리거·Android v2 구제도 그대로 보낸다(기록을 잇는다).
- **달라지는 것**: 응답·`GET /devices/me`의 `no_receiver=true`(앱이 알림을 바꾼다), +60분(`job_early_safety_net` — 공용 선점 SQL은 그대로 두고 선점 뒤에 거른다, 뺀 행은 선점을 풀지 않는다)·+2시간(`_process_missed_heartbeat`) 본인 미전송 안내를 보내지 않는다. 옛 순수 대상자도 보호자가 모두 만료되면 이 두 안내를 받지 않는다(기존 동작에서 바뀐 점).
- **만료 당일 알림**은 §6.2, **무료 체험 7일·1일 전 알림**은 §6.2.1.

#### 기기 시간대 동기화 (`services/timezone_sync.py`, 2026-09-25)

`devices.timezone`은 원래 가입 때 한 번만 저장됐다. 폰은 **현재 있는 곳의 현지 시각**으로 동작하므로(WorkManager 예약, `scheduled_key`의 날짜·시각, iOS 확장) 대상자가 해외로 여행·이주하면 서버와 폰의 "오늘"과 "예약시각"이 어긋났다 — 서쪽 이동은 미수신 체크(+2h)가 현지 전송보다 먼저 돌아 매일 미수신 판정, 큰 시차의 서쪽 이동은 현지 정시 전송이 서울 기준 다음 날 도착이라 **지난 기록 보정으로 오분류**(`last_seen` 미갱신).

- 클라가 heartbeat와 `PUT /devices/fcm-token`에 현재 IANA 시간대를 싣고, 서버는 **저장값과 다르고 유효할 때만** 갱신한다.
- **`heartbeat_hour/minute`의 의미는 "현재 있는 곳의 현지 시각"**이다(폰 동작과 일치). 이동해도 바꾸지 않는다.
- ⚠️ **갱신은 기기 조회 직후, 분류(`is_backfill`)·도착일·`is_first_today`보다 먼저** 한다. 이후 `process_heartbeat` 안에서는 `device_tz_name` 변수만 읽는다(`device["timezone"]` 직접 참조 금지). 순서가 바뀌면 시간대를 바꾼 **첫 전송**이 옛 시간대로 오분류된다.
- **키 종류(정시·`recovery_`·지난 기록·수동)와 무관하게** 갱신한다. 서쪽으로 이동한 iOS와 앱옵 차단 Android는 정시 전송이 막혀 **회복 전송이 첫 전송**이 되기 때문이다.
- ⚠️ **유효성은 Python `ZoneInfo`와 `pg_timezone_names` 양쪽을 통과해야 한다.** heartbeat 분류는 Python으로, 미수신 체크·`is_first_today`는 SQL로 시간대를 해석하므로 한쪽에만 있는 이름을 저장하면 두 판정이 갈린다. 그래서 Railway PG에 없는 legacy alias(`US/Pacific`·`Japan`·`ROK` 등, §4.4)는 **갱신하지 않고 옛 값을 유지**한다(알려진 한계).
- ⚠️ **절대 heartbeat를 막지 않는다.** 검증·UPDATE 실패는 로그만 남기고 옛 값으로 진행한다. 필드에 `max_length`를 걸지 않는 것도 같은 이유다(초과 시 422 — 아래 하위호환 계약 위반). 길이 검사는 `timezone_sync`가 한다.
- **값이 없거나 저장값과 같으면 쿼리를 실행하지 않는다** — 구버전 앱의 처리 경로가 이전과 동일하다.
- 변경 시 로그: `[tz change] device_id=… old→new key=…` (fcm-token 경로는 `user_id=… (fcm-token)`).
- 클라는 시간대를 **전송 직전의 현재 값**으로 싣고 보류 큐 payload에는 저장하지 않는다 — 서울에서 저장된 지난 기록이 파리에서 재전송될 때 서버 값을 되돌리지 않게 하기 위함이다(PRD-FrontEnd §2.2.3).
- **이동한 날 하루는 판정이 어긋날 수 있다**(이미 돈 체크는 되돌리지 않는다). 서쪽 이동은 정시 전송이 "예약시각 전"으로 막혀 **1~2일 미전송 뒤 회복 전송(2일 갭 조건)으로 자가 복구**되며, 그다음 날부터 정상이다.
- 보호자 방해금지(DND)는 **보호자 기기 시간대**로만 판정한다(`alert_service.is_in_dnd`). 대상자가 어디로 이동해도 보호자 DND에는 영향이 없다. 보호자 본인이 이동하면 보호자 앱의 `PUT /devices/fcm-token`이 갱신한다(보호자는 heartbeat를 보내지 않으므로 이 경로가 유일하다).

#### Heartbeat 영구 하위호환 계약 (`HeartbeatIn`)

> **불변식: heartbeat 수신은 어떤 앱 버전이 보내도 절대 스키마 사유로 거부하지 않는다.**
> 이 계약 덕분에 클라이언트는 **heartbeat 전송 유도 알림(Android `subject_safety_net`, iOS `gs_deadman`, Android `send_failed`)으로 앱이 런치되면 버전 체크(강제 업데이트 포함)를 skip**할 수 있다 — 구버전이 보낸 안부 신호도 항상 수신되므로 "보낸 줄 알았는데 서버가 거부"하는 거짓 안심이 구조적으로 발생하지 않는다. (보호자 알림/일반 아이콘 실행 런치는 버전 체크 정상 적용 — 구버전 호환성이 깨진 화면을 잘못 보여주느니 업데이트를 유도. 클라 분기는 PRD-FrontEnd §9.0 / `splash_controller`.)

`HeartbeatIn` Pydantic 모델(`models/heartbeat.py`)은 이 계약을 다음으로 강제한다:

| 방향 | 시나리오 | 처리 | 구현 |
|------|----------|------|------|
| **상위호환 (forward)** | 신버전이 서버가 **모르는 새 필드**를 추가해 전송 | 무시하고 200 OK 수신 → 서버 스키마 마이그레이션 없이 클라가 자율 진화 | `model_config = ConfigDict(extra="ignore")` (Pydantic v2 기본값이나 **명시적으로 박아 계약화**) |
| **하위호환 (backward)** | 구버전이 일부 필드를 **누락**하고 전송 | 기본값으로 흡수, 400 미발생 | 아래 필드별 기본값 |

**필드별 required/기본값:**

| 필드 | required | 누락 시 | 비고 |
|------|----------|---------|------|
| `device_id` | ✅ 필수 | (없으면 처리 불가 — 기기 조회 키) | 유지 |
| `timestamp` | ✅ 필수 | (없으면 처리 불가) | 유지 |
| `manual` | optional | `False` | |
| `steps_delta` | optional | `None` | `ge=0`(음수 차단) |
| `suspicious` | optional | **`False`(정상/활동확인)** | 과거 required였으나 누락으로 400 내지 않도록 안전 기본값 부여 — 누락을 "정상"으로 흡수해 거짓 경고 방지 |
| `battery_level` | optional | `None` | `0~100` |
| `scheduled_key` | optional | `None` | idempotency key |
| `trigger` · `v2_received` · `diag` · `v2_capable` | optional | `None` | Android FCM v2 Phase C — 타입 제약 없이 받고 서버가 정리(위 "Android FCM v2 필드") |

> ⚠️ **`extra="forbid"`로 절대 변경 금지** — 변경 시 신버전이 추가한 필드 때문에 구버전 호환이 깨지고, 위 "버전 체크 skip" 전제가 무너진다. 라우터는 `body.model_dump()`로 처리 로직에 넘기므로 extra 필드는 검증 단계에서 드롭되어 처리 로직은 알려진 필드만 받는다(부수효과 없음).
>
> **신규 필드 추가 시 규칙**: 새 heartbeat 필드는 **항상 optional + 안전 기본값**으로 추가한다(절대 required로 추가 금지). 그래야 구버전이 그 필드를 안 보내도 계속 수신되어 위 불변식이 유지된다.

- 서버는 heartbeat 수신 시 해당 기기의 `last_seen`을 갱신한다 — **단 "오늘의 안부 확인"으로 분류된 기록만**(`is_todays_report`)

> ⚠️ **`last_seen`은 "오늘의 안부가 확인된 시각"이다.** 지난 기록 보정(`<지난날>_HH:MM`)과 살아있음 신호(`recovery_<날짜>`)는 이 값을 **전진시키지 않는다** (2026-09-09 수정, `services/heartbeat_service.py`).
>
> 전진시키면 스케줄러의 두 잡이 그 기기를 **그날 통째로 건너뛴다** — 둘 다 `last_seen < 오늘 로컬 자정`으로 대상을 거르기 때문이다:
> - `job_ios_heartbeat_trigger`(예약시각 정각) — iOS는 이것이 유일한 자동 전송 트리거라, 미발사되면 사용자가 앱을 다시 열지 않는 한 **그날 안부 경로가 통째로 사라진다**
> - `job_heartbeat_check`(예약시각 +2h) — 실제로 미수신인 날의 보호자 경고가 조용히 사라진다
>
> **운영 데이터로 실증됨(30일, 2026-09-09 측정)**: 마스킹 기록 19건 / 13일이며 **전부 그날 예약시각 이전에 도착했다(예외 0건)**. 우연이 아니라 구조다 — recovery는 `예약시각 −15분` 이전에만 발동하고 백필은 아침 큐 플러시로 나간다. iOS 3대는 그날 트리거가 실제로 미발사됐고, 안드로이드 1대는 09-02·09-03 **이틀 연속 미수신 경고가 소실**됐다(09-04에 09-03분이 백필로 도착 = 그날 정시 전송이 없었다는 증거).
>
> ⚠️ `steps_delta`도 같은 조건으로 묶인다 — recovery는 걸음수를 싣지 않으므로(null), 묶지 않으면 마지막으로 알던 값을 NULL로 덮는다. 반면 `battery_level`은 **어느 경우에도 갱신한다**(계약이 "마지막으로 수신한 배터리 값"이고 미수신 스케줄러의 배터리 분기 입력이다).
>
> ⚠️ **단, 배터리 값이 없는(null) heartbeat는 덮어쓰지 않는다**(`COALESCE($n, battery_level)`, 2026-10-10). null은 "0%"가 아니라 "모름"이다 — iOS 백필은 지금 배터리가 어제 값이 아니라서 일부러 싣지 않고, 기기가 배터리를 읽지 못하면(iOS `-1`, Android 예외) 역시 빠진다. 예전에는 그대로 NULL로 덮어 ① 백필이 1초 전 정시 전송이 적어 둔 오늘 값을 지웠고(대시보드 배터리 표시 소실), ② 다음 날 미수신이면 스케줄러가 `battery_level or 0`으로 0%를 읽어 '배터리 방전 추정 (0%)'만 보내고 return해 **주의→경고→긴급 사다리가 매일 거기서 멈췄다**(정보 경고가 남아 있어 다음 날도 같은 분기). 스케줄러도 NULL을 "모름"으로 보고 배터리 분기를 건너뛴다(§6.1 4-a). 둘 중 하나만 고치면 다른 경로(G+S 해제 시 `battery_level = NULL` 초기화 등)로 다시 걸린다.
>
> 같은 규칙을 `POST /api/v1/devices/me/steps`가 이미 따르고 있다(§4.17.1) — "걸음수를 확인한 것"과 "오늘 안부가 확인된 것"은 다른 사실이다.
>
> ⚠️ **살아있음 신호(`recovery_`)는 `last_seen`은 밀지 않지만 활성 경고는 해소한다** (2026-09-12 확정). 이 둘은 별개의 사실이다 — `last_seen`을 밀면 그날 트리거와 미수신 체크가 그 기기를 통째로 건너뛰지만, 경고 해소는 그런 부작용이 없다(`alerts`는 독립 테이블).
>
> **해소하는 이유 둘.** ① 증거의 양이 정상 전송과 같다 — 해소는 `suspicious=false` 분기에서만 일어나고, 회복 전송이 나가는 조건(`걸음수>0 || 잠금해제 || 오늘앱실행`)은 정상 전송이 `suspicious=false`가 되는 조건과 **같은 세 신호**다. 빠진 것은 "예약시각에"뿐이다. ② 죽어 있던 기기가 살아났다는 사실은 **한시라도 빨리** 보호자에게 닿아야 한다 — 보호자가 헛되이 전화하거나 찾아가는 것을 막는 것이 이 신호의 존재 이유다. 알리지 않으면 매일 "안부 확인 완료"는 정상으로 가는데 대시보드 카드만 경고로 남는 불일치도 굳는다.
>
> **대가(알고 받아들인다)**: 회복 전송이 도착한 날 **그날 정시 전송까지 실패하면** 그 날짜의 등급이 한 칸 오르지 않는다(주의 → 주의). 영구 상한이 아니라 그만큼 지연이다 — 기기가 완전히 죽으면 회복 전송도 멈춰 사다리가 정상적으로 오르고, 정시 전송이 성공한 날은 어차피 그쪽이 해소하므로 결과가 같다.
>
> ⚠️ 2026-09-10에 이것을 `is_todays_report`로 게이팅했다가 09-12에 되돌렸다. 당시 근거였던 **"사다리가 매일 리셋된다"는 과장**이었다 — 미수신 사다리는 `alerts` **행**으로 오르므로(`scheduler.py`의 `has_active_alert`), 정시 전송이 성공한 날에는 그 전송이 어차피 경고를 지운다. 같은 근거로 다시 게이팅하지 말 것.
>
> ⚠️ **`suspicious_count`도 같이 묶인다** — 한쪽만 게이팅하면 "경고는 지워졌는데 카운터는 2"가 되어 다음 suspicious 한 번에 곧장 상위 등급으로 튄다. 두 처리는 **반드시 함께** 움직인다.
>
> ⚠️ **SOS(`note='emergency_request'`)도 함께 해소된다**(`include_emergency=True`). 자동 경로를 `False`로 바꾸지 말 것 — 사람 흔적이 확인된 분기에서만 도달하므로 "쓰러진 사람 옆에서 폰이 혼자 SOS를 지우는" 경로는 없고, SOS 푸시는 이미 즉시·무조건 전 보호자에게 나갔으며 알림 목록에도 그날 내내 남는다. 여기서 지우는 것은 사건이 아니라 카드 등급이다. 막으면 SOS 행을 지우는 경로가 보호자의 [건강 확인 완료]뿐이 되어, 아무도 누르지 않을 때 카드가 **영구히 긴급**으로 박힌다(자정 정리도 만료도 없다). 단 **지난 기록 보정(backfill)은 `False`** — 그건 "그 날 살아 있었다"는 사후 증거라 지금의 SOS 상태를 말해 주지 못한다.

- heartbeat 수신 시 해당 대상자의 active 경고가 있으면 → 자동 해소 (status: `resolved`) + 보호자에게 "정상 복귀" Push 발송
- 대상자는 구독과 무관하게 항상 heartbeat 전송 (구독은 보호자가 관리)
- 보호자 구독이 만료된 경우, heartbeat는 수신하되 보호자에게 경고/알림을 발송하지 않음
- **서버 판정 로직** (상세: [heartbeat_flowchart.md](../../kr.co.anbucheck/.claude/docs/heartbeat_flowchart.md) 차트 2):
  - `is_first_today` 판정: 기기 로컬 타임존 자정 이후 수신 이력 — `heartbeat_logs` INSERT **전**에 조회해야 정확 (INSERT 이후엔 항상 false). `auto_report` / `steps` 알림 **중복 방지에만** 사용. heartbeat_logs INSERT는 매번 수행 (이력·차트용)
    - **legacy timezone alias 처리**: Android `flutter_timezone`이 반환하는 "US/Pacific", "Japan", "ROK", "PRC", "Brazil/East" 등 legacy IANA alias는 Railway PostgreSQL `pg_timezone_names`에 존재하지 않아 `AT TIME ZONE` 사용 시 `InvalidParameterValueError`로 크래시. `heartbeat_service.py`의 `is_first_today` 쿼리에 scheduler.py와 동일한 `pg_timezone_names LEFT JOIN COALESCE(..., 'Asia/Seoul')` CTE 패턴을 적용 — 미인식 alias는 Asia/Seoul로 폴백(날짜 경계가 UTC+9 기준으로 계산되나 크래시 없음).
    - ⚠️ **불변 규칙**: 사용자 제공 timezone 문자열을 SQL `AT TIME ZONE`에 직접 전달하는 패턴은 사용 금지. 반드시 `WITH safe AS (SELECT COALESCE(z.name, 'Asia/Seoul') AS tz FROM (SELECT $N::text AS inp) t LEFT JOIN pg_timezone_names z ON z.name = t.inp)` CTE를 앞에 두고 `safe.tz`를 참조하거나, Python-side에서 버킷팅하여 SQL `AT TIME ZONE` 자체를 제거해야 한다.
  - `battery_level` < 20% + 기존 info 경고 없으면 → 정보 등급 1회 발송 (중복 방지, DND 적용)
  - `suspicious` = false → `resolve_active_alerts` 호출 후 반환된 `resolved_levels` 기준 분기:
    - caution / warning / urgent 중 **하나라도** 해소 → "정상 복귀" Push (auto_report 중복이라 스킵)
        - **"정상 복귀" Push 본문은 같은 날 정시 전송이면 걸음수로 나간다**(2026-10). 제목 `✅ 정상 복귀`가 이미 "경고가 풀렸다"를 말하므로 본문을 `noti_steps_body`("오늘 N보를 걸으셨습니다")로 **교체**한다 — 접힌 알림 한 화면에서 복귀와 걸음수가 함께 보이고, 위에서 `auto_report`를 생략한 날 걸음수가 담길 유일한 푸시가 된다. `push_auto_report`와 같은 설계(제목 고정·본문만 교체·걸음수 없으면 폴백).
        - ⚠️ **오늘 날짜의 정시 전송(`is_todays_report`)이고 `steps > 0`일 때만.** 회복 전송(걸음수 없음)·지난 기록 보정(어제 걸음수가 오늘 수치처럼 보임)·수동 보고(자체 푸시가 따로 있음)·0보/권한 거부(거짓 안심)는 기존 `push_resolved_body`. 가드는 `auto_report`·`steps` 알림 생성 조건과 문자 그대로 같다. 앱 알림 목록의 "정상" 카드 본문은 바꾸지 않는다.
    - info(배터리)만 해소 또는 해소 없음:
      - `manual = true` → "수동 안부 확인" Push (사용자 의도적 액션이라 매번 발송, is_first_today 가드 없음)
      - `manual = false` → "오늘 안부 확인 완료" Push. **가드는 `not serious_resolved and is_todays_report`뿐이며 `is_first_today`는 걸려 있지 않다**
        - 추가로 `steps_delta > 0`이면 활동 정보 알림(`message_key="steps"`, Push 없음) 생성 — **`is_first_today`로 당일 1회인 것은 이쪽뿐이다**
        - ⚠️ 그래서 같은 날 auto_report가 두 번 나가는 경로(낮에 예약시각을 바꿔 새 `scheduled_key`로 정시 전송)에서는 **걸음수가 다른 본문이 두 번** 도착한다. 두 값 모두 그 시점의 참이고 경로 자체가 드물어 현행 유지다 — **`is_first_today`를 auto_report에 붙이지 말 것.** 붙이면 경고 해소 후 재전송 같은 정상 경로가 조용히 죽는다
        - **Push 본문은 걸음수가 있으면 `noti_steps_body`("오늘 N보를 걸으셨습니다")로 나간다** — 보호자에게는 "정상 수신되었습니다"보다 그날 무엇을 했는지가 더 구체적인 안심 신호다. 제목은 그대로(`✅ 오늘 안부 확인 완료`) — 다른 ✅ 계열(정상 복귀·수동 안부 확인·안부 확인 완료)과 체계를 맞춰 둔 것이라 여기만 바꾸면 보호자가 날에 따라 다른 제목을 보게 된다
        - ⚠️ **걸음수 가드는 `steps` 알림 생성 조건과 문자 그대로 같아야 한다**(`steps_delta is not None and steps_delta > 0`). `steps == 0`인데 `suspicious == false`인 상태는 실제로 도달 가능하다 — worker 발화 시점에 화면이 켜져 있으면(`isInteractiveAtTrigger=true`) 걸음이 0이어도 정상으로 판정된다. 그때 "오늘 0보를 걸으셨습니다"가 나가면 안전 알림이 거짓 안심 문구가 된다. 걸음수 권한 거부(`None`)도 같다. 두 경우 모두 기존 `push_auto_report_body`로 폴백한다. 두 곳의 가드가 갈라지면 **Push는 걸음수를 말하는데 앱 알림 목록에는 걸음수 카드가 없는** 불일치가 생긴다
        - ⚠️ `notification_events`에 저장하는 본문은 **바꾸지 않는다**(`push_auto_report_body` 그대로) — 그 행은 대상자당 1건을 모든 보호자가 공유하고, 앱 알림 목록은 저장된 body가 아니라 `message_key`로 자체 번역해 그린다. 보호자별로 달라지는 렌더링(별칭·걸음수)은 `push_*` 안에서만 일어난다는 규칙(§6.7)의 연장이다. 결과적으로 앱 목록에는 `auto_report` 카드와 `steps` 카드가 그대로 둘 다 남는다(수용)
  - `suspicious` = true:
    - 기존 warning/urgent 경고 → caution으로 하향 (정상 복귀 알림 없음)
    - ⚠️ **SOS(`note='emergency_request'`)도 하향 대상이다 — 의도된 현행 동작**(2026-09-12 검토 후 유지). `downgrade_alerts_on_suspicious`는 `alert_level IN ('warning','urgent')`만 보고 내리므로 대상자가 누른 SOS 긴급도 주의로 내려간다. 방향이 거꾸로로 보인다 — `suspicious=false`(사람 흔적 있음)는 SOS를 **해소**하는데 `suspicious=true`(사람 흔적 **전무**)는 긴급을 **낮춘다**. 도움을 요청한 사람이 그 뒤로 폰을 전혀 안 만졌다는 뜻이니 경보를 낮출 이유가 아니라는 지적이 가능하다. 그럼에도 유지하는 근거는 **영구히 묻히지 않는다**는 것이다 — 바로 아래 `suspicious_count` 기반으로 새 경고가 생성되어 걸음수 0이 사흘 이어지면 다시 긴급으로 올라간다. 바꾸려면 그 UPDATE에 `AND (note IS NULL OR note != 'emergency_request')` 한 줄을 더하면 된다. **버그로 오인해 고치지 말 것.**
    - suspicious_count=1 → caution 등급 + `message_key="caution_suspicious"` + `push_caution(reason="suspicious")` (중복 방지)
    - suspicious_count=2 → warning 등급 + `message_key="warning_suspicious"` + `push_warning(reason="suspicious")` (warning/urgent 없을 때만)
    - suspicious_count≥3 → urgent 등급 + `message_key="urgent_suspicious"` + `push_urgent(reason="suspicious")` (매일 반복, days_inactive 반영)
    - 보호자 경고 클리어 시 suspicious_count 리셋 → 다음 suspicious부터 1차 재시작
    - suspicious 경로는 scheduler 미수신 경로(`warning`/`urgent`)와 별도 문구("활동 기록 없음" — 걸음 0 + 발화 시점 기기 미사용)로 분리됨
    - ⚠️ **사고 이력 (2026-07-10)**: suspicious 전용 문구 도입 시 `push_caution`에만 `reason` 파라미터가 추가되고 `push_warning`/`push_urgent`에는 누락 → suspicious_count 2회차(warning)·3회차(urgent) 판정 순간 `TypeError: unexpected keyword argument 'reason'`으로 **POST /heartbeat 전체가 500**으로 죽는 프로덕션 장애 발생(1회차 caution은 정상이라 늦게 발현). 수정: 두 함수에 `reason: str = "missing"` 추가 + suspicious 분기(`push_warning_suspicious_body`/`push_urgent_suspicious_body`, 20개 언어). scheduler 미수신 경로는 `reason` 미전달 → 기본값 `"missing"`으로 기존 문구 유지. push_* 시그니처 변경 시 **세 등급 함수(caution/warning/urgent)를 항상 함께** 변경할 것. 같은 커밋에서 미사용 잔재 `alert_service.send_alert_to_guardians`(locale 미전달 결함 보유, 호출부 0곳) 삭제됨 — 보호자 발송은 `heartbeat_service._push_to_guardians`(heartbeat 경로)와 `scheduler.py` lambda(미수신 경로)만 사용


### 4.7 긴급 도움 요청 (대상자 전용)
```
POST /api/v1/emergency
Headers:
  Authorization: Bearer <device_token>  (대상자)
Body:
{
  "device_id": "uuid-v4",
  "location": {                    // optional — 사용자 동의 시에만 첨부
    "latitude": 37.5665,           // -90.0 ~ 90.0
    "longitude": 126.9780,         // -180.0 ~ 180.0
    "accuracy_meters": 12.5,       // optional, ge=0
    "captured_at": "2026-04-19T14:32:00+09:00"  // optional, ISO 8601
  },
  "message": "가슴이 아파요"        // optional, max_length=100 — 대상자가 다이얼로그에 직접 입력한 선택 메시지
  "to_guardians": true,            // optional, 기본 true
  "to_contact": false              // optional, 기본 false — 나를 위한 안부의 연락받을 분께도(§4.7.2)
}
Response: 200 OK
{
  "status": "ok",
  "message": "긴급 알림이 발송되었습니다",
  "sent_guardians": 2,             // 긴급 푸시가 실제로 나간 보호자 수
  "sent_contact": false            // 연락받을 분께 메일이 한 통이라도 나갔는가
}
```

- **받을 사람(2026-12-17, `feature/self-care`):** 두 값은 나를 위한 안부도 쓰는 사람이 받을 사람을 고른 때만 앱이 싣는다. 싣지 않는 앱은 지금까지와 똑같다. 둘 다 `false`면 400. `to_guardians=false`면 경고·알림 기록·푸시를 하나도 만들지 않는다
- **보호자가 먼저다.** 메일은 그 뒤에 보내고, 메일 쪽에서 무엇이 실패해도 200에 `sent_contact=false`로 답한다(§6.9 `sos`)
- 위치가 있고 나를 위한 안부를 쓰면 "마지막 위치"로도 저장한다(§4.7.2)

- **대상자만** 호출 가능 (`require_subject` 인증, 보호자가 호출 시 403)
- 기존 heartbeat 경고 에스컬레이션(suspicious_count, days_inactive)과 **완전히 독립** 동작
- 즉시 urgent 등급 경고 생성 (caution→warning→urgent 단계를 거치지 않음)
- `alerts` 테이블에 `alert_level='urgent'`, `note='emergency_request'`로 저장 (위치 저장 안 함 — alerts는 활성 상태 추적 전용)
- `notification_events` 테이블에 `message_key='emergency'`로 저장. `location` 필드 첨부 시 `location_lat/lng/accuracy/captured_at` 컬럼에 같이 기록 (모두 nullable, 권한 거부/GPS 실패 시 생략 가능)
- ⚠️ **`captured_at`에 시간대(오프셋)가 없으면 버린다**(`LocationPayload._drop_naive`, 2026-12-08) — 1.3.8 이하 앱은 기기 현지 시각을 오프셋 없이 보내(`2026-12-08T13:10:46`) `TIMESTAMPTZ`에 UTC로 저장됐고, 보호자 지도의 수집 시각이 시간대만큼 늦게 보였다(KST +9시간). 시간대를 알 수 없으므로 `None`으로 두면 보호자 앱(1.3.8 포함)은 알림 수신 시각을 보여 준다. 1.3.9 앱부터 UTC(`…Z`)로 보낸다. 위치 공유(§4.7.1)도 같은 `LocationPayload`라 같은 규칙
- **`message` 필드 처리 (방식 A — 대상자 육성 그대로)**: 서버가 공백 정규화(공백만이면 없는 것으로 간주) 후, 값이 있으면 `notification_events.message_params`에 `{"note": "<원문>"}`로 저장하고 **보호자 긴급 Push 본문(`body`)을 대상자 원문으로 치환**한다. 제목(`push_emergency_title`)은 로케일별 정형 문구를 유지하므로 긴급 상황임은 그대로 전달된다. 자유 입력 원문이므로 번역하지 않고 대상자가 쓴 언어 그대로 전 보호자에게 발송. 미입력 시 `message_params`는 NULL, Push 본문은 로케일별 `push_emergency_body`. `message_params.note`는 보호자 앱 알림 목록 카드에서도 원문으로 렌더링(위치와 별개, `DB 마이그레이션 불필요` — 기존 `message_params` JSON 컬럼 재사용)
- 연결된 보호자 전원에게 긴급 Push 발송 (DND 무시, `asyncio.gather` 병렬). FCM `data` 필드에 `lat`/`lng`/`accuracy` 값이 있을 때만 문자열로 포함 — 보호자 앱이 이 값으로 지도 페이지 라우팅
- 보호자 구독 만료와 무관하게 항상 발송
- 클라이언트에서 확인 다이얼로그를 표시하여 오탐 방지
- 위치·메시지 프라이버시: 정기 heartbeat에는 수집하지 않으며, 저장 범위는 `notification_events` 1곳, 보관 기간은 대상자·보호자 모두의 자정까지, 최대 24시간 (알림 정리 스케줄러가 삭제, §6.4). 메시지는 대상자 **본인의 자발적 자기 진술**이며 서버가 능동 수집하는 개인정보가 아님


### 4.7.1 위치 공유 (대상자 전용, 2026-12-07)
```
POST /api/v1/location-share
Headers:
  Authorization: Bearer <device_token>  (대상자 또는 G+S — require_subject_feature)
Body:
{
  "device_id": "uuid-v4",
  "location": {                    // 필수 — 위치가 이 요청의 전부다
    "latitude": 37.5665,
    "longitude": 126.9780,
    "accuracy_meters": 12.5,       // optional
    "captured_at": "2026-12-07T14:32:00+09:00"  // optional
  }
}
Response: 200 OK
{ "status": "ok", "guardians": 2, "saved": false }   // guardians: 연결 보호자 수(구독 상태 무관). 0이면 알림 기록도 푸시도 없다
// saved: 나를 위한 안부의 "마지막 위치"로 저장했는가. 보호자가 없어도 저장한다(§4.7.2)
```

- 대상자가 **자기 안부 알림을 탭**했을 때만 앱이 보낸다(앱 PRD-FrontEnd §2.5.3). 정기 heartbeat에는 위치를 싣지 않는다
- ⚠️ **안부 보고가 아니다** — `devices`(last_seen 등)·`alerts`·`suspicious_count`를 갱신하지 않는다. 갱신하면 정시 트리거·미수신 체크가 그날 그 기기를 건너뛴다(§4.6 last_seen 규칙). 경고 해소도 하지 않는다
- `notification_events`에 `alert_level='info'`, `message_key='location_share'`, `location_lat/lng/accuracy/captured_at` 저장 → 긴급 위치와 같이 **대상자·보호자 모두의 자정이 지나면 삭제**(§6.4)
- Push: `push_service.push_location_share` — type `location_share`, 제목 `push_location_share_title`, 본문 `push_location_share_body`(앱 `noti_location_share_body`와 같은 글자), 별칭은 본문 앞 ` · `. data에 lat/lng/accuracy(참고용 — 목록이 서버에서 다시 읽는다). `info` 등급이라 보호자 '정보' 스위치·DND를 따른다
- 응답 `guardians`는 **연결 보호자 수**다(구독 만료 포함) — 만료 보호자만 있는 상태를 대상자에게 드러내지 않으려고 구독으로 거르지 않는다. 0이면 앱이 "연결된 보호자가 없다"고 안내한다
- 앱 탭 진입이 사용자 동작 1회라 서버 측 빈도 제한은 두지 않는다


### 4.7.2 나를 위한 안부 — 셀프케어 (2026-12-17, `feature/self-care` 개발 중)

전체 설계와 요청·응답 모양은 앱 저장소 `.ref/나를-위한-안부-최종보고.md` §6-4가 권위다. 여기에는 **서버에 만들어진 것**만 적는다.

| API | 하는 일 |
| --- | --- |
| `GET·PUT·DELETE /api/v1/self-care` | 조회 / 등록·수정 / 그만두기(연락처·글 즉시 삭제, 거절 기록은 유지) |
| `POST /self-care/pause`·`/resume` | 잠시 멈추기 / 다시 시작(오늘부터 새로 센다) |
| `POST /self-care/confirm` | 본인 확인(앱 열기·알림 누르기·[괜찮아요]) `{locale}` → `{missed_days, message, contact_sent_at}`. `missed_days`는 **확인되기 전의 날수**, `message`가 비면 앱이 자기 문구를 쓴다. 미등록 404. 멈춘 상태는 풀지 않는다. 떠 있는 보호자 경고도 함께 푼다(§4.17.3) |
| `POST /self-care/verify-email` | 인증번호 메일(앱 언어, 20개 언어. 링크 없음) → `{cooldown, expires}`. 6자리·10분·60초 뒤 다시 받기, 24시간에 사용자별·주소별 10통 |
| `POST /self-care/verify-email/confirm` | → `{token}`(24시간 유효). 틀림 400 · 만료 410 · 5번 틀림 429 |
| `POST /self-care/check-email` | 연락받을 분 주소 `{email}` → `{deliverable}`. @ 뒤쪽의 DNS만 본다(MX, 없으면 A·AAAA). 없는 도메인·메일을 받지 않는다는 선언(`MX 0 .`)만 `false`, 3초 초과·DNS 장애는 `true`. 사용자별 1분 20번(`services/self_care_domain.py`) |
| `POST /self-care/message` | [저장된 메시지 보내기] `{message?}` → `{sent: true}`. 글이 있으면 이번에만 그 글로 보내고 저장된 글은 바꾸지 않는다. **한 통이라도 업체가 받은 뒤에만 200**, 나머지 분께는 대기열이 이어 보낸다(§6.9). 한 통도 못 보내면 모두 취소하고 503(주소가 모두 거절되면 400). 24시간에 5번, 넘으면 409. 2분 안에 같은 글을 다시 보내면 또 보내지 않고 200. 받을 분이 없거나 모두 거절 400(`services/self_care_message.py`) |
| `POST /self-care/test-email` | 저장된 내용으로 만든 연락 메일을 **내 이메일로** → `{sent: true}`. 실제로 나간 뒤에만 200, 실패 503. 24시간에 5번(저장된 메시지와 따로 센다), 넘으면 409. solo 400. 잠시 멈춘 동안에도 된다 |
| `POST /self-care/preview` | 저장과 같은 본문 → `{subject, body}`. 연락 메일의 글자를 돌려주고 **저장하지 않는다**. 주소(URL)는 빼고 위치·거절은 이름만 보인다. 위치 줄은 화면의 체크(`include_location`)를 따르고, 저장된 위치가 있을 때만 나온다. solo·글자 규칙 위반 400. 이메일 확인표와 동의는 보지 않는다 |

- **대상:** 보호자 역할만(S 모드는 403). 저장은 대상자 기능(`invite_code`)이 켜져 있어야 한다.
- **상태 코드:** 404 기능 꺼짐 · 402 내 체험·구독 끝남 · 409 인원 한도 · 410 이메일 다시 인증(확인표 없음·만료·다른 주소 모두).
- **인원:** 나를 포함해 `max_subjects`명. `link_subject`와 `/subjects`의 `can_add_more`도 나를 센다(`count_used_slots`).
- **`contacts: []`(solo):** 다른 사람에게 연락하지 않기. 저장된 이메일·닉네임·글·날짜·동의를 지운다.
- **개인정보:** 이메일·닉네임·글·위치는 `SELF_CARE_ENC_KEY`로 암호화해 저장하고, 비교용 값은 열쇠를 넣은 해시로만 둔다. 로그·Discord에 남기지 않는다.
- **안부와 별개:** `devices`·`alerts`·`last_seen`을 바꾸지 않는다.
- **날짜 세기와 매일 묻는 알림:** §6.8. `POST /heartbeat`의 `suspicious=false` 안부(회복·수동·지난 기록 포함)도 본인 확인이다(`services/self_care_alive.py`).
- **본인·연락 메일과 확인 페이지:** §6.9.
- **마지막 위치(`services/self_care_location.py`):** 긴급 요청과 위치 공유로 받은 위치 1건을 암호문으로 남기고 새 위치가 오면 덮어쓴다. 등록하지 않았거나 내 구독이 끝났으면 저장하지 않는다. 시각이 없거나 미래면 받은 시각으로 적는다. **30일**이 지나면 매일 04:00에 지우되, 연락을 앞두고 날짜를 세는 사람의 것은 연락이 나갈 때까지 남긴다(`last_location_at`).
- **`GET /devices/me`의 `reachable_guardian_count`:** 무료 체험·구독이 끝나지 않은 보호자 수(기능 스위치와 무관하게 항상 준다). 앱이 긴급·보고 버튼을 켤지 정한다. 푸시 토큰이 없는 보호자도 센다 — 토큰이 잠시 없어도 긴급 요청은 경고와 알림 목록에 남기 때문이다.
- **아직 없는 것:** 문자·전화. ⚠️ `SELF_CARE_ENABLED`를 켜기 전에 메일 링크 주소(`PUBLIC_BASE_URL`), 실제 메일 시험, 개인정보처리방침이 먼저다.


### 4.8 구독 상태 확인 (보호자용) 
```
GET /api/v1/subscription
Headers:
  Authorization: Bearer <device_token>  (보호자)
Response: 200 OK
{
  "plan": "free_trial",
  "started_at": "2026-03-18T00:00:00+09:00",
  "expires_at": "2026-06-18T00:00:00+09:00",
  "days_remaining": 72,
  "is_active": true
}
```

- 보호자만 호출 가능 (대상자가 호출 시 403)


### 4.9 구독 갱신 (인앱 결제 영수증 검증, 보호자용)
```
POST /api/v1/subscription/verify
Headers:
  Authorization: Bearer <device_token>  (보호자만 — require_guardian)
Body:
{
  "platform": "android",                 // "android" | "ios"
  "product_id": "anbu_yearly",           // 클라이언트 표시용 (서버는 응답 productId로 재검증)
  "receipt": "purchase-token-string"
}
Response: 200 OK
{
  "plan": "yearly",
  "expires_at": "2027-03-18T00:00:00+00:00",  // ISO 8601 UTC
  "is_active": true
}
```

- 단일 상품 (`anbu_yearly`) — 대상자 최대 5명, 티어 구분 없음
- **`receipt` 포맷 (클라이언트 합의)**:
  - **iOS**: `PurchaseDetails.purchaseID` (= transactionId 문자열)
  - **Android**: `verificationData.serverVerificationData` (= purchaseToken)
- **검증 흐름** (`services/subscription_service.py::_verify_and_persist`):
  1. `platform ∈ {ios, android}` 검증 (그 외 → 400)
  2. 플랫폼별 검증:
     - **iOS**: `verify_apple_transaction(receipt)` — App Store Server API `get_all_subscription_statuses(transactionId)` 호출, Production 우선 → 404 시 Sandbox 재시도 (Apple 권장 fallback). JWS 페이로드 디코드 후 정규화 식별자로 `originalTransactionId` 추출
     - **Android**: `verify_google_purchase(receipt)` — Play Developer API `androidpublisher.purchases.subscriptionsv2.get` 호출. `subscriptionState ∈ {ACTIVE, IN_GRACE_PERIOD}` (= `GOOGLE_ACTIVE_STATES`)만 활성 인정 (그 외 → 400). `acknowledgementState == ACKNOWLEDGEMENT_STATE_PENDING`이면 서버에서 자동 `acknowledge` 호출 (3일 경과 시 Google 자동 환불 방지 안전망). 정규화 식별자로 `purchaseToken` 추출
  3. **응답 productId 재검증**: 클라이언트가 보낸 `product_id`는 무시하고, Apple/Google 응답의 productId가 `config.IAP_PRODUCT_ID`(=`anbu_yearly`)와 일치하는지 확인 (다른 상품 영수증으로 yearly entitlement 우회 차단). 불일치 → 400
  4. `expires_at > UTC now` 재검증 (이미 만료 → 400)
  5. `subscriptions` 테이블 upsert: `plan='yearly'`, `expires_at=응답값`, `receipt_data=정규화 식별자`, `platform=ios|android`
- `receipt_data` 컬럼에는 정규화된 식별자만 저장 (iOS: `originalTransactionId`, Android: `purchaseToken`). RTDN 수신 시 이 식별자로 user 역매핑하는 키로 사용 (§4.22 참조)
- **환경변수**: `APPLE_IAP_ISSUER_ID`, `APPLE_IAP_KEY_ID`, `APPLE_IAP_KEY_P8` (single-line `\n` 자동 복원), `APPLE_BUNDLE_ID`, `GOOGLE_SERVICE_ACCOUNT_JSON`, `GOOGLE_PACKAGE_NAME`, `IAP_PRODUCT_ID`


### 4.10 구독 복원 (보호자 앱 재설치 시)
```
POST /api/v1/subscription/restore
Headers:
  Authorization: Bearer <device_token>  (보호자만 — require_guardian)
Body:
{
  "platform": "android",                 // "android" | "ios"
  "product_id": "anbu_yearly",
  "receipt": "purchase-token-string"
}
Response: 200 OK
{
  "plan": "yearly",
  "expires_at": "2027-03-18T00:00:00+00:00",
  "is_active": true,
  "restored": true                       // /restore 전용 플래그
}
```

- 보호자 앱 재설치 / 기기 교체 후 Apple/Google에서 기존 구독 영수증을 가져와 서버에 검증 요청
- 유효한 구독이 확인되면 새 보호자 계정에 구독 활성화
- **`/verify`와 동일한 `_verify_and_persist` 검증 로직 재사용** + 응답에 `restored: true` 플래그만 추가. 즉 검증 실패 케이스(미활성 state, productId 불일치, 만료된 구독, ACK pending 자동 호출 등)는 양 엔드포인트에서 동일하게 동작
- 인앱 결제는 보호자의 Apple ID / Google 계정에 귀속되므로 개인정보 없이도 복구 가능
- 클라이언트는 [구독 복원] 탭 → `restorePurchases()` → `purchaseStream`의 `PurchaseStatus.restored` 수신 시 이 엔드포인트 호출. 복원할 영수증이 없을 때는 클라이언트가 5초 안전망으로 사용자에게 "복원할 구독이 없습니다" 정보 안내 (서버 호출 발생하지 않음)


### 4.11 경고 목록 조회 (보호자용)
```
GET /api/v1/alerts?subject_user_id={id}
Headers:
  Authorization: Bearer <device_token>
Response: 200 OK
{
  "alerts": [
    {
      "id": 10,
      "subject_user_id": 1,
      "invite_code": "K7M-4PXR",
      "status": "active",
      "days_inactive": 2,
      "last_seen_at": "2026-03-16T14:32:00+09:00",
      "created_at": "2026-03-17T14:32:00+09:00"
    }
  ]
}
```

- 보호자 본인에게 연결된 대상자의 경고만 조회 가능
- `active` 상태 경고만 반환 (`cleared`/`resolved` 경고는 서버에서 즉시 삭제되므로 조회 불필요)
- 이름 없음 — `invite_code`로 식별, 클라이언트가 로컬 별칭과 매칭


### 4.12 경고 클리어 (보호자용)

#### 4.11.1 개별 경고 클리어
```
PUT /api/v1/alerts/{alert_id}/clear
Headers:
  Authorization: Bearer <device_token>
Response: 200 OK
{
  "message": "경고가 클리어되었습니다. 이후 다음 지정 시각에 미수신 시 새로운 경고가 발생합니다."
}
- 클리어 처리 시 해당 alert 행을 DB에서 즉시 삭제 (이력은 클라이언트 로컬에 보관)
```

#### 4.11.2 대상자별 일괄 클리어 (안부 확인 완료)
```
PUT /api/v1/alerts/clear-all
Headers:
  Authorization: Bearer <device_token>
Body:
{
  "subject_user_id": 1
}
Response: 200 OK
{
  "cleared_count": 3,
  "cleared_levels": ["info", "caution", "warning"],
  "cleared_by": 2,
  "cleared_at": "2026-03-18T10:00:00+09:00",
  "message": "모든 경고가 클리어되었습니다."
}
```

**클리어 시 서버 처리 시퀀스:**
```
보호자가 [건강 확인 완료] 버튼 탭
    │
    ├─ 1. 해당 대상자의 active 상태인 모든 경고를 DB에서 즉시 삭제
    │      (정보/주의/경고/긴급 등급 모두 포함, 이력은 클라이언트 로컬에 보관)
    │
    ├─ 2. days_inactive 카운트 리셋
    │
    ├─ 3. devices 테이블의 suspicious_count 리셋 (0으로 초기화)
    │
    └─ 4. 예약된 미발송 알림(push_pending) 취소
```

- 보호자가 대상자의 건강을 직접 확인한 후 경고를 클리어
- 일괄 클리어 시 해당 대상자의 **모든 활성 경고**(정보/주의/경고/긴급)를 한 번에 DB에서 즉시 삭제
- `days_inactive` 카운트 리셋 + `suspicious_count` 리셋
- 클리어 후에도 대상자의 heartbeat가 여전히 없으면 → 다음 날 같은 시각에 **새로운 경고가 1차부터 다시 생성**됨
- 보호자 본인에게 연결된 대상자의 경고만 클리어 가능 (권한 검증)


### 4.13 FCM 토큰 갱신
```
PUT /api/v1/devices/fcm-token
Headers:
  Authorization: Bearer <device_token>
Body:
{
  "fcm_token": "new-fcm-token-string",
  "locale": "ko_KR",
  "supports_push_heartbeat": false,
  "timezone": "Asia/Seoul"
}
Response: 200 OK
{
  "message": "FCM 토큰이 갱신되었습니다"
}
```

- FCM 토큰은 OS에 의해 주기적으로 변경될 수 있으므로 앱 시작 시마다 확인/갱신
- `timezone`(선택): 기기의 현재 IANA 시간대. 앱 콜드 스타트와, 포그라운드 복귀 시 시간대가 바뀌었을 때 실린다. 토큰 갱신과 **독립된 별도 UPDATE**로 처리하며 실패해도 토큰 갱신 결과에 영향이 없다. 검증 규칙은 §4.6 "기기 시간대 동기화"와 같다. **보호자 기기 시간대(DND 판정 기준)를 갱신하는 유일한 경로**다.


### 4.14 Heartbeat 시각 변경
```
PATCH /api/v1/devices/{device_id}/heartbeat-schedule
Headers:
  Authorization: Bearer <device_token>
Body:
{
  "heartbeat_hour": 8,
  "heartbeat_minute": 0
}
Response: 200 OK
{
  "device_id": "uuid-v4",
  "heartbeat_hour": 8,
  "heartbeat_minute": 0,
  "message": "heartbeat 시각이 변경되었습니다. 다음 확인부터 적용됩니다."
}
```

- **대상자 본인만** 변경 가능 (보호자가 호출 시 403 Forbidden)
- 대상자 본인 기기(device_id + user_id) 검증
- **허용 범위: `00:00 ~ 21:59` (시: 0~21, 분: 0~59)** — 상수는 `config.HEARTBEAT_HOUR_MIN/MAX`.
  범위 밖은 `models.device.HeartbeatScheduleIn`의 pydantic 제약에서 422, 라우터의 명시 검사에서 400으로 거부된다(이중).
  - ⚠️ **상한 21시는 §4.20 미수신 체크의 구조적 제약이다(제품 취향 아님).** 그 쿼리는 발화 시각을
    "그날 로컬 자정 + (예약시각 + 2h)"로 계산하고 "그날"을 매 tick마다 `now()`에서 다시 파생시키므로,
    `heartbeat_hour * 60 + heartbeat_minute + 120 >= 1440`(= **22시 이상**)이면 우변이 항상 `now()`보다
    미래라 **등호가 영원히 성립하지 않는다.** 그러면 그 대상자는 미수신 판정 자체가 실행되지 않아
    `subject_safety_net` 푸시·보호자 caution→warning→urgent 에스컬레이션·`alerts` 생성이 **전부 조용히
    사라진다.** 22시 이상을 허용하려면 발화 시각뿐 아니라 판정 창(`last_seen < 로컬 자정`)까지 같은
    "예약 슬롯 기준"으로 함께 옮겨야 한다 — 발화 시각만 다음 날로 미루면 전날 정상 전송한 사용자에게
    매일 거짓 미수신 경고가 나간다.
  - ⚠️ **하한은 의도적으로 두지 않는다(0시 허용). 다시 넣지 말 것** — "새벽 예약은 걸음수 0이라
    suspicious 오탐"은 주간 생활자만 가정한 논리다. `steps_delta`가 "오늘 자정~현재" 누적이라, 밤에
    일하고 아침에 잠드는 사람에게는 00:00~07:00이 곧 자기 활동 시간이라 걸음이 가장 잘 잡힌다.
    하한을 두면 야간 노동 1인 가구가 자기 생활에 맞는 시각을 못 고르게 된다.
  - ⚠️ 400/422의 `detail`은 **한국어 하드코딩**이며 클라이언트에 노출되지 않는다(`DeviceRemoteDatasource`가
    상태코드만 담아 throw). 노출하려면 서버 에러 메시지 i18n이 선행돼야 한다 — 지금 노출하면 19개 언어
    사용자에게 한국어가 그대로 보인다.
- 클라이언트도 같은 범위로 피커를 제한한다(`HeartbeatScheduleMixin.heartbeatHourMin/Max`). **두 값은 반드시 일치.**
  단 구버전 앱이 계속 PATCH할 수 있으므로 **진짜 방어선은 서버**다. 등록 경로(`POST /users`,
  `/users/enable-subject`)는 `DEFAULT_HEARTBEAT_HOUR` 상수로 고정되므로 이 엔드포인트가 유일한 유입구다.
- 서버에서 `devices.heartbeat_hour`, `devices.heartbeat_minute` 갱신
- 클라이언트가 응답 수신 후 WorkManager/BGTask + 로컬 안전망 알림 재예약


### 4.15 앱 버전 체크 (강제 업데이트)
```
GET /api/v1/app/version-check?platform=android&current_version=1.0.0
Response: 200 OK
{
  "platform": "android",
  "current_version": "1.0.0",
  "latest_version": "1.2.0",
  "min_version": "1.1.0",
  "force_update": true,
  "store_url": "https://play.google.com/store/apps/details?id=com.anbu.app"
}
```

**판정 로직:**
```
client_version < min_version   → force_update = true  (앱 사용 차단, 스토어 이동 강제)
client_version < latest_version → force_update = false (선택적 업데이트 안내 가능)
client_version >= latest_version → 최신 상태
```

- 앱 구동 시(Splash) 매번 호출
- `platform`: `android` 또는 `ios`
- `min_version`: 이 버전 미만은 강제 업데이트 (보안 패치, 호환성 문제 등)
- `latest_version`: 최신 배포 버전
- `store_url`: 플랫폼별 스토어 URL (서버에서 관리)
- 서버 응답 실패 시(네트워크 오류 등) → 버전 체크 건너뛰고 앱 정상 진행 (차단하지 않음)

**관리:** Admin API(4.15)로 Postman에서 직접 설정


### 4.16 앱 버전 설정 (Admin API)

> 별도 관리자 페이지 없이 **Postman에서 직접 호출**하여 버전을 관리한다.
> `ADMIN_SECRET_KEY` 환경변수로 인증한다.

```
PUT /api/v1/admin/app-version
Headers:
  X-Admin-Key: <ADMIN_SECRET_KEY>
Body:
{
  "platform": "android",
  "latest_version": "1.2.0",
  "min_version": "1.1.0",
  "store_url": "https://play.google.com/store/apps/details?id=com.anbu.app"
}
Response: 200 OK
{
  "platform": "android",
  "latest_version": "1.2.0",
  "min_version": "1.1.0",
  "store_url": "https://play.google.com/store/apps/details?id=com.anbu.app",
  "updated_at": "2026-03-20T10:00:00+09:00"
}
```

**인증:**
- `X-Admin-Key` 헤더가 서버 환경변수 `ADMIN_SECRET_KEY`와 일치해야 함
- 불일치 시 `403 Forbidden` 반환
- Railway 환경변수에 `ADMIN_SECRET_KEY=<충분히 긴 랜덤 문자열>` 설정

**사용 시나리오:**
```
# 일반 배포 — 선택적 업데이트
{
  "platform": "android",
  "latest_version": "1.2.0",
  "min_version": "1.0.0"        ← 1.0.0 미만만 강제 업데이트
}
→ 1.0.0~1.1.x 사용자: 업데이트 안내 (건너뛰기 가능)

# 긴급 보안 패치 — 강제 업데이트
{
  "platform": "android",
  "latest_version": "1.2.0",
  "min_version": "1.2.0"        ← 1.2.0 미만 전부 강제 업데이트
}
→ 1.1.x 이하 모든 사용자: 앱 사용 차단, 스토어 이동

# iOS도 동일하게 별도 호출
{
  "platform": "ios",
  "latest_version": "1.2.0",
  "min_version": "1.2.0",
  "store_url": "https://apps.apple.com/app/id000000000"
}
```

**현재 설정 조회:**
```
GET /api/v1/admin/app-version?platform=android
Headers:
  X-Admin-Key: <ADMIN_SECRET_KEY>
Response: 200 OK
{
  "platform": "android",
  "latest_version": "1.2.0",
  "min_version": "1.1.0",
  "store_url": "https://play.google.com/store/apps/details?id=com.anbu.app",
  "updated_at": "2026-03-20T10:00:00+09:00"
}
```

- `store_url`은 선택 — 생략 시 기존 값 유지
- `latest_version` ≥ `min_version` 이어야 함 (위반 시 `400 Bad Request`)
- 플랫폼별(android/ios) 독립 관리


### 4.17 기기 정보 조회
```
GET /api/v1/devices/me
Headers:
  Authorization: Bearer <device_token>
Response: 200 OK
{
  "device_id": "uuid-v4",
  "heartbeat_hour": 18,
  "heartbeat_minute": 0,
  "last_seen": "2026-03-18T14:32:00+09:00",
  "subscription_active": true,
  "subscription_plan": "free_trial",
  "guardian_count": 1,
  "reachable_guardian_count": 1,
  "no_receiver": false
}
```

- 대상자/보호자 모두 호출 가능
- `subscription_active`: 대상자는 연결된 보호자 중 활성 구독 존재 여부, 보호자는 본인 구독 상태
- `subscription_plan`: 보호자의 현재 구독 플랜 (`free_trial` / `yearly` / `expired`, 대상자는 `null`)
  - `free_trial`: 보호자 등록 시 서버 자동 생성 (3개월)
  - `yearly`: 인앱 결제 완료 후 영수증 검증 시 서버가 변경
  - `expired`: 서버 스케줄러가 만료 시 자동 변경
- `guardian_count`: 대상자에 연결된 보호자 수
- `reachable_guardian_count`: 그중 무료 체험·구독이 끝나지 않은 보호자 수(§4.7.2)
- `no_receiver`(2026-12-18): 지금 내 안부를 받을 사람이 없는가 — 안부 응답의 같은 값(§4.6 「받을 사람이 없을 때」)
- 앱 포그라운드 진입 시 서버 스케줄 동기화 용도
- `share_steps`(2026-12-03 추가): 이 사용자의 걸음수 공개 여부(`users.share_steps`). §4.17.3


### 4.17.3 걸음수 공개 설정 (안부 시각 설정 창의 스위치, 2026-12-03)
```
PUT /api/v1/devices/me/share-steps
Headers:
  Authorization: Bearer <device_token>
Body: { "share_steps": false }
Response: 200 OK
{ "share_steps": false }
```

- 권한: 대상자 또는 G+S 보호자(`require_subject_feature`). 예약시각·heartbeat 상태는 건드리지 않는다.
- **표시만 바꾼다.** 걸음수 수집·저장·`weekly_steps`·`step-history` 응답은 그대로다(사용자 결정 — 구버전
  보호자 앱에는 계속 보인다). 바뀌는 것:
  - 보호자 Push(`auto_report`·`alert_resolved`) 본문을 걸음수 대신 **그날 활동량 등급** 한 줄로 바꾼다
    (`엄마 · 오늘 활동량 : 활동적` — 정형 문구는 빠지고 별칭은 앞에 ` · `). 등급은 **그날 걸음수**(정시 전송의
    `steps_delta`)에 앱 카드와 같은 기준값(≥6000 아주 활동적 / ≥3000 활동적 / 그 외 운동 필요)을 적용한다
    (`services/activity_level.py`, 2026-12-11 — 이전엔 카드와 같은 7일 평균). 보호자 카드는 그대로 7일 평균이라
    같은 날 푸시와 카드 등급이 다를 수 있다(의도, 카드 라벨이 "7일 활동량 : …"으로 기간을 밝힌다). 오늘의 정시 전송 + 걸음수 > 0일
    때만 붙이고, 아니면 정형 문구.
  - `steps` 알림 카드(notification_events)는 **계속 저장**한다 — 새 보호자 앱이 숨기고, 다시 공개하면 보인다.
  - `GET /subjects`·연결 응답의 `share_steps`로 새 보호자 앱이 그래프 대신 활동량 라벨+애니메이션을 그린다.
- 기본값: DB는 `true`(기존 사용자·구버전 앱 신규 가입 = 공개). **새 앱**이 가입(`POST /users/register`의
  `share_steps: false`, 신규 INSERT에만 적용)과 G+S 활성화(`POST /users/enable-subject` 본문
  `{"share_steps": false}`, 선택)에 false를 실어 신규 대상자를 기본 비공개로 시작한다. DB 기본값을 false로
  바꾸지 말 것 — 구버전 앱 신규 설치자가 스위치 없이 비공개로 묶인다.


### 4.17.1 걸음수 스냅샷 ([내 걸음수] 버튼)
```
POST /api/v1/devices/me/steps
Headers:
  Authorization: Bearer <device_token>
Body:
{
  "steps_delta": 3421,      // 0 ~ 200000, 그 시점까지의 당일 누적 걸음수
  "days": 30                // 7 ~ 30 (기본 30)
}
Response: 200 OK
{
  "step_history": [null, 0, 1200, ..., 3421]   // index 0 = (days-1)일 전, 마지막 = 오늘
}
```

- 인증: `require_subject_feature` — 대상자 또는 invite_code를 가진 G+S 보호자
- 구독 상태로 게이팅하지 않는다(본인 데이터. 앱이 만료 시 버튼 자체를 숨긴다)
- rate limit: `steps:{user_id}` 60초 10회 (`STEPS_RATE_LIMIT`)
- **적재하지 않는다(2026-10-17 변경).** 예전에는 `heartbeat_logs`에 `scheduled_key = "steps_<기기 로컬 날짜>"`로
  하루 1행을 upsert했는데, 정시 안부가 오기 전에 보호자 차트에 오늘 막대가 먼저 나타나 혼란을 만들었다.
  지금은 N일 이력을 돌려주되 **오늘 칸에만** `max(저장된 값, 요청 값)`을 얹어 응답한다 — 오늘 값은 이 응답에만
  존재한다. 저장 코드를 되살리지 말 것(`subject_service.record_steps_snapshot`). 과거에 적재된 `steps_` 행은
  그대로 두며 읽기에서 계속 집계된다. `steps_` 키는 지금 §4.17.2(지난 걸음수 채우기)만 만든다

> ⚠️ **이것은 안부 보고가 아니다.** 다음 셋을 **의도적으로** 하지 않는다 — "일관성 수정"으로 합치지 말 것.
> - `devices.last_seen` 갱신 — 갱신하면 버튼을 누른 것만으로 미수신 체크(예약시각 +2h)가 무력화되어
>   대상자 안전망 푸시(`subject_safety_net`)와 보호자 경고가 조용히 사라진다. 걸음수를 확인한 것과
>   "오늘 안부가 확인됐다"는 것은 다른 사실이다
> - `devices.steps_delta` / `suspicious_count` 갱신 — 안부 판정 입력값이다
> - 보호자 Push(`auto_report` / `steps`) 발송

> ⚠️ **`steps_` 키는 안부 판정에서 반드시 제외돼야 한다.** `left('steps_2026-08-28', 10)`은
> `'steps_2026'`이고 `'s' > '2'`라서 `heartbeat_service`의 `is_first_today` SQL
> (`left(key,10) >= 오늘`)을 그냥 통과한다 — 제외하지 않으면 사용자가 버튼을 한 번만 눌러도
> 그날 `auto_report`와 "오늘 N보" 알림이 통째로 사라진다. 대응 3곳:
> `heartbeat_service.is_first_today`(`NOT LIKE 'steps%'`), `heartbeat_keys.intended_date`(접두사 스트립 —
> 안 하면 날짜 해석 실패로 `server_ts` 폴백해 자정 근처에서 차트 날짜가 어긋난다),
> `admin_diag.recent_logs`(진단 목록 오염 방지). 회귀 테스트: `tests/test_heartbeat_keys.py::TestStepsSnapshotKey`


### 4.17.2 지난 걸음수 채우기 (2026-11-29, 앱 1.3.8+73)
```
POST /api/v1/devices/me/steps-backfill
Headers:
  Authorization: Bearer <device_token>
Body:
{
  "days": [ {"date": "2026-11-23", "steps": 128}, ... ]   // 최대 10개, steps 0 ~ 200000
}
Response: 200 OK
{
  "filled":  ["2026-11-23"],          // 이번에 채운 날짜
  "skipped": ["2026-11-21", ...]      // 이미 값이 있음·범위 밖·충돌
}
```

안부가 나가지 못한 날(망 두절·기기 꺼짐·백그라운드 차단)의 걸음수를 **나중에 기기 기록으로** 채운다.
앱이 포그라운드(콜드 스타트·복귀)에서 하루 1회, 기기에 남은 최근 일별 걸음수를 통째로 보낸다
(Android 9일 / iOS 6일 — 기기 보관 기간 10일·7일보다 하루 적게). **어느 날이 비었는지는 서버가 판정한다** —
앱 쪽 표시(`lastHeartbeatDate` 등)는 Dart·Kotlin v2·iOS 확장·보류 큐가 각자 보내 신뢰할 수 없다.
같은 요청이 두 번 와도 결과가 같다. 구현: `services/step_backfill.py`.

- 인증: `require_subject_feature` — 대상자 또는 invite_code를 가진 G+S 보호자. 아니면 **403**
  (`대상자 기능이 활성화되어야 합니다`)
- rate limit: `steps_backfill:{user_id}` (`STEPS_RATE_LIMIT`)
- 받는 범위: `[max(오늘 − 9일, 가입일), 어제]` (기기 `devices.timezone` 기준). **오늘은 받지 않는다** —
  오늘 칸은 정시 전송의 몫이다(§4.17.1에서 오늘 저장을 없앤 이유와 같다)
- 빈 날 판정: 그날로 귀속되는 기록 중 `steps_delta IS NOT NULL`인 것이 **하나도 없으면** 빈 날(0 포함하면 값 있음).
  회복 전송(`recovery_`, 걸음수 null)만 있는 날은 빈 날이다. 날짜 귀속은 차트(`get_step_history`)와 **같은 함수**
  `log_local_date`를 쓴다 — 어긋나면 채웠는데 안 보이거나, 보이는데 또 채운다
- 적재: `heartbeat_logs`에 `scheduled_key = "steps_<날짜>"`, `suspicious=0`, `battery_level=NULL`로 INSERT.
  ⚠️ `ON CONFLICT DO NOTHING`은 **충돌 열을 적지 않는다** — 유니크 인덱스가 부분 인덱스
  (`WHERE scheduled_key IS NOT NULL`)라 `ON CONFLICT (device_id, scheduled_key)`는 실패한다
- 같은 날짜가 두 번 오면 큰 값을 쓴다(일별 누적)
- 로그: `[steps backfill] device_id=<8자> today=... window=... requested=N filled=[...] skipped=M`

> ⚠️ **차트 전용 기록이다 — 안부 보고가 아니다.** `last_seen`·`devices.steps_delta`·`suspicious_count`·`alerts`·
> 보호자 Push를 **건드리지 않는다.** 지난날 안부 키(`<날짜>_HH:mm`)로 넣으면 heartbeat 경로의 "지난 기록 보정"이
> 활성 경고를 해소해 버린다(어제 증거로 오늘 경고를 지우는 거짓 안심). `steps_` 키가 안부 판정에서 제외돼야 하는
> 이유와 대응 3곳은 §4.17.1 끝의 경고와 같다.

> **실기기 검증 (2026-11-29~30)**: 샤오미 — 11-23 기록을 지운 뒤 앱 실행 → `requested=9 filled=['2026-11-23'] skipped=8`,
> `steps_2026-11-23=128`. 아이폰 — 11-25 채움, 다음 날 재실행은 `filled=[]`. 11-29 12:37 403 1건은 원인 미확인
> (인증 의존성상 서버에 invite_code가 없는 기기의 요청이었다는 뜻)

### 4.17.3 대상자가 앱을 열었다 — 남아 있는 보호자 경고 해소 (2026-12-23, 앱 2.0.0+92)
```
POST /api/v1/devices/me/app-opened
Headers:
  Authorization: Bearer <device_token>
Body: {}
Response: 200 OK
{ "resolved": true }      // 이번 요청이 경고를 풀었는가
```

경고는 사람 흔적이 있는 안부가 도착해야 풀리는데, 오늘 안부가 이미 "활동 기록 없음"으로 갔으면 앱을 열어도 새 안부가
나가지 않아 무사한데도 경고가 남았다(2026-12-23 실측). 앱은 열릴 때마다 부르고 **풀 것이 있는지는 서버가 판단한다** —
폰의 전송 기록은 서버와 어긋날 수 있다. 구현: `services/alert_service.resolve_on_self_confirm`, 시험: `tests/test_app_open_resolve_pg.py`.

- 인증: `require_subject_feature`(대상자 또는 G+S 보호자). 순수 보호자는 **403**
- 주의·경고·긴급이 하나라도 있으면 활성 경고를 모두 지우고 `suspicious_count = 0`, "정상 복귀" Push 1회. 없으면 아무 일도 없다
- 삭제는 `DELETE … RETURNING` 한 문장 — 동시에 두 번 들어와도 Push는 1회. Push는 커밋된 뒤에만 보낸다

> ⚠️ **안부 보고가 아니다.** `last_seen`·`heartbeat_logs`를 건드리지 않는다 — 건드리면 그날 안부가 끝내 오지 않아도 미수신
> 체크(+2h)가 지나간다. 앱을 연 뒤 안부가 오지 않거나 흔적 없이 오면 **주의부터** 새로 뜬다.
> ⚠️ **긴급 도움 요청(`note='emergency_request'`)이 떠 있으면 아무것도 하지 않는다** — 함께 있는 주의·경고도 그대로 두고 Push도
> 없다. 요청 직후 앱을 다시 열기만 해도 긴급이 지워지거나 "정상"이 가면 보호자가 진짜 위험을 놓친다.
> ⚠️ 배터리 안내(info)만 있으면 그대로 둔다.

**[괜찮아요]도 같다.** `POST /self-care/confirm`(알림 버튼·알림 누르기·앱 열기)과 본인 확인 메일의 [괜찮아요](`POST /c/{token}`)도 본인 확인을
끝낸 뒤 같은 함수를 부른다. 경고 해소가 실패해도 본인 확인은 성공으로 응답한다.

### 4.18 보호자 알림 설정 조회/변경
```
GET /api/v1/guardian/notification-settings
Headers:
  Authorization: Bearer <device_token>
Response: 200 OK
{
  "all_enabled": true,
  "urgent_enabled": true,
  "warning_enabled": true,
  "caution_enabled": true,
  "info_enabled": true,
  "dnd_enabled": false,
  "dnd_start": null,
  "dnd_end": null
}
```

```
PUT /api/v1/guardian/notification-settings
Headers:
  Authorization: Bearer <device_token>
Body:
{
  "all_enabled": true,
  "urgent_enabled": true,
  "warning_enabled": true,
  "caution_enabled": true,
  "info_enabled": true,
  "dnd_enabled": true,
  "dnd_start": "22:00",
  "dnd_end": "08:00"
}
Response: 200 OK
{ ... 동일 구조 ... }
```

- 보호자만 호출 가능
- `dnd_start`, `dnd_end`: HH:MM 형식, 자정 넘김(22:00~08:00) 지원
- 긴급 등급은 DND 무관하게 항상 Push 발송
- 알림 설정이 없으면 기본값(전체 ON) 자동 생성


### 4.19 알림 목록 조회 (보호자용)
```
GET /api/v1/notifications
Headers:
  Authorization: Bearer <device_token>
  X-Timezone-Offset: +09:00
Response: 200 OK
{
  "notifications": [
    {
      "id": 1,
      "subject_user_id": 1,
      "invite_code": "K7M-4PXR",
      "alert_level": "info",
      "title": "✅ 오늘 안부 확인 완료",
      "body": "대상자의 오늘 안부 확인이 정상 수신되었습니다.",
      "created_at": "2026-04-02T09:32:00+00:00"
    }
  ]
}
```

- 보호자에 연결된 **모든 대상자**의 당일 알림 이벤트를 조회
- 해당 보호자가 이미 숨김(dismiss) 처리한 알림은 제외 (`dismissed_notifications` 테이블 참조)
- 알림은 대상자 중심(`notification_events`) 테이블에 저장되므로, 같은 대상자를 보는 모든 보호자가 동일한 알림을 볼 수 있음
- 보호자별 알림 설정(`guardian_notification_settings`)에 따라 서버에서 필터링하여 반환
  - `all_enabled = false` → 전체 비활성
  - 등급별 ON/OFF (`urgent_enabled`, `warning_enabled`, `caution_enabled`, `info_enabled`)
- `X-Timezone-Offset` 헤더로 클라이언트 타임존 전달 → 오늘 자정 기준 필터링
- 파싱 실패 시 기본값 KST(+09:00) 적용


### 4.20 알림 전체 숨김 (보호자용)
```
DELETE /api/v1/notifications
Headers:
  Authorization: Bearer <device_token>
  X-Timezone-Offset: +09:00
Response: 200 OK
{
  "deleted_count": 5
}
```

- 보호자별 숨김(dismiss) 방식: `dismissed_notifications` 테이블에 해당 보호자의 숨김 기록을 저장
- **다른 보호자에게는 영향 없음** — 동일 대상자의 알림은 다른 보호자에게 여전히 표시됨
- `notification_events` 원본 데이터는 삭제되지 않음 (자정 정리 스케줄러가 삭제)


### 4.21 사용자 탈퇴
```
DELETE /api/v1/users/me
Headers:
  Authorization: Bearer <device_token>
Response: 204 No Content
```

**탈퇴 시 서버 삭제 정책:**

| 테이블 | 처리 | 비고 |
| ----------------------- | ------ | ------------------------------------------------- |
| `heartbeat_logs` | 삭제 | 해당 기기의 heartbeat 로그 |
| `guardian_notification_settings` | 삭제 | 보호자 알림 설정 |
| `notification_events` | 삭제 | `subject_user_id` 기준 대상자 알림 이벤트 |
| `alerts` | 삭제 | `subject_user_id` 기준 활성 경고 |
| `guardians` | 삭제 | 보호자-대상자 연결 (양방향) |
| `subscriptions` | 삭제 | 구독 정보 |
| `devices` | 삭제 | 기기 정보 |
| `users` | 삭제 | 사용자 계정 |
| `self_care`·`self_care_contacts`·`self_care_email_codes`·`self_care_refusals` | 삭제 | 나를 위한 안부(§4.7.2). `disable-subject`는 거절 기록만 남기고 지운다 |
| `self_care_messages` | 사용자 번호만 지움 | 하루 발송 횟수를 세는 해시만 남고 2일 뒤 삭제 — 탈퇴·재가입으로 남의 주소에 인증번호를 계속 보내는 것을 막는다 |
| `trial_grants` | **보존** | ⚠️ 무료 체험 부여 이력 — 여기 삭제를 추가하면 체험 farming 구멍이 다시 열린다(§4.2.1). 저장값은 `device_id`의 sha256 해시 + 만료일뿐 |

- 대상자 탈퇴 시 연결된 보호자에게 "대상자 탈퇴 알림" Push 발송 (DB 저장 없음)
- 탈퇴 후 같은 기기로 재등록하면 **새 90일이 아니라 최초 만료일이 복원**된다(§4.2.1)


### 4.22 인앱 결제 서버 알림 (RTDN / Server-to-Server Notifications)

> 외부 시스템(Google Cloud Pub/Sub, Apple App Store Connect)이 발신하는 비동기 알림을 수신해 `subscriptions` 테이블을 자동 갱신한다. **`Authorization: Bearer <device_token>` 인증 미사용** — 발신자는 device_token을 보유하지 않는다. 대신 발신자별 서명을 검증한다.

#### 4.22.1 Google Play RTDN (Pub/Sub Push)
```
POST /api/v1/iap/google-notifications
Headers:
  Authorization: Bearer <OIDC JWT (Pub/Sub Push가 자동 첨부)>
Body (Pub/Sub envelope):
{
  "message": {
    "data": "<base64-encoded JSON>",
    "messageId": "...",
    "publishTime": "..."
  },
  "subscription": "projects/{gcp-project}/subscriptions/{subscription}"
}
Response: 200 OK
{ "status": "ok", "kind": "activated|revoked|noop|...", ... }
```

- **인증**: `google.oauth2.id_token.verify_oauth2_token`로 OIDC JWT 검증
  - 서명: Google 공개키
  - audience: `config.PUBSUB_AUDIENCE` 일치 (Pub/Sub Push subscription 생성 시 지정한 값)
  - email claim: `config.PUBSUB_SERVICE_ACCOUNT_EMAIL` 일치 + `email_verified=true`
  - 검증 실패 → 401/403 반환
- **페이로드 디코딩**: `message.data`를 base64 디코딩한 JSON 사용
  - `testNotification` (Play Console 초기 검증용) / `oneTimeProductNotification` → graceful 무시 (200 반환)
  - `packageName != GOOGLE_PACKAGE_NAME` → graceful 무시
- **notificationType 분기** (`services/iap_notification_service.py::handle_google_notification`):
  | type | 이름 | 처리 |
  |---|---|---|
  | 1 | `SUBSCRIPTION_RECOVERED` | 재조회 후 expires_at 갱신 |
  | 2 | `SUBSCRIPTION_RENEWED` | 재조회 후 expires_at 갱신 |
  | 3 | `SUBSCRIPTION_CANCELED` | 재조회 — state가 ACTIVE면 expires만 갱신, 비활성이면 expired |
  | 4 | `SUBSCRIPTION_PURCHASED` | 재조회 후 expires_at 갱신 |
  | 5 | `SUBSCRIPTION_ON_HOLD` | 즉시 `plan='expired'` |
  | 6 | `SUBSCRIPTION_IN_GRACE_PERIOD` | 재조회 후 expires_at 갱신 |
  | 7 | `SUBSCRIPTION_RESTARTED` | 재조회 후 expires_at 갱신 |
  | 8 | `SUBSCRIPTION_PRICE_CHANGE_CONFIRMED` | noop |
  | 9 | `SUBSCRIPTION_DEFERRED` | noop |
  | 10 | `SUBSCRIPTION_PAUSED` | 즉시 `plan='expired'` |
  | 11 | `SUBSCRIPTION_PAUSE_SCHEDULE_CHANGED` | noop |
  | 12 | `SUBSCRIPTION_REVOKED` | 즉시 `plan='expired'` |
  | 13 | `SUBSCRIPTION_EXPIRED` | 즉시 `plan='expired'` |
- **재조회 = source of truth**: 활성화 type은 알림 본문의 정보를 신뢰하지 않고 `verify_google_purchase(purchaseToken)`로 Play Developer API 재조회 → 최신 `expires_at`/`subscriptionState` 반영. RTDN 순서 역전(RENEWED 직후 EXPIRED 도착 등) 케이스 방어
- **DB 매핑**: `UPDATE subscriptions SET ... WHERE receipt_data = $purchaseToken AND platform = 'android'`. `receipt_data`는 §4.9의 `/verify` 단계에서 채워진 값
- **멱등성**: 같은 알림이 재전송돼도 UPDATE 결과 동일
- **2xx 보장**: 서명 검증 통과 이후엔 어떤 실패도 200 반환 (Pub/Sub 무한 retry 폭주 방지)
  - 재조회 실패 → `kind=verify_failed`
  - `UPDATE affected=0` (클라이언트 `/verify` 이전에 RTDN이 먼저 도착한 race) → `kind=not_mapped`
  - 알 수 없는 type → `kind=noop`
  - 잘못된 productId → `kind=wrong_product`

#### 4.22.2 Apple App Store Server Notifications V2
```
POST /api/v1/iap/apple-notifications
Headers: (Apple은 별도 Authorization 헤더 없음 — 서명은 payload 내부 JWS)
Body:
{
  "signedPayload": "<JWS>"
}
Response: 200 OK
{ "status": "ok", "kind": "activated|revoked|noop|...", ... }
```

- **인증**: `app-store-server-library.SignedDataVerifier`로 JWS 서명 검증
  - x5c 헤더의 인증서 체인을 **Apple Root CA 3종(G2 + G3 + Apple Inc.)**으로 검증 (`apple_root_ca/*.cer` 디렉토리에서 자동 로드)
  - Apple Computer, Inc. Root Certificate(1995년 발급)는 현 S2S V2 JWS 체인에 사용 안 됨 → 3개로 충분 (2026-05-28 sandbox 테스트 알림 검증으로 확정)
  - `bundle_id` = `APPLE_BUNDLE_ID` 일치
  - environment 분기: 환경변수 `APPLE_ENVIRONMENT` 우선, 미설정 시 payload `data.environment` 자동 분기
  - 검증 실패 → 401 반환
- **페이로드 디코딩** (`routers/iap_notification.py::_shallow_to_dict`):
  - `SignedDataVerifier.verify_and_decode_notification()`이 반환하는 `ResponseBodyV2DecodedPayload`·`Data` 등은 `app-store-server-library`의 `attr.s(slots=True)` 기반 모델이라 `vars(obj)/__dict__`가 비어있음. `attr.has()` + `attr.fields()` 기반 재귀 변환 + `rawNotificationType` → `notificationType` 등 enum **raw alias 매핑**으로 처리하여 service 코드가 string 키로 접근 가능
  - raw alias 영역: `rawNotificationType`/`rawSubtype`/`rawEnvironment`/`rawStatus`/`rawConsumptionRequestReason` → enum 필드명
- **notificationType 분기** (`services/iap_notification_service.py::handle_apple_notification`):
  | type | 처리 |
  |---|---|
  | `SUBSCRIBED`, `DID_RENEW`, `DID_CHANGE_RENEWAL_STATUS`, `OFFER_REDEEMED`, `PRICE_INCREASE`, `RENEWAL_EXTENDED`, `RENEWAL_EXTENSION` | `verify_apple_transaction(originalTransactionId)` 재조회 후 expires_at 갱신 |
  | `EXPIRED`, `GRACE_PERIOD_EXPIRED`, `REVOKE`, `REFUND` | 즉시 `plan='expired'` |
  | `DID_FAIL_TO_RENEW`, `CONSUMPTION_REQUEST`, 그 외 | noop |
- **DB 매핑**: `UPDATE subscriptions SET ... WHERE receipt_data = $originalTransactionId AND platform = 'ios'`
- **2xx 보장**: 서명 검증 통과 후엔 무조건 200 (재시도 폭주 방지)

#### 4.22.3 운영 외부 작업

- Google: GCP Pub/Sub Topic 생성 → Push subscription에 OIDC 인증 + audience 지정 → Topic에 `google-play-developer-notifications@system.gserviceaccount.com` (Google Play가 모든 개발자에 공유로 쓰는 글로벌 system 계정)의 `roles/pubsub.publisher` 권한 부여 → Play Console Monetization setup에 topic 등록. UI는 system 계정을 검증 거부할 수 있어 `gcloud pubsub topics add-iam-policy-binding`으로 우회 처리하는 게 표준
- Apple: Apple Root CA **3종(G2/G3/AppleInc)** 다운로드 + 컨테이너에 번들 (Apple Computer Inc 1995년 인증서는 현 S2S V2 JWS 체인에 사용 안 됨 → 3개로 충분) → App Store Connect "앱 정보 → App Store 서버 알림"에서 Production/Sandbox URL 등록. **Version 선택 옵션은 최근 UI에서 제거되고 신규 등록은 자동 V2 적용** (V1 deprecated)
- Apple 테스트 알림 발송: App Store Connect UI에서 "Request a Test Notification" 버튼이 제거됨 → `AppStoreServerAPIClient.request_test_notification()` API 직접 호출이 표준 우회 경로 (반환된 `testNotificationToken`으로 서버 로그에서 수신 추적)
- Railway 환경변수: `PUBSUB_AUDIENCE`, `PUBSUB_SERVICE_ACCOUNT_EMAIL` (Google 필수), `APPLE_ENVIRONMENT` (Apple 선택, 미설정 시 payload `data.environment` 자동 분기), `APPLE_ROOT_CA_DIR` (Apple, 기본 `./apple_root_ca`)
- 운영 상세는 `.ref/인앱결제-연동-체크리스트.md §8` 참조


#### 4.22.4 구독 라이프사이클 통합 플로우

> 결제부터 만료까지의 전체 사이클을 Apple/Google 공통 관점에서 정리. type 매핑 디테일은 §4.22.1/§4.22.2 표 참조.

**설계 원칙 — Push 기반 (Apple/Google → 우리 서버)**

- Apple/Google이 구독 상태 변경 시 RTDN으로 우리 서버에 push (수 초 내 도달)
- **우리 서버는 Apple/Google API를 polling 하지 않음** — RTDN을 source of truth로 사용
- Push 선택 이유: 즉시 반영, Apple/Google API rate limit·비용 회피, 대규모 사용자 지원
- 안전망: `services/subscription_service.py:29` 응답 시점에 `is_active = expires_dt > now and plan != 'expired'`로 시간 기반 1회 비교 (polling 아님). RTDN 누락/지연 시에도 클라가 만료 카드 정확 표시

**정상 사이클 (Production)**

```
[결제 시점]
사용자 [구독하기] 탭 → Apple/Google 결제 다이얼로그 → 결제 완료
   ↓
RTDN: SUBSCRIBED(Apple) / PURCHASED(Google) 발송
   ↓
클라: POST /api/v1/subscription/verify (영수증 전송)
   ↓
서버: verify_apple_transaction / verify_google_purchase 호출로 검증
   ↓
DB: subscriptions UPSERT (plan='yearly', expires_at=<1년 후>, receipt_data=<originalTransactionId / purchaseToken>)
   ↓
클라: onVerified 콜백 → _loadSubscription() → 카드 "프리미엄 구독 중" + [구독 관리]

[1년 후 자동 갱신 시점 — 사용자가 자동 갱신 OFF 안 한 경우]
Apple/Google: 1년 결제 사이클 도달 → 자동 청구 → 갱신 처리
   ↓
RTDN: DID_RENEW(Apple) / RENEWED(Google) 발송
   ↓
서버: 재조회 후 expires_at 갱신 (다음 1년 연장)
   ↓
클라: 카드 "프리미엄 구독 중" 유지 (UI 변화 없음)

[사용자가 자동 갱신 OFF 한 경우 — iOS 설정 → 구독 / Google Play 구독에서 토글]
현재 기간(expires_at)까지는 active 유지
   ↓
expires_at 도달 → 자동 결제 안 됨 → 만료 처리
   ↓
RTDN: EXPIRED(Apple) / EXPIRED(Google) 발송
   ↓
서버: plan='expired' UPDATE
   ↓
클라: 카드 "구독 만료" + [구독하기] 재표시 (다음 _loadSubscription 호출 시점)

[환불/취소 케이스]
사용자 환불 요청 → Apple/Google 처리
   ↓
RTDN: REVOKE(Apple) / REVOKED(Google) 발송
   ↓
서버: plan='expired' UPDATE 즉시
```

**Sandbox 테스트 사이클 (시간 압축)**

| 환경 | 1년 압축 시간 | 자동 갱신 횟수 | 총 사이클 | 비고 |
|---|---|---|---|---|
| Apple Sandbox | **1년 = 1일(24h)** | 6회 후 자동 만료 | **7일** | TestFlight/Xcode Dev 공통 |
| Google Sandbox (License Tester) | **1년 = 30분** | 6회 후 자동 만료 | **3시간 30분** | §9-1 실측 검증 완료 |

**Apple Sandbox iOS 설정 UI 특이사항 (사용자 오해 유발 포인트)**

- iOS 설정 → Apple ID → 구독에서 **sandbox 영수증은 표시되지 않음** (Apple의 sandbox/production 채널 완전 분리 정책)
- "구독 중인 항목 없음" 표시는 sandbox에서 **만료 의미가 아니다** — 단순히 sandbox UI 분리
- 실 구독 상태 확인 경로:
  1. 우리 앱의 보호자 설정 카드 (가장 빠름)
  2. `AppStoreServerAPIClient.get_all_subscription_statuses(transactionId)` API 직접 조회 (정확한 expiresDate / autoRenewStatus / status 확인)

**클라이언트 카드 분기 (PRD-FrontEnd §9.7 참조)**

- `isPremium = plan == 'yearly' && isActive` — plan + isActive 둘 다 확인
- `isExpired = plan == 'expired' || (plan == 'yearly' && !isActive)` — RTDN 누락 시 시간 안전망 자동 트리거
- 이중 확인으로 RTDN 누락·지연 케이스에도 만료 카드 자동 전환 보장

**카드 상태 전환 시각화**

```
[가입 직후]
   회색 "무료 체험 중" (plan='free_trial', is_active=true)
   [구독하기] + [구독 복원]
        ↓
   [구독하기] → 결제 완료 → SUBSCRIBED/PURCHASED RTDN
        ↓
[활성 구독]
   인디고 "프리미엄 구독 중" (plan='yearly', is_active=true)
   [구독 관리] 버튼만
        ↓
   ┌─ 자동 갱신 (1년마다) ─→ "프리미엄 구독 중" 유지
   ├─ 자동 갱신 OFF + 기간 종료 ─→ EXPIRED RTDN
   ├─ 환불/취소 ─→ REVOKE/REVOKED RTDN
   └─ RTDN 누락 + expires_at < now ─→ is_active=false (시간 안전망)
        ↓
[만료]
   주황 "구독 만료" (plan='expired' OR plan='yearly' + is_active=false)
   [구독하기] 재표시
```

**핵심 invariant — 한 줄 정리**

> 우리 서버는 Apple/Google에 한 번도 가지 않는다. RTDN으로 받는다. 그리고 클라가 GET /subscription 호출하면 시간 비교 1회로 안전망까지 적용해 응답한다. 끝.


---


## 5. DB 스키마 (PostgreSQL)

**DB**: Railway 제공 PostgreSQL (asyncpg 비동기 드라이버 사용)

```sql
-- 사용자 테이블 (개인정보 미포함)
CREATE TABLE IF NOT EXISTS users (
    id              SERIAL PRIMARY KEY,
    role            TEXT NOT NULL DEFAULT 'subject',
                    -- 'subject' (대상자) 또는 'guardian' (보호자)
    invite_code     TEXT UNIQUE,                       -- 대상자 고유 코드 (보호자는 NULL)
    device_token    TEXT NOT NULL UNIQUE,               -- API 인증용 Bearer 토큰 (무제한)
    max_subjects    INTEGER NOT NULL DEFAULT 5,         -- 보호자별 최대 대상자 등록 인원 (기본 5, 유료로 상향 가능). 과거 전역 상수 MAX_SUBJECTS 대체
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
-- 기존 DB 대응: ALTER TABLE users ADD COLUMN IF NOT EXISTS max_subjects INTEGER NOT NULL DEFAULT 5
--   (NOT NULL DEFAULT 로 기존 보호자 행에도 5가 자동 백필)

CREATE INDEX IF NOT EXISTS idx_users_role ON users (role);


-- 기기 테이블
CREATE TABLE IF NOT EXISTS devices (
    id              SERIAL PRIMARY KEY,
    user_id         INTEGER NOT NULL REFERENCES users(id),
    device_id       TEXT NOT NULL UNIQUE,
    platform        TEXT NOT NULL,                     -- 'android' 또는 'ios'
    os_version      TEXT,
    fcm_token       TEXT,
    steps_delta     INTEGER,                           -- 마지막 heartbeat 이후 걸음수 증가량 (권한 거부 시 NULL)
    last_steps      INTEGER,                           -- 마이그레이션 호환용 이전 걸음수
    battery_level   INTEGER,                           -- 마지막 배터리 잔량 (0~100)
    suspicious_count INTEGER DEFAULT 0,                -- 연속 suspicious 횟수
    heartbeat_hour  INTEGER NOT NULL DEFAULT 18,       -- heartbeat 시각 (시, 0~23, 기본 18)
    heartbeat_minute INTEGER NOT NULL DEFAULT 0,       -- heartbeat 시각 (분, 0~59, 기본 0)
    timezone        TEXT NOT NULL DEFAULT 'Asia/Seoul', -- 기기 시간대 (IANA timezone) — 가입 시 저장 + heartbeat·fcm-token으로 갱신(§4.6)
    last_seen       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_devices_user ON devices (user_id);
CREATE INDEX IF NOT EXISTS idx_devices_last_seen ON devices (last_seen);
CREATE INDEX IF NOT EXISTS idx_devices_platform ON devices (platform);
CREATE INDEX IF NOT EXISTS idx_devices_heartbeat_time ON devices (heartbeat_hour, heartbeat_minute);


-- 보호자-대상자 매핑 테이블
CREATE TABLE IF NOT EXISTS guardians (
    id                  SERIAL PRIMARY KEY,
    subject_user_id     INTEGER NOT NULL REFERENCES users(id),
    guardian_user_id    INTEGER NOT NULL REFERENCES users(id),
    alias               TEXT,
                        -- 보호자가 대상자에게 붙인 별칭 ("삼촌"). 보호자별로 다른 값.
                        -- Push 본문에 "누구의 알림인지"를 표시하는 용도로만 쓴다.
                        -- 원본은 보호자 앱 로컬이며 서버는 렌더링용 사본을 보관한다.
                        -- NULL이면 정형 문구만 표시 → 미동기화 기기도 무해.
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE(subject_user_id, guardian_user_id)
);

CREATE INDEX IF NOT EXISTS idx_guardians_subject ON guardians (subject_user_id);
CREATE INDEX IF NOT EXISTS idx_guardians_guardian ON guardians (guardian_user_id);


-- 구독 테이블 (보호자만 보유, 대상자는 구독 없음)
-- 단일 상품: anbu_yearly ($9.99/년), 대상자 최대 5명, 티어 없음
CREATE TABLE IF NOT EXISTS subscriptions (
    id              SERIAL PRIMARY KEY,
    user_id         INTEGER NOT NULL REFERENCES users(id),
                    -- 보호자 user_id만 참조
    plan            TEXT NOT NULL DEFAULT 'free_trial',
                    -- free_trial, yearly, expired
    started_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at      TIMESTAMPTZ NOT NULL,
    receipt_data    TEXT,                             -- 인앱 결제 영수증
    platform        TEXT,                            -- 결제 플랫폼 (android/ios)
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_subscriptions_user ON subscriptions (user_id);
CREATE INDEX IF NOT EXISTS idx_subscriptions_expires ON subscriptions (expires_at);


-- 무료 체험 부여 이력 (§4.2.1)
-- ⚠️ 이 앱에서 **탈퇴 시 삭제하지 않는 유일한 테이블**이다. 탈퇴가 users/devices/
--    subscriptions를 하드 삭제하므로, 체험 소진을 기억할 키는 device_id뿐이다.
--    delete_me의 DELETE 목록에 추가하면 "탈퇴 → 재등록" farming이 다시 가능해진다.
CREATE TABLE IF NOT EXISTS trial_grants (
    device_id_hash    TEXT PRIMARY KEY,                  -- sha256(device_id), pepper 없음(§4.2.1)
    first_expires_at  TIMESTAMPTZ NOT NULL,              -- 최초 부여 시 만료일 — 재등록 시 이 값이 복원된다
    granted_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    source            TEXT NOT NULL DEFAULT 'grant'      -- 'grant'(정상 부여) / 'backfill'(도입 시 1회성 이관)
);


-- 경고 테이블
CREATE TABLE IF NOT EXISTS alerts (
    id                  SERIAL PRIMARY KEY,
    subject_user_id     INTEGER NOT NULL REFERENCES users(id),
    alert_level         TEXT NOT NULL DEFAULT 'warning',
                        -- info, caution, warning, urgent
    status              TEXT NOT NULL DEFAULT 'active',
                        -- active, resolved, false_alarm
                        -- cleared/resolved/false_alarm 확정 시 행 즉시 삭제 (이력 미보관)
    days_inactive       INTEGER NOT NULL DEFAULT 1,
    last_seen_at        TIMESTAMPTZ NOT NULL,
    push_count          INTEGER NOT NULL DEFAULT 0,        -- 긴급이 이어진 날 수(기록용, 발송 제한 없음 — 2026-12-14)
    last_push_at        TIMESTAMPTZ,                       -- 마지막 Push 발송 시각
    resolved_at         TIMESTAMPTZ,
    note                TEXT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_alerts_status ON alerts (status);
CREATE INDEX IF NOT EXISTS idx_alerts_subject ON alerts (subject_user_id, created_at DESC);


-- Heartbeat 로그 (감사/디버깅용)
CREATE TABLE IF NOT EXISTS heartbeat_logs (
    id              SERIAL PRIMARY KEY,
    device_id       TEXT NOT NULL,
    steps_delta     INTEGER,                           -- heartbeat 이후 걸음수 증가량 (권한 거부 시 NULL)
    suspicious      INTEGER DEFAULT 0,                 -- 활동 지표 미달 (0/1)
    battery_level   INTEGER,
    client_ts       TEXT NOT NULL,                      -- 클라이언트 제공 타임스탬프 (문자열)
    server_ts       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 30일 보관 후 삭제 정책 권장
CREATE INDEX IF NOT EXISTS idx_heartbeat_device_ts ON heartbeat_logs (device_id, server_ts DESC);


-- 앱 버전 관리 테이블
CREATE TABLE IF NOT EXISTS app_versions (
    platform        TEXT PRIMARY KEY,                      -- android, ios
    latest_version  TEXT NOT NULL,                         -- 최신 배포 버전
    min_version     TEXT NOT NULL,                         -- 강제 업데이트 기준 버전 (미만이면 차단)
    store_url       TEXT NOT NULL,                         -- 플랫폼별 스토어 URL
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 초기 데이터
INSERT INTO app_versions (platform, latest_version, min_version, store_url)
VALUES
  ('android', '1.0.0', '1.0.0', 'https://play.google.com/store/apps/details?id=com.anbu.app'),
  ('ios', '1.0.0', '1.0.0', 'https://apps.apple.com/app/id000000000')
ON CONFLICT (platform) DO NOTHING;


-- 알림 이벤트 테이블 (대상자 중심)
-- 대상자별 1건 저장, 보호자 조회 시 guardians 테이블 JOIN으로 필터링
CREATE TABLE IF NOT EXISTS notification_events (
    id                    SERIAL PRIMARY KEY,
    subject_user_id       INTEGER NOT NULL,              -- 대상자 user_id
    invite_code           TEXT,                          -- 대상자 고유 코드 (조회 편의)
    alert_level           TEXT NOT NULL,                 -- info, caution, warning, urgent, health
    message_key           TEXT,                          -- 클라이언트 번역 키 (auto_report, emergency, ...)
    message_params        TEXT,                          -- JSON 파라미터 (예: {"days": 3})
    title                 TEXT NOT NULL,
    body                  TEXT NOT NULL,
    -- 긴급 도움 요청 시에만 첨부되는 위치 (사용자 동의 기반, 1회성)
    location_lat          DOUBLE PRECISION,
    location_lng          DOUBLE PRECISION,
    location_accuracy     DOUBLE PRECISION,
    location_captured_at  TIMESTAMPTZ,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_ne_subject_created ON notification_events (subject_user_id, created_at DESC);


-- 알림 숨김 테이블 (보호자별 — 다른 보호자에 영향 없음)
CREATE TABLE IF NOT EXISTS dismissed_notifications (
    id                  SERIAL PRIMARY KEY,
    guardian_user_id    INTEGER NOT NULL REFERENCES users(id),
    event_id            INTEGER NOT NULL REFERENCES notification_events(id) ON DELETE CASCADE,
    dismissed_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE(guardian_user_id, event_id)
);

CREATE INDEX IF NOT EXISTS idx_dn_guardian ON dismissed_notifications (guardian_user_id);


-- 보호자 알림 설정 테이블
CREATE TABLE IF NOT EXISTS guardian_notification_settings (
    guardian_user_id  INTEGER PRIMARY KEY REFERENCES users(id),
    all_enabled       BOOLEAN NOT NULL DEFAULT TRUE,   -- 전체 알림 ON/OFF
    urgent_enabled    BOOLEAN NOT NULL DEFAULT TRUE,   -- 긴급 등급 ON/OFF
    warning_enabled   BOOLEAN NOT NULL DEFAULT TRUE,   -- 경고 등급 ON/OFF
    caution_enabled   BOOLEAN NOT NULL DEFAULT TRUE,   -- 주의 등급 ON/OFF
    info_enabled      BOOLEAN NOT NULL DEFAULT TRUE,   -- 정보 등급 ON/OFF
    dnd_enabled       BOOLEAN NOT NULL DEFAULT FALSE,  -- 방해금지 모드 ON/OFF
    dnd_start         TEXT,                            -- 방해금지 시작 시각 (HH:MM)
    dnd_end           TEXT,                            -- 방해금지 종료 시각 (HH:MM)
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
```

**나를 위한 안부(셀프케어) 표 9개** — `self_care`, `self_care_contacts`, `self_care_refusals`, `self_care_messages`, `self_care_links`, `self_care_email_codes`, `self_care_clock`·`self_care_outages`(날짜 세기가 멈췄던 구간), `self_care_control`(발송 차단 상태). 열 설명은 `database.py`의 `_create_self_care_tables`. `*_enc` 열은 암호문이다.

**알림 아키텍처 설계 원칙:**
- 알림 이벤트는 **대상자 중심**으로 1건만 저장 (이전: 보호자마다 각각 저장)
- 보호자가 알림을 조회할 때 `guardians` 테이블 JOIN으로 연결된 대상자 필터링
- 보호자별 알림 설정(`guardian_notification_settings`)은 **조회 시점에 적용** (저장 시점 아님)
- Push 알림은 보호자마다 개별 발송 (FCM 토큰별), DB 저장과 분리
- 같은 대상자를 여러 보호자가 보는 경우 모두 동일한 알림 목록을 확인 가능

**PostgreSQL 참고사항:**
- `BOOLEAN` → 네이티브 타입 사용 (`TRUE`/`FALSE`)
- `TIMESTAMPTZ` → 타임존 포함 타임스탬프 (UTC 저장, 조회 시 KST 변환)
- `SERIAL` → 자동 증가 정수 (PostgreSQL 시퀀스)
- asyncpg 비동기 드라이버 사용 (`$1`, `$2` 파라미터 바인딩)
- Railway PostgreSQL 플러그인으로 배포 시 DB 영구 보존 (Volume 불필요)


---


## 6. 서버 스케줄러


### 6.0 iOS heartbeat 트리거 푸시 (예약시각 **정각**, 매 1분 체크)

> `services/scheduler.py: job_ios_heartbeat_trigger` / 락 `LOCK_IOS_HB_TRIGGER=6`

iOS는 앱이 강제 종료되면 어떤 클라 스케줄러도 돌지 않는다(BGTaskScheduler 미사용).
킬 상태에서도 실행되는 **유일한** 경로가 표시형 푸시가 띄우는 **Notification Service
Extension**이고, 그 확장이 heartbeat를 직접 전송한다. 그래서 서버가 트리거가 된다.

실측 근거는 앱 repo `kr.co.anbucheck/.claude/docs/ios_nse_field_notes.md`
(2026-08-22, iPhone XS/iOS 17.4.1): **강제 종료 + 화면 잠금 상태**에서 확장이 실행됐고,
HTTPS 왕복 200(1220ms/1613ms), 걸음수 조회(`steps=34`), 다른 프로세스가 심어둔 pending
알림 제거까지 전부 성공했다.

**발송 조건** (`platform='ios'` + G+S + 게이팅 + 오늘 미수신):

```sql
WHERE u.invite_code IS NOT NULL
  AND d.platform = 'ios'
  AND d.supports_push_heartbeat = true
  AND d.fcm_token IS NOT NULL
  AND date_trunc('minute', now()) = date_trunc('minute',
        (date_trunc('day', now() AT TIME ZONE zz.tz)
           + make_interval(mins => d.heartbeat_hour * 60 + d.heartbeat_minute)
        ) AT TIME ZONE zz.tz)
  AND d.last_seen < (date_trunc('day', now() AT TIME ZONE zz.tz) AT TIME ZONE zz.tz)
```

쿼리 구조는 §6.1의 미수신 체크와 동일하다(기기 로컬 타임존 + 불량 zone은
`pg_timezone_names` LEFT JOIN으로 `Asia/Seoul` 폴백). **차이는 `+120` 오프셋이 없다는 것뿐.**

⚠️ **+2h가 아니라 정각인 이유**: 미수신 체크(+2h)보다 **먼저** 도착해야 그날 안부가
제때 전달되고 거짓 미수신 경고가 나가지 않는다. +2h에 보내면 이미 경고가 나간 뒤다.

⚠️ **`supports_push_heartbeat` 게이팅은 최적화가 아니라 전제조건이다.**
확장이 없는 구버전 iOS 앱은 기존 `gs_deadman` 정시 로컬 알림을 그대로 갖고 있어, 이
푸시까지 받으면 **같은 시각에 알림이 2개** 뜬다. 대상이 고령 사용자라 그 혼란은 이 앱이
없애려는 문제 그 자체다. 게다가 클라의 `subject_safety_net` 처리는 2026-06-01
(`fb73356`)에 들어왔으므로 그 이전 버전은 탭해도 대시보드로 떨어져 "안부 전달됨"
다이얼로그조차 뜨지 않는다.

- 플래그는 **새 클라만** 등록(`POST /users`)·토큰 갱신(`PUT /devices/fcm-token`)에서
  `true`로 올린다. 구버전은 필드를 보내지 않아 `false`로 남는다.
- **미지정 = false로 항상 덮어쓴다** — 플래그가 "현재 실행 중인 클라"를 반영해야
  게이팅이 정확해지므로, 신버전→구버전 재설치(다운그레이드) 시 자가 치유된다.
- **배포 순서가 저절로 안전해진다**: 이 잡을 앱 배포보다 먼저 켜도 그 시점엔 `true`인
  기기가 없어 **실제 발송이 0건**이다. 앱이 퍼지며 점진 전환되고, 문제가 생기면
  조건 한 줄로 전원 롤백된다. **강제 업데이트에 기대지 않는다**(§4.6의 버전 체크 skip
  정책 때문에 iOS G+S 사용자에겐 강제 업데이트가 걸리지 않을 수 있다).

**푸시 내용** (`push_heartbeat_trigger`):

| 항목 | 값 |
|---|---|
| `data.type` | `heartbeat_push` |
| 제목/본문 | `push_subject_safety_net_title/body` **재사용** |
| `apns-collapse-id` | `anbu_heartbeat_push` — 전날 알림을 새 알림이 대체 |

⚠️ 문구를 재사용하는 이유: **확장이 성공하면 이 문구를 "전달했습니다"로 덮어쓴다.**
여기 있는 문구는 확장이 실행되지 못했을 때(자원 부족 등) 사용자가 보게 되는 **폴백**이고,
그때는 기존처럼 탭 유도가 맞다. 즉 실패해도 현재 동작으로 안전하게 되돌아간다.

⚠️ `apns-collapse-id`를 **보호자 경고 계열에 주지 말 것** — 경고끼리 서로 지운다.

⚠️ **미수신 체크(§6.1)의 `subject_safety_net`은 Android 한정 그대로 유지한다.**
iOS는 정각 트리거가 실패한 경우에도 폴백 문구가 이미 표시돼 있으므로 +2h에 또 보내면
같은 날 알림이 2개가 된다.

### 6.0.1 Android 조기 미전송 알림 (예약시각 **+60분**, 매 1분 체크)

> `services/scheduler.py: job_early_safety_net` / 락 `LOCK_EARLY_SAFETY_NET=7` / job id `early_safety_net`
> 2026-09-13 +30m 사일런트로 도입 → **2026-09-14 +60m 표시형으로 교체**

**이 잡은 미전송을 "해결"하지 않는다. 막혀 있던 것을 "뚫는다."**

삼성 등 일부 Android 기기는 `RUN_ANY_IN_BACKGROUND` 앱옵을 `ignore`로 돌려 패키지 단위로
백그라운드 실행을 차단한다. 0차 알람과 1차 WorkManager job이 **한꺼번에** 막히고, 문을 여는 것은
**고우선순위 FCM이 받는 temp-power-save allowlist**(약 20초)뿐이다(실측: 앱 repo
`android_scheduling_field_notes.md` §8). 진입은 마지막 포그라운드 실행 +약 3일, 해제는 포그라운드
실행 1회라 **앱을 열지 않는 순수 대상자에게만** 선택적으로 걸린다.

지금까지 문을 연 것은 §6.1의 `subject_safety_net`(+2h)인데 **그 tick이 보호자 경고를 만드는 tick**이라
안부가 7~14초 뒤 도착하는데도 매일 미수신 판정이 먼저 났다. 이 잡이 **같은 알림을 1시간 먼저** 보낸다.

**발송 조건** — §6.1 쿼리의 복사본이며 차이는 **`+120` → `+60`**과 **`AND d.platform = 'android'`**뿐:

```sql
WHERE u.invite_code IS NOT NULL
  AND d.platform = 'android'
  AND d.fcm_token IS NOT NULL
  AND date_trunc('minute', now()) = date_trunc('minute',
        (date_trunc('day', now() AT TIME ZONE zz.tz)
           + make_interval(mins => d.heartbeat_hour * 60 + d.heartbeat_minute + 60)
        ) AT TIME ZONE zz.tz)
  AND d.last_seen < (date_trunc('day', now() AT TIME ZONE zz.tz) AT TIME ZONE zz.tz)
```

⚠️⚠️ **platform 필터는 필수다.** §6.1 쿼리에는 platform 필터가 없고 Android 게이팅이
`_process_missed_heartbeat` **안**에 있다. 복사할 때 빠뜨리면 iOS 대상자에게 가서 **APNs 보관 슬롯
(앱당 1칸)을 빼앗아 §6.0의 그날 트리거를 소실**시킨다(`ios_nse_field_notes.md` §13.5).

**푸시 내용 — `push_subject_safety_net`을 그대로 재사용한다(새 함수 금지):**

| 항목 | 값 | 이유 |
|---|---|---|
| 제목/본문 | `push_subject_safety_net_title/body` (+2h와 동일) | +60분 시점에도 "아직 안 나갔다"가 참 |
| `data.type` | `subject_safety_net` | 탭 라우팅이 기존과 동일(safety_home) |
| tag | `anbu_safety_net` | 안부 전송 성공 시 앱이 이 태그로 **알림을 지운다**(실측 1.7초). +2h 알림이 또 가도 **교체**되어 쌓이지 않음 |

⚠️⚠️ **데이터 전용(사일런트) 푸시로 되돌리지 말 것.** 09-13에 +30m 사일런트로 배포했다가 다음 날
교체했다. FCM 문서: *"If FCM detects a pattern in which messages don't result in user-facing
notifications, your messages may be deprioritized to normal priority"* / *"When the device is in Doze
mode, delivery may be delayed"*. ⚠️ 실측 근거는 아직 없다 — 09-14 A66-Q1OR(09-06~09-10 매일
20:00:12~14 전송)이 18:30 사일런트에 무반응이었으나 **같은 날 20:00 표시형에도 무반응**(기기 도달
불가)이라 판정 불가였다. 교체는 **문서 근거 + 표시형이 문을 연다는 실측**(삼성폰 9일)에 기댄다. 게다가 "your messages"라 **앱 전체 메시지가 강등될 위험**이 있어, 효과 없는 사일런트가 유일하게 문을
여는 +2h 알림까지 해칠 수 있었다.

⚠️ **왜 +60분인가** — allow-while-idle 알람의 배달 창이 **[예약시각, +60분]**이다(`window=+1h0m0s`).
+30분이면 알람이 창 후반(실측 +29~32분)에 뜨는 **정상 기기까지** 매일 알림음을 듣는다(09-13 테스트폰은
+30분 20초 전에 보냈다). +60분이면 정상 기기는 이미 보낸 뒤라 **막힌 기기만** 받는다.

⚠️ **소리·진동이 난다.** 안드로이드 8+는 소리를 서버가 아니라 **앱의 알림 채널**이 정하고, 앱 채널은
`anbu_alerts`(Importance.high) 하나뿐이다. 서버가 없는 채널 ID를 지정하면 FCM이 기본 채널로 폴백한다.
조용히 하려면 **앱에 저중요도 채널을 추가**해야 한다(미착수). 막힌 기기는 원래 +2h에 같은 알림을
받았으므로 **새 부담이 아니라 시각이 당겨지는 것**이며, +2h 알림·보호자 미수신 경고가 대신 사라진다.

**§6.1(+2h)과의 관계**: 함수·쿼리·락·job id 전부 독립이고 `job_heartbeat_check`는 무변경.
끄려면 `add_job` 한 줄만 주석 처리. 뚫리면 `last_seen`이 오늘이 되어 §6.1이 자동 제외, 못 뚫리면
§6.1이 기존대로 — **최악이 현재 동작이다.** 보호자 경고는 만들지 않는다.

**부하**: 대상은 +60분까지 미전송인 부분집합, 루프 본문 FCM 1회, DB 쓰기 없음 → `asyncio.gather` +
세마포어(20) 동시 발송, 커넥션은 gather 전 반납. 요약 로그 `[조기 미전송 알림] 발송 — 대상 N건 / 성공 N건 /
Nms`, 기기별로는 `send_push`가 `subject_safety_net (토큰 앞 10자)`를 남긴다.

### 6.1 경고 생성 스케줄러 (고정 시각 기반 + 등급별 판정)

> ⚠️⚠️ **2026-10 대상 선택 방식 전환 — 이 절과 §6.0·§6.1b의 SQL 중 `date_trunc('minute', now()) = …`(정확히 그 분)는 옛 방식이다.**
> 세 잡(미수신 체크 / iOS 트리거 / Android +60m)은 이제 **창 + 슬롯 선점**이다. 현행 쿼리·불변 규칙은
> `services/schedule_claim.py` 상단 주석이 유일한 권위이며, 아래 SQL은 "무엇을 고르는가"(타임존·자정·오프셋)의 설명으로만 읽을 것.
>
> | | 옛 방식 | 현행 |
> |---|---|---|
> | 대상 조건 | 지금이 `fire`와 **같은 분** | `fire ≤ now < fire + 창` (미수신 +60m(2026-11-30, 30→60) / iOS +30m / +60m 잡 +30m / v2 +10m 시작 +20m) |
> | tick 1회 누락(배포·재시작·지연) | 그 분 집단 **영구 누락** | 창 안이면 다음 tick이 이어받음(최대 +1분) |
> | 중복 방지 | advisory lock(겹쳐 도는 것만 막음) | `devices.{ios_trigger,early_net,missed_check}_slot`(그날 슬롯의 UTC 시각)을 `UPDATE … RETURNING`으로 선점 — 레플리카가 몇 개든 한 슬롯은 한 번 |
> | 처리 직전 재확인 | 없음(SELECT 후 순차 처리 → 뒤쪽 행이 오발송) | 선점 UPDATE의 `last_seen < 로컬자정` + 미수신 체크는 행 처리 직전 재조회 |
> | 처리 방식 | 순차 `await` | 푸시 잡 동시성 20(FCM 스레드풀), 미수신 체크 동시성 8(2026-11-30, 5→8 — `SCHED_POOL_MAX - 7` 이하로 묶임, 행마다 자기 커넥션, 사용자 단위 직렬화) |
> | 한 tick 상한 | 없음 | 푸시 잡 1,500건 선점 / 미수신은 300건씩 **40초까지 반복**(2026-11-30 — 예전엔 tick당 300건 고정이라 대량 미수신일에 30분 창이 끝나 그날 보호자 경고가 누락될 수 있었다). 나머지는 다음 tick이 창 안에서 처리 |
>
> **표시는 날짜가 아니라 슬롯 시각이다 — 되돌리지 말 것.** 날짜로 저장하면 예약시각을 18:00→21:00으로 바꾼 날 21:00 트리거가 나가지 않는다.
> **하한 `fire ≤ now`는 반드시 유지** — 정각보다 일찍 보내면 iOS 확장이 무시하고 정상 Android 기기를 깨운다.
> **선점 해제(`release_claims`)는 순수 푸시 잡 두 개에서만, FCM이 수락하지 않은 건에 한해** 쓴다. 미수신 체크는 alerts를 쓰므로 절대 되돌리지 않는다.
> **배포는 발화 창(+0~+30분: 18:00·19:00·20:00 부근) 안을 피한다** — 롤링 배포 중 구·신 인스턴스가 겹치는 1분은 막을 수 없다.
> 컬럼을 **처음 만드는** 배포에서만 "오늘 이미 지난 슬롯"을 백필한다(`database._migrate_slot_columns`) — 안 하면 첫 배포 직후 이미 처리된 사람이 다시 처리된다.


> 📊 상세 플로우차트: [heartbeat_flowchart.md](../../kr.co.anbucheck/.claude/docs/heartbeat_flowchart.md) — 차트 3 참조

```
실행 주기: 매 분 정각 (APScheduler CronTrigger(second=0))

처리 흐름:
1. 현재 시각이 heartbeat 시각 + 2시간에 해당하는 기기 중
   오늘 heartbeat를 수신하지 못한 대상자 조회
   ※ 판정은 **기기 로컬 타임존(devices.timezone) 기준**으로 수행한다 — "오늘 자정"과
     "예약시각 +2h"를 모두 기기 로컬 시각으로 계산한 뒤 UTC instant로 환산해 now()와 비교.
     (과거 datetime.now(KST) 하드코딩은 비-KST 사용자에게 예약+2h를 (offset-9)시간
      어긋나게 발화시켰다. 자정 정리·걸음수 통계 등 다른 잡과 동일하게 devices.timezone 존중.)
     불량 tz 1건이 매분 전체 쿼리를 throw시키지 않도록 pg_timezone_names에 LEFT JOIN해
     유효하지 않은 zone은 'Asia/Seoul'로 폴백한다.
   SELECT u.id, d.device_id, d.last_seen, d.battery_level,
          d.suspicious_count, d.platform,
          d.heartbeat_hour, d.heartbeat_minute,
          d.fcm_token, d.locale          -- 대상자 본인 푸시용
   FROM users u
   JOIN devices d ON u.id = d.user_id
   LEFT JOIN pg_timezone_names z ON z.name = d.timezone
   CROSS JOIN LATERAL (SELECT COALESCE(z.name, 'Asia/Seoul') AS tz) zz
   WHERE u.invite_code IS NOT NULL      -- 활성 대상자/G+S (subject 역할 보유)
     AND date_trunc('minute', now()) = date_trunc('minute',
           (date_trunc('day', now() AT TIME ZONE zz.tz)
              + make_interval(mins => d.heartbeat_hour * 60 + d.heartbeat_minute + 120)
           ) AT TIME ZONE zz.tz)
     AND d.last_seen < (date_trunc('day', now() AT TIME ZONE zz.tz) AT TIME ZONE zz.tz)

   ※ 기본: heartbeat_hour=18, heartbeat_minute=0 → 기기 로컬 20:00에 체크

   ⚠️ **이 쿼리가 heartbeat_hour 상한을 21시로 강제하는 이유다(§4.14).**
      우변은 "그날 로컬 자정 + (예약시각 + 2h)"인데, 그 "그날"이 매 tick마다 now()에서 다시
      파생된다. 따라서 heartbeat_hour * 60 + heartbeat_minute + 120 >= 1440(= 22시 이상)이면
      우변이 항상 now()보다 미래가 되어 **등호가 영원히 성립하지 않는다** — 해당 대상자는
      미수신 판정이 한 번도 실행되지 않고, 조용히 실패하므로 로그에도 남지 않는다.
      (21:59 → 23:59로 하루 안에 머무는 것이 마지막 유효 케이스.)
      22시 이상을 지원하려면 발화 시각과 함께 마지막 줄의 판정 창(last_seen < 로컬 자정)까지
      같은 "예약 슬롯 기준"으로 옮겨야 한다. 발화 시각만 다음 날로 미루면 전날 정상 전송한
      사용자가 매일 거짓 미수신으로 잡힌다.

2. 대상자 본인 안부유도 푸시 (Android 한정 — 구독·보호자 유무와 무관):
   - row.platform == 'android' 이고 fcm_token이 있으면 push_subject_safety_net(fcm_token, locale)
     발송 (data.type = 'subject_safety_net', i18n push_subject_safety_net_title/body).
   - 아래 보호자 게이팅(3단계)보다 **먼저** 실행해, 보호자가 없거나 전원 구독 만료여도
     대상자에겐 "앱을 열어 안부를 보내달라"는 푸시가 전달되게 한다.
   - 미수신일마다 1회 발화 → 무시 시 매일 반복(클라의 버그 있던 Android 일일 로컬 안전망
     알림을 대체. iOS 대상자는 클라 정시 로컬알림 gs_deadman이 PRIMARY라 서버 푸시 제외).
   - ⚠️ **이 푸시가 "LAST-RESORT"가 아니라 그날의 유일한 전송 트리거가 되는 기기 상태가
     있다** — `RUN_ANY_IN_BACKGROUND: ignore`(§6.0.1). 그리고 이 tick이 보호자 경고를 만드는
     바로 그 tick이라, 그 상태에선 안부 도착 **7초 전**에 미수신 판정이 먼저 난다. 그래서
     1시간 앞서 같은 알림을 보내는 §6.0.1을 따로 뒀다.
   - 클라는 탭 시 safety_home으로 이동 후 미전송 heartbeat 자동 재전송(자세히는 FrontEnd §2.5.1).

3. 보호자 구독 확인:
   a. 보호자 구독 만료 → 보호자 알림 미발송 (heartbeat는 계속 수신, 대상자 푸시는 위에서 이미 발송)
   b. 보호자 구독 활성 → 등급 판정 진행

4. 등급 판정 (누적 미수신 횟수 기반):
   a. battery_level < 20%
      → **첫 미수신일만** 정보 등급 '배터리 방전 추정'(소리 없음) 발송 후 종료
      → **둘째 날부터는 b~e 사다리**(주의 → 경고 → 긴급)로 오른다. 첫날 여부는 마지막 안부가
        어제인지로 본다. 일수(days_inactive, 긴급 본문의 "N일간")는 방전을 알린 첫날도 센다
      → ⚠️ 정보 등급에서 끝내는 예전 동작으로 되돌리지 말 것(2026-12-14) — 배터리가 부족한 채 안부가
        끊기면 며칠이 지나도 보호자에게 경고가 가지 않았다(배터리 부족 heartbeat가 정보 경고를 이미
        만들어 둔 경우엔 방전 알림조차 안 갔다)
      → ⚠️ battery_level이 NULL이면 이 분기를 **건너뛴다** — 모름은 0%가 아니다. `or 0`으로 읽으면
        실제로 안부가 끊긴 날 '배터리 방전 추정 (0%)'만 나가고 사다리가 멈춘다(§4.6, 2026-10-10 수정)
      → heartbeat 수신 시 자동 해소

   b. 활성 경고 없음 (1회 미수신)
      → 주의 등급: "오늘 안부 확인이 없습니다" (1회 발송)

   c. caution 활성 (2회 미수신)
      → 경고 등급: "안부 확인이 없습니다. 통신 불가 상태일 수 있습니다"

   d. warning 활성 (3회 이상 미수신)
      → 긴급 등급: "즉시 확인이 필요합니다"

   e. urgent 활성 (긴급 지속)
      → 긴급 반복: days_inactive 증가, **매일 Push 발송 — 횟수 제한 없음**(2026-12-14, 예전엔 5회까지라
        9일째부터 조용히 멈췄다). 멈추는 조건: 안부 재개 / 보호자 확인 완료 / 구독·무료 체험 종료

5. DND(방해금지) 설정 반영:
   - 보호자별 DND 시간대 설정 가능 (기본 OFF)
   - 긴급 등급은 DND 무관하게 항상 발송

6. 경고 반복 정책:
   - 정보 등급(배터리 방전 추정): 첫 미수신일 1회 발송, 다음 날도 미수신이면 주의 등급부터 상향
   - 주의 등급: 1회 발송
   - 경고 등급: 1~2회 다음날 재발송 → 3회 이상 긴급 상향
   - 긴급 등급: 보호자 확인까지 매일 반복 (종료 없음 — 구독·무료 체험이 유효한 동안)

7. 보호자 Push 병렬 발송 (alert_service.send_alert_to_guardians):
   - 경고 등급 판정 후 연결된 보호자 전체에 Push 발송 시 `asyncio.gather + asyncio.to_thread` 패턴
   - FCM `send()`는 동기 블로킹 호출이라 `to_thread`로 풀어 이벤트 루프 차단 회피
   - 각 보호자의 FCM 발송은 독립적이므로 완전 병렬화 가능
   - DB 작업 없이 FCM I/O만 수행하는 함수이므로 커넥션 공유 문제 없음
   - **토큰 무효화 DB 업데이트는 순차 처리** (InvalidRegistration/NotRegistered 에러 수신 시 `fcm_token` NULL — 커넥션 공유 이슈 회피 위해 병렬화 안 함, §6.6 참조)
```


### 6.2 구독 만료 체크 (보호자 기준)
```
실행 주기: 매일 00:00 KST

처리 흐름:
1. SELECT u.id FROM users u
   JOIN subscriptions s ON u.id = s.user_id
   WHERE u.role = 'guardian'
     AND s.plan IN ('free_trial', 'yearly')
     AND s.expires_at < NOW()

2. 조회된 각 보호자:
   a. subscriptions.plan = 'expired'로 변경 (모두 바꾼 **뒤에** b — 같은 날 끝난 두 사람이 서로를 지켜보는 경우)
   b. 알림 — 유료 구독(plan='yearly')이 끝난 사람만, no_receiver.notify_subscription_ended (2026-12-18)
      · 무료 체험이 끝난 날 → 보내지 않음(7일·1일 전에 이미 알렸다, §6.2.1)
      · 유료 구독 → 잃는 것이 있는 사람(no_receiver.LOSES_SOMETHING_SQL: 본인이 지켜보는 대상자가 있거나
        나를 위한 안부 등록 — 잠시 멈춤 포함)에게만 "프리미엄 구독이 만료되었습니다."(type=subscription_expired).
        유료 구독에는 미리 알리는 알림이 없고, 끝나면 보호자 알림(SOS 포함)이 아무 소리 없이 끊기므로 이날 한 번은 알린다
      · 그 밖(안전 코드만 있거나 아무도 지켜보지 않음) → 보내지 않음(안부 보내기는 계속되어 잃는 것이 없다)
   스토어가 알려 온 유료 구독 만료(iap_notification_service)도 같은 함수를 쓴다.

3. 구독 만료 시 동작:
   - 안부는 계속 받아 기록한다(구독과 무관). 받을 사람이 없으면 미전송 안내만 보내지 않는다(§4.6 「받을 사람이 없을 때」)
   - 해당 보호자에게 경고 알림 발송 중단
   - 보호자 대시보드는 정상 접근 가능 (대상자 목록·상태 조회 가능, 상단에 구독 만료 안내 배너 표시)
```

### 6.2.1 무료 체험 끝나기 7일·1일 전 알림 (`job_trial_ending_notice`, 2026-12-18)
```
실행 주기: 매시 정각 50초 (LOCK_TRIAL_NOTICE=10)

대상: plan='free_trial' · 잃는 것이 있는 사람(no_receiver.LOSES_SOMETHING_SQL — 본인이 지켜보는 대상자가 있거나
     나를 위한 안부 등록). 안전 코드만 있는 사람은 받지 않는다(안부 보내기는 구독과 무관하게 계속된다)
     (유료 구독은 받지 않는다 — 자동 갱신되는데 서버가 해지 여부를 저장하지 않아 거짓 안내가 된다)
문구: "무료 체험이 7일 남았습니다. / 내일 끝납니다. 계속 이용하시려면 구독해 주세요." (2026-12-18 승인, 20개 언어)
체험이 끝난 날에는 따로 알리지 않는다(§6.2)
날짜: 사용자 기기 시간대로 (만료 날짜 − 오늘) = 7 → push_trial_ending_7d_body, = 1 → _1d_body
시각: 사용자 시간대 10시~21시에만. 놓치면 그날은 보내지 않는다
중복: subscriptions.notice_7d_for / notice_1d_for 에 보낸 만료 시각을 먼저 적고 보낸다(같은 체험에 한 번)
type: trial_ending (앱은 구독 화면으로 연다). iOS 확장 허용목록에 넣지 않는다(구독 계열)
```


### 6.3 보호자 미연결 대상자 자동 정리
```
실행 주기: 매일 03:00 KST

처리 흐름:
1. SELECT u.id FROM users u
   WHERE u.role = 'subject'
     AND u.created_at < NOW() - INTERVAL '30 days'
     AND NOT EXISTS (
       SELECT 1 FROM guardians g WHERE g.subject_user_id = u.id
     )

2. 조회된 각 대상자:
   a. heartbeat_logs 삭제 (해당 device_id)
   b. alerts 삭제
   c. notification_events 삭제
   d. devices 삭제
   e. users 삭제

3. 별도 알림 없음 (앱은 그대로 남아있음)
   · 이후 대상자가 앱 실행 시 → API 호출 → 401 응답
   · 앱이 모드 선택 화면으로 이동 → 재등록 → 새 고유 코드 발급
   · 무료 체험은 device_id로 판단하므로 기존 기간 유지
```


### 6.4 알림 정리 — 대상자·보호자 모두 자정이 지난 알림 삭제
```
실행 주기: 15분마다(매 :00·:15·:30·:45의 40초) — services/scheduler.py job_cleanup_notifications

컷오프(대상자별) = 대상자 기기와 연결된 모든 보호자 기기의 "오늘 로컬 0시" 중 가장 이른 값
  - 기기가 없거나 timezone이 잘못된 이름이면 Asia/Seoul로 본다

처리 흐름 (왕복 2회, 대상자별 루프 없음):
1. SELECT DISTINCT timezone FROM devices
   → 시간대 이름마다 오늘 0시(UTC)를 Python ZoneInfo로 한 번씩 계산
2. 집합 DELETE 한 번: notification_events의 대상자별로 대상자·보호자 기기 시간대를
   위 표와 붙여 MIN(0시)를 구하고, created_at < 컷오프인 행 삭제
   (dismissed_notifications는 ON DELETE CASCADE로 함께 삭제)
```

⚠️ **대상자 시간대 하나만 보고 지우지 말 것(2026-12-08).** 보호자 알림 목록(§`GET /notifications`)은
**보호자** `X-Timezone-Offset` 기준 "오늘 0시 이후"를 보여 준다. 예전 잡(매일 00:00 KST, 대상자 자정
이전 삭제)은 대상자가 보호자보다 시간이 앞선 지역일 때(대상자 한국·보호자 뉴욕) 뉴욕 오전 10시에 보호자가
**아직 오늘 받은 알림과 긴급·공유 위치를 잃게** 했다. 지금 규칙은 누군가에게 아직 오늘인 알림을 남긴다.

- 보관 기간: **최대 24시간**(+정리 주기 15분, 서머타임 바뀌는 날 25시간). 각자의 '다음 자정'은 누구에게나
  24시간 안에 오고 알림은 그중 가장 늦은 자정에 지워진다(시간대 조합 무작위 대입으로 확인, 12-08).
  예전 매일 00:00 KST 잡은 KST보다 늦은 시간대 대상자의 알림을 최대 약 34시간 남겼다. 처리방침(averic-lab 20개 언어)은
  "대상자와 보호자 모두의 자정이 지나면, 최대 24시간"으로 고지한다 — 규칙을 바꾸면 그 문구도 함께 고친다
- 15분 주기: 인도(+5:30)·네팔(+5:45) 같은 시간대의 자정도 15분 안에 지운다. 지울 게 없으면 로그도 남기지 않는다
- 부하(12-08 실측, 대상자 10만·보호자 15만·알림 30만): 시간대 조회 15ms + DELETE 평소 0.3초.
  0초(미수신·조기 미전송·v2)·15초(iOS 트리거) 잡과 겹치지 않게 40초에 돈다
- 알려진 틈: 정리는 `devices.timezone`(보호자는 `PUT /devices/fcm-token` 때 갱신), 목록은 요청 헤더를 쓴다.
  여행 중이라 저장된 시간대가 옛 값이면 어긋날 수 있다(드묾, 고치지 않음)
- 테스트: tests/test_notification_cleanup_pg.py(실제 Postgres), tests/test_notification_cleanup_cutoff.py


### 6.5 heartbeat_logs 30일 초과 삭제
```
실행 주기: 매일 04:00 KST

처리 흐름:
1. DELETE FROM heartbeat_logs WHERE server_ts < NOW() - INTERVAL '30 days'

※ 30일 이상 지난 heartbeat 로그를 삭제하여 DB 용량 관리
```


### 6.6 보호자 Push 발송 실패 처리
```
실행 주기: Push 발송 시마다

처리 흐름:
1. FCM 발송 시 InvalidRegistration 또는 NotRegistered 에러 수신
2. 해당 보호자 기기의 fcm_token을 NULL 처리
3. 대상자에게 "보호자 연결 끊김" 일반 Push 발송
```


### 6.7 보호자 Push 대상 조회 규칙 (중복 전송 방지)

heartbeat 수신·경고 발송·긴급 도움 요청·대상자 탈퇴 Push 등 **대상자 이벤트 → 연결된 보호자 전원에게 Push**를 보내는 모든 경로는 아래 조회 규칙을 따른다.

**규칙:** `guardians JOIN devices` 쿼리에 반드시 `DISTINCT ON (g.guardian_user_id)` + `ORDER BY g.guardian_user_id, d.updated_at DESC` 를 적용하여, 보호자 1명당 **가장 최근 갱신된 `devices` 1건의 `fcm_token`으로만** Push를 발송한다.

```sql
SELECT DISTINCT ON (g.guardian_user_id)
       g.guardian_user_id, g.alias, d.fcm_token, d.locale
FROM guardians g
JOIN subscriptions s ON s.user_id = g.guardian_user_id
JOIN devices d ON d.user_id = g.guardian_user_id
WHERE g.subject_user_id = $1
  AND s.plan != 'expired'
  AND s.expires_at > NOW()
  AND d.fcm_token IS NOT NULL
  AND d.fcm_token != ''
ORDER BY g.guardian_user_id, d.updated_at DESC;
```

**배경:** `guardians` 테이블에는 `UNIQUE(subject_user_id, guardian_user_id)` 제약이 걸려 있어 보호자-대상자 매핑은 1행으로 유일하나, `devices` 테이블에는 동일 `user_id`에 대해 여러 행이 남아있을 수 있다 (OS/기기 교체, orphan 레코드 등). 단순 JOIN 시 보호자당 N행이 반환되어 **같은 보호자에게 Push가 N회 발송**되는 이슈가 발생하므로 `DISTINCT ON` + `updated_at DESC`로 최신 토큰 1건만 선택한다.

**적용 대상 쿼리 (예시):**
- `services/heartbeat_service.py::_get_active_guardians` — 보호자 조회의 단일 통로. `alert_service` / `scheduler` / `emergency_service`가 모두 이 함수를 재사용한다
- `routers/user.py::delete_me`·`disable_subject` — 대상자 탈퇴 Push (2곳, 자체 쿼리)

⚠️ **이 문서가 "적용됨"이라고 적어둔 것과 코드가 어긋난 전례가 있다** — `delete_me`의 쿼리에 `DISTINCT ON`이 빠진 채로 오래 남아, 기기를 교체한 보호자가 탈퇴 Push를 기기 수만큼 중복 수신하고 죽은 구형 토큰으로도 발송되고 있었다(2026-08-08 수정, 실 DB로 3건→1건 재현·검증). 목록을 믿지 말고 아래로 실제 쿼리를 훑을 것 — `FROM guardians g`에 `devices`를 JOIN해 `fcm_token`을 뽑는데 `DISTINCT ON`이 없으면 중복 발송이다(EXISTS 검사·대상자 목록 조회는 해당 없음):

```bash
grep -rn -A4 "FROM guardians g" services/ routers/ | grep -B1 -A3 "JOIN devices" | grep -L "DISTINCT ON"
# 또는 육안 확인:
grep -rn -B3 -A5 "JOIN devices d ON d.user_id = g.guardian_user_id" services/ routers/
```

⚠️ **`emergency_service`는 `_get_active_guardians`로 보호자를 조회하지만 `_push_to_guardians`는 쓰지 않고 직접 순회**한다(DND 무시 로직이 달라서). 따라서 seam을 바꿀 때 이 경로가 AST 검사에 걸리지 않으므로 **별도로 확인**해야 한다. 아래 grep으로 "람다 밖에서 `push_*`를 직접 부르는 곳"을 함께 훑을 것:

```bash
grep -rnE "push_(caution|warning|urgent|urgent_secondary|resolved|auto_report|manual_report|battery_low|battery_dead|alert_cleared|emergency)\(" services/ routers/ \
  | grep -v "^services/push_service.py" | grep -v "lambda token, locale, alias"
```

**⚠ alias(대상자 별칭)를 seam으로 넘기는 이유 — 합치지 말 것:**

`_push_to_guardians(db, guardians, level, push_fn)`의 `push_fn` 계약은 **`(fcm_token, locale, alias) → coroutine`**이다. `alias`를 호출부 람다의 클로저에 묶으면 안 된다 — 람다는 **대상자 단위로 한 번** 만들어지는데 `alias`는 **보호자마다 다르기** 때문이다(같은 대상자를 A는 "삼촌", B는 "아버지"로 부름). 반드시 `_push_to_guardians`의 보호자 루프 안에서 `g.get("alias")`로 건네야 한다.

계약을 바꾸면 **모든 호출부 람다를 빠짐없이** 함께 고쳐야 한다(현재 13곳). 파이썬이라 누락은 런타임 `TypeError`로만 드러나므로, 배포 전 아래 AST 검사로 확인한다 — 람다 인자가 `(token, locale, alias)`인지 + 내부 `push_*` 호출에 `alias=`가 전달되는지.

```bash
python3 -c "
import ast, pathlib
bad, ok = [], 0
for f in list(pathlib.Path('services').glob('*.py')) + list(pathlib.Path('routers').glob('*.py')):
    for n in ast.walk(ast.parse(f.read_text())):
        if not (isinstance(n, ast.Call) and getattr(n.func, 'attr', getattr(n.func, 'id', None)) == '_push_to_guardians'): continue
        lam = next((a for a in n.args if isinstance(a, ast.Lambda)), None)
        names = [a.arg for a in lam.args.args] if lam else []
        if names[:3] != ['token','locale','alias'] or 'alias' not in [k.arg for k in lam.body.keywords]:
            bad.append(f'{f}:{n.lineno}')
        else: ok += 1
print(f'통과 {ok}건'); [print(' ✗', b) for b in bad]
"
```

**Push 본문 렌더링**: `push_service.decorate_body(body, alias)`가 `"오늘 안부 확인이…" → "삼촌 · 오늘 안부 확인이…"`처럼 **본문 앞에** 덧붙인다. 이 함수는 모든 보호자 알림이 지나는 단일 통로 앞단이므로 **어떤 입력에도 예외를 던지지 않는다** — `alias`가 NULL·빈 문자열·비문자열이면 원본 본문을 그대로 반환한다. 여기서 예외가 나면 경고·긴급 Push 전체가 죽는다.

⚠️ **제목이 아니라 본문인 이유 (실기기 확인, 2026-08-09)**: 접힌 알림에서 제목은 어떤 기기에서도 줄바꿈되지 않고, 샤오미(MIUI/HyperOS)는 제목과 본문을 **한 줄에 이어붙여** 표시해 긴 제목(`✅ 오늘 안부 확인 완료`) 뒤의 별칭이 먼저 잘린다. 펼친 알림에서 여러 줄로 늘어나는 건 본문뿐이라 본문 앞에 둬야 20자가 온전히 읽힌다. **제목·본문 양쪽에 넣지 말 것** — 한 줄에 별칭이 두 번 나온다.

⚠️ **별칭은 문장 *바깥*에 구분자로만 붙인다** — 문장 안에 끼워 넣으면(`"삼촌의 안부 확인이…"`) 한국어 주격조사 이/가, 러시아어·폴란드어 격변화, 터키어 소유격 모음조화, 아랍어 정관사가 걸리는데 별칭은 자유 입력이라 규칙을 세울 수 없다. 구분자를 ` · `로 고정한 것도 같은 이유(쉼표·콜론은 로케일별 조판 규칙이 있음). 덕분에 20개 언어 문구는 무수정이다.

⚠️ **`notification_events` 저장 경로에는 별칭을 넣지 않는다** — 대상자당 1행을 모든 보호자가 공유하는데 별칭은 보호자마다 다르다. 부착은 보호자별 `push_*` 함수 안에서만 일어난다.

**alias 미적용 대상(의도)**: `push_subject_safety_net`(대상자 본인에게 감), `push_subscription_expired`·`push_subscription_grace_period`(특정 대상자와 무관). 대칭성을 이유로 붙이지 말 것.

**본문이 고정 문구가 아닌 두 경우** — 별칭 프리픽스는 **치환 후** 붙으므로 두 경우 모두 `별칭 · 원문` 형태가 된다:
- `push_auto_report`: 걸음수가 있으면(`steps > 0`) 본문이 `noti_steps_body`("오늘 N보를 걸으셨습니다")로 대체된다. 가드·폴백·`notification_events` 미변경 규칙은 §4.6 참조. 번역은 `noti_steps_body`가 이미 20개 로케일에 있어 신규 문구가 없다
- `push_emergency`: 대상자가 남긴 메시지가 있으면 본문이 그 원문으로 치환된다(방식 A)

신규로 보호자 전원에게 Push를 보내는 쿼리를 추가할 때도 동일 규칙을 적용한다.


---


### 6.8 나를 위한 안부 — 날짜 세기와 매일 묻는 알림 (매 1분, 30초)
> `services/self_care_daily.py` / 락 `LOCK_SELF_CARE=9` / `SELF_CARE_ENABLED`가 켜져 있을 때만 등록된다

- **판정:** 예약시각 +2시간이 지났는데 `self_care.last_proof_at`이 기기 현지 오늘이 아니면 `missed_days`를 하루 더한다. 안부가 안 온 날과 흔적 없는 안부만 온 날을 함께 센다. 배터리는 보지 않는다.
- **하루 한 번:** 센 날짜는 `last_counted_date`, 알림을 보낸 날짜는 `push_day`. FCM이 받지 않으면 센 뒤 30분 동안 알림만 다시 보낸다.
- **세지 않는 사람:** 멈춤, 내 체험·구독 끝남, 대상자 기능 꺼짐. **세지 않는 날:** 예약시각 ~ +2시간 사이에 서버가 30분 넘게 멈췄던 날, 자정까지 판정하지 못한 날.
- **알림:** type `self_care_check`. Android는 v2(태그 `anbu_safety_net`), iPhone은 `apns-collapse-id=anbu_self_care`. 문구 순서는 `pick_message`, 원문은 앱 저장소 `.ref/나를-위한-안부-화면과-문구.md` §1. 이 알림이 가는 사람에게는 §6.1의 +2시간 Android 안내를 보내지 않는다(+60분 안내와 보호자 경고는 그대로).
- **연락할 시각:** N일째에 `contact_due_at` = 다음 날 현지 09:00. 연락받을 분이 없거나 모두 거절했으면 정하지 않고, 알림에서도 연락을 예고하지 않는다.
- **확인되면:** `missed_days` 0, `contact_due_at` 비움. 늦게 온 지난 기록은 그 날짜까지만 확인된 것으로 보고 그 뒤에 센 날은 남긴다.
- ⚠️ **등록한 사람이 생긴 뒤에는 `SELF_CARE_ENABLED`를 끄지 말 것.** 꺼진 동안 온 안부는 본인 확인으로 남지 않아, 다시 켜면 멀쩡한 사람의 날짜가 늘 수 있다. 급히 멈출 때는 전체 정지(`POST /api/v1/admin/self-care/stop?on=true`, §6.10)를 쓴다.

### 6.9 나를 위한 안부 — 본인·연락 메일과 확인 페이지
> `services/self_care_outbox.py`(대기열) · `self_care_mail.py`(제목·본문) · `self_care_links.py`(링크) · `routers/self_care_page.py`(페이지). 문구 원문은 앱 저장소 `.ref/나를-위한-안부-최종보고.md` §3

| 메일 | 받는 사람 | 언제 |
|---|---|---|
| `self` | 본인 | 하루를 센 순간. N≥7이면 N-6일째부터 매일, N<7이면 N일째만. N일이 지난 뒤 예정이 다시 잡히면(모두 실패, 전체 정지 해제) 그날도 한 번. 다음 날 09:00까지 못 보내면 버린다 |
| `contact` | 거절하지 않은 연락받을 분 모두 | `contact_due_at`이 지난 뒤 한 번 |
| `message` | 거절하지 않은 연락받을 분 모두 | 본인이 [저장된 메시지 보내기]를 누른 때. 첫 통은 요청 안에서, 나머지는 1분 안에. 본인이 확인되거나 연락 멈춤·전체 정지 중이어도 취소하지 않는다 |
| `test` | 본인 | 본인이 [내 이메일로 시험 메일 받기]를 누른 때, 요청 안에서. `contact`와 같은 내용에 제목 표시와 첫 줄만 더한다. ⚠️ 거절은 링크 없이 글자만 둔다(본인이 누르면 연락받을 분이 거절된다) |
| `sos` | 거절하지 않은 연락받을 분 모두 | 긴급 요청에서 연락받을 분을 고른 때, 보호자 푸시 뒤에(첫 통은 요청 안에서, 길어야 16초). 남긴 말·지금 위치·저장된 글. 남긴 말에 인터넷 주소가 있으면 메일에서만 뺀다. `message`처럼 취소하지 않고 대기열에서 가장 먼저 나간다. **첫 통이 실패하면 `sent_contact=false`로 답하되 다시 보낸다** — 두 번 가는 것보다 가지 않는 것이 나쁘다. 어느 분께든 누른 지 1시간이 지나면 보내지 않는다. 24시간에 5번 |

⚠️ **연락한 뒤 본인이 확인돼도 연락받을 분께 다시 보내지 않는다**(그만두기·탈퇴 포함, 2026-12-17 결정). 본인에게 직접 소식을 전하라고 안내하지도 않는다.

- **대기열은 `self_care_messages`다.** 요청이나 안부 수신은 줄을 넣기만 하고, 업체에 보내는 일은 §6.8의 매분 작업이 한다. 내용(`payload_enc`)은 암호문이고 보내면 지운다.
- **보내기 직전에 다시 확인한다.** 기다리는 사이에 본인이 확인됐거나 멈췄거나 구독이 끝났으면 `canceled`.
- **다시 보내기:** 같은 `dedupe_key`와 **글자까지 같은 내용**으로(다르면 업체가 409로 거절한다) 1·2·5·10·20·30분 간격, 23시간까지(업체가 중복을 막아 주는 시간이 24시간). 422는 바로 포기한다. 429(한도)면 그 분에는 더 보내지 않는다. 3번째 실패와 포기는 Discord로 알린다.
- **연락 상태:** `contact_due_at`(예정) → `contact_queued_at`(대기열) → `contact_sent_at`(한 통이라도 나감) → `contact_pushed_at`("연락을 드렸어요" 알림). 한 통도 나가지 못했거나 예정 시각이 12시간 넘게 지났으면 예정을 비우고, 다음 날짜 세기가 그다음 날 09:00으로 다시 잡는다.
- **그만두기·탈퇴:** 보내지 않은 메일의 내용을 지우고 취소한다.
- **링크 `/c/<토큰>`:** 로그인 없음. `GET`은 화면만, `POST`가 처리한다. DB에는 해시만 두고 접속 로그에서는 토큰을 가린다. 본인 확인 30일, 거절 1년. 기한이 지났거나 없는 토큰은 410이고, 누구의 링크인지 모르므로 `Accept-Language`로 언어를 고른다. 거절 페이지의 이름은 저장된 닉네임이라, 본인이 그만둔 뒤에는 이름 줄 없이 버튼만 보인다.
- **하루 메일 수 알림:** UTC 0시(한국 09:00, Resend의 하루)부터 나간 메일이 `MAIL_DAILY_ALERT`(기본 70)통을 넘으면 Discord로 하루 한 번 알린다(`self_care_guard.check_daily_mail`). 막지는 않는다. 유료로 바꾼 뒤에는 값을 올리거나 0으로 끈다.
- **환경변수 `PUBLIC_BASE_URL`**(메일에 적을 이 서버의 주소)이 없으면 링크가 든 메일을 만들지 않고 실패한다(Discord). `MAIL_BACKEND`와 같은 방식이다.

### 6.10 나를 위한 안부 — 대량 발송 차단과 정지 스위치
> `services/self_care_guard.py` · `routers/admin_self_care.py` · 상태는 표 `self_care_control`(항상 한 줄)

| | 연락 멈춤 | 전체 정지 |
|---|---|---|
| 거는 사람 | 기준을 넘으면 저절로, 또는 관리자 | 관리자 |
| 막는 것 | 연락 메일만 | 매분 작업이 보내는 푸시와 메일 전부 |
| 계속되는 것 | 날짜 세기, 묻는 알림, 본인 메일, 본인 확인 | 날짜 세기, 본인 확인, 본인이 눌러서 나가는 메일(인증번호, 저장된 메시지, 도움 요청, 시험 메일). 기존 +2시간 미전송 알림은 셀프케어 알림 대신 다시 나간다 |
| 푸는 사람 | 관리자만 | 관리자만 |

- **저절로 거는 기준(둘 중 하나):** ① 최근 24시간에 1일째가 된 사람이 **5명 이상이고 어제까지 확인되던 사람의 30% 이상**(오래 끊긴 사람은 양쪽에서 뺀다) ② 연락 예정인 사람과 최근 24시간에 연락한 사람의 합이 **5명과 연락처 등록자의 2% 중 큰 값을 넘음**. 날짜를 센 직후에 보므로 다음 날 09:00보다 먼저 걸린다.
- **걸리면:** 대기 중이던 연락 메일은 취소하고 새로 만들지 않는다. 예정은 남기되 12시간이 지나면 비우고 다음 날짜 세기가 다시 잡는다(§6.9). Discord에 바로 한 번, 연락 시각이 지난 사람이 있으면 1시간마다 알린다. 기준을 확인하는 쿼리가 실패하면 그 분에는 보내지 않는다.
- ⚠️ **걸려 있는 동안에는 정말 연락이 필요한 사람의 연락도 늦어진다.** 장애였다면 고친 뒤 안부가 다시 들어와 `to_contact`가 줄어든 것을 보고 푼다. 장애가 아니면 바로 푼다.
- **연락 멈춤을 풀면** 남은 예정이 1분 안에(시각이 지났으면) 나가고, 24시간 동안은 저절로 걸리지 않는다. 그 사이에 나간 사람은 다음 판정에서 세지 않는다.
- **전체 정지를 풀면** 멈춘 사이에 마지막 날이 된 사람의 예정은 비운다. "내일 연락드립니다"를 받지 못했으므로 다음 저녁에 푸시와 본인 메일로 예고하고 그다음 날 09:00에 연락한다.

| 관리자 API(`X-Admin-Key`) | 내용 |
|---|---|
| `GET /api/v1/admin/self-care` | 멈춤 상태와 사람 수(`newly_lost`·`until_yesterday`·`to_contact`·`overdue`·`contacted_today`·`contact_limit`). 누구인지는 주지 않는다 |
| `POST /api/v1/admin/self-care/contact-hold?on=true\|false` | 연락 멈춤 걸기·풀기 |
| `POST /api/v1/admin/self-care/stop?on=true\|false` | 전체 정지 걸기·풀기 |

---

## 7. 인증


### 7.1 device_token 기반 인증
- 사용자 등록 시 서버에서 `device_token` 발급 (`secrets.token_urlsafe(32)` 기반)
- **만료 없음**: 한 번 발급하면 영구적으로 유효
- 이후 모든 API 호출에 `Authorization: Bearer <device_token>` 사용
- 구독 상태는 서버가 판단하여 heartbeat 응답에 포함

### 7.2 무료 체험 중복 방지 (보호자 기준)
- **보호자 device_id**로 판단 (대상자는 구독 없음)
- 동일 device_id + 보호자 앱 재설치 → 기존 무료 체험 기간 유지 (device_id로 식별)
- 다른 device_id → 새 무료 체험 허용 (기기 변경)
- iOS 추가 대응: Apple 구독 시스템이 자체적으로 "이 Apple ID는 이미 무료 체험을 사용했음"을 관리

### 7.3 앱 재설치 시 동작
**대상자 앱 재설치:**
- 재등록 시 서버가 device_id로 기존 계정 조회 → 기존 계정 자동 복원
- 기존 invite_code 유지, device_token만 재발급
- 보호자 연결 유지 → 재연결 불필요
- 결제 관련 동작 없음 (대상자는 무료)

**보호자 앱 재설치:**
- 재등록 시 서버가 device_id로 기존 계정 조회 → 기존 계정 자동 복원
- 기존 구독·대상자 연결 유지, device_token만 재발급
- 대상자 재연결 불필요 (로컬 별칭만 재설정 필요)

**device_id 영속성 보장 (클라이언트):**
- Android: SSAID(`Settings.Secure.ANDROID_ID`)는 공장 초기화 전까지 유지되므로 자연스럽게 동일 값 전달
- iOS: `identifierForVendor`는 vendor 앱 전부 삭제 후 재설치 시 값이 변경되므로, 클라이언트가 최초 발급 시 Keychain(`accessibility=unlocked_this_device`)에 백업 → 재설치 시 Keychain 우선 조회로 동일 device_id 복원
- 서버는 플랫폼과 무관하게 동일 device_id를 수신하므로 위 복원 로직(기존 계정 자동 복원)이 그대로 유효
- iOS Keychain 백업은 계정 복원 전용이며 iCloud 동기화 차단 → fingerprinting 정책과 무관
- ⚠️ **이 가정이 실제로 깨졌던 사고 (2026-07-04)**: 클라이언트가 한동안 Android SSAID 대신 `device_info_plus`의 `AndroidDeviceInfo.id`(=`Build.ID`, 펌웨어 빌드 식별자)를 device_id로 잘못 사용 — 같은 기종·같은 빌드의 서로 다른 물리 기기가 동일 device_id를 서버로 보내면서, 아래 "기존 기기 재가입" 분기가 두 사람의 계정을 하나로 병합하고 원래 소유자의 device_token을 덮어써 401로 잠그는 사고로 이어짐. 클라이언트 수정 완료(`kr.co.anbucheck` PRD-FrontEnd.md §3.4 참조, 네이티브 채널로 진짜 SSAID 조회). **다만 서버 쪽 근본 메커니즘("device_id 일치만으로 기존 계정을 통째로 넘겨주고 device_token을 덮어씀")은 그대로 남아있다** — device_id 위조/우연한 충돌 시 계정 탈취로 이어질 수 있는 구조적 위험이므로, 클라이언트 수정과 별개로 향후 검토 대상


---


## 8. 보안


### 8.1 통신
- HTTPS 필수 (TLS 1.2+)
- heartbeat payload 최소화 (걸음수 + suspicious 플래그 포함, 민감 정보 없음)


### 8.2 데이터
- **개인정보 최소 저장**: 이름, 전화번호, 사용 앱 목록 일절 저장하지 않음. 위치정보는 정기 heartbeat에서 미수집이며, 대상자가 긴급 도움 요청 버튼을 누른 경우에만 사용자 동의 하에 `notification_events` 테이블에 1회 저장되고 대상자 기기 타임존 자정 스케줄러가 일괄 삭제
- 수집 데이터: device_id, 걸음수(steps_delta), suspicious 플래그, 배터리 잔량, 앱 버전, 긴급 요청 시 lat/lng/accuracy — 최소 수준
- DB 유출 시에도 개인 식별 불가 (invite_code, device_id만 존재)


### 8.3 고유 코드 보안
- invite_code는 7자리 영숫자 (36^7 = 약 783억 조합)
- 무작위 대입 방지: API 요청 제한 (rate limiting) 적용
  - `/api/v1/subjects/link` 엔드포인트: 분당 5회 제한
  - 연속 실패 시 일시 차단


### 8.4 결제
- 인앱 결제는 보호자만 수행 (대상자 앱에는 결제 기능 없음)
- 인앱 결제 영수증은 서버에서 Apple/Google 서버와 직접 검증
- 영수증 원본은 DB에 보관 (분쟁 대비)
- 대상자 사망 시 보호자가 본인 계정에서 직접 구독 취소 가능


---


## 9. 알림 다국어(i18n) 설계


### 9.1 개요

서버는 20개 언어로 Push 알림 메시지를 발송하며, `notification_events`에 `message_key`/`message_params`를 저장하여 클라이언트가 로컬 언어로 재렌더링할 수 있도록 한다.

**지원 언어 (20개):**
ko_KR, en_US, ja_JP, zh_CN, zh_TW, de_DE, fr_FR, es_ES, it_IT, nl_NL, pt_BR, ru_RU, ar_SA, tr_TR, pl_PL, vi_VN, th_TH, sv_SE, hi_IN, id_ID

⚠️ **발음 부호(diacritic)를 제거하지 말 것.** 과거 라틴 문자권 문자열이 ASCII로 치환돼 있었는데, 관례가 아니라 손상이었다(같은 로케일 안에서 부호가 있는 문자열과 없는 문자열이 뒤섞여 있었고, 스웨덴어는 `ö→oe`와 `ö→o`를 혼용했다). 단순 미관 문제가 아니라 **문장이 깨진다**:

| 언어 | 손상 | 결과 |
|---|---|---|
| 이탈리아어 | `è`(이다) → `e`(그리고) | 문장에서 동사가 사라짐 — `La batteria e inferiore al 20%` |
| 프랑스어 | `à`(~에) → `a`(가지다) | 전치사가 동사가 됨 |
| 스페인어·포르투갈어 | `está`(이다) → `esta`(이것) | 동사가 지시대명사가 됨 |
| 베트남어 | 성조 부호 전체 | 성조가 의미를 결정하는 언어라 판독성 급락 |

UTF-8로 정상 저장·전송되므로 인코딩 제약도 없다. 2026-08-10에 전 로케일 복원 완료(커밋 `66c3d09`).

**용어 일관성**: 한 로케일 안에서 같은 개념에 여러 어휘를 쓰지 말 것. 중국어가 `安否`·`健康确认`·`问安`·`安全确认` 네 가지를 혼용하고 있었고(`安否`는 《예기》 출전 문언체라 현대 중국어에 부적합), `平安`으로 통일했다. 독일어는 `Wohlstand`(부유함·번영)가 `Wohlbefinden`(안녕) 자리에 8곳 들어가 있었다.


### 9.2 기기 locale 저장

클라이언트가 기기 등록(`POST /api/v1/users`) 및 FCM 토큰 갱신(`PUT /api/v1/devices/fcm-token`) 시 `locale` 필드를 전달한다. 서버는 `devices.locale` 컬럼에 저장한다.

```sql
-- devices 테이블 locale 컬럼
locale TEXT NOT NULL DEFAULT 'ko_KR'
```

- 기본값: `ko_KR` (미전달 시)
- 형식: `{languageCode}_{countryCode}` (예: `en_US`, `ja_JP`)


### 9.3 서버 Push 메시지 다국어 발송

`i18n/messages.py`에 20개 언어별 메시지 딕셔너리를 관리한다.

```python
# i18n/messages.py
MESSAGES: dict[str, dict[str, str]] = {
    "ko_KR": {
        "push_battery_low_title": "🔋 폰 배터리 부족",
        "push_caution_title": "⚠ 주의",
        "push_warning_title": "⚠ 경고",
        "push_urgent_title": "🚨 긴급",
        "push_auto_report_title": "✅ 오늘 안부 확인 완료",
        ...
    },
    "en_US": {
        "push_battery_low_title": "🔋 Low Battery",
        ...
    },
    # ... 20개 언어
}

def get_message(locale: str, key: str, **kwargs) -> str:
    """locale별 메시지 반환. 미지원 locale → en_US fallback."""
    msgs = MESSAGES.get(locale, MESSAGES["en_US"])
    template = msgs.get(key, MESSAGES["en_US"].get(key, key))
    return template.format(**kwargs) if kwargs else template
```

**Push 발송 흐름:**
```
heartbeat 수신 / 미수신 판정
    ↓
보호자 목록 조회 (guardians + devices JOIN → fcm_token, locale 획득)
    ↓
각 보호자의 locale로 get_message() 호출 → 번역된 title/body 생성
    ↓
FCM Push 발송 (보호자별 locale 독립)
```

- 모든 push_service 함수는 `locale: str = "ko_KR"` 파라미터를 수신
- 탈퇴 Push, 구독 만료 Push 등도 동일하게 locale 적용


### 9.4 notification_events 다국어 저장

`notification_events` 테이블에 `message_key`와 `message_params`를 추가 저장한다.
`title`/`body` 컬럼은 ko_KR 기본값으로 저장하며, 클라이언트가 `message_key`로 로컬 번역을 렌더링할 수 있다.

```sql
-- notification_events 테이블 추가 컬럼
message_key    TEXT,          -- 클라이언트 번역 키 (예: 'auto_report', 'urgent')
message_params TEXT,          -- JSON 파라미터 (예: '{"days": 3}')
```

**message_key 목록:**

| message_key | alert_level | 설명 | params |
|---|---|---|---|
| `auto_report` | info | 자동 안부 확인 완료 | - |
| `manual_report` | info | 수동 안부 확인 | - |
| `battery_low` | info | 배터리 20% 미만 | - |
| `battery_dead` | info | 배터리 방전 추정 | `{"battery_level": 15}` |
| `caution_suspicious` | caution | 활동 기록 없음 (suspicious=true 1회) | - |
| `caution_missing` | caution | 안부 미수신 1회 (scheduler) | - |
| `warning` | warning | 연속 미수신 2회 (scheduler) | - |
| `warning_suspicious` | warning | 활동 기록 연속 없음 (suspicious=true 2회) | - |
| `urgent` | urgent | 긴급 미수신 3회+ (scheduler) | `{"days": 3}` |
| `urgent_suspicious` | urgent | 활동 기록 연속 없음 (suspicious=true 3회+) | `{"days": 3}` |
| `steps` | health | 걸음수 활동 정보 ("오늘 N보를 걸으셨습니다") | `{"steps": "342"}` |
| `emergency` | urgent | 긴급 도움 요청 (대상자 직접) | - |
| `cleared_by_guardian` | info | 보호자 수동 경고 클리어 (다른 보호자에게 발송) | - |

**API 응답 (GET /api/v1/notifications):**
```json
{
  "notifications": [
    {
      "id": 1,
      "subject_user_id": 1,
      "invite_code": "K7M-4PXR",
      "alert_level": "info",
      "title": "✅ 오늘 안부 확인 완료",
      "body": "보호 대상자가 오늘 예정시각에 알림을 보냈습니다.",
      "message_key": "auto_report",
      "message_params": null,
      "created_at": "2026-04-06T09:32:00+00:00"
    }
  ]
}
```


### 9.5 프로젝트 구조

```
server/
├── i18n/
│   ├── __init__.py
│   └── messages.py              # 20개 언어 Push 메시지 딕셔너리 + get_message()
├── ...
```


---


## 10. Python 핵심 패키지

| 패키지 | 용도 |
|--------|------|
| `fastapi` | 웹 프레임워크 (API 자동 문서화, Swagger UI) |
| `uvicorn` | ASGI 서버 (FastAPI 실행) |
| `asyncpg` | PostgreSQL 비동기 드라이버 |
| `apscheduler` | 스케줄러 (Silent Push, 경고 체크, 구독 만료) |
| `firebase-admin` | FCM/APNs Push 발송 (Silent Push + 일반 Push) |
| `pydantic` | 요청/응답 데이터 검증 (FastAPI 내장) |
| `python-dotenv` | 환경변수 로드 (.env 파일) |

**requirements.txt:**
```
fastapi==0.115.*
uvicorn==0.34.*
asyncpg==0.30.*
apscheduler==3.11.*
firebase-admin==6.6.*
python-dotenv==1.1.*
```


---


## 11. 배포 및 인프라


### 10.1 인프라 구성

| 구성요소 | 서비스 | 비고 |
|----------|--------|------|
| **Python 서버 + PostgreSQL** | Railway | Git push 자동 배포, HTTPS 자동, PostgreSQL 플러그인 포함 월 $5~10 |
| **Push** | FCM (Firebase Cloud Messaging) | Silent Push + 일반 Push, 무제한 무료 |


### 10.2 서버 배포 (Railway)

**배포 과정:**
```
1. GitHub에 서버 코드 push
2. railway.app 가입 → GitHub 연동
3. New Project → Deploy from GitHub Repo 선택
4. 환경변수 설정 (FIREBASE_CREDENTIALS 등)
5. 자동 빌드 + 배포 + HTTPS 설정
6. 이후 Git push 할 때마다 자동 재배포
```

- **HTTPS**: Railway가 자동 제공 (인증서 설정 불필요)
- **커스텀 도메인**: Railway 대시보드에서 `anbucheck.co.kr` 연결 가능
- **로그 확인**: Railway 웹 대시보드에서 실시간 확인
- **환경변수**: Railway 대시보드에서 설정 (코드에 비밀 정보 포함하지 않음)
  - `FIREBASE_CREDENTIALS`: FCM 인증 키 JSON
  - `ADMIN_SECRET_KEY`: Admin API 인증 키 (Postman에서 앱 버전 설정 시 사용)
  - `DISCORD_WEBHOOK_URL`: 에러 알림 Discord 웹훅 URL (§10.5 운영 모니터링). 미설정 시 알림 기능 자동 비활성(no-op)이라 로컬/테스트에 안전
  - 나를 위한 안부(§4.7.2): `SELF_CARE_ENABLED`(기본 꺼짐 → 404), `SELF_CARE_ENC_KEY`(없으면 켜지지 않음. ⚠️ **잃으면 등록된 내용을 되살릴 수 없다** — 따로 보관), `MAIL_BACKEND=resend`(없으면 메일이 나가지 않고 503), `RESEND_API_KEY`, `MAIL_FROM`(선택), `PUBLIC_BASE_URL`(§6.9), `MAIL_DAILY_ALERT`(선택, 기본 70)

**Dockerfile (Railway 배포 설정):**
```dockerfile
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
CMD ["python", "main.py"]
```

- `main.py`에서 `PORT` 환경변수를 읽어 uvicorn 직접 실행


### 10.3 데이터베이스 (PostgreSQL)
- **서비스**: Railway PostgreSQL 플러그인
- **드라이버**: asyncpg (비동기)
- **연결**: 환경변수 `DATABASE_URL` (Railway가 자동 주입)
- **영구 보존**: Railway PostgreSQL은 배포 시 데이터 유지 (Volume 불필요)
- **백업**: Railway 대시보드에서 수동 백업 가능
- **용량 관리**: `heartbeat_logs` 테이블 30일 보관 후 자동 삭제 (스케줄러)


### 10.4 비용 요약

| 항목 | 월 비용 |
|------|---------|
| Python 서버 + PostgreSQL (Railway) | **$5~10** (PostgreSQL 플러그인 포함) |
| FCM | **무료** |
| 도메인 | 연 11,000원 (~$8) |
| **합계** | **약 $2~6/월** |

**손익분기점:** 구독자 **7명**이면 서버 비용 충당 ($9.99 × 7 × 85% ÷ 12 = $4.95/월)


### 10.5 운영 모니터링 (Discord 에러 알림)

**목적:** 실서버에서 예외가 발생하면 **즉시 Discord로 실시간 경보**를 보내 조용한 실패를 막는다. 특히 ① **APScheduler 잡**(매 분 도는 미수신 체크 등)이 예외로 죽으면 보호자 경고가 통째로 멈추는데도 로그만 남고 아무도 모르던 문제, ② Railway가 재배포 시 로그를 휘발시켜 사후 추적이 어려운 문제를 함께 완화한다.

**구현:** `services/notify.py` (신규). **새 외부 의존성 없이** 표준 라이브러리(`urllib`)로 Discord 웹훅에 POST한다.

| 원칙 | 내용 |
|------|------|
| 비활성 안전 | `DISCORD_WEBHOOK_URL` 미설정 시 완전 no-op — 로컬/테스트 영향 없음 |
| 본 기능 보호 | 알림 전송 실패는 삼킨다(절대 예외를 밖으로 던지지 않음) — 알림이 본 로직을 깨면 안 됨 |
| 도배 방지 | 같은 컨텍스트는 인메모리 throttle로 **5분 1회**만 전송 (매 분 실패하는 잡 대응) |
| Discord 403 회피 | 기본 `Python-urllib` User-Agent가 403 차단되므로 명시 User-Agent 헤더 전송 |

**포착 지점 (3곳):**

1. **스케줄러 잡 오류** — `setup_scheduler()`에 `EVENT_JOB_ERROR` 리스너 1개를 달아 7개 잡 전부를 단일 포착한다. 리스너가 이벤트 루프 스레드에서 호출된다는 보장이 없어 동기 전송 진입점(`notify_error_sync`)을 쓰고, 스택은 예외 객체의 `__traceback__`(리스너까지 살아오지 않을 수 있음) 대신 APScheduler가 주는 사전 포맷 문자열 `event.traceback`을 쓴다.
2. **API 미처리 예외(500)** — `main.py`의 전역 `@app.exception_handler(Exception)`. `HTTPException`(401/404 등 의도된 4xx)·422 검증 오류는 FastAPI가 별도 처리하므로 여기로 오지 않는다(진짜 서버 오류만 포착). 비동기 컨텍스트라 전송은 `asyncio.to_thread`로 떼어 이벤트 루프를 막지 않는다.

3. **DB 장애 — "응답 없음 1건 + 복구 1건"** (2026-11-20 추가, `services/db_outage.py`). 스케줄러 잡이 매분 가장 먼저 보내는 `pg_try_advisory_lock`을 DB 상태 점검으로 쓴다.
   - 락 단계(커넥션 획득 + 락 쿼리)에 `SCHED_LOCK_TIMEOUT`(기본 10초) 상한을 두고, 넘으면 `DbUnreachableError`로 그 tick을 끝낸다. 이 오류는 잡 오류(1번)로 올리지 않는다.
   - 첫 실패에 `🔴 DB 응답 없음 — 첫 감지 시각`을 1건 보내고, 30분 넘게 이어지면 30분마다 "지속" 1건을 더 보낸다. 장애 중에는 "tick 누락" 알림을 생략한다.
   - 락 쿼리가 다시 정상 왕복하면 `🟢 DB 응답 복구 — 첫 감지 ~ 복구 시각 (지속 시간, 실패 횟수)`을 1건 보낸다.
   - ⚠️ 락 쿼리가 실패한 커넥션은 반납 전에 **`terminate()`로 끊는다(되돌리지 말 것).** asyncpg는 타임아웃된 쿼리의 취소가 끝날 때까지 `pool.release`가 제한 없이 기다리고, 그 취소도 같은 DB에 접속해야 끝난다. 그날 Railway 내부망이 3분 40초 끊겼을 때 60초 타임아웃이 3분 40초 뒤에야 올라왔고, 그 사이 tick 3개가 "겹침"으로 버려져 Discord 알림이 6건 왔다.
   - 한계: 잡 **본문** 도중에 DB가 끊기는 경우는 여전히 `DB_COMMAND_TIMEOUT`(60초)과 반납 대기를 거친다. 지속 시간은 감지 기준이라 실제 시작보다 락 타임아웃만큼 늦게 찍힌다. 상태는 프로세스 메모리라 장애 중 재시작되면 시작 알림이 1건 더 간다.

**알림에 담기는 정보:** 예외 타입+메시지 · 발생 위치(잡 ID 또는 `METHOD /path`) · 스택트레이스 · **에러 직전 로그 N줄**.
- "에러 직전 로그"는 루트 로거에 부착한 고정 크기 deque 링버퍼(`_RingBufferHandler`, 기본 50줄)에서 가져온다. `emit`은 포맷된 한 줄을 deque에 append할 뿐이라 **O(1)·고정 메모리**이고, **네트워크 전송은 에러 순간에만** 일어난다 — 외부 로그 저장소(예: Axiom)로 모든 로그를 상시 전송하는 방식과 달리 **평소 자원 부담이 사실상 0**이다. 그 대신 보관 범위는 "에러 직전 맥락"으로 한정되며 장기 추세·검색은 제공하지 않는다(현 단계에선 의도된 트레이드오프).

**부담 / 한계:**
- throttle·링버퍼는 **프로세스 단위**다. Railway 레플리카가 여럿이면 같은 API 500이 레플리카당 1회씩 알림될 수 있다. 단 **스케줄러 잡은 advisory lock으로 단일 실행**되므로 잡 오류 알림은 중복되지 않는다.
- **개인정보:** "직전 로그"에 device_id 등 운영 데이터가 섞일 수 있으나, ⓐ 운영자 **비공개 Discord 채널**로만 가고 ⓑ **에러 순간에만** 전송된다(스택트레이스도 동일 성격). 외부 저장소로 상시 내보내는 방식이 아니므로 별도 마스킹 설계는 두지 않는다 — 외부 로그 저장소를 도입할 경우엔 민감값 마스킹을 함께 설계해야 한다.

**미채택 (참고):** 전체 로그를 외부 저장소(Axiom 등)로 상시 전송하는 영구 로그 보관은 상시 CPU·네트워크 부담과 버퍼 누적 위험이 있어 현 단계에선 보류한다. 간헐적 버그의 과거 시점 추적·응답시간 추세·로그 검색이 필요해지는 시점에 재검토한다.


---


## 12. 연동 API 목록 (FrontEnd 참조)

| API | 메서드 | 용도 |
|-----|--------|------|
| `/api/v1/users` | POST | 사용자 등록 (대상자/보호자) |
| `/api/v1/users/me` | DELETE | 사용자 탈퇴 (계정 및 관련 데이터 전체 삭제) |
| `/api/v1/heartbeat` | POST | 안부 확인 heartbeat 수신 |
| `/api/v1/subjects/link` | POST | 고유 코드로 대상자 연결 (보호자용) |
| `/api/v1/subjects` | GET | 연결된 대상자 목록 조회 (보호자용) |
| `/api/v1/subjects/aliases` | PUT | 대상자 별칭 동기화 (보호자용, Push 본문 표시용) |
| `/api/v1/subjects/{id}/unlink` | DELETE | 대상자 연결 해제 (보호자용) |
| `/api/v1/subscription` | GET | 구독 상태 확인 |
| `/api/v1/subscription/verify` | POST | 인앱 결제 영수증 검증 |
| `/api/v1/subscription/restore` | POST | 구독 복원 (앱 재설치 시) |
| `/api/v1/alerts` | GET | 대상자별 경고 목록 조회 (보호자용) |
| `/api/v1/alerts/{id}/clear` | PUT | 개별 경고 클리어 (보호자가 건강 확인 후) |
| `/api/v1/alerts/clear-all` | PUT | 대상자별 모든 활성 경고 일괄 클리어 + 적응형 주기 복원 |
| `/api/v1/devices/me` | GET | 기기 정보 조회 (스케줄 동기화, 구독 상태 확인) |
| `/api/v1/devices/me/share-steps` | PUT | 걸음수 공개 설정 — 표시만 바꿈(Push 본문·보호자 앱 그래프). §4.17.3 |
| `/api/v1/devices/me/steps` | POST | [내 걸음수] — 당일 걸음수 적재 + N일 이력 반환. ⚠️ 안부 보고 아님(last_seen 미갱신·Push 없음) |
| `/api/v1/devices/fcm-token` | PUT | FCM 토큰 갱신 |
| `/api/v1/devices/{device_id}/heartbeat-schedule` | PATCH/PUT | heartbeat 시각 변경 (대상자만) |
| `/api/v1/notifications` | GET | 당일 알림 목록 조회 (보호자용, 대상자 중심 + 설정 필터링) |
| `/api/v1/notifications` | DELETE | 당일 알림 전체 숨김 (보호자별, 다른 보호자 영향 없음) |
| `/api/v1/guardian/notification-settings` | GET | 보호자 알림 설정 조회 |
| `/api/v1/guardian/notification-settings` | PUT | 보호자 알림 설정 변경 (등급별 ON/OFF, DND) |
| `/api/v1/app/version-check` | GET | 앱 버전 체크 (강제 업데이트 판정) |
| `/api/v1/admin/app-version` | PUT | 앱 버전 설정 (Admin, Postman용) |
| `/api/v1/admin/app-version` | GET | 앱 버전 설정 조회 (Admin, Postman용) |
| `/api/v1/emergency` | POST | 긴급 도움 요청 (대상자 → 보호자 전원 즉시 urgent Push, 에스컬레이션 독립. body.location optional: lat/lng/accuracy/captured_at 첨부 시 `notification_events`에 저장 + FCM data에 포함. body.message optional(max 100): `message_params.note` 저장 + Push 본문을 대상자 원문으로 치환) |
| `/api/v1/location-share` | POST | 위치 공유 (대상자·G+S가 안부 알림 탭 시 현재 위치만 전송. body.location 필수. 안부 보고 아님 — devices·alerts 미변경. `notification_events`(info, `location_share`) 저장 + 활성 보호자 Push. 응답 `guardians`=연결 보호자 수) |
| `/api/v1/self-care` 외 | GET·PUT·DELETE·POST | 나를 위한 안부(§4.7.2, 개발 중 — 스위치가 꺼져 있으면 404) |
| `/api/v1/iap/google-notifications` | POST | Google Play RTDN 수신 (Pub/Sub Push OIDC JWT 인증, device_token 미사용) |
| `/api/v1/iap/apple-notifications` | POST | Apple S2S Notifications V2 수신 (JWS 서명 검증, device_token 미사용) |
| `/health` | GET | 헬스체크 |

> FrontEnd 상세는 [PRD-FrontEnd.md](PRD-FrontEnd.md) 참조


---


## 13. 성공 지표 (서버)

| 지표 | 목표 |
|------|------|
| 서버 응답 시간 | heartbeat API p99 < 200ms |
| 서버 가용성 | ≥ 99.5% |
| 경고 Push 발송 성공률 | ≥ 98% |
| 경고 생성 정확도 | 거짓 경고 ≤ 5% |
| 보호자 Push 전달률 | ≥ 95% |


---


## 14. 향후 확장 (v2.0+, 참고용)

- **알림 채널 확장**: 경고 발생 시 SMS, 카카오톡, 이메일 자동 발송
- **보호자 웹 대시보드**: 관리 대상자 목록, 실시간 상태 모니터링 UI
- **경고 에스컬레이션**: 단계별 심각도 상향 + 외부 기관 연계
- **통계/리포트**: 주간/월간 활동 리포트 생성
- **다중 기기 통합**: 동일 사용자의 여러 기기를 하나의 프로필로 묶기
- **관리자 대시보드 API**: 웹 기반 관리자 화면용 API 확장
- **DB 스케일업**: 사용자 폭증 시 Railway PostgreSQL 플랜 업그레이드


---


## 15. 개발 일정 (예상)

| 단계 | 산출물 |
|------|--------|
| 1단계: DB + 사용자 등록/연결 API | FastAPI 서버, PostgreSQL 스키마, 사용자 등록, 고유 코드 생성, 대상자 연결 API |
| 2단계: Heartbeat + 경고 | heartbeat 수신, 경고 생성/클리어 로직 |
| 3단계: Push 서비스 | Silent Push 발송, 보호자 FCM Push 발송 |
| 4단계: 스케줄러 | APScheduler — iOS Silent Push 주기, 경고 체크, 구독 만료 체크 |
| 5단계: 구독/결제 API | 구독 상태 관리, 영수증 검증, 구독 복원 |
| 6단계: Railway 배포 + 통합 테스트 | Railway 배포, E2E 테스트 |


---

## 부하·동시성 설계 (2026-10 — 18:00 집중 대비)

기본 예약시각이 18:00이라 heartbeat 수신(18:00~18:10), iOS 트리거(18:00), +60m 알림(19:00), 미수신 체크(20:00)가
세 분에 몰린다. 아래는 그 대비로 바뀐 구조이며 **전부 실제 Postgres(Docker)로 실측**했다.

| 항목 | 변경 | 근거 |
|---|---|---|
| API / 스케줄러 풀 분리 | `database.py`: API 풀(`DB_POOL_MAX`, 기본 10) + 스케줄러 풀(`SCHED_POOL_MAX`, 기본 16 — 2026-11-30 10→16: 매분 잡 5개의 락 커넥션 5 + 미수신 체크 동시성 8 + 여유 3). 인스턴스당 총량 = 합. **(인스턴스×워커×합)이 Postgres `max_connections` 이하여야 한다** | 풀 하나를 같이 쓰면 API 폭주가 잡의 쿼리를 다음 분으로 밀어 그 분 집단이 누락될 수 있었다 |
| 풀 획득 타임아웃 | `DB_ACQUIRE_TIMEOUT`(기본 10초) 초과 시 **503 + `Retry-After: 5`** | 무한 대기하면 클라이언트가 이미 포기한 요청을 서버가 끝까지 처리해 재시도 폭주로 번진다 |
| heartbeat 푸시를 응답 뒤로 | `push_service.begin/spawn_deferred_pushes`. 설정 조회 등 DB는 요청 안에서 끝내고 **발송만** 백그라운드. 종료 시 `drain_background_pushes`가 DB 풀 닫기 전에 대기 | 예전엔 FCM 왕복(수백 ms) 내내 DB 커넥션을 쥐어 풀이 처리량 천장이었다 |
| FCM 전용 스레드풀 | `FCM_THREADS`(기본 20), `FCM_HTTP_TIMEOUT`(기본 10초, SDK 기본 120초) | 기본 executor는 `cpu+4`라 사양에 따라 달라지고 다른 `to_thread`와 풀을 나눠 썼다 |
| heartbeat 중복 선점 | `INSERT … ON CONFLICT DO NOTHING RETURNING id`를 devices 갱신보다 **먼저**, 한 트랜잭션으로. 비어 오면 부수효과 없이 200 | 과부하 재시도로 같은 키가 동시에 오면 보호자 푸시·알림이 이중으로 나갔다 |
| `pg_timezone_names` 제거(요청 경로) | `is_first_today`의 자정·날짜를 파이썬(`device_tz`)이 계산해 파라미터로 전달 | 그 뷰는 쿼리마다 전 세계 시간대 목록을 새로 만든다. heartbeat마다 치르던 비용 |
| 건너뛴 tick 경보 | `EVENT_JOB_MAX_INSTANCES`/`EVENT_JOB_MISSED` → Discord(스레드로 전송, 5분 스로틀). `misfire_grace_time` 1→30초 | 건너뜀은 WARNING 로그 한 줄뿐이라 아무도 몰랐다. 규모가 한계에 닿는 가장 이른 신호 |

**실측(로컬 Docker Postgres, FCM만 0.3초 지연으로 대체 — DB 왕복이 운영보다 빨라 숫자는 상대 비교용):**

| 시나리오 | 수정 전 | 수정 후 |
|---|---|---|
| heartbeat API 처리량 (1,500건, 동시 200) | 29 req/s (**분당 약 1,770건**), p95 12.9초 | 743 req/s, p95 0.5초 |
| 보호자 푸시 실제 전달 완료 (1,500건) | (응답과 동시, 50초) | **23초** — FCM 스레드(20)×초당 3.3건이 새 천장 |
| iOS 트리거 1회 실행 (대상 300) | 90초 → **1분 초과, 다음 tick 버려짐** | 4.6초 |
| iOS 트리거 (대상 3,000) | — | 1 tick에 1,500건 22.7초, 나머지는 다음 tick |
| 미수신 체크 (대상 100) | 61초 → **1분 초과** | 12초 |
| 미수신 체크 (대상 1,000) | — | 1 tick에 300건 37초, 나머지는 창(30분) 안에서 이어서 — ⚠️ 2026-11-30 이후 tick 안 반복·동시성 8·창 60분으로 바뀜(재측정 안 함) |

**남은 한계(코드로 못 푸는 것):** FCM 처리량(스레드 수·FCM 쿼터), 단일 Postgres, `devices` 전수 스캔(분당 3회 — 수십만 행까지는 무난).
10만 단위 이상은 레플리카 증설(API는 무상태, 스케줄러는 슬롯 선점으로 안전) + `FCM_THREADS` 상향 + DB 사양 점검이 필요하다.
**배포 전 확인 SQL(다기기 사용자):** `SELECT user_id, count(*) FROM devices GROUP BY 1 HAVING count(*) > 1;` — 있다면 미수신 체크가 사용자당 한 행(가장 최근 기기)만 처리한다.

