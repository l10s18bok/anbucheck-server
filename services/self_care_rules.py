"""셀프케어 입력 규칙 — 앱과 **같은 규칙**이어야 한다. 앱이 통과시킨 값을 서버가 거절하면 사용자는 이유를 알 수 없다.

앱 쪽 짝: lib/app/modules/self_care_setup/controllers/self_care_forms.dart (SelfCareEmailRule·SelfCareMessageForm),
self_care_entity.dart (SelfCareContact.key·한도).
"""
from __future__ import annotations

import re
import unicodedata

from fastapi import HTTPException, status

MIN_DAYS = 2
MAX_DAYS = 90
MAX_CONTACTS = 5

# 지금 켜 둔 연락 방법. 문자·전화는 발송 방법을 정한 뒤 나라 목록과 함께 켠다.
ENABLED_METHODS = ("email",)

# 앱은 눈에 보이는 글자 단위로 20자·500자를 센다. 파이썬은 코드포인트로 세어 힌디어·태국어·이모지에서 더 크게
# 나오므로, 정확한 길이는 앱에 맡기고 서버는 지나치게 긴 값만 막는다.
_NICKNAME_RAW_MAX = 20 * 5
_MESSAGE_RAW_MAX = 500 * 5

_EMAIL = re.compile(r"[!-?A-~]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")

# ⚠️ re.ASCII 필수 — 없으면 \w가 한글까지 포함해 "홈페이지naver.com"을 앱은 막고 서버는 통과시킨다.
_LINK = re.compile(
    r"https?://|www\.|(?<![@\w.-])[a-z0-9][a-z0-9-]*(\.[a-z0-9-]+)*\."
    r"(com|net|org|kr|jp|cn|tw|de|fr|es|it|nl|br|ru|sa|tr|pl|vn|th|se|in|io|co|me|ly|gl|gg|app|dev|xyz|info|biz"
    r"|link|shop|site|online|top|live)(?![a-z0-9-])",
    re.IGNORECASE | re.ASCII,
)


def bad_request(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=detail)


def clean_email(raw: str | None) -> str:
    """앞뒤 공백을 뗀 주소. 모양이 틀리면 400. 대소문자는 쓴 그대로 두고 비교할 때만 소문자로 본다."""
    email = (raw or "").strip()
    if not _EMAIL.fullmatch(email):
        raise bad_request("이메일 주소가 올바르지 않습니다")
    return email


def clean_nickname(raw: str | None) -> str:
    """메일 제목에 들어가므로 줄바꿈과 제어문자를 없앤다."""
    text = "".join(" " if unicodedata.category(c) == "Cc" else c for c in raw or "")
    text = " ".join(text.split())
    if not text or len(text) > _NICKNAME_RAW_MAX:
        raise bad_request("닉네임이 올바르지 않습니다")
    return text


def clean_message(raw: str | None) -> str:
    text = (raw or "").strip()
    if not text or len(text) > _MESSAGE_RAW_MAX:
        raise bad_request("전할 글이 올바르지 않습니다")
    if _LINK.search(text):
        raise bad_request("전할 글에 인터넷 주소를 넣을 수 없습니다")
    return text


def mail_note(note: str | None) -> str | None:
    """긴급 요청에 남긴 말 중 메일에 넣을 것. 인터넷 주소가 있으면 뺀다 — 급한 요청이라 거절하지 않고 나머지만 보낸다."""
    return None if not note or _LINK.search(note) else note


def clean_days(raw: int | None) -> int:
    if raw is None or not MIN_DAYS <= raw <= MAX_DAYS:
        raise bad_request("연락할 날짜가 올바르지 않습니다")
    return raw


def contact_key(method: str, value: str) -> str:
    """같은 곳인지 비교하는 값(이메일은 앱 SelfCareContact.key와 같다). 거절 기록도 이 값으로 찾는다.

    ⚠️ 문자·전화를 켤 때는 앱처럼 숫자만 남겨 비교하게 고친다.
    """
    return f"{method}:{value.lower()}"


def clean_contacts(raw: list, my_email: str) -> list[dict]:
    """연락받을 분 목록. 너무 많거나, 겹치거나, 내 이메일이 들어 있으면 400."""
    if len(raw) > MAX_CONTACTS:
        raise bad_request(f"연락받을 분은 {MAX_CONTACTS}곳까지 등록할 수 있습니다")
    contacts = []
    seen = {contact_key("email", my_email)}
    for c in raw:
        if c.method not in ENABLED_METHODS:
            raise bad_request("지원하지 않는 연락 방법입니다")
        value = clean_email(c.value)
        key = contact_key(c.method, value)
        if key in seen:
            raise bad_request("같은 연락처가 있거나 내 이메일과 같습니다")
        seen.add(key)
        contacts.append({"method": c.method, "value": value, "key": key})
    return contacts
