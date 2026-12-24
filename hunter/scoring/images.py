"""把商品实拍图取下来，转成多模态消息能用的 data URL。

原则：
- 只读商品图，不碰闲鱼登录态；
- 有本地缓存，同一张图不重复下载；
- 单张限制大小，任何一张失败都跳过，不影响文字复核。
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
from pathlib import Path
from typing import Awaitable, Callable, Optional

import httpx

from hunter import httpclient
from hunter.config import PATHS

MAX_IMAGE_BYTES = 2 * 1024 * 1024
MAX_IMAGES_HARD = 5
_UA = ("Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/122.0 Mobile Safari/537.36")
FetchOne = Callable[[str], Awaitable[Optional[tuple[bytes, str]]]]


def _mime(data: bytes, header: str = "") -> str:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    header = (header or "").split(";")[0].strip().lower()
    if header.startswith("image/"):
        return header
    return "image/jpeg"


def _ext(mime: str) -> str:
    return {
        "image/jpeg": "jpg",
        "image/png": "png",
        "image/webp": "webp",
        "image/gif": "gif",
    }.get(mime, "jpg")


def _normalize_url(url: str) -> str:
    url = (url or "").strip()
    if url.startswith("//"):
        return "https:" + url
    return url


def _cache_file(url: str, cache_dir: Path) -> Optional[Path]:
    digest = hashlib.sha1(url.encode("utf-8")).hexdigest()
    for ext in ("jpg", "png", "webp", "gif"):
        path = cache_dir / f"{digest}.{ext}"
        if path.exists() and path.stat().st_size > 0:
            return path
    return None


async def _http_fetch(url: str) -> Optional[tuple[bytes, str]]:
    headers = {
        "User-Agent": _UA,
        "Referer": "https://www.goofish.com/",
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
    }
    async with httpclient.async_client(timeout=12, follow_redirects=True) as client:
        response = await client.get(url, headers=headers)
        response.raise_for_status()
        data = response.content
    if not data or len(data) > MAX_IMAGE_BYTES:
        return None
    return data, _mime(data, response.headers.get("content-type", ""))


async def _load_one(url: str, cache_dir: Path, fetcher: FetchOne) -> Optional[tuple[bytes, str]]:
    cached = _cache_file(url, cache_dir)
    if cached is not None:
        return cached.read_bytes(), _mime(cached.read_bytes())
    try:
        got = await fetcher(url)
    except Exception:  # noqa: BLE001 - 单张图失败不影响整条复核
        return None
    if not got:
        return None
    data, mime = got
    if not data or len(data) > MAX_IMAGE_BYTES:
        return None
    cache_dir.mkdir(parents=True, exist_ok=True)
    (cache_dir / f"{hashlib.sha1(url.encode('utf-8')).hexdigest()}.{_ext(mime)}").write_bytes(data)
    return data, mime


async def fetch_image_data_urls(
    item: dict,
    *,
    limit: int = 3,
    fetcher: Optional[FetchOne] = None,
    cache_dir: Optional[Path] = None,
) -> list[str]:
    """返回 `data:image/...;base64,...` 列表；失败/超限自动截断。"""
    limit = max(0, min(int(limit or 0), MAX_IMAGES_HARD))
    if limit <= 0:
        return []
    urls: list[str] = []
    for raw in item.get("pics_json") or []:
        url = _normalize_url(str(raw))
        if url.startswith("http") and url not in urls:
            urls.append(url)
        if len(urls) >= MAX_IMAGES_HARD:
            break
    if not urls:
        return []
    directory = cache_dir or (PATHS.data / "image_cache")
    fetch = fetcher or _http_fetch
    results = await asyncio.gather(*(_load_one(url, directory, fetch) for url in urls[:limit]))
    data_urls: list[str] = []
    for got in results:
        if not got:
            continue
        data, mime = got
        data_urls.append(f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}")
    return data_urls
