"""/api/v1/self-care — "나를 위한 안부"(셀프케어) 요청 모양.

여기서는 크기만 막는다. 뜻이 있는 검사(링크·중복·내 이메일과 같음 등)는 services.self_care_service가 한다.
"""
from pydantic import BaseModel, Field


class SelfCareContactIn(BaseModel):
    method: str = Field(..., max_length=20)
    value: str = Field(..., max_length=254)
    country: str | None = Field(default=None, max_length=2)


class SelfCareIn(BaseModel):
    # ⚠️ 빈 목록은 "다른 사람에게 연락하지 않기"(solo)다 — 저장돼 있던 이메일·글을 지운다.
    # 그래서 기본값을 두지 않는다(빠뜨린 요청이 저장된 글을 지우면 안 된다).
    contacts: list[SelfCareContactIn] = Field(..., max_length=20)
    my_email: str | None = Field(default=None, max_length=254)
    nickname: str | None = Field(default=None, max_length=200)
    message: str | None = Field(default=None, max_length=5000)
    contact_after_days: int | None = None
    include_location: bool = True
    locale: str | None = Field(default=None, max_length=32)
    email_token: str | None = Field(default=None, max_length=2000)
    consent_version: int | None = Field(default=None, ge=1, le=10000)


class VerifyEmailIn(BaseModel):
    email: str = Field(..., max_length=254)
    locale: str | None = Field(default=None, max_length=32)


class VerifyEmailOut(BaseModel):
    cooldown: int  # 다시 받을 수 있을 때까지(초)
    expires: int   # 번호가 유효한 시간(초)


class ConfirmEmailIn(BaseModel):
    email: str = Field(..., max_length=254)
    code: str = Field(..., max_length=20)


class ConfirmEmailOut(BaseModel):
    token: str  # PUT /self-care의 email_token


class CheckEmailIn(BaseModel):
    email: str = Field(..., max_length=254)


class CheckEmailOut(BaseModel):
    deliverable: bool


class PreviewOut(BaseModel):
    subject: str
    body: str


class SendMessageIn(BaseModel):
    message: str | None = Field(default=None, max_length=5000)  # 없으면 저장된 글


class ConfirmAliveIn(BaseModel):
    locale: str | None = Field(default=None, max_length=32)
