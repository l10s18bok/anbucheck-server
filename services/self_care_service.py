"""셀프케어("나를 위한 안부") 등록·수정·조회·멈춤·그만두기.

`self_care` 행이 있으면 셀프케어 사용자다. 보호자 표(guardians)에 나 → 나로 넣지 않는다 — 넣으면 보호자용 경고와
SOS가 자기 폰으로 가고 화면에 보호자 1명으로 보인다.

⚠️ 안부 보고(heartbeat)와 별개다. devices·alerts·last_seen을 바꾸지 않는다.
⚠️ 이메일·닉네임·글은 로그에 남기지 않는다.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

import asyncpg
from fastapi import HTTPException, status

from i18n.messages import resolve_locale
from services import self_care_outbox as outbox
from services.self_care_crypto import decrypt_json, encrypt_json, is_valid_email_token, keyed_hash
from services.self_care_rules import (
    ENABLED_METHODS, bad_request, clean_contacts, clean_days, clean_email, clean_message, clean_nickname,
)
from services.subject_service import _to_utc_str, count_used_slots, get_max_subjects, get_step_history

logger = logging.getLogger(__name__)


def _options() -> dict:
    """등록 화면이 그릴 연락 방법과 나라 목록. 문자·전화를 켤 때 나라 목록(요청한 언어의 이름)을 채운다."""
    return {"methods": list(ENABLED_METHODS), "countries": []}


def _level(missed_days: int) -> str:
    """내 카드의 등급 — 보호자 경고와 같은 단계(1일 주의, 2일 경고, 3일부터 긴급)."""
    return ("normal", "caution", "warning", "urgent")[min(missed_days, 3)]


async def stop_reason(db: asyncpg.Connection, user_id: int) -> str | None:
    """내 무료 체험·구독이 끝나 멈췄으면 그 이유, 쓸 수 있으면 None.

    나를 지켜보는 보호자의 구독은 보지 않는다 — 앱도 내 구독만 보고 등록을 막는다.
    결제한 적이 있는지는 `platform`으로 안다(영수증 검증 때만 채워지고, 구독이 다른 계정으로 옮겨져도 남는다).
    """
    row = await db.fetchrow(
        """SELECT plan <> 'expired' AND expires_at > NOW() AS active, platform
             FROM subscriptions WHERE user_id = $1 ORDER BY expires_at DESC LIMIT 1""",
        user_id,
    )
    if row is None:
        return "subscription"
    if row["active"]:
        return None
    return "subscription" if row["platform"] else "trial"


async def get_self_care(db: asyncpg.Connection, user_id: int) -> dict:
    sc = await db.fetchrow("SELECT * FROM self_care WHERE user_id = $1", user_id)
    if sc is None:
        return {"status": "none", "options": _options()}

    contacts = await db.fetch(
        """SELECT method, value_enc, country, status, status_at
             FROM self_care_contacts WHERE user_id = $1 ORDER BY position""",
        user_id,
    )
    device = await db.fetchrow(
        """SELECT u.created_at, d.device_id, d.timezone, d.last_seen, d.battery_level,
                  d.heartbeat_hour, d.heartbeat_minute
             FROM users u
             LEFT JOIN devices d ON d.id = (
                 SELECT id FROM devices WHERE user_id = u.id ORDER BY updated_at DESC LIMIT 1)
            WHERE u.id = $1""",
        user_id,
    )
    profile = decrypt_json(sc["profile_enc"]) if sc["profile_enc"] else {}
    reason = await stop_reason(db, user_id)
    # 안부가 오지 않아도 앱이나 메일에서 확인했으면 그때가 마지막 확인이다.
    last_seen = max(t for t in (device["last_seen"], sc["last_proof_at"]) if t is not None)

    return {
        "status": "stopped" if reason else sc["status"],
        "stopped_reason": reason,
        "contact_after_days": sc["contact_after_days"],
        "missed_days": sc["missed_days"],
        "contact_sent_at": _to_utc_str(sc["contact_sent_at"]),
        "nickname": profile.get("nickname", ""),
        "my_email": profile.get("my_email", ""),
        "message": profile.get("message", ""),
        "contacts": [
            {
                "method": c["method"],
                "value": decrypt_json(c["value_enc"])["value"],
                "country": c["country"],
                "status": c["status"],
                "status_at": _to_utc_str(c["status_at"]),
            }
            for c in contacts
        ],
        "options": _options(),
        "include_location": sc["include_location"],
        "last_location": decrypt_json(sc["last_location_enc"]) if sc["last_location_enc"] else None,
        "level": _level(sc["missed_days"]),
        "last_seen": _to_utc_str(last_seen),
        "battery_level": device["battery_level"],
        "weekly_steps": await get_step_history(
            db, device_id=device["device_id"], tz_name=device["timezone"] or "Asia/Seoul",
            user_created_at=device["created_at"], days=7,
        ),
        "heartbeat_hour": device["heartbeat_hour"] if device["heartbeat_hour"] is not None else 18,
        "heartbeat_minute": device["heartbeat_minute"] or 0,
    }


async def save_self_care(db: asyncpg.Connection, user_id: int, body) -> dict:
    """등록과 수정. 잠시 멈춘 상태와 세던 날짜는 건드리지 않는다.

    연락받을 분이 없으면(solo) 저장돼 있던 이메일·닉네임·글·날짜·동의를 지운다.
    """
    solo = not body.contacts
    if solo:
        profile, contacts, days = None, [], None
    else:
        my_email = clean_email(body.my_email)
        contacts = clean_contacts(body.contacts, my_email)
        profile = {
            "my_email": my_email,
            "nickname": clean_nickname(body.nickname),
            "message": clean_message(body.message),
        }
        days = clean_days(body.contact_after_days)
        if body.consent_version is None:
            raise bad_request("개인정보 동의가 필요합니다")
    now = datetime.now(timezone.utc)

    async with db.transaction():
        user = await db.fetchrow("SELECT invite_code FROM users WHERE id = $1 FOR UPDATE", user_id)
        if not user["invite_code"]:
            # 내 안부를 보내는 기능이 꺼져 있으면 매일 "확인 안 됨"이 된다.
            raise HTTPException(status.HTTP_403_FORBIDDEN, detail="대상자 기능이 활성화되어야 합니다")
        if await stop_reason(db, user_id):
            raise HTTPException(status.HTTP_402_PAYMENT_REQUIRED, detail="구독이 필요합니다")

        old = await db.fetchrow("SELECT * FROM self_care WHERE user_id = $1", user_id)
        if old is None and await count_used_slots(db, user_id) >= await get_max_subjects(db, user_id):
            raise HTTPException(status.HTTP_409_CONFLICT, detail="등록할 수 있는 인원을 넘었습니다")

        verified_at = consent_version = consent_at = None
        if profile:
            old_profile = decrypt_json(old["profile_enc"]) if old and old["profile_enc"] else {}
            if old_profile.get("my_email", "").lower() == profile["my_email"].lower():
                verified_at = old["email_verified_at"]
            elif is_valid_email_token(body.email_token, user_id, profile["my_email"]):
                verified_at = now
            else:
                # 없거나·지났거나·다른 주소의 확인표 모두 410 — 앱이 이메일 칸으로 돌아가 다시 인증하게 하는 코드다.
                raise HTTPException(status.HTTP_410_GONE, detail="이메일을 다시 인증해 주세요")
            # 수정할 때마다 같은 번호가 오므로, 처음 동의했거나 문구가 바뀐 때의 시각만 남긴다.
            consent_version = body.consent_version
            same_consent = old is not None and old["consent_version"] == consent_version
            consent_at = old["consent_at"] if same_consent else now

        await db.execute(
            """INSERT INTO self_care (user_id, status, profile_enc, locale, email_verified_at, include_location,
                                      contact_after_days, last_proof_at, consent_version, consent_at)
               VALUES ($1, 'active', $2, $3, $4, $5, $6, $7, $8, $9)
               ON CONFLICT (user_id) DO UPDATE SET
                 profile_enc = EXCLUDED.profile_enc, locale = EXCLUDED.locale,
                 email_verified_at = EXCLUDED.email_verified_at, include_location = EXCLUDED.include_location,
                 contact_after_days = EXCLUDED.contact_after_days,
                 contact_due_at = CASE WHEN EXCLUDED.contact_after_days IS NOT NULL THEN self_care.contact_due_at END,
                 contact_queued_at = CASE WHEN EXCLUDED.contact_after_days IS NOT NULL THEN self_care.contact_queued_at END,
                 consent_version = EXCLUDED.consent_version, consent_at = EXCLUDED.consent_at, updated_at = NOW()""",
            user_id, encrypt_json(profile) if profile else None, resolve_locale(body.locale), verified_at,
            body.include_location, days, now, consent_version, consent_at,
        )

        # 거절 여부는 저장할 때마다 거절 기록에서 다시 읽는다 — 지웠다가 다시 넣어도 거절 상태가 유지된다.
        refused = {
            r["value_hash"]: r["refused_at"]
            for r in await db.fetch("SELECT value_hash, refused_at FROM self_care_refusals WHERE user_id = $1", user_id)
        }
        await db.execute("DELETE FROM self_care_contacts WHERE user_id = $1", user_id)
        for position, c in enumerate(contacts):
            refused_at = refused.get(keyed_hash(c["key"]))
            await db.execute(
                """INSERT INTO self_care_contacts (user_id, position, method, value_enc, status, status_at)
                   VALUES ($1, $2, $3, $4, $5, $6)""",
                user_id, position, c["method"], encrypt_json({"value": c["value"]}),
                "refused" if refused_at else "ok", refused_at,
            )

    logger.info("[셀프케어] %s user_id=%s 연락처=%d 날짜=%s", "등록" if old is None else "수정", user_id, len(contacts), days)
    return await get_self_care(db, user_id)


async def delete_self_care(db: asyncpg.Connection, user_id: int) -> None:
    """그만두기·탈퇴·대상자 기능 해제. 거절 기록은 남긴다(다시 등록해도 보내지 않으려고). 탈퇴하면 users와 함께 지워진다.

    이미 연락한 분이 있으면 무사 소식부터 넣는다 — 본인이 앱에서 한 일이고, 지우고 나면 보낼 주소가 없다.
    """
    await db.execute("SELECT 1 FROM self_care WHERE user_id = $1 FOR UPDATE", user_id)
    await outbox.queue_safe_mail(db, datetime.now(timezone.utc), user_id, leaving=True)
    await outbox.drop_waiting(db, user_id)
    await db.execute("DELETE FROM self_care_links WHERE user_id = $1 AND kind = 'alive'", user_id)
    await db.execute("DELETE FROM self_care WHERE user_id = $1", user_id)  # 연락처는 CASCADE
    await db.execute("DELETE FROM self_care_email_codes WHERE user_id = $1", user_id)


async def set_paused(db: asyncpg.Connection, user_id: int, paused: bool) -> str:
    """잠시 멈추기 / 다시 시작하기. 다시 시작하면 오늘부터 새로 센다."""
    if not await db.fetchval("SELECT 1 FROM self_care WHERE user_id = $1", user_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="등록되어 있지 않습니다")
    if paused:
        await db.execute(
            """UPDATE self_care SET status = 'paused', contact_due_at = NULL, contact_queued_at = NULL, updated_at = NOW()
                WHERE user_id = $1""",
            user_id,
        )
    else:
        # 멈춰 있을 때만 — 이미 쓰는 중에 불렸다고 세던 날짜를 지우면 안 된다.
        await db.execute(
            """UPDATE self_care SET status = 'active', missed_days = 0, contact_due_at = NULL, contact_queued_at = NULL,
                      last_proof_at = NOW(), updated_at = NOW()
                WHERE user_id = $1 AND status = 'paused'""",
            user_id,
        )
    return "paused" if paused else "active"
