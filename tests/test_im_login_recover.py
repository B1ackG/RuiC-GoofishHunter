"""会话监听遇到登录跳转时，应自动重建浏览器，而不是立刻判登录态失效。"""
import json

import pytest

from hunter.goofish.errors import LoginRequired
from hunter.goofish.session import BrowserHub, IM_INBOX_URL, _is_login_url


def test_is_login_url_matches_passport_and_login_hosts():
    assert _is_login_url("https://passport.goofish.com/mini_login.htm")
    assert _is_login_url("https://www.goofish.com/login?redirect=/im")
    assert _is_login_url("https://login.taobao.com/")
    assert not _is_login_url("https://www.goofish.com/im")
    assert not _is_login_url("https://www.goofish.com/im?itemId=1&peerUserId=2")


class _FakePage:
    def __init__(self, owner):
        self.owner = owner
        self.url = "about:blank"

    async def goto(self, url, **kwargs):
        self.owner.gotos.append(url)
        if self.owner.redirect_im and url.startswith("https://www.goofish.com/im"):
            self.url = "https://passport.goofish.com/mini_login.htm"
        else:
            self.url = url

    async def close(self):
        self.owner.closed += 1

    async def evaluate(self, js):
        return json.dumps(self.owner.payload)


class _FakeCtx:
    def __init__(self, owner):
        self.owner = owner
        self.pages = []

    async def new_page(self):
        return _FakePage(self.owner)


def _hub_for_im(owner) -> BrowserHub:
    hub = BrowserHub()

    async def login_state(account):
        return {"logged_in": True, "detail": "已登录"}

    async def context(account, **kwargs):
        owner.context_kwargs.append(kwargs)
        return _FakeCtx(owner)

    async def revive(account):
        owner.revived += 1
        owner.redirect_im = False
        return {"logged_in": True, "detail": "已登录"}

    async def settle(page, linger):
        return

    async def detect(account, page):
        return

    hub.login_state = login_state
    hub.context = context
    hub.revive_session = revive
    hub._settle_im_page = settle
    hub._detect_chat_wall = detect
    hub.cooldown_remaining = lambda account: 0.0
    return hub


class _Owner:
    def __init__(self):
        self.gotos = []
        self.closed = 0
        self.revived = 0
        self.redirect_im = True
        self.context_kwargs = []
        self.payload = [{"nick": "小明", "seller_id": "1", "item_id": "2",
                         "last_message": "在吗", "unread": 0}]


async def test_read_im_inbox_revives_after_login_redirect():
    owner = _Owner()
    hub = _hub_for_im(owner)
    data = await hub.read_im_inbox("default")
    assert owner.revived == 1
    assert data[0]["nick"] == "小明"
    assert owner.gotos.count(IM_INBOX_URL) == 2


async def test_read_im_inbox_raises_when_revive_still_logged_out():
    owner = _Owner()
    hub = _hub_for_im(owner)

    async def revive(account):
        owner.revived += 1
        return {"logged_in": False, "detail": "缺少 unb / _m_h5_tk，需要扫码登录"}

    hub.revive_session = revive
    with pytest.raises(LoginRequired, match="缺少 unb"):
        await hub.read_im_inbox("default")
    assert owner.revived == 1
    assert owner.gotos.count(IM_INBOX_URL) == 1


async def test_read_im_conversation_revives_after_login_redirect():
    owner = _Owner()
    owner.payload = [{"direction": "seller", "text": "还在吗"}]
    hub = _hub_for_im(owner)
    data = await hub.read_im_conversation("default", "1001", "9001")
    assert owner.revived == 1
    assert data[0]["text"] == "还在吗"


async def test_revive_session_rebuilds_desktop_window():
    hub = BrowserHub()
    calls = []

    async def restart(account):
        calls.append("restart")

    async def context(account, **kwargs):
        calls.append(("context", kwargs))
        return object()

    async def goto_home(account):
        calls.append("home")

    async def login_state(account):
        return {"logged_in": True, "detail": "已登录"}

    async def save_state(account):
        calls.append("save")

    async def minimize(account, attempts=6):
        calls.append("min")
        return True

    hub.restart = restart
    hub.context = context
    hub.goto_home = goto_home
    hub.login_state = login_state
    hub.save_state = save_state
    hub.minimize = minimize
    hub.window_alive = lambda account: False

    state = await hub.revive_session("default")
    assert state["logged_in"] is True
    assert calls[0] == "restart"
    assert calls[1] == ("context", {"headless": False, "minimized": True, "mobile": False})
    assert "home" in calls and "save" in calls and "min" in calls

    hub.window_alive = lambda account: True
    second = await hub.revive_session("default")
    assert second["logged_in"] is True
    assert calls.count("restart") == 1
