"""셀프케어 메일의 제목과 본문 — 본인에게 묻는 메일, 연락 메일, 저장된 메시지 메일, 도움 요청 메일, 시험 메일.

글자만 있는 본문과 단순한 HTML을 함께 만든다. 그림·열람 추적은 넣지 않는다(스팸으로 분류되기 쉽다).
문구는 확정본이다(앱 저장소 `.ref/나를-위한-안부-최종보고.md` §3). ⚠️ 받는 분께 시키는 말투("…해 주세요")와 긴급 번호
안내를 넣지 말 것.
⚠️ 닉네임·전할 글은 사용자가 쓴 것이다 — HTML에는 반드시 escape해서 넣는다.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from html import escape

from i18n.dates import month_day, month_day_time
from i18n.messages import MESSAGES, get_message, resolve_locale

_LINK = "color:#4355b9"
_BUTTON = ("display:inline-block;padding:16px 32px;border-radius:14px;background:#4355b9;color:#ffffff;"
           "font-size:18px;font-weight:700;text-decoration:none")
_QUOTE = "margin:0 0 20px;padding:16px;border-radius:12px;background:#f1f2f8;white-space:pre-wrap"
_SMALL = "margin:40px 0 0;font-size:14px"


@dataclass(frozen=True)
class Mail:
    subject: str
    text: str
    html: str


def is_rtl(locale: str) -> bool:
    return resolve_locale(locale).startswith("ar")


def _html(locale: str, parts: list[str]) -> str:
    lang = resolve_locale(locale).replace("_", "-")
    direction = "rtl" if is_rtl(locale) else "ltr"
    wrap = ";word-break:keep-all" if lang == "ko-KR" else ""  # 일본어·중국어에 넣으면 줄이 바뀌지 않는다
    return (f'<!doctype html><html lang="{lang}" dir="{direction}"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1"></head>'
            '<body style="margin:0;padding:24px;font-family:sans-serif;font-size:16px;line-height:1.6;color:#1a1c1c">'
            f'<div style="max-width:560px;margin:0 auto{wrap}">{"".join(parts)}</div></body></html>')


def _p(text: str) -> str:
    return f'<p style="margin:0 0 20px">{escape(text).replace(chr(10), "<br>")}</p>'


def _a(url: str | None, label: str, style: str = _LINK) -> str:
    if url is None:
        return f'<span style="{style};text-decoration:underline">{escape(label)}</span>'
    return f'<a href="{escape(url)}" style="{style}">{escape(label)}</a>'


def ask_mail(locale: str, nickname: str, missed: int, contact_day: date, *, last: bool, url: str) -> Mail:
    """본인에게 "괜찮으세요?". contact_day는 연락하는 날(마지막 날의 다음 날). last면 그날이 내일이다."""
    key = "mail_self_care_ask_days"
    if missed == 1 and f"{key}_one" in MESSAGES[resolve_locale(locale)]:
        key = f"{key}_one"
    days = get_message(locale, key, days=missed)
    body = get_message(locale, "mail_self_care_ask_tomorrow" if last else "mail_self_care_ask_by",
                       date=month_day(locale, contact_day))
    button = get_message(locale, "mail_self_care_ask_button")
    return Mail(
        subject=get_message(locale, "mail_self_care_ask_subject", name=nickname),
        text=f"{days}\n\n{body}\n\n[{button}]\n{url}\n",
        html=_html(locale, [_p(days), _p(body), f'<p style="margin:28px 0">{_a(url, button, _BUTTON)}</p>']),
    )


def contact_mail(
    locale: str, nickname: str, missed: int, message: str, *, location: tuple[str | None, datetime] | None,
    refuse_url: str | None
) -> Mail:
    """소식이 끊겨 연락받을 분께."""
    return _to_contact(
        locale, nickname, message, location, refuse_url,
        subject=get_message(locale, "mail_self_care_contact_subject", name=nickname, days=missed),
        intro=get_message(locale, "mail_self_care_contact_intro", name=nickname, days=missed))


def message_mail(
    locale: str, nickname: str, message: str, *, saved: bool, location: tuple[str, datetime] | None, refuse_url: str
) -> Mail:
    """본인이 [저장된 메시지 보내기]를 눌러 연락받을 분께. 이번에만 고쳐 쓴 글이면(saved=False) "미리 저장해 둔 글"이라고
    적지 않는다."""
    intro = get_message(locale, "mail_self_care_message_intro", name=nickname)
    if saved:
        intro += "\n" + get_message(locale, "mail_self_care_message_saved", name=nickname)
    return _to_contact(
        locale, nickname, message, location, refuse_url,
        subject=get_message(locale, "mail_self_care_message_subject", name=nickname), intro=intro)


def trial_mail(
    locale: str, nickname: str, days: int, message: str, *, location: tuple[str, datetime] | None
) -> Mail:
    """연락받을 분께 갈 메일을 본인이 미리 받아 보는 것. 제목에도 시험임을 적고, 거절은 누를 수 없게 글자로만 둔다."""
    mark = get_message(locale, "mail_self_care_test_mark")
    subject = get_message(locale, "mail_self_care_contact_subject", name=nickname, days=days)
    return _to_contact(
        locale, nickname, message, location, None, subject=f"[{mark}] {subject}",
        intro=get_message(locale, "mail_self_care_contact_intro", name=nickname, days=days),
        above=get_message(locale, "mail_self_care_test_intro"))


def sos_mail(
    locale: str, nickname: str, at: datetime, note: str | None, saved: str, *,
    location: tuple[str, datetime] | None, refuse_url: str
) -> Mail:
    """본인이 [도움이 필요해요]를 눌러 연락받을 분께. 위치는 누른 순간의 것이라 "마지막으로 저장한 위치" 설명을 넣지 않는다.
    남긴 말이나 위치가 없으면 그 줄을 뺀다."""
    intro = get_message(locale, "mail_self_care_sos_intro", name=nickname, time=month_day_time(locale, at))
    below = get_message(locale, "mail_self_care_message_saved", name=nickname)
    blocks = [(intro, f'<p style="margin:0 0 20px;font-weight:700">{escape(intro)}</p>')]
    if note:
        blocks.append(_quote(note))
    if location:
        blocks.append(_where(locale, location, "mail_self_care_sos_location"))
    return _mail(
        locale, get_message(locale, "mail_self_care_sos_subject", name=nickname),
        [*blocks, (below, _p(below)), _quote(saved), _refuse(locale, refuse_url)])


def _to_contact(
    locale: str, nickname: str, message: str, location: tuple[str | None, datetime] | None, refuse_url: str | None, *,
    subject: str, intro: str, above: str | None = None
) -> Mail:
    """location은 (지도 주소, 저장한 시각 — 본인 시간대). 글 상자 밖에 둬서 글 속 주소와 섞이지 않게 한다.
    주소가 None이면(미리 보기, 시험 메일의 거절) 누를 수 없는 글자로만 적는다."""
    blocks = [(intro, _p(intro)), _quote(message)]
    if above:
        blocks.insert(0, (above, f'<p style="margin:0 0 28px;font-weight:700;color:#4355b9">{escape(above)}</p>'))
    if location:
        blocks.append(_where(
            locale, location, "mail_self_care_location_link",
            get_message(locale, "mail_self_care_location_note", name=nickname)))
    return _mail(locale, subject, [*blocks, _refuse(locale, refuse_url)])


# 메일의 한 덩어리 — (글자 본문, HTML)

def _quote(message: str) -> tuple[str, str]:
    return f"─────────\n{message}\n─────────", f'<div style="{_QUOTE}" dir="auto">{escape(message)}</div>'


def _where(locale: str, location: tuple[str | None, datetime], label_key: str, note: str = "") -> tuple[str, str]:
    url, at = location
    label, when = get_message(locale, label_key), month_day_time(locale, at)
    return (
        "\n".join(x for x in (f"📍 {label} · {when}", url, note) if x),
        f'<p style="margin:0 0 20px">📍 {_a(url, label)} · {escape(when)}{"<br>" if note else ""}{escape(note)}</p>')


def _refuse(locale: str, url: str | None) -> tuple[str, str]:
    label = get_message(locale, "mail_self_care_refuse")
    return f"[{label}]\n{url}\n" if url else f"{label}\n", f'<p style="{_SMALL}">{_a(url, label, "color:#6b6f7a")}</p>'


def _mail(locale: str, subject: str, blocks: list[tuple[str, str]]) -> Mail:
    return Mail(subject=subject, text="\n\n".join(t for t, _ in blocks), html=_html(locale, [h for _, h in blocks]))
