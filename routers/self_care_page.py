"""/c/<토큰> — 셀프케어 메일의 버튼이 여는 웹 페이지. 앱이 없는 컴퓨터에서도 열리고 로그인이 없다.

⚠️ GET은 화면만 보여 준다. 메일 회사와 보안 프로그램이 링크를 미리 열어 보므로, 처리는 버튼을 눌러 보낸 POST에서만 한다.
"""
import logging
from datetime import datetime, timezone
from html import escape

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse

from database import get_db
from i18n.messages import get_message, resolve_locale
from services import self_care_alive, self_care_crypto, self_care_links
from services.self_care_mail import is_rtl

router = APIRouter(include_in_schema=False)

_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Robots-Tag": "noindex, nofollow",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'",
}
_STYLE = (
    "body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#f6f6fb;"
    "color:#1a1c1c;font:20px/1.6 system-ui,sans-serif}"
    "main{box-sizing:border-box;width:100%;max-width:440px;padding:32px;text-align:center}:lang(ko){word-break:keep-all}"
    "h1{margin:0 0 32px;font-size:18px;color:#4355b9}p{margin:0 0 12px}"
    "button{width:100%;min-height:64px;margin-top:20px;border:0;border-radius:16px;background:#4355b9;color:#fff;"
    "font:700 20px system-ui,sans-serif;cursor:pointer}button.quiet{background:#e3e5ee;color:#1a1c1c}"
)


def hide_token(path: str) -> str:
    return "/c/…" if path.startswith("/c/") else path


class HideLinkTokens(logging.Filter):
    """uvicorn 접속 로그의 인자는 (주소, 방법, 경로, 버전, 상태)다."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple) and len(record.args) == 5:
            record.args = (*record.args[:2], hide_token(str(record.args[2])), *record.args[3:])
        return True


def _page(locale: str, lines: list[str], *, button: str | None = None, quiet: bool = False, status: int = 200):
    brand = "안부" if resolve_locale(locale) == "ko_KR" else "Anbu"
    form = (f'<form method="post"><button{" class=quiet" if quiet else ""}>{escape(button)}</button></form>'
            if button else "")
    return HTMLResponse(
        f'<!doctype html><html lang="{resolve_locale(locale).replace("_", "-")}" dir="{"rtl" if is_rtl(locale) else "ltr"}">'
        f'<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{brand}</title><style>{_STYLE}</style></head><body><main><h1>{brand}</h1>"
        f'{"".join(f"<p>{escape(x)}</p>" for x in lines)}{form}</main></body></html>',
        status_code=status, headers=_HEADERS)


async def _link(token: str, db: asyncpg.Connection = Depends(get_db)) -> asyncpg.Record | None:
    if not self_care_crypto.is_enabled():
        raise HTTPException(status_code=404, detail="Not Found")
    return await self_care_links.find_link(db, token, datetime.now(timezone.utc))


def _expired(request: Request) -> HTMLResponse:
    """모르는 링크라 누구의 것인지 모른다 — 브라우저가 쓰는 언어로 적는다."""
    locale = request.headers.get("accept-language", "").split(",")[0].split(";")[0].strip()
    return _page(locale, [get_message(locale, "page_self_care_expired")], status=410)


async def _with_name(db: asyncpg.Connection, link: asyncpg.Record, key: str, otherwise: list[str]) -> list[str]:
    """이름이 들어가는 줄. 본인이 이미 그만뒀으면 이름이 남아 있지 않다."""
    name = await self_care_links.nickname(db, link["user_id"])
    return [get_message(link["locale"], key, name=name)] if name else otherwise


@router.api_route("/c/{token}", methods=["GET", "HEAD"])
async def show(request: Request, link: asyncpg.Record | None = Depends(_link), db: asyncpg.Connection = Depends(get_db)):
    if link is None:
        return _expired(request)
    if link["kind"] == "refuse":
        return _page(link["locale"], await _with_name(db, link, "page_self_care_refuse_ask", []),
                     button=get_message(link["locale"], "mail_self_care_refuse"), quiet=True)
    return _page(link["locale"], [get_message(link["locale"], "page_self_care_ask")],
                 button=get_message(link["locale"], "mail_self_care_ask_button"))


@router.post("/c/{token}")
async def press(request: Request, link: asyncpg.Record | None = Depends(_link), db: asyncpg.Connection = Depends(get_db)):
    if link is None:
        return _expired(request)
    locale, now = link["locale"], datetime.now(timezone.utc)
    if link["kind"] == "refuse":
        await self_care_links.refuse(db, link["user_id"], link["value_hash"], now)
        return _page(locale, await _with_name(db, link, "page_self_care_refuse_done", ["✓"]))
    contacted = await self_care_alive.confirm_from_mail(db, link["user_id"], now)
    if contacted is None:
        return _page(locale, [get_message(locale, "page_self_care_expired")], status=410)
    lines = ["page_self_care_done"] if contacted else ["page_self_care_done", "page_self_care_no_contact"]
    return _page(locale, [get_message(locale, k) for k in lines])
