"""셀프케어 암호화 — 이메일·닉네임·전할 글·위치는 암호문으로만 DB에 둔다.

환경변수 `SELF_CARE_ENC_KEY`: Fernet 열쇠. 바꿀 때는 **새 열쇠를 앞에** 쉼표로 이어 적는다("새열쇠,옛열쇠").
  만들기: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"

· 암호화는 맨 앞 열쇠로, 복호화는 적힌 열쇠 전부로 한다.
· 비교용 해시(keyed_hash)는 **맨 뒤 열쇠**로만 만든다 — 새 열쇠를 앞에 더해도 거절 기록이 그대로 맞는다.
⚠️ 열쇠를 잃으면 등록된 사람 전원의 연락처와 글을 읽을 수 없다. 맨 뒤 열쇠를 지우면 거절 기록이 무효가 되어
   받지 않겠다고 한 분께 다시 메일이 간다.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import time
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

logger = logging.getLogger(__name__)

# 이메일 인증을 마쳤다는 확인표의 유효 시간. 쓰다 만 등록을 다음 날 이어 할 수 있을 만큼만.
EMAIL_TOKEN_TTL_SECONDS = 24 * 3600


@lru_cache(maxsize=4)
def _load(raw: str) -> tuple[MultiFernet, bytes] | None:
    """(암호화 도구, 해시 열쇠). 열쇠가 없거나 잘못됐으면 None."""
    keys = [k.strip() for k in raw.split(",") if k.strip()]
    if not keys:
        return None
    try:
        return MultiFernet([Fernet(k) for k in keys]), base64.urlsafe_b64decode(keys[-1])
    except ValueError:
        logger.error("SELF_CARE_ENC_KEY 형식이 잘못되어 셀프케어를 끈다")
        return None


def _keys() -> tuple[MultiFernet, bytes]:
    loaded = _load(os.environ.get("SELF_CARE_ENC_KEY", ""))
    if loaded is None:
        raise RuntimeError("SELF_CARE_ENC_KEY가 없다")  # is_enabled()가 먼저 막는다
    return loaded


def is_enabled() -> bool:
    """셀프케어를 켤 수 있는가. 열쇠가 없으면 스위치가 켜져 있어도 끈다 — 평문으로 저장하지 않는다."""
    on = os.environ.get("SELF_CARE_ENABLED", "").strip().lower() in ("1", "true", "yes", "on")
    return on and _load(os.environ.get("SELF_CARE_ENC_KEY", "")) is not None


def encrypt_json(data: dict) -> str:
    return _keys()[0].encrypt(json.dumps(data, ensure_ascii=False).encode("utf-8")).decode("ascii")


def decrypt_json(value: str) -> dict:
    return json.loads(_keys()[0].decrypt(value.encode("ascii")))


def keyed_hash(value: str) -> str:
    """이메일·전화번호·인증번호 비교용. 종류가 적어 짐작할 수 있는 값이라 열쇠 없는 해시는 쓰지 않는다."""
    return hmac.new(_keys()[1], value.encode("utf-8"), hashlib.sha256).hexdigest()


def make_email_token(user_id: int, email: str) -> str:
    """이 사용자가 이 주소를 인증했다는 확인표(DB에 저장하지 않는다)."""
    return encrypt_json({
        "kind": "email", "user": user_id, "email": email.lower(),
        "exp": int(time.time()) + EMAIL_TOKEN_TTL_SECONDS,
    })


def is_valid_email_token(token: str | None, user_id: int, email: str) -> bool:
    try:
        data = decrypt_json(token or "")
    except (InvalidToken, ValueError):
        return False
    return (
        data.get("kind") == "email"
        and data.get("user") == user_id
        and data.get("email") == email.lower()
        and data.get("exp", 0) > time.time()
    )
