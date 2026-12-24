"""联网查价：AI 没给出一手价时，用型号搜一次公开报价。

设计边界：
- 只读搜索，不登录电商、不抓详情页，只拿搜索 API 返回的标题/摘要/链接；
- 搜索失败、超时、没配置 Key 一律当没有，不影响 AI 复核；
- 搜到的价格不直接信，交给提取模型按「同型号、全新整机」口径收敛后再入库。

默认用 DeepSeek 官方搜索（复用 llm_base_url + llm_api_key，不需要额外搜索 Key）；
博查（中文电商）、Tavily、Serper 保留为可选。
"""
from __future__ import annotations

import os
import re
from typing import Any, Optional

import httpx

from hunter import httpclient

DEFAULT_TIMEOUT = 12.0
MAX_RESULTS = 8
DEFAULT_PROVIDER = "deepseek"
PROVIDERS = ("deepseek", "bocha", "tavily", "serper")
PROVIDER_LABELS = {
    "deepseek": "DeepSeek 官方搜索（复用 AI Key）",
    "bocha": "博查（中文电商）",
    "tavily": "Tavily",
    "serper": "Serper（Google）",
}

_DEEPSEEK_SEARCH_PATH = "/v1/tools/search"
_BOCHA_URLS = (
    "https://api.bocha.cn/v1/web-search",
    "https://api.bochaai.com/v1/web-search",
)
_TAVILY_URL = "https://api.tavily.com/search"
_SERPER_URL = "https://google.serper.dev/search"


def _llm_key(settings: dict[str, str]) -> str:
    return (
        settings.get("llm_api_key")
        or os.getenv("HUNTER_LLM_API_KEY")
        or os.getenv("DEEPSEEK_API_KEY")
        or os.getenv("OPENAI_API_KEY")
        or ""
    )


def _search_key(settings: dict[str, str]) -> str:
    return settings.get("search_api_key") or os.getenv("HUNTER_SEARCH_API_KEY") or ""


def _api_key(settings: dict[str, str]) -> str:
    return _llm_key(settings) if provider(settings) == "deepseek" else _search_key(settings)


def _base_url(settings: dict[str, str]) -> str:
    return (settings.get("llm_base_url") or "https://api.deepseek.com").strip().rstrip("/")


def is_official_deepseek(base_url: str) -> bool:
    return "deepseek.com" in (base_url or "").lower()


def deepseek_search_url(settings: dict[str, str]) -> str:
    """DeepSeek Search 与 Chat 共用 Key，但路径是 /v1/tools/search。"""
    base = _base_url(settings)
    for suffix in ("/chat/completions", "/tools/search"):
        if base.endswith(suffix):
            base = base[: -len(suffix)].rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3].rstrip("/")
    return f"{base}{_DEEPSEEK_SEARCH_PATH}"


def enabled(settings: dict[str, str]) -> bool:
    if settings.get("search_enabled", "1") != "1":
        return False
    if provider(settings) == "deepseek":
        return bool(_llm_key(settings)) and is_official_deepseek(_base_url(settings))
    return bool(_search_key(settings))


def provider(settings: dict[str, str]) -> str:
    name = (settings.get("search_provider") or DEFAULT_PROVIDER).strip().lower()
    return name if name in PROVIDERS else DEFAULT_PROVIDER


def _limit(settings: dict[str, str]) -> int:
    try:
        return max(1, min(int(settings.get("search_max_results") or 5), MAX_RESULTS))
    except (TypeError, ValueError):
        return 5


def build_query(model_name: str, title: str = "") -> str:
    """搜索词：型号优先；没有型号就清洗标题。"""
    base = (model_name or "").strip()
    if not base:
        base = re.sub(
            r"【[^】]*】|\[[^\]]*\]|（[^）]*）|\([^)]*\)|"
            r"包邮|自用|闲置|二手|全新|仅拆|国行|现货|急出|出个|转让|捡漏",
            " ",
            title or "",
        )
        base = re.sub(r"\s+", " ", base).strip()
    if not base:
        return ""
    # 「京东自营」比泛泛的「京东 天猫」更容易命中官方页面价，实测能避开淘宝加价链接
    return f"{base[:60]} 京东自营 价格"[:120]


def _clean(value: Any, limit: int) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()[:limit]


def _row(title: Any, url: Any, snippet: Any, limit: int = 500) -> Optional[dict]:
    title_text = _clean(title, 120)
    url_text = _clean(url, 300)
    snippet_text = _clean(snippet, limit)
    if not title_text and not snippet_text:
        return None
    return {"title": title_text, "url": url_text, "snippet": snippet_text}


def _dedupe(rows: list[dict]) -> list[dict]:
    seen: set[str] = set()
    out: list[dict] = []
    for row in rows:
        key = row["url"] or row["title"]
        if key and key in seen:
            continue
        seen.add(key)
        out.append(row)
    return out


async def _deepseek(query: str, key: str, limit: int,
                    settings: dict[str, str]) -> list[dict]:
    body = {"query": query.strip()[:128], "count": limit, "need_content": False}
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    async with httpclient.async_client(timeout=DEFAULT_TIMEOUT) as client:
        response = await client.post(deepseek_search_url(settings), json=body, headers=headers)
        response.raise_for_status()
        data = response.json()
    items = data.get("results") or (data.get("data") or {}).get("results") or []
    rows = [
        _row(item.get("title"), item.get("url"),
             item.get("summary") or item.get("snippet") or item.get("content"), limit=700)
        for item in items[:limit] if isinstance(item, dict)
    ]
    return _dedupe([row for row in rows if row])


async def _bocha(query: str, key: str, limit: int) -> list[dict]:
    body = {"query": query, "summary": True, "freshness": "noLimit", "count": limit}
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    last_error: Optional[Exception] = None
    for url in _BOCHA_URLS:
        try:
            async with httpclient.async_client(timeout=DEFAULT_TIMEOUT) as client:
                response = await client.post(url, json=body, headers=headers)
                response.raise_for_status()
                data = response.json()
            if int(data.get("code") or 200) != 200:
                raise RuntimeError(data.get("msg") or f"博查返回 {data.get('code')}")
            pages = (
                ((data.get("data") or {}).get("webPages") or {}).get("value")
                or (data.get("webPages") or {}).get("value")
                or []
            )
            rows = [_row(page.get("name"), page.get("url"),
                          page.get("summary") or page.get("snippet"))
                    for page in pages[:limit]]
            return _dedupe([row for row in rows if row])
        except Exception as exc:  # noqa: BLE001 - 换下一个域名再试
            last_error = exc
            continue
    raise last_error or RuntimeError("博查没有返回")


async def _tavily(query: str, key: str, limit: int) -> list[dict]:
    body = {
        "query": query,
        "search_depth": "basic",
        "max_results": limit,
        "include_answer": False,
        "topic": "general",
        "country": "china",
        "language": "zh-cn",
    }
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    async with httpclient.async_client(timeout=DEFAULT_TIMEOUT) as client:
        response = await client.post(_TAVILY_URL, json=body, headers=headers)
        response.raise_for_status()
        data = response.json()
    rows = [_row(item.get("title"), item.get("url"), item.get("content"))
            for item in (data.get("results") or [])[:limit]]
    return _dedupe([row for row in rows if row])


async def _serper(query: str, key: str, limit: int) -> list[dict]:
    body = {"q": query, "gl": "cn", "hl": "zh-cn", "num": limit}
    headers = {"X-API-KEY": key, "Content-Type": "application/json"}
    async with httpclient.async_client(timeout=DEFAULT_TIMEOUT) as client:
        response = await client.post(_SERPER_URL, json=body, headers=headers)
        response.raise_for_status()
        data = response.json()
    rows: list[dict] = []
    for item in (data.get("organic") or [])[:limit]:
        rows.append(_row(item.get("title"), item.get("link"), item.get("snippet")))
    for item in (data.get("shopping") or [])[: max(0, limit - len(rows))]:
        if not isinstance(item, dict):
            continue
        snippet = " ".join(str(part) for part in (item.get("source"), item.get("price"))
                           if part).strip()
        rows.append(_row(item.get("title"), item.get("link"), snippet))
    return _dedupe([row for row in rows if row])


async def search(query: str, settings: dict[str, str], *,
                 limit: Optional[int] = None) -> list[dict]:
    """返回 [{title, url, snippet}]；调用方负责捕获异常和降级。"""
    if not query.strip() or not enabled(settings):
        return []
    key = _api_key(settings)
    count = max(1, min(int(limit or _limit(settings)), MAX_RESULTS))
    name = provider(settings)
    if name == "deepseek":
        if not is_official_deepseek(_base_url(settings)):
            return []
        return await _deepseek(query, key, count, settings)
    if name == "tavily":
        return await _tavily(query, key, count)
    if name == "serper":
        return await _serper(query, key, count)
    return await _bocha(query, key, count)


def format_results(results: list[dict], limit: int = 1800) -> str:
    """压成给提取模型看的紧凑文本，控制 prompt 预算。"""
    blocks: list[str] = []
    used = 0
    for index, row in enumerate(results, 1):
        block = f"[{index}] {row.get('title', '')}\n{row.get('url', '')}\n{row.get('snippet', '')}"
        if used + len(block) > limit:
            break
        blocks.append(block)
        used += len(block)
    return "\n\n".join(blocks)
