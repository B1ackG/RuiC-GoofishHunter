"""后台浏览器不得抢前台、不得把用户从其他虚拟桌面拽过来。"""
from dataclasses import replace
from pathlib import Path

from hunter.config import RUNTIME
from hunter.goofish import session as session_mod
from hunter.goofish.session import (
    SW_SHOWMINNOACTIVE,
    BrowserHub,
    _chrome_window_args,
    _minimize_hwnds_no_activate,
)
from hunter.login import interactive_login


def test_chrome_window_args_start_minimized_off_screen():
    quiet = _chrome_window_args(want_headless=False, want_minimized=True)
    assert "--start-minimized" in quiet
    assert "--window-position=80,80" not in quiet
    visible = _chrome_window_args(want_headless=False, want_minimized=False)
    assert "--start-minimized" not in visible
    assert "--window-position=80,80" in visible
    assert _chrome_window_args(want_headless=True, want_minimized=True) == []


def test_minimize_hwnds_no_activate_uses_show_min_no_active():
    shown = []
    posed = []

    class FakeUser32:
        def ShowWindow(self, hwnd, cmd):
            shown.append((hwnd, cmd))
            return True

        def SetWindowPos(self, hwnd, insert_after, x, y, cx, cy, flags):
            posed.append((hwnd, insert_after, flags))
            return True

    assert _minimize_hwnds_no_activate([11, 22], user32=FakeUser32()) == 2
    assert shown == [(11, SW_SHOWMINNOACTIVE), (22, SW_SHOWMINNOACTIVE)]
    assert all(item[0] in {11, 22} for item in posed)
    assert _minimize_hwnds_no_activate([]) == 0


async def test_apply_window_policy_never_raises():
    hub = BrowserHub()
    raised = []
    minimized = []

    async def raise_window(account):
        raised.append(account)
        return True

    async def minimize(account, attempts=6):
        minimized.append(attempts)
        return True

    hub.raise_window = raise_window
    hub.minimize = minimize

    await hub._apply_window_policy("default", want_headless=True, want_minimized=False)
    await hub._apply_window_policy("default", want_headless=False, want_minimized=True)
    await hub._apply_window_policy("default", want_headless=False, want_minimized=False)

    assert raised == []
    assert minimized == [2]


async def test_chat_context_desktop_stays_minimized():
    hub = BrowserHub()
    calls = []

    async def context(account, **kwargs):
        calls.append(kwargs)
        return object()

    hub.context = context
    ctx, mode, switched = await hub._chat_context("default", "desktop")
    assert ctx is not None
    assert mode == "desktop"
    assert calls == [{"headless": False, "minimized": True, "mobile": False}]
    assert switched is RUNTIME.headless


async def test_return_to_background_relaunches_headless(monkeypatch):
    monkeypatch.setattr(session_mod, "RUNTIME", replace(RUNTIME, headless=True))
    hub = BrowserHub()
    calls = []

    async def restart(account):
        calls.append("restart")

    async def context(account, **kwargs):
        calls.append(("context", kwargs))
        return object()

    async def minimize(account, attempts=6):
        calls.append("min")
        return True

    hub.restart = restart
    hub.context = context
    hub.minimize = minimize
    await hub.return_to_background("default")
    assert calls == ["restart", ("context", {})]


async def test_return_to_background_minimizes_when_headed(monkeypatch):
    monkeypatch.setattr(session_mod, "RUNTIME", replace(RUNTIME, headless=False))
    hub = BrowserHub()
    calls = []

    async def restart(account):
        calls.append("restart")

    async def minimize(account, attempts=6):
        calls.append("min")
        return True

    hub.restart = restart
    hub.minimize = minimize
    await hub.return_to_background("default")
    assert calls == ["min"]


class _LoginPage:
    def __init__(self):
        self.url = "https://www.goofish.com/"
        self.closed = False

    def is_closed(self):
        return self.closed

    async def goto(self, url, **kwargs):
        self.url = url


class _LoginCtx:
    def __init__(self, page):
        self.pages = [page]


async def test_interactive_login_returns_to_background_not_minimize():
    page = _LoginPage()
    calls = []

    class Hub:
        async def restart(self, account):
            calls.append("restart")

        async def context(self, account, **kwargs):
            calls.append(("context", kwargs))
            return _LoginCtx(page)

        async def raise_window(self, account):
            calls.append("raise")
            return True

        async def login_state(self, account):
            return {"logged_in": True}

        async def save_state(self, account):
            calls.append("save")
            return Path("default.json")

        async def minimize(self, account, attempts=6):
            calls.append("min")
            return True

        async def return_to_background(self, account):
            calls.append("bg")

        def window_alive(self, account):
            return True

    result = await interactive_login(Hub(), "default", timeout=5, poll=1)
    assert result["ok"] is True
    assert "bg" in calls
    assert "min" not in calls
    assert "raise" in calls


class _CookieCtx:
    def __init__(self, cookies):
        self._cookies = cookies

    async def cookies(self):
        return self._cookies


class _StatePage:
    def __init__(self, url, cookies):
        self.url = url
        self.context = _CookieCtx(cookies)


def _state_hub(url, cookies):
    hub = BrowserHub()
    page = _StatePage(url, cookies)
    hub.window_alive = lambda account: True

    async def get_page(account):
        return page

    hub.page = get_page
    return hub


_LOGIN_COOKIES = [{"name": "unb", "value": "1"}, {"name": "_m_h5_tk", "value": "t"}]


async def test_login_state_rejects_cookie_present_but_redirected_to_login():
    hub = _state_hub("https://passport.goofish.com/mini_login.htm?appName=xianyu", _LOGIN_COOKIES)
    state = await hub.login_state("default")
    assert state["logged_in"] is False
    assert "登录页" in state["detail"]


async def test_login_state_accepts_goofish_page_with_cookies():
    hub = _state_hub("https://www.goofish.com/im", _LOGIN_COOKIES)
    state = await hub.login_state("default")
    assert state["logged_in"] is True


async def test_login_state_does_not_trust_cookies_on_blank_page():
    hub = _state_hub("about:blank", _LOGIN_COOKIES)
    state = await hub.login_state("default")
    assert state["logged_in"] is False


async def test_ensure_login_reports_redirect_not_missing_mtop(monkeypatch):
    import pytest

    from hunter.goofish.errors import LoginRequired
    from hunter.goofish.session import HOME

    async def instant(*_args, **_kwargs):
        return None

    monkeypatch.setattr(session_mod.asyncio, "sleep", instant)

    class _RedirectPage(_StatePage):
        def __init__(self):
            super().__init__(HOME, _LOGIN_COOKIES)

        async def reload(self, **kwargs):
            self.url = "https://passport.goofish.com/mini_login.htm?appName=xianyu"

        async def evaluate(self, js):
            return False

    hub = BrowserHub()
    page = _RedirectPage()
    hub.window_alive = lambda account: True

    async def get_page(account):
        return page

    hub.page = get_page

    with pytest.raises(LoginRequired) as caught:
        await hub.ensure_login("default")
    assert "登录页" in str(caught.value)
    assert "mtop" not in str(caught.value)


async def test_login_state_waits_out_home_shell_redirect_to_login():
    """首页先回 200 壳页、再被前端踢去登录：不能当成已登录。"""

    class _ShellPage(_StatePage):
        def __init__(self):
            super().__init__("https://www.goofish.com/", _LOGIN_COOKIES)
            self.settled = False

        async def wait_for_load_state(self, state, timeout=0):
            self.settled = True
            self.url = "https://passport.goofish.com/mini_login.htm?appName=xianyu"

    page = _ShellPage()
    hub = BrowserHub()
    hub.window_alive = lambda account: True

    async def get_page(account):
        return page

    hub.page = get_page
    state = await hub.login_state("default")
    assert page.settled is True
    assert state["logged_in"] is False
    assert "登录页" in state["detail"]


async def test_login_state_rejects_desktop_home_with_login_wall():
    """桌面端首页不跳转但挂出登录框/登录入口时，不能因为地址还是首页就判已登录。"""

    class _WallPage(_StatePage):
        def __init__(self, signal):
            super().__init__("https://www.goofish.com/", _LOGIN_COOKIES)
            self.signal = signal

        async def wait_for_load_state(self, state, timeout=0):
            return None

        async def evaluate(self, js):
            return self.signal

    for signal in ("login_frame", "login_entry", "blocked"):
        hub = _state_hub("https://www.goofish.com/", _LOGIN_COOKIES)
        page = _WallPage(signal)

        async def get_page(account, _page=page):
            return _page

        hub.page = get_page
        state = await hub.login_state("default")
        assert state["logged_in"] is False, signal
        assert state["detail"]


async def test_login_state_accepts_desktop_home_without_login_wall():
    class _CleanPage(_StatePage):
        async def wait_for_load_state(self, state, timeout=0):
            return None

        async def evaluate(self, js):
            return ""

    hub = _state_hub("https://www.goofish.com/", _LOGIN_COOKIES)
    page = _CleanPage("https://www.goofish.com/", _LOGIN_COOKIES)

    async def get_page(account):
        return page

    hub.page = get_page
    state = await hub.login_state("default")
    assert state["logged_in"] is True
