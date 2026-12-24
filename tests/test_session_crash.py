"""详情抓取：Windows + Edge 无头下 new_page 会 Target crashed，应走常驻页并重建。"""
import asyncio

import pytest

from hunter.goofish.session import (
    BrowserHub,
    INIT_SCRIPT,
    _is_target_crash,
    _safe_page_url,
)


class _Resp:
    def __init__(self, payload):
        self._payload = payload

    async def json(self):
        return self._payload


class _Ready:
    def __init__(self, result):
        self._result = result

    def __await__(self):
        async def inner():
            return self._result
        return inner().__await__()


class _Info:
    def __init__(self, payload):
        self.value = _Ready(_Resp(payload))


class _Expect:
    def __init__(self, payload):
        self._info = _Info(payload)

    async def __aenter__(self):
        return self._info

    async def __aexit__(self, *args):
        return False


class _FakePage:
    def __init__(self, owner, *, crash_goto=False):
        self.owner = owner
        self.url = "https://www.goofish.com/search?q=x"
        self._crash_goto = crash_goto
        self.closed = False
        self.gotos = []

    def is_closed(self):
        return self.closed

    def on(self, event, cb):
        self.owner.page_events.append(event)

    def expect_response(self, predicate, timeout=0):
        self.owner.expected += 1
        return _Expect(self.owner.payload)

    async def goto(self, url, **kwargs):
        self.gotos.append(url)
        self.owner.gotos.append(url)
        if self._crash_goto:
            self._crash_goto = False
            raise RuntimeError("Page.goto: Target crashed")
        self.url = url

    async def close(self):
        self.closed = True
        self.owner.closed += 1


class _FakeCtx:
    def __init__(self, owner):
        self.owner = owner
        self.pages = [owner.resident]

    async def new_page(self):
        self.owner.new_pages += 1
        raise RuntimeError("BrowserContext.new_page: Target crashed ")


def test_is_target_crash_detects_playwright_message():
    assert _is_target_crash(RuntimeError("BrowserContext.new_page: Target crashed "))
    assert _is_target_crash(RuntimeError("Target closed"))
    assert not _is_target_crash(RuntimeError("timeout 30000ms"))
    assert _safe_page_url(None) == ""


def test_init_script_cannot_throw_out_of_iife():
    assert INIT_SCRIPT.strip().startswith("(() => {")
    assert "try" in INIT_SCRIPT
    from hunter.goofish import session as session_mod
    from pathlib import Path

    source = Path(session_mod.__file__).read_text(encoding="utf-8")
    assert "--disable-gpu" in source
    assert "--disable-extensions" in source


@pytest.fixture(autouse=True)
def _fast_sleep(monkeypatch):
    async def instant(*_args, **_kwargs):
        return None

    monkeypatch.setattr("hunter.goofish.session.asyncio.sleep", instant)


class _Owner:
    def __init__(self):
        self.new_pages = 0
        self.closed = 0
        self.expected = 0
        self.gotos = []
        self.page_events = []
        self.restarts = 0
        self.payload = {"ret": ["SUCCESS::调用成功"], "data": {"itemId": "1"}}
        self.resident = _FakePage(self)


def _hub(owner) -> BrowserHub:
    hub = BrowserHub()

    async def context(account, **kwargs):
        return _FakeCtx(owner)

    async def restart(account):
        owner.restarts += 1
        owner.resident = _FakePage(owner)
        hub._pages.pop(account, None)
        hub._dead_accounts.discard(account)

    async def throttle(account):
        return

    hub.context = context
    hub.restart = restart
    hub._throttle = throttle
    hub._pages["default"] = owner.resident
    hub._contexts["default"] = _FakeCtx(owner)
    return hub


def test_page_detail_uses_resident_page_not_new_page():
    owner = _Owner()
    hub = _hub(owner)

    payload = asyncio.run(hub.page_detail("default", "1109219160228"))

    assert payload["ret"][0].startswith("SUCCESS")
    assert owner.new_pages == 0
    assert owner.closed == 0
    assert owner.resident.gotos == ["https://www.goofish.com/item?id=1109219160228"]
    assert not owner.resident.closed


def test_page_detail_retries_once_after_resident_page_crash():
    owner = _Owner()
    owner.resident._crash_goto = True
    hub = _hub(owner)

    payload = asyncio.run(hub.page_detail("default", "1"))

    assert payload["ret"][0].startswith("SUCCESS")
    assert owner.restarts == 1
    assert owner.gotos[-1].endswith("id=1")


def test_borrow_page_falls_back_and_remembers_new_page_is_broken():
    owner = _Owner()
    hub = _hub(owner)

    page1, owned1 = asyncio.run(hub._borrow_page("default"))
    page2, owned2 = asyncio.run(hub._borrow_page("default"))

    assert owned1 is False and owned2 is False
    assert page1 is owner.resident
    assert owner.new_pages == 1
    assert "default" in hub._new_page_broken
    assert owner.restarts == 0


def test_close_page_does_not_close_resident():
    owner = _Owner()
    hub = _hub(owner)

    asyncio.run(hub._close_page(owner.resident))
    assert owner.closed == 0
    assert not owner.resident.closed
