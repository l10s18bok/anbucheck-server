"""셀프케어 메일 속 링크(`/c/<토큰>`) — 본인의 [괜찮아요]와 연락받을 분의 [더 이상 받지 않기].

링크가 열린 것만으로는 아무것도 바뀌지 않는다(GET은 화면, POST가 처리). 메일 회사와 보안 프로그램이 링크를 미리
열어 보기 때문이다.

환경변수 `PUBLIC_BASE_URL`: 메일에 적을 이 서버의 주소(예: https://anbu.example.com). ⚠️ 없으면 링크가 든 메일을 만들지
않고 실패한다 — 눌러도 열리지 않는 메일을 보내지 않으려고.
"""
from __future__ import annotations

import hashlib
import os
import secrets
from datetime import datetime, timedelta

import asyncpg

from services.mail_service import MailError

# 본인이 한참 뒤에 눌러도 살아 있다는 확인이므로 연락한 뒤까지 넉넉히 둔다. 거절은 오래된 메일에서도 눌려야 한다.
TTL = {"alive": timedelta(days=30), "refuse": timedelta(days=365)}


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


async def make_link(
    db: asyncpg.Connection, user_id: int, kind: str, *, locale: str, now: datetime, value_hash: str | None = None
) -> str:
    base = os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
    if not base:
        raise MailError("PUBLIC_BASE_URL 미설정")
    token = secrets.token_urlsafe(24)
    await db.execute(
        """INSERT INTO self_care_links (token_hash, user_id, kind, value_hash, locale, expires_at)
           VALUES ($1, $2, $3, $4, $5, $6)""",
        _hash(token), user_id, kind, value_hash, locale, now + TTL[kind],
    )
    return f"{base}/c/{token}"


async def find_link(db: asyncpg.Connection, token: str, now: datetime) -> asyncpg.Record | None:
    return await db.fetchrow(
        "SELECT user_id, kind, value_hash, locale FROM self_care_links WHERE token_hash = $1 AND expires_at > $2",
        _hash(token), now)


async def nickname(db: asyncpg.Connection, user_id: int) -> str | None:
    from services.self_care_crypto import decrypt_json

    profile = await db.fetchval("SELECT profile_enc FROM self_care WHERE user_id = $1", user_id)
    return decrypt_json(profile).get("nickname") if profile else None


async def refuse(db: asyncpg.Connection, user_id: int, value_hash: str, now: datetime) -> None:
    """이 사용자 일로는 이 주소에 더 보내지 않는다. 사용자가 그만뒀다가 다시 등록해도 유지된다."""
    from services.self_care_crypto import decrypt_json, keyed_hash
    from services.self_care_rules import contact_key

    async with db.transaction():
        await db.execute(
            """INSERT INTO self_care_refusals (user_id, value_hash, refused_at) VALUES ($1, $2, $3)
               ON CONFLICT DO NOTHING""", user_id, value_hash, now)
        for c in await db.fetch(
            "SELECT id, method, value_enc FROM self_care_contacts WHERE user_id = $1 AND status = 'ok'", user_id
        ):
            if keyed_hash(contact_key(c["method"], decrypt_json(c["value_enc"])["value"])) == value_hash:
                await db.execute(
                    "UPDATE self_care_contacts SET status = 'refused', status_at = $2 WHERE id = $1", c["id"], now)
