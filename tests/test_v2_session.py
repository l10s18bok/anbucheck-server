"""v2 REST 발송이 인증 토큰·연결을 재사용하는가 — 실제 구글 호출 없음(HTTPAdapter.send를 가로챈다)."""
from __future__ import annotations

from datetime import datetime, timedelta

import requests
from google.oauth2.credentials import Credentials

from services import push_service


class _FakeApp:
    project_id = "test-project"

    def __init__(self, gcred):
        self._gcred = gcred
        self.credential = self

    def get_credential(self):
        return self._gcred


def test_v2_send_reuses_token_and_session(monkeypatch):
    refreshed = []

    class _Cred(Credentials):
        def refresh(self, request):  # 유효한 토큰이면 불리면 안 된다
            refreshed.append(1)
            super().refresh(request)

    # google-auth는 만료 시각을 naive UTC로 비교한다.
    gcred = _Cred(token="tok-1", expiry=datetime.utcnow() + timedelta(hours=1))
    monkeypatch.setattr(push_service, "_firebase_app", _FakeApp(gcred))
    monkeypatch.setattr(push_service, "_V2_SESSION", None)

    sent = []

    def fake_send(self, request, **kwargs):
        sent.append((id(self), request.headers.get("Authorization"), request.url))
        r = requests.Response()
        r.status_code = 200
        r._content = b"{}"
        r.request = request
        r.url = request.url
        return r

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", fake_send)

    for _ in range(3):
        status, _ = push_service._send_android_v2_blocking({"token": "x"})
        assert status == 200

    assert refreshed == []  # 건마다 토큰을 새로 받지 않는다
    assert len({s[0] for s in sent}) == 1  # 같은 어댑터(연결 풀)를 쓴다
    assert all(s[1] == "Bearer tok-1" for s in sent)
    assert all(s[2].endswith("/v1/projects/test-project/messages:send") for s in sent)
    assert push_service._V2_SESSION is push_service._v2_session()
