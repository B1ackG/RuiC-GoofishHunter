"""联网查价：DeepSeek/博查/Tavily/Serper 的响应归一化与开关。"""
import asyncio

import httpx
import pytest

from hunter.scoring import websearch


class _FakeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.text = ""

    def raise_for_status(self):
        if self.status_code >= 400:
            request = httpx.Request("POST", "https://api.example.com")
            raise httpx.HTTPStatusError(
                "bad", request=request,
                response=httpx.Response(self.status_code, request=request),
            )

    def json(self):
        return self._payload


def _fake_client(monkeypatch, payload):
    class FakeClient:
        last_url = ""
        last_headers = None
        last_body = None

        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url, json=None, headers=None):
            FakeClient.last_url = url
            FakeClient.last_headers = headers
            FakeClient.last_body = json
            return _FakeResponse(payload)

    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)
    return FakeClient


def _clear_keys(monkeypatch):
    for key in ("HUNTER_LLM_API_KEY", "DEEPSEEK_API_KEY",
                "HUNTER_SEARCH_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(key, raising=False)


def test_build_query_prefers_model():
    assert "狼途 GK65" in websearch.build_query("狼途 GK65", "出个键盘")
    assert "价格" in websearch.build_query("狼途 GK65")
    assert websearch.build_query("", "【包邮】狼途 GK65 三模键盘 闲置") == (
        "狼途 GK65 三模键盘 京东自营 价格"
    )


def test_provider_defaults_to_deepseek():
    assert websearch.provider({}) == "deepseek"
    assert websearch.provider({"search_provider": "bogus"}) == "deepseek"
    assert websearch.provider({"search_provider": "Tavily"}) == "tavily"


def test_enabled_requires_key(monkeypatch):
    _clear_keys(monkeypatch)
    assert websearch.enabled({"search_provider": "bocha", "search_api_key": "k"}) is True
    assert websearch.enabled({"search_provider": "bocha", "search_api_key": ""}) is False
    assert websearch.enabled({
        "search_provider": "bocha", "search_api_key": "k", "search_enabled": "0",
    }) is False

    assert websearch.enabled({
        "search_provider": "deepseek", "llm_api_key": "sk",
        "llm_base_url": "https://api.deepseek.com",
    }) is True
    assert websearch.enabled({
        "search_provider": "deepseek", "llm_api_key": "",
        "llm_base_url": "https://api.deepseek.com",
    }) is False
    assert websearch.enabled({
        "search_provider": "deepseek", "llm_api_key": "sk",
        "llm_base_url": "https://api.openai.com/v1",
    }) is False


@pytest.mark.parametrize("base", [
    "https://api.deepseek.com",
    "https://api.deepseek.com/",
    "https://api.deepseek.com/v1",
    "https://api.deepseek.com/v1/",
    "https://api.deepseek.com/v1/chat/completions",
    "https://api.deepseek.com/v1/tools/search",
])
def test_deepseek_search_url_dedupes_v1(base):
    assert websearch.deepseek_search_url({"llm_base_url": base}) == (
        "https://api.deepseek.com/v1/tools/search"
    )


def test_deepseek_normalizes_results(monkeypatch):
    payload = {"results": [{
        "title": "狼途 GK65", "url": "https://item.jd.com/1",
        "snippet": "短摘要", "summary": "京东自营 99.9 元，" + "详情" * 100,
    }]}
    client = _fake_client(monkeypatch, payload)
    rows = asyncio.run(websearch.search(
        "狼途 GK65 价格",
        {"search_enabled": "1", "search_provider": "deepseek",
         "llm_api_key": "sk-llm", "llm_base_url": "https://api.deepseek.com",
         "search_max_results": "5"},
    ))
    assert client.last_url == "https://api.deepseek.com/v1/tools/search"
    assert client.last_headers["Authorization"] == "Bearer sk-llm"
    assert client.last_body["count"] == 5
    assert rows[0]["snippet"].startswith("京东自营 99.9 元")
    assert len(rows[0]["snippet"]) <= 700


def test_deepseek_requires_official_base(monkeypatch):
    called = {"n": 0}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            called["n"] += 1

    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)
    settings = {
        "search_provider": "deepseek", "llm_api_key": "sk",
        "llm_base_url": "https://api.openai.com/v1",
    }
    assert websearch.enabled(settings) is False
    assert asyncio.run(websearch.search("x", settings)) == []
    assert called["n"] == 0


def test_bocha_normalizes_web_pages(monkeypatch):
    payload = {"code": 200, "data": {"webPages": {"value": [
        {"name": "狼途 GK65", "url": "https://item.jd.com/1",
         "summary": "京东自营 99.9 元", "snippet": "..."},
    ]}}}
    _fake_client(monkeypatch, payload)
    rows = asyncio.run(websearch.search(
        "狼途 GK65 价格",
        {"search_enabled": "1", "search_api_key": "k", "search_provider": "bocha"},
    ))
    assert rows == [{"title": "狼途 GK65", "url": "https://item.jd.com/1",
                     "snippet": "京东自营 99.9 元"}]


def test_tavily_normalizes_results(monkeypatch):
    payload = {"results": [
        {"title": "狼途 GK65", "url": "https://example.com/gk65", "content": "参考价 99.9 元"},
    ]}
    _fake_client(monkeypatch, payload)
    rows = asyncio.run(websearch.search(
        "狼途 GK65 价格",
        {"search_enabled": "1", "search_api_key": "k", "search_provider": "tavily"},
    ))
    assert rows[0]["title"] == "狼途 GK65"
    assert "99.9" in rows[0]["snippet"]


def test_serper_merges_organic_and_shopping(monkeypatch):
    payload = {
        "organic": [{"title": "狼途 GK65", "link": "https://example.com/1",
                     "snippet": "三模机械键盘"}],
        "shopping": [{"title": "狼途 GK65 京东", "link": "https://item.jd.com/2",
                      "source": "京东", "price": "¥99.9"}],
    }
    _fake_client(monkeypatch, payload)
    rows = asyncio.run(websearch.search(
        "狼途 GK65 价格",
        {"search_enabled": "1", "search_api_key": "k", "search_provider": "serper"},
    ))
    assert len(rows) == 2
    assert "¥99.9" in rows[1]["snippet"]


def test_search_without_key_returns_empty(monkeypatch):
    _clear_keys(monkeypatch)
    called = {"n": 0}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            called["n"] += 1

    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)
    rows = asyncio.run(websearch.search(
        "x", {"search_provider": "bocha", "search_api_key": ""},
    ))
    assert rows == [] and called["n"] == 0

    rows = asyncio.run(websearch.search("x", {
        "search_provider": "deepseek", "llm_api_key": "",
        "llm_base_url": "https://api.deepseek.com",
    }))
    assert rows == [] and called["n"] == 0


def test_format_results_respects_budget():
    rows = [{"title": f"标题 {i}", "url": f"https://e.com/{i}", "snippet": "描述" * 100}
            for i in range(5)]
    text = websearch.format_results(rows, limit=300)
    assert len(text) <= 400
    assert text.startswith("[1]")
