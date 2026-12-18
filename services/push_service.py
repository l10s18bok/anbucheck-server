import asyncio
import contextvars
import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Awaitable, Callable, Optional

from i18n.messages import activity_body, get_message, get_steps_message
from services.alias import clean_alias

logger = logging.getLogger(__name__)

_firebase_app = None

# ─────────────────────────────────────────────────────────────
# FCM 전용 스레드풀
#
# messaging.send는 블로킹 HTTP라 스레드에서 돌려야 한다. 예전에는 asyncio.to_thread(기본
# executor)를 썼는데, 그 크기는 min(32, cpu_count+4)라 **컨테이너 사양에 따라 달라지고**
# (작은 사양이면 스케줄러의 동시성 20보다 작다) Discord 알림·IAP 검증 같은 다른 to_thread
# 호출과도 같은 풀을 나눠 썼다. 크기를 명시한 전용 풀로 분리해 FCM 폭주가 그 둘을 굶기지 않게 한다.
#
# firebase_admin의 HTTP 세션 풀(requests 기본 maxsize 10)보다 크면 연결을 만들었다 버리는
# 낭비가 생기므로 기본값을 20으로 두되 env로 조정한다(FCM_THREADS).
# ─────────────────────────────────────────────────────────────
_FCM_THREADS = int(os.getenv("FCM_THREADS", "20"))
_FCM_EXECUTOR = ThreadPoolExecutor(max_workers=_FCM_THREADS, thread_name_prefix="fcm")

# 보호자 알림 전용 통로(2026-12-05). 위 `_FCM_EXECUTOR`는 이제 **대상자 기기로 가는 대량 트리거**
# (iOS 정시 트리거·Android v2 구제·+60분 미전송 알림)만 쓴다. 예전에는 보호자 알림(경고·긴급·정상 안부)도
# 같은 풀을 썼는데, 가장 붐비는 정각에 iOS 트리거 수백 건과 Android 안부 도착으로 생긴 보호자 정상 안부
# 푸시가 한꺼번에 몰려 **긴급·경고 알림이 트리거 뒤에 줄을 섰다**. 크기는 기존 풀과 같게 둬서, 보호자
# 알림만 나가는 시간대의 처리량은 예전 그대로다(줄이지 말 것 — 정각 보호자 안부 푸시가 이 풀을 가득 쓴다).
# ⚠️ 대량 트리거 풀도 줄이지 말 것 — iOS 확장은 정각에 도착해야 의미가 있다.
_FCM_GUARDIAN_THREADS = int(os.getenv("FCM_GUARDIAN_THREADS", str(_FCM_THREADS)))
_FCM_GUARDIAN_EXECUTOR = ThreadPoolExecutor(
    max_workers=_FCM_GUARDIAN_THREADS, thread_name_prefix="fcm-guardian",
)

# FCM HTTP 호출 타임아웃(초). SDK 기본값은 120초라 응답 없는 호출 하나가 스레드를 2분간 붙잡아
# 풀 전체를 굳게 만들 수 있다.
_FCM_HTTP_TIMEOUT = float(os.getenv("FCM_HTTP_TIMEOUT", "10"))


def _init_firebase() -> None:
    global _firebase_app
    if _firebase_app is not None:
        return

    try:
        import firebase_admin
        from firebase_admin import credentials

        creds_json = os.getenv("FIREBASE_CREDENTIALS", "")
        if not creds_json:
            logger.warning("FIREBASE_CREDENTIALS 환경변수가 설정되지 않았습니다. Push 기능이 비활성화됩니다.")
            return

        cred_dict = json.loads(creds_json)
        cred = credentials.Certificate(cred_dict)
        _firebase_app = firebase_admin.initialize_app(cred, options={"httpTimeout": _FCM_HTTP_TIMEOUT})
        logger.info("Firebase 초기화 완료")
    except Exception as e:
        logger.error(f"Firebase 초기화 실패: {e}")


def _get_messaging():
    _init_firebase()
    if _firebase_app is None:
        return None
    from firebase_admin import messaging
    return messaging


# FCM data["type"] → 로그 레벨 라벨. ASCII 코드로 grep 친화적.
_LEVEL_LABELS = {
    "alert_caution": "CAUTION",
    "alert_warning": "WARNING",
    "alert_urgent": "URGENT",
    "alert_emergency": "EMERGENCY",
    "alert_info": "INFO",
    "alert_resolved": "NORMAL",
    "alert_cleared": "NORMAL",
    "auto_report": "NORMAL",
    "manual_report": "NORMAL",
    "location_share": "LOCATION",
    "subscription_expired": "EXPIRED",
}

# 대상자 invite_code를 함께 로깅할 레벨 (보호자가 어느 대상자 때문에 알림을 받았는지 식별용)
_LEVELS_WITH_SUBJECT = {"CAUTION", "WARNING", "URGENT", "EMERGENCY"}


# ─────────────────────────────────────────────────────────────
# 응답 뒤로 미루는 보호자 푸시 (API 요청 경로 전용)
#
# heartbeat 요청은 DB 작업을 끝낸 뒤에도 보호자 푸시를 await하느라 **DB 커넥션을 쥔 채**
# FCM 왕복(수백 ms)을 기다렸다. 풀이 10개뿐이라 이것이 API 처리량의 천장(분당 약 1,500건)이었고,
# 클라이언트 응답도 그만큼 늦었다. 푸시는 안부 수신의 성공 여부와 무관하므로(실패는 어차피 삼킨다)
# 응답을 먼저 돌려주고 뒤에서 보낸다.
#
# 동작:
#   1. 라우터가 begin_deferred_pushes()로 수집 통을 연다(ContextVar — 이 요청에만 보인다).
#   2. heartbeat_service._push_to_guardians가 통이 열려 있으면 발송을 **즉시 하지 않고 담는다**.
#      (설정 조회 등 DB 작업은 그 자리에서 끝낸다 — 커넥션이 필요한 일은 여기서 모두 끝나야 한다.)
#   3. 라우터가 끝나면 spawn_deferred_pushes()가 별도 태스크로 발송한다. 이 태스크는 요청의
#      DB 커넥션을 **절대 쓰지 않는다**(그 시점엔 이미 풀에 반납됐다).
#
# 통이 열려 있지 않은 경로(스케줄러·긴급 요청 등)는 기존대로 즉시 await한다 — 스케줄러는 처리
# 시간 측정과 동시성 제한이 필요하고, 긴급(SOS)은 응답 전에 발송이 시작돼야 한다.
#
# ⚠️ 같은 요청 안의 푸시 **그룹 순서는 보존**한다(정상 복귀 → 오늘 안부 확인 순). 그룹 안은
# 병렬이다.
# ─────────────────────────────────────────────────────────────
_deferred_groups: contextvars.ContextVar[Optional[list]] = contextvars.ContextVar(
    "deferred_push_groups", default=None
)
# create_task의 결과는 약한 참조만 남는다 — 전역 set에 붙들어 두지 않으면 실행 도중 GC될 수 있다.
_background_tasks: set = set()


def begin_deferred_pushes():
    """수집 통을 열고 (통, 토큰)을 돌려준다. 끝나면 end_deferred_pushes(토큰)을 부른다."""
    groups: list = []
    return groups, _deferred_groups.set(groups)


def end_deferred_pushes(token) -> None:
    _deferred_groups.reset(token)


def current_deferred_groups() -> Optional[list]:
    """수집 통이 열려 있으면 그 통, 아니면 None(= 즉시 발송 경로)."""
    return _deferred_groups.get()


async def _run_push_groups(groups: list) -> None:
    for group in groups:
        try:
            await asyncio.gather(*(fn() for fn in group), return_exceptions=True)
        except Exception as e:  # noqa: BLE001 — 백그라운드 태스크는 절대 죽어서 조용히 사라지면 안 된다
            logger.error(f"[지연 푸시] 그룹 발송 중 예외: {e}")


def spawn_deferred_pushes(groups: list) -> None:
    """수집된 푸시 그룹을 응답과 무관하게 백그라운드에서 발송한다."""
    if not groups:
        return
    task = asyncio.get_running_loop().create_task(_run_push_groups(groups))
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


async def drain_background_pushes(timeout: float = 20.0) -> None:
    """종료 전에 남은 백그라운드 푸시가 끝나기를 기다린다.

    Railway 재배포는 SIGTERM을 보낸다. 이걸 기다리지 않으면 그 순간 응답은 나갔지만 발송되지
    않은 보호자 푸시가 조용히 사라진다. DB 풀을 닫기 **전에** 호출해야 한다.
    """
    pending = [t for t in _background_tasks if not t.done()]
    if not pending:
        return
    logger.info(f"[종료] 백그라운드 푸시 {len(pending)}건 완료 대기 (최대 {timeout:.0f}s)")
    await asyncio.wait(pending, timeout=timeout)


PushFn = Callable[[], Awaitable[object]]


async def dispatch_or_defer(fns: list) -> None:
    """푸시 호출(인자 없는 callable) 묶음을 지금 보내거나, 수집 통이 열려 있으면 담는다."""
    if not fns:
        return
    groups = _deferred_groups.get()
    if groups is not None:
        groups.append(fns)
        return
    await asyncio.gather(*(fn() for fn in fns), return_exceptions=True)


def decorate_body(body: str, alias: Optional[str]) -> str:
    """보호자 Push 본문 앞에 대상자 별칭을 덧붙인다 — "삼촌 · 오늘 안부 확인이…".

    제목이 아니라 본문에 붙이는 이유:
    - 접힌 알림에서 제목은 절대 줄바꿈되지 않는다. 일부 기기(샤오미 등)는
      제목과 본문을 아예 한 줄에 이어붙이므로 제목이 길수록 별칭이 먼저 잘린다.
      펼친 알림에서 여러 줄로 늘어나는 건 본문뿐이라, 본문 앞에 둬야 별칭
      20자가 항상 온전히 읽힌다.
    - 접힌 상태에서는 제목 바로 뒤가 본문이므로, 본문 앞에 둬도 짧은 등급
      라벨("⚠ 주의") 직후에 그대로 붙어 나온다 — 잃는 게 없다.

    별칭은 문장 *바깥*에 구분자로만 붙인다. 문장 안에 끼워 넣으면 한국어
    주격조사 이/가(받침 의존), 러시아어·폴란드어 격변화, 터키어 소유격 모음조화,
    아랍어 정관사 같은 언어별 문법이 걸리는데, 별칭은 영문·숫자·이모지가
    올 수 있는 자유 입력이라 어떤 규칙도 세울 수 없다. 구분자로 ` · `를 쓰는 것도
    같은 이유다 — 쉼표는 아랍어 `،`·전각 `，`, 콜론은 프랑스어 앞 공백 규칙처럼
    로케일별 분기가 되살아나지만, 가운뎃점은 어느 언어의 문장부호도 아니다.

    이 함수는 모든 보호자 알림이 지나는 단일 통로(send_push) 앞단에 놓이므로
    어떤 입력에도 예외를 던지지 않는다 — alias가 없거나 비었거나 문자열이
    아니면 원본 본문을 그대로 반환해 기존 동작으로 폴백한다(구버전 앱 하위호환).
    """
    cleaned = clean_alias(alias)
    if not cleaned:
        return body
    return f"{cleaned} · {body}"


def _format_push_log_prefix(fcm_token: str, data: Optional[dict]) -> str:
    d = data or {}
    msg_type = str(d.get("type") or "")
    label = _LEVEL_LABELS.get(msg_type, msg_type or "OTHER")
    parts = [f"[보호자 알림] {label}"]
    if label in _LEVELS_WITH_SUBJECT:
        invite = str(d.get("invite_code") or "") or "?"
        parts.append(f"대상자={invite}")
    parts.append(f"({fcm_token[:10]}...)")
    return " ".join(parts)


async def send_push(
    fcm_token: str,
    title: str,
    body: str,
    data: Optional[dict] = None,
    sound: Optional[str] = "default",
    notification_tag: Optional[str] = None,
    apns_collapse_id: Optional[str] = None,
    bulk: bool = False,
    apns_expiration: Optional[int] = None,
) -> bool:
    """일반 Push 알림 발송.

    bulk: True면 대량 트리거 통로(`_FCM_EXECUTOR`)로 보낸다 — 스케줄러가 대상자 기기로 한꺼번에 보내는
      iOS 정시 트리거·+60분 미전송 알림만. 기본(False)은 보호자 알림 통로(`_FCM_GUARDIAN_EXECUTOR`).
      새 푸시 함수를 만들 때 보호자에게 가는 것이면 기본값 그대로 둔다.

    notification_tag: Android AndroidNotification.tag 직접 지정.
      None이면 data의 subject_user_id / invite_code 기반 자동 계산.
    apns_collapse_id: 지정 시 iOS에서 **같은 id의 이전 알림을 새 알림이 대체**한다.
      매일 반복되는 트리거 푸시가 알림센터에 쌓이지 않게 하는 용도.
      ⚠️ 보호자 경고 계열에는 절대 주지 말 것 — 경고끼리 서로 지운다.
    apns_expiration: 이 시각(UTC epoch 초)이 지나면 APNs가 보관을 그만둔다. None이면 APNs 기본값.
    """
    messaging = _get_messaging()
    if messaging is None:
        return False
    try:
        msg_data = {k: str(v) for k, v in (data or {}).items()}
        # 발송 시각(UTC epoch 초). iOS 확장이 "보관됐다가 뒤늦게 배달된 푸시"를 가려내는 데
        # 쓴다 — 늦게 온 경고에만 안부를 얹어 보내고, 제때 온 경고는 즉시 통과시킨다.
        # 구버전 앱은 이 키를 무시한다.
        msg_data["sent_at"] = str(int(time.time()))

        # 대상자별 그룹화 키 — subject_user_id 우선, 없으면 invite_code, 둘 다 없으면 'default'
        # 앱이 포그라운드/백그라운드/종료 상태 모두에서 OS가 같은 키로 묶어 표시
        group_id = msg_data.get("subject_user_id") or msg_data.get("invite_code") or "default"
        group_key = notification_tag or f"anbu_subject_{group_id}"

        message = messaging.Message(
            notification=messaging.Notification(title=title, body=body),
            data=msg_data,
            android=messaging.AndroidConfig(
                priority="high",  # Doze 모드에서도 즉시 전달
                notification=messaging.AndroidNotification(
                    sound=sound,
                    channel_id="anbu_alerts",  # 앱 종료 시 OS가 직접 표시할 채널
                    tag=group_key,  # 같은 대상자 알림 그룹화 (Android notification group)
                )
            ),
            apns=messaging.APNSConfig(
                headers={
                    "apns-priority": "10",  # 즉시 전달 (배터리 절약 무시)
                    "apns-push-type": "alert",  # 알림 표시형 Push
                    **({"apns-collapse-id": apns_collapse_id} if apns_collapse_id else {}),
                    **({"apns-expiration": str(apns_expiration)} if apns_expiration else {}),
                },
                payload=messaging.APNSPayload(
                    aps=messaging.Aps(
                        sound=sound or "default",
                        content_available=True,  # 백그라운드 수신 보장
                        mutable_content=True,  # 알림 서비스 확장 허용
                        thread_id=group_key,  # iOS 알림센터 스레드 그룹화
                    )
                )
            ),
            token=fcm_token,
        )
        executor = _FCM_EXECUTOR if bulk else _FCM_GUARDIAN_EXECUTOR
        await asyncio.get_running_loop().run_in_executor(executor, messaging.send, message)
        logger.info(f"{_format_push_log_prefix(fcm_token, data)} 발송 완료")
        return True
    except Exception as e:
        logger.error(f"{_format_push_log_prefix(fcm_token, data)} 발송 실패: {e}")
        if _is_dead_token_error(e):
            await _invalidate_fcm_token(fcm_token)
        return False


def _is_dead_token_error(exc: Exception) -> bool:
    """FCM 토큰이 영구적으로 죽었는지 판정 (재시도 무의미)"""
    # firebase-admin 예외 타입 우선 판정
    try:
        from firebase_admin import messaging as _m, exceptions as _fx
        if isinstance(exc, (_m.UnregisteredError, _m.SenderIdMismatchError)):
            return True
        if isinstance(exc, _fx.NotFoundError):
            return True
    except Exception:
        pass
    # 문자열 폴백 (FCM v1 에러 메시지)
    msg = str(exc).lower()
    return (
        "registration-token-not-registered" in msg
        or "invalid-registration-token" in msg
        or "requested entity was not found" in msg
        or "unregistered" in msg
    )


async def _invalidate_fcm_token(fcm_token: str) -> None:
    """죽은 FCM 토큰을 devices 테이블에서 NULL 처리하여 이후 발송 시도 차단"""
    try:
        from database import get_pool
        pool = get_pool()
        if pool is None:
            return
        async with pool.acquire() as conn:
            result = await conn.execute(
                "UPDATE devices SET fcm_token = NULL, updated_at = NOW() WHERE fcm_token = $1",
                fcm_token,
            )
        logger.info(f"[FCM 토큰 무효화] {fcm_token[:10]}... → NULL 처리 ({result})")
    except Exception as e:
        logger.error(f"[FCM 토큰 무효화 실패] {fcm_token[:10]}...: {e}")


# ── locale 기반 경고 Push 메시지 헬퍼 ──

async def push_subject_safety_net(fcm_token: str, locale: str = "ko_KR") -> bool:
    """대상자 본인에게 보내는 안부유도 푸시 (Android 한정).

    heartbeat 미수신 체크 시점(예약시각 +2h)에 발송한다. 구독·보호자 유무와 무관
    (대상자 본인 안부 신호 유도이므로 보호자 경고 게이팅과 별개).
    클라는 data.type 'subject_safety_net'을 받아 safety_home으로 이동 후 미전송
    heartbeat 자동 재전송 + 안내 다이얼로그를 처리한다.
    iOS는 클라 정시 로컬알림(gs_deadman)이 PRIMARY 트리거이므로 호출부에서 제외한다.
    """
    return await send_push(
        fcm_token,
        title=get_message(locale, "push_subject_safety_net_title"),
        body=get_message(locale, "push_subject_safety_net_body"),
        data={"type": "subject_safety_net"},
        sound="default",
        notification_tag="anbu_safety_net",  # 전용 태그 — 구독/보호자 알림의 anbu_subject_default와 분리
        bulk=True,  # 스케줄러가 대상자 기기로 한꺼번에 보낸다 — 보호자 알림 통로를 막지 않게
    )


async def push_heartbeat_trigger(fcm_token: str, locale: str = "ko_KR", collapse: bool = True) -> bool:
    """iOS 대상자 기기로 보내는 **예약시각 heartbeat 트리거 푸시**.

    iOS는 앱이 강제 종료되면 어떤 스케줄러도 돌지 않아, 킬 상태에서 실행되는 유일한
    경로가 **표시형 푸시가 띄우는 Notification Service Extension**이다(실측:
    kr.co.anbucheck/.claude/docs/ios_nse_field_notes.md). 그 확장이 이 푸시를 받아
    heartbeat를 직접 전송하므로, 사용자가 알림을 **탭하지 않아도** 안부가 전달된다.

    - 발송 시각: 예약시각 **정각**(+2h가 아니다). 미수신 체크(+2h)보다 먼저 도착해야
      거짓 미수신 경고를 막는다.
    - 대상: `platform='ios'` + G+S(`invite_code IS NOT NULL`) + **`supports_push_heartbeat`**
      + 오늘 미수신. 게이팅은 전제조건이다 — 확장이 없는 구버전에 보내면 기존
      gs_deadman 로컬 알림과 겹쳐 같은 시각에 알림이 2개 뜬다.
    - 문구는 기존 안전망 문구를 그대로 재사용한다. **확장이 성공하면 이 문구를
      "전달했습니다"로 덮어쓰므로**, 여기 있는 문구는 확장이 실행되지 못했을 때
      사용자가 보게 되는 **폴백**이다 — 그때는 탭 유도가 맞다.
    - `apns-collapse-id`로 전날 알림을 새 알림이 대체한다.
    """
    return await send_push(
        fcm_token,
        title=get_message(locale, "push_subject_safety_net_title"),
        body=get_message(locale, "push_subject_safety_net_body"),
        data={"type": "heartbeat_push"},
        sound="default",
        notification_tag="anbu_heartbeat_push",
        # 진단용으로 끌 수 있게 둔다 — collapse-id가 전달을 막는지 A/B로 가르기 위함.
        apns_collapse_id="anbu_heartbeat_push" if collapse else None,
        bulk=True,  # 정각에 수백 건이 한꺼번에 나간다 — 보호자 알림 통로를 막지 않게
    )



# v2 REST 세션 — 프로세스당 하나(스레드풀이 공유). 처음 쓸 때 만든다.
_V2_SESSION = None
_V2_SESSION_LOCK = threading.Lock()


def _v2_session():
    """인증 토큰을 **만료 전까지 재사용**하고 연결을 **계속 유지**하는 세션.

    ⚠️ 예전에는 건마다 `credential.get_access_token()`(firebase-admin 6.6 — 부를 때마다 토큰을 **새로
    발급**받는다)과 `requests.post`(매번 새 TLS 연결)를 썼다. v2 1건이 구글 왕복 2~3번이 되어, 발송이 몰리는
    시각에 CPU를 먹고 토큰 서버 거절(→ 실패 → 다음 tick 재발송)로 번질 수 있었다. `AuthorizedSession`은
    토큰이 유효하면 그대로 쓰고(만료 직전·401일 때만 갱신), 연결 풀 크기는 FCM 스레드 수에 맞춘다.
    """
    global _V2_SESSION
    if _V2_SESSION is not None:
        return _V2_SESSION
    with _V2_SESSION_LOCK:
        if _V2_SESSION is None:
            import requests
            from google.auth.transport.requests import AuthorizedSession

            session = AuthorizedSession(_firebase_app.credential.get_credential())
            adapter = requests.adapters.HTTPAdapter(pool_connections=1, pool_maxsize=_FCM_THREADS)
            session.mount("https://", adapter)
            _V2_SESSION = session
    return _V2_SESSION


def _send_android_v2_blocking(message: dict) -> tuple[int, str]:
    """HTTP v1 REST로 `android_v2` 메시지 1건 발송(블로킹 — 스레드에서 돈다).

    ⚠️ firebase-admin(6.6)은 `android_v2`를 모른다(Python SDK PR #968 미병합, 2026-11-28).
    이미 초기화된 앱의 서비스 계정 자격 증명으로 REST를 직접 부른다(토큰·연결 재사용은 [_v2_session]).
    """
    resp = _v2_session().post(
        f"https://fcm.googleapis.com/v1/projects/{_firebase_app.project_id}/messages:send",
        json={"message": message},
        timeout=_FCM_HTTP_TIMEOUT,
    )
    return resp.status_code, resp.text[:500]


async def push_android_v2_trigger(
    fcm_token: str,
    locale: str = "ko_KR",
    fire_date: str | None = None,
    ttl_seconds: int = 7200,
) -> bool:
    """Android 대상자 기기로 보내는 **v2 구제 트리거**(예약시각 +10분, 미전송 기기만 — FCM AndroidConfigV2).

    `remote_notification.mutable_content=true`라 GMS가 앱의 `onNotificationReceived()`를
    부르고, 앱(Kotlin `AnbuMessagingService`)이 **Flutter 엔진 없이** 20초 안에 안부를 보낸 뒤
    알림을 조용한 "전달 완료"로 바꾼다 — iOS Notification Service Extension과 같은 구조.
    앱이 응답하지 못하면 여기 넣은 원본(기존 미전송 안내 문구)을 GMS가 대신 띄운다.

    - `fire_date`(기기 로컬 날짜): 자정을 넘겨 배달된 어제 트리거로 오늘 슬롯을 소비하지 않게
      앱이 대조한다(iOS 자정 가드와 같은 이유).
    - 원본 알림 태그 `anbu_safety_net` — +60분·+2h 미전송 알림과 같은 태그라 쌓이지 않는다.
    - `ttl`: 열린 결정(체크리스트 O1). 2시간이면 +2h 판정 뒤에는 기존 안전망이 맡는다.
    - ⚠️ 구버전 앱(v2 콜백 없음)에는 GMS가 v1 `onMessageReceived`로 바꿔 전달하고 **원본이 그대로
      뜬다** — 정상인 날에도 매일 "아직 전하지 못했습니다"가 된다. 호출부가 반드시
      `supports_push_heartbeat`(또는 시험 모드)로 대상을 제한할 것.
    - 앱 저장소 `.ref/Android-FCM-v2-정시트리거-체크리스트.md`.
    """
    data = {"type": "heartbeat_push_v2", "sent_at": str(int(time.time()))}
    if fire_date:
        data["fire_date"] = fire_date
    return await _push_android_v2(
        fcm_token, data,
        title=get_message(locale, "push_subject_safety_net_title"),
        body=get_message(locale, "push_subject_safety_net_body"),
        ttl_seconds=ttl_seconds,
    )


async def push_self_care_check(
    fcm_token: str, platform: str, title: str, body: str, *, ttl_seconds: int
) -> bool:
    """셀프케어 사용자 본인에게 보내는 매일 묻는 알림(services/self_care_daily.py).

    [괜찮아요] 버튼과 안내 문장은 앱이 붙인다 — 여기 문구에 넣지 말 것.
    ⚠️ Android는 반드시 v2다. v1으로 보내면 시스템이 알림을 그려 버튼을 붙일 수 없다. 태그는 미전송 알림과 같아
       알림이 쌓이지 않는다. iOS의 collapse-id는 정시 트리거(`anbu_heartbeat_push`)와 겹치면 안 된다.
    """
    if platform == "android":
        data = {"type": "self_care_check", "sent_at": str(int(time.time()))}
        return await _push_android_v2(fcm_token, data, title=title, body=body, ttl_seconds=ttl_seconds)
    return await send_push(
        fcm_token, title=title, body=body,
        data={"type": "self_care_check"},
        notification_tag="anbu_safety_net",
        apns_collapse_id="anbu_self_care",
        apns_expiration=int(time.time()) + int(ttl_seconds),
        bulk=True,
    )


async def _push_android_v2(fcm_token: str, data: dict, *, title: str, body: str, ttl_seconds: int) -> bool:
    """앱의 `onNotificationReceived()`가 알림을 바꿀 수 있는 메시지 1건. 앱이 답하지 못하면 title·body가 그대로 뜬다."""
    if _get_messaging() is None:
        return False
    message = {
        "token": fcm_token,
        "data": data,
        "android_v2": {
            "ttl": f"{int(ttl_seconds)}s",
            "remote_notification": {
                "mutable_content": True,
                "notification": {
                    "title": title,
                    "body": body,
                    "tag": "anbu_safety_net",
                    "channel_id": "anbu_alerts",
                    "sound": "default",
                },
            },
        },
    }
    prefix = f"[FCM v2] {data['type']} ({fcm_token[:10]})"
    try:
        status, text = await asyncio.get_running_loop().run_in_executor(
            _FCM_EXECUTOR, _send_android_v2_blocking, message
        )
    except Exception as e:
        logger.error(f"{prefix} 발송 실패: {e}")
        return False
    if 200 <= status < 300:
        logger.info(f"{prefix} 발송 완료")
        return True
    logger.error(f"{prefix} 발송 실패 status={status} body={text}")
    # 영구적으로 죽은 토큰(UNREGISTERED·NOT_FOUND)만 정리한다 — 400(형식 오류)은 우리 쪽 문제다.
    if status == 404 or "UNREGISTERED" in text:
        await _invalidate_fcm_token(fcm_token)
    return False


async def push_battery_low(fcm_token: str, subject_user_id: int, sound: Optional[str] = "default", invite_code: str | None = None, locale: str = "ko_KR", alias: str | None = None) -> bool:
    return await send_push(
        fcm_token,
        title=get_message(locale, "push_battery_low_title"),
        body=decorate_body(get_message(locale, "push_battery_low_body"), alias),
        data={"type": "alert_info", "reason": "battery_low", "subject_user_id": str(subject_user_id), "invite_code": invite_code or ""},
        sound=sound,
    )


async def push_battery_dead(fcm_token: str, subject_user_id: int, battery_level: int, sound: Optional[str] = "default", invite_code: str | None = None, locale: str = "ko_KR", alias: str | None = None) -> bool:
    return await send_push(
        fcm_token,
        title=get_message(locale, "push_battery_dead_title"),
        body=decorate_body(get_message(locale, "push_battery_dead_body", battery_level=battery_level), alias),
        data={"type": "alert_info", "reason": "battery_dead", "subject_user_id": str(subject_user_id), "invite_code": invite_code or ""},
        sound=sound,
    )


async def push_caution(fcm_token: str, subject_user_id: int, sound: Optional[str] = "default", invite_code: str | None = None, reason: str = "missing", locale: str = "ko_KR", alias: str | None = None) -> bool:
    if reason == "suspicious":
        body = get_message(locale, "push_caution_suspicious_body")
    else:
        body = get_message(locale, "push_caution_missing_body")
    return await send_push(
        fcm_token,
        title=get_message(locale, "push_caution_title"),
        body=decorate_body(body, alias),
        data={"type": "alert_caution", "subject_user_id": str(subject_user_id), "invite_code": invite_code or ""},
        sound=sound,
    )


async def push_warning(fcm_token: str, subject_user_id: int, sound: Optional[str] = "default", invite_code: str | None = None, reason: str = "missing", locale: str = "ko_KR", alias: str | None = None) -> bool:
    if reason == "suspicious":
        body = get_message(locale, "push_warning_suspicious_body")
    else:
        body = get_message(locale, "push_warning_body")
    return await send_push(
        fcm_token,
        title=get_message(locale, "push_warning_title"),
        body=decorate_body(body, alias),
        data={"type": "alert_warning", "subject_user_id": str(subject_user_id), "invite_code": invite_code or ""},
        sound=sound,
    )


async def push_urgent(fcm_token: str, subject_user_id: int, days: int = 3, sound: Optional[str] = "default", invite_code: str | None = None, reason: str = "missing", locale: str = "ko_KR", alias: str | None = None) -> bool:
    if reason == "suspicious":
        body = get_message(locale, "push_urgent_suspicious_body", days=days)
    else:
        body = get_message(locale, "push_urgent_body", days=days)
    return await send_push(
        fcm_token,
        title=get_message(locale, "push_urgent_title"),
        body=decorate_body(body, alias),
        data={"type": "alert_urgent", "subject_user_id": str(subject_user_id), "invite_code": invite_code or ""},
        sound=sound,
    )


async def push_urgent_secondary(fcm_token: str, subject_user_id: int, days: int = 3, sound: Optional[str] = "default", invite_code: str | None = None, locale: str = "ko_KR", alias: str | None = None) -> bool:
    return await send_push(
        fcm_token,
        title=get_message(locale, "push_urgent_title"),
        body=decorate_body(get_message(locale, "push_urgent_secondary_body", days=days), alias),
        data={"type": "alert_urgent", "subject_user_id": str(subject_user_id), "invite_code": invite_code or ""},
        sound=sound,
    )


async def push_resolved(fcm_token: str, subject_user_id: int, sound: Optional[str] = "default", invite_code: str | None = None, locale: str = "ko_KR", alias: str | None = None, steps: int | None = None, activity: str | None = None) -> bool:
    """정상 복귀 Push. 본문은 걸음수가 있으면 "오늘 N보를 걸으셨습니다"로 나간다.

    제목("✅ 정상 복귀")이 이미 "경고가 풀렸다"를 말하므로, 본문의 "정상적으로 확인되었습니다"는
    같은 말의 되풀이다. 그 자리에 걸음수를 넣으면 접힌 알림 한 화면에서 복귀와 걸음수가 함께
    보인다. `push_auto_report`와 같은 설계다 — 제목은 고정하고 본문만 바꾸며, 걸음수가 없으면
    정형 문구로 폴백한다.

    **이유:** 경고가 해소되는 날은 `auto_report`를 생략한다(같은 초에 "정상 복귀"와 "안부 확인
    완료"가 겹치는 것을 막기 위해). 그러면 그날 걸음수가 담길 푸시가 사라진다. 몇 시간 늦었을 뿐인
    같은 날 안부라면 보호자에게 가장 구체적인 안심 신호가 걸음수다.

    ⚠️ **호출부는 "오늘 날짜의 정시 전송"일 때만 steps를 넘긴다**(heartbeat_service의
    `is_todays_report`). 회복 전송은 걸음수가 없고, 지난 기록 보정(backfill)의 걸음수는 어제 것이라
    오늘 수치처럼 보이면 오정보다. 수동 보고는 "수동 안부 확인" 푸시가 따로 나간다.

    ⚠️ **걸음수 가드(`> 0`)는 `push_auto_report`·steps 알림 저장 조건과 문자 그대로 같아야 한다.**
    0보나 권한 거부(None)를 안심 문구로 내보내면 거짓 안심이 된다 — 그때는 정형 문구로 폴백한다.
    notification_events의 "정상" 카드 본문은 바꾸지 않는다(보호자 간 공유 데이터, 걸음수 카드는 따로 있다).
    """
    if steps is not None and steps > 0:
        body = get_steps_message(locale, steps)
    else:
        # 걸음수 비공개 대상자: 본문 전체를 "오늘 활동량 : 활동적" 한 줄로(그날 걸음수 등급, 2026-12-11).
        # 등급이 없으면(activity=None) 정형 문구 그대로.
        body = activity_body(locale, activity) or get_message(locale, "push_resolved_body")
    return await send_push(
        fcm_token,
        title=get_message(locale, "push_resolved_title"),
        body=decorate_body(body, alias),
        data={"type": "alert_resolved", "subject_user_id": str(subject_user_id), "invite_code": invite_code or ""},
        sound=sound,
    )


async def push_manual_report(fcm_token: str, subject_user_id: int, sound: Optional[str] = "default", invite_code: str | None = None, locale: str = "ko_KR", alias: str | None = None) -> bool:
    return await send_push(
        fcm_token,
        title=get_message(locale, "push_manual_report_title"),
        body=decorate_body(get_message(locale, "push_manual_report_body"), alias),
        data={"type": "manual_report", "subject_user_id": str(subject_user_id), "invite_code": invite_code or ""},
        sound=sound,
    )


async def push_auto_report(fcm_token: str, subject_user_id: int, sound: Optional[str] = "default", invite_code: str | None = None, locale: str = "ko_KR", alias: str | None = None, steps: int | None = None, activity: str | None = None) -> bool:
    """정상 상태 자동 안부 확인 Push.

    본문은 걸음수가 있으면 "오늘 N보를 걸으셨습니다"로 나간다 — 보호자에게는
    "정상 수신되었습니다"보다 그날 무엇을 했는지가 더 구체적인 안심 신호이기 때문.
    제목("✅ 오늘 안부 확인 완료")은 바꾸지 않는다 — 다른 ✅ 계열 제목
    (정상 복귀·수동 안부 확인·안부 확인 완료)과 체계를 맞춰 둔 것이다.

    ⚠️ **걸음수 가드는 heartbeat_service의 steps 알림 조건과 문자 그대로 같아야 한다**
    (`steps_delta is not None and steps_delta > 0`, heartbeat_service._save_steps_info_notification
    호출부). steps==0인데 suspicious==false인 상태는 실제로 도달 가능하다 — worker
    발화 시점에 화면이 켜져 있으면(`isInteractiveAtTrigger=true`) 걸음이 0이어도
    정상으로 판정된다. 그때 "오늘 0보를 걸으셨습니다"가 나가면 안전 알림이 거짓
    안심 문구가 된다. 걸음수 권한 거부(None)도 마찬가지다. 두 경우 모두 기존
    정형 문구로 폴백한다. 가드를 두 곳에서 다르게 쓰면 푸시는 걸음수를 말하는데
    앱 알림 목록에는 걸음수 카드가 없는 불일치가 생긴다.
    (예외: 걸음수 비공개 대상자는 호출부가 steps=None을 넘긴다 — 카드는 저장되고 보호자 앱이 숨긴다.
    heartbeat_service.process_heartbeat의 push_steps 참조. 이 예외는 가드 불일치 버그가 아니다.)

    ⚠️ notification_events에 저장되는 본문은 바꾸지 않는다 — 그 행은 대상자당 1건을
    모든 보호자가 공유하고, 앱 알림 목록은 message_key로 자체 번역해 그린다.
    보호자별로 달라지는 렌더링(별칭·걸음수)은 push_* 안에서만 일어난다.
    """
    if steps is not None and steps > 0:
        body = get_steps_message(locale, steps)
    else:
        # 걸음수 비공개 대상자: 본문 전체를 "오늘 활동량 : 활동적" 한 줄로(그날 걸음수 등급, 2026-12-11).
        # 등급이 없으면(activity=None) 정형 문구 그대로.
        body = activity_body(locale, activity) or get_message(locale, "push_auto_report_body")
    return await send_push(
        fcm_token,
        title=get_message(locale, "push_auto_report_title"),
        body=decorate_body(body, alias),
        data={"type": "auto_report", "subject_user_id": str(subject_user_id), "invite_code": invite_code or ""},
        sound=sound,
    )


async def push_subscription_expired(fcm_token: str, locale: str = "ko_KR") -> bool:
    return await send_push(
        fcm_token,
        title=get_message(locale, "push_subscription_expired_title"),
        body=get_message(locale, "push_subscription_expired_body"),
        data={"type": "subscription_expired"},
    )


async def push_send_paused(fcm_token: str, locale: str = "ko_KR", *, was_trial: bool) -> bool:
    """구독(무료 체험)이 끝나 **안부 보내기가 멈춘** 날 본인에게 — 기존 만료 푸시 대신 보낸다(services/send_gate).

    type은 기존 만료와 같게 둔다 — 앱이 같은 동선(구독 화면)으로 연다. iOS 확장 허용목록에 넣지 말 것(구독 계열).

    `send_paused="1"`: iOS 확장이 이 표시를 보면 **안부를 보내지 않고** 멈춤 상태만 적고 미리 깔린 미전송 예약 알림
    (`anbu_offline_<날짜>`, 최대 7일치)을 지운다 — 서버가 정시 푸시를 멈추면 그 예약이 매일 "안부를 아직 전하지 못했습니다"로
    뜨기 때문이다(2026-12-18). 알림 본문은 원본 그대로 뜬다. Android는 이 표시를 쓰지 않는다(앱이 안부 응답으로 안다).
    """
    key = "push_send_paused_trial_body" if was_trial else "push_send_paused_subscription_body"
    return await send_push(
        fcm_token,
        title=get_message(locale, "push_subscription_expired_title"),
        body=get_message(locale, key),
        data={"type": "subscription_expired", "send_paused": "1"},
    )


async def push_trial_ending(fcm_token: str, locale: str = "ko_KR", *, days_left: int) -> bool:
    """무료 체험이 끝나기 7일·1일 전 — 끝나면 안부 보내기가 멈출 사람에게만(scheduler.job_trial_ending_notice).

    유료 구독에는 보내지 않는다 — 자동 갱신되는데 서버가 해지 여부를 저장하지 않아 거짓 안내가 된다.
    """
    key = "push_trial_ending_7d_body" if days_left >= 7 else "push_trial_ending_1d_body"
    return await send_push(
        fcm_token,
        title=get_message(locale, "push_subscription_expired_title"),
        body=get_message(locale, key),
        data={"type": "trial_ending"},
    )


async def push_subscription_grace_period(fcm_token: str, locale: str = "ko_KR") -> bool:
    """Apple DID_FAIL_TO_RENEW(grace period 진입) 시점 보호자 안내.

    카드 한도초과·만료 등으로 결제 재시도 중인 동안 곧 안부 알림이 끊길 수 있음을
    보호자에게 알린다. iap_notification_service._apple_grace_period에서 호출.
    """
    return await send_push(
        fcm_token,
        title=get_message(locale, "push_subscription_grace_period_title"),
        body=get_message(locale, "push_subscription_grace_period_body"),
        data={"type": "subscription_grace_period"},
    )


async def push_alert_cleared(fcm_token: str, subject_user_id: int, sound: Optional[str] = "default", invite_code: str | None = None, locale: str = "ko_KR", alias: str | None = None) -> bool:
    return await send_push(
        fcm_token,
        title=get_message(locale, "push_alert_cleared_title"),
        body=decorate_body(get_message(locale, "push_alert_cleared_body"), alias),
        data={"type": "alert_cleared", "subject_user_id": str(subject_user_id), "invite_code": invite_code or ""},
        sound=sound,
    )


async def push_location_share(
    fcm_token: str,
    subject_user_id: int,
    sound: Optional[str] = "default",
    invite_code: str | None = None,
    locale: str = "ko_KR",
    alias: str | None = None,
    lat: float | None = None,
    lng: float | None = None,
    accuracy: float | None = None,
) -> bool:
    """대상자가 안부 알림을 탭해 보낸 **현재 위치 공유** Push (긴급 아님).

    탭하면 보호자 앱은 알림 목록으로 가고, 지도는 목록 카드의 [위치 보기]로 연다(긴급 위치와 같은 동선).
    좌표는 목록이 서버에서 다시 읽으므로 data에는 참고용으로만 싣는다.
    """
    data: dict = {
        "type": "location_share",
        "subject_user_id": str(subject_user_id),
        "invite_code": invite_code or "",
    }
    if lat is not None:
        data["lat"] = str(round(lat, 6))
    if lng is not None:
        data["lng"] = str(round(lng, 6))
    if accuracy is not None:
        data["accuracy"] = str(round(accuracy, 2))
    return await send_push(
        fcm_token,
        title=get_message(locale, "push_location_share_title"),
        body=decorate_body(get_message(locale, "push_location_share_body"), alias),
        data=data,
        sound=sound,
    )


async def push_emergency(
    fcm_token: str,
    subject_user_id: int,
    sound: Optional[str] = "default",
    invite_code: str | None = None,
    locale: str = "ko_KR",
    lat: float | None = None,
    lng: float | None = None,
    accuracy: float | None = None,
    message: str | None = None,
    alias: str | None = None,
) -> bool:
    data: dict = {
        "type": "alert_emergency",
        "subject_user_id": str(subject_user_id),
        "invite_code": invite_code or "",
    }
    # FCM data는 모두 문자열이어야 하며, 값이 있을 때만 키를 포함한다.
    if lat is not None:
        data["lat"] = str(round(lat, 6))
    if lng is not None:
        data["lng"] = str(round(lng, 6))
    if accuracy is not None:
        data["accuracy"] = str(round(accuracy, 2))
    # 대상자가 함께 남긴 말이 있으면 본문을 그 원문으로 치환한다(방식 A).
    # 제목은 로케일별 정형 문구를 유지하므로 긴급 상황임은 그대로 전달된다.
    note = message.strip() if message else None
    body = note if note else get_message(locale, "push_emergency_body")
    return await send_push(
        fcm_token,
        title=get_message(locale, "push_emergency_title"),
        body=decorate_body(body, alias),
        data=data,
        sound=sound,
    )
