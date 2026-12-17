"""연락받을 분 주소의 @ 뒤쪽이 메일을 받는 곳인가(POST /self-care/check-email).

DNS만 조회한다 — 그 주소로 메일을 보내거나 그쪽 메일 서버에 접속하지 않으므로 받는 분은 알 수 없다. @ 앞쪽이 실제로
있는지는 확인하지 않는다.

⚠️ 막는 것은 "없는 곳"이라는 답을 **분명히 받았을 때뿐**이다. 시간 초과나 DNS 장애는 통과시킨다 — 우리 쪽 문제로 등록을
막지 않는다.
⚠️ 주소는 로그에 남기지 않는다.
"""
from __future__ import annotations

import asyncio
import logging

import dns.asyncresolver
import dns.exception
import dns.name
import dns.resolver

logger = logging.getLogger(__name__)

# 앱은 5초까지만 기다리고 통과시킨다(self_care_repository_impl.dart). 그 안에 답한다.
TIMEOUT_SECONDS = 3
# 조회하는 동안 요청이 DB 커넥션을 쥔다. DNS가 느려도 안부 수신이 쓸 커넥션을 다 차지하지 않게 묶고, 넘치면 통과시킨다.
_MAX_ASKING = 3
_asking = 0


async def can_receive(email: str) -> bool:
    global _asking
    if _asking >= _MAX_ASKING:
        return True
    _asking += 1
    try:
        return await asyncio.wait_for(_look_up(email.rpartition("@")[2]), TIMEOUT_SECONDS)
    except (dns.resolver.NXDOMAIN, dns.name.LabelTooLong, dns.name.NameTooLong):
        return False
    except Exception as e:  # noqa: BLE001 — 시간 초과·DNS 장애. 예외 글에는 주소가 들어 있어 종류만 적는다
        logger.warning("[셀프케어] 주소 조회 실패 — 통과시킴: %s", type(e).__name__)
        return True
    finally:
        _asking -= 1


async def _look_up(domain: str) -> bool:
    name = dns.name.from_text(domain)  # 끝에 점이 붙은 이름이라 서버의 내부 주소를 덧붙여 찾지 않는다
    resolver = dns.asyncresolver.Resolver()
    try:
        answer = await resolver.resolve(name, "MX")
        # "0 ." 하나뿐이면 메일을 받지 않는다는 선언이다(RFC 7505).
        return any(mx.exchange != dns.name.root for mx in answer)
    except dns.resolver.NoAnswer:
        pass
    # MX가 없으면 그 이름의 서버가 직접 받는다(RFC 5321 §5.1).
    for kind in ("A", "AAAA"):
        try:
            await resolver.resolve(name, kind)
            return True
        except dns.resolver.NoAnswer:
            continue
    return False
