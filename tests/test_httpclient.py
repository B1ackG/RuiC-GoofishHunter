"""共享 httpx 客户端：SSLContext 只建一次，避免每次请求在事件循环里重载证书。"""
from hunter import httpclient


class _FakeCtx:
    def get_ca_certs(self):
        return ["fake-ca"]


def test_shared_ssl_context_is_created_once(monkeypatch):
    calls = {"n": 0}
    ctx = _FakeCtx()

    def fake_create_default_context(*args, **kwargs):
        calls["n"] += 1
        return ctx

    monkeypatch.setattr(httpclient, "_context", None)
    monkeypatch.setattr(httpclient.ssl, "create_default_context", fake_create_default_context)
    first = httpclient.shared_ssl_context()
    second = httpclient.shared_ssl_context()
    assert first is ctx and second is ctx
    assert calls["n"] == 1


def test_async_client_reuses_shared_context(monkeypatch):
    seen = {}

    class FakeClient:
        def __init__(self, **kwargs):
            seen.update(kwargs)

    ctx = object()
    monkeypatch.setattr(httpclient, "shared_ssl_context", lambda: ctx)
    monkeypatch.setattr(httpclient.httpx, "AsyncClient", FakeClient)
    httpclient.async_client(timeout=5)
    assert seen == {"timeout": 5, "verify": ctx}

    custom = object()
    seen.clear()
    httpclient.async_client(timeout=5, verify=custom)
    assert seen == {"timeout": 5, "verify": custom}
