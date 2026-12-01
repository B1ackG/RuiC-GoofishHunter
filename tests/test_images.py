"""实拍图抓取：缓存、失败跳过、数量上限。"""
import asyncio

from hunter.scoring import images


def test_fetch_image_data_urls_uses_cache_and_limit(tmp_path):
    item = {"pics_json": ["https://img/a.jpg", "https://img/b.jpg", "https://img/c.jpg"]}
    calls = []

    async def fetcher(url):
        calls.append(url)
        return b"\xff\xd8\xff" + b"x" * 10, "image/jpeg"

    first = asyncio.run(images.fetch_image_data_urls(
        item, limit=2, fetcher=fetcher, cache_dir=tmp_path
    ))
    assert len(first) == 2
    assert all(url.startswith("data:image/jpeg;base64,") for url in first)
    assert len(calls) == 2

    second = asyncio.run(images.fetch_image_data_urls(
        item, limit=2, fetcher=fetcher, cache_dir=tmp_path
    ))
    assert len(second) == 2
    assert len(calls) == 2  # 第二遍全走缓存


def test_fetch_skips_broken_images(tmp_path):
    async def fetcher(url):
        if "bad" in url:
            raise RuntimeError("404")
        return b"\x89PNG\r\n\x1a\n" + b"y" * 10, "image/png"

    got = asyncio.run(images.fetch_image_data_urls(
        {"pics_json": ["https://img/bad.jpg", "https://img/good.png"]},
        limit=3, fetcher=fetcher, cache_dir=tmp_path,
    ))
    assert len(got) == 1
    assert got[0].startswith("data:image/png;base64,")


def test_fetch_returns_empty_without_urls(tmp_path):
    assert asyncio.run(images.fetch_image_data_urls({}, limit=3, cache_dir=tmp_path)) == []
    assert asyncio.run(images.fetch_image_data_urls(
        {"pics_json": ["https://img/a.jpg"]}, limit=0, cache_dir=tmp_path
    )) == []
