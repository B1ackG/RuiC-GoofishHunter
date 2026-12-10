"""浏览器会话：不是去「点页面」，而是把浏览器当成一台带签名的 API 网关。

为什么这么绕：
- 裸 HTTP 直连 mtop 会被风控拦（实测 ret = RGV587_ERROR::SM）；
- 但页面里的 `window.lib.mtop.request` 自带签名与安全头，能在页面内直接拿到 JSON；
- 于是每个账号只维持一个后台页面，搜索/详情/卖家全部走页面内 mtop 调用，
  不为每件商品开详情页、不点筛选按钮，这是整条链路能跑快的关键。
"""
from __future__ import annotations

import asyncio
import json
import os
import random
import re
import signal
import subprocess
import time
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote

from hunter.config import PATHS, RUNTIME
from hunter.goofish.errors import (
    ApiError,
    ChatPageUnusable,
    LoginRequired,
    RiskControl,
    SessionStale,
    TokenExpired,
)
from hunter.logbus import BUS

HOME = "https://www.goofish.com/"
SEARCH_PAGE = "https://www.goofish.com/search?q={keyword}"
SEARCH_RESPONSE_FRAGMENT = "/h5/mtop.taobao.idlemtopsearch.pc.search/1.0/"
DETAIL_RESPONSE_FRAGMENT = "/h5/mtop.taobao.idle.pc.detail/1.0/"
NEXT_PAGE_SELECTOR = (
    "button[class*='search-pagination-arrow-container']"
    ":has([class*='search-pagination-arrow-right']):not([disabled])"
)
SEARCH_API = "mtop.taobao.idlemtopsearch.pc.search"
DETAIL_API = "mtop.taobao.idle.pc.detail"
SELLER_HEAD_API = "mtop.idle.web.user.page.head"
SELLER_ITEM_API = "mtop.idle.web.xyh.item.list"
SELLER_RATE_API = "mtop.idle.web.trade.rate.list"
SCROLL_JS = "window.scrollBy(0, Math.floor(Math.random() * 420) + 160)"

# ---------------------------------------------------------------- 私信（唯一的写操作）
CHAT_URL = "https://www.goofish.com/im?itemId={item_id}&peerUserId={seller_id}"

# 会话列表页（只读监听入口）
IM_INBOX_URL = "https://www.goofish.com/im"

# 会话列表：闲鱼 H5/桌面类名带哈希，走多套兜底选择器 + 结构推断。
# 只读，不点任何东西；抓不到就返回空数组，由上层记一次页面失败。
JS_EXTRACT_IM_LIST = r"""
(() => {
    const out = [];
    const seen = new Set();
    const pickText = (el, sels) => {
        for (const s of sels) {
            const n = el.querySelector(s);
            if (n && n.textContent && n.textContent.trim()) return n.textContent.trim();
        }
        return '';
    };
    // 常见会话行：li / [role=listitem] / 带头像与昵称的锚点
    const rows = Array.from(document.querySelectorAll(
        'li[role=listitem], li[class*="conversation"], li[class*="session"], ' +
        'div[role=listitem], a[class*="conversation-item"], [class*="chat-list"] li, ' +
        '[class*="msg-list"] li, [class*="im-list"] li'
    ));
    for (const row of rows) {
        try {
            const nick = pickText(row, ['.name-text', '[class*="nick"]', '[class*="name"]', 'h3', 'h4']);
            const last = pickText(row, ['.last-msg-text', '[class*="last-msg"]', '[class*="message"]', '[class*="desc"]']);
            if (!nick && !last) continue;
            // 从 href / data-* 里抠 userId、itemId
            let userId = '', itemId = '';
            const anchors = [row, ...Array.from(row.querySelectorAll('a[href]'))];
            for (const a of anchors) {
                const href = a.getAttribute && a.getAttribute('href') || '';
                const mUser = href.match(/peerUserId=(\d+)/) || href.match(/userId=(\d+)/);
                const mItem = href.match(/itemId=(\d+)/);
                if (mUser && !userId) userId = mUser[1];
                if (mItem && !itemId) itemId = mItem[1];
            }
            for (const attr of ['data-user-id', 'data-peer-user-id', 'data-seller-id']) {
                if (!userId) userId = row.getAttribute(attr) || '';
            }
            const unreadEl = row.querySelector('[class*="unread"], [class*="badge"], [class*="dot"]');
            const unread = unreadEl && (unreadEl.textContent || '').trim();
            const key = (userId || itemId || nick) + '|' + last.slice(0, 20);
            if (seen.has(key)) continue;
            seen.add(key);
            out.push({
                nick: nick.slice(0, 60),
                last_message: last.slice(0, 300),
                seller_id: userId,
                item_id: itemId,
                unread: /^\d+$/.test(unread || '') ? parseInt(unread, 10) : (unread ? 1 : 0),
                ts: Date.now()
            });
        } catch (e) {}
    }
    return JSON.stringify(out);
})()
"""

# 单个会话的完整消息：打开 im?itemId=&peerUserId= 后抓气泡
JS_EXTRACT_IM_MESSAGES = r"""
(() => {
    const out = [];
    const bubbles = Array.from(document.querySelectorAll(
        '[class*="msg-item"], [class*="message-item"], [class*="bubble"], ' +
        '[class*="chat-message"], [class*="self"], [class*="other"]'
    ));
    for (const el of bubbles) {
        try {
            const text = (el.innerText || el.textContent || '').trim();
            if (!text || text.length > 500) continue;
            const cls = String(el.className || '').toLowerCase();
            const isMe = /self|mine|outgoing|my-|right/.test(cls);
            const isBubble = /msg|message|bubble|chat/.test(cls);
            if (!isBubble && !isMe) continue;
            out.push({direction: isMe ? 'me' : 'seller', text: text.slice(0, 400)});
        } catch (e) {}
    }
    if (!out.length) {
        // 兜底：整页文本按行切，前面带「我」的算我方
        const body = (document.body && document.body.innerText || '').split('\n');
        for (const line of body) {
            const t = line.trim();
            if (t && t.length <= 300) out.push({direction: 'seller', text: t});
        }
    }
    return JSON.stringify(out.slice(-80));
})()
"""

# 会话页输入框：桌面 IM 与移动端 H5 的形态不一样，按顺序试
CHAT_INPUT_SELECTORS = (
    "textarea[placeholder*='说点什么']",
    "textarea[placeholder*='发消息']",
    "textarea[placeholder*='输入']",
    "div[contenteditable='true'][data-placeholder]",
    "[contenteditable='true']",
    "textarea",
)
CHAT_INPUT_PLACEHOLDER = re.compile(r"说点什么|发消息|输入消息|和.*打个招呼|请输入")
CHAT_SEND_SELECTORS = (
    # 实测：按钮在 .sendbox-bottom 里，文案是「发 送」（中间有空格）
    ".sendbox-bottom--O2c5fyIe button",
    "[class*='sendbox-bottom'] button",
    "button:has-text('发 送')",
    "button:has-text('发送')",
    "div[role='button']:has-text('发送')",
    "[class*='send-btn']",
    "[class*='sendBtn']",
)
# 页面级护栏：不是接口 ret，而是肉眼可见的墙
CHAT_RISK_MARKERS = (
    "验证码", "安全验证", "滑块", "请完成验证", "访问受限",
    "操作过于频繁", "当前环境异常", "系统繁忙", "被挤爆",
)
CHAT_LOGIN_MARKERS = ("扫码登录", "请登录", "登录后查看", "手机号登录")


def _is_login_url(url: str) -> bool:
    text = (url or "").lower()
    return (
        "passport" in text
        or "/login" in text
        or "login.goofish." in text
        or "login.taobao." in text
    )
CHAT_CAPTCHA_SELECTORS = (
    "#nc_1_wrapper",
    ".nc-container",
    "iframe[src*='baxia']",
    "iframe[src*='captcha']",
    "[class*='captcha']",
)

# 无头浏览器在闲鱼这边是「能用」的，但必须伪装成移动端页面：
# 桌面 UA 的登录页会直接判「非法访问」，而移动端 UA + 触摸仿真可以正常出搜索结果。
MOBILE_UA = (
    "Mozilla/5.0 (Linux; Android 6.0; Nexus 5 Build/MRA58N) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
)
MOBILE_VIEWPORT = {"width": 412, "height": 915}
DESKTOP_VIEWPORT = {"width": 1440, "height": 900}

INIT_SCRIPT = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
Object.defineProperty(navigator, 'languages', {get: () => ['zh-CN', 'zh', 'en-US', 'en']});
window.chrome = {runtime: {}, loadTimes: function() {}, csi: function() {}};
Object.defineProperty(navigator, 'maxTouchPoints', {get: () => 5});
const originalQuery = window.navigator.permissions.query;
window.navigator.permissions.query = (parameters) => (
    parameters.name === 'notifications'
        ? Promise.resolve({state: Notification.permission})
        : originalQuery(parameters)
);
"""

CALL_JS = """
async ({api, data, v}) => {
    if (!(window.lib && typeof window.lib.mtop === 'function')) {
        return {__err: 'NO_MTOP'};
    }
    try {
        const r = await window.lib.mtop.request({
            api, v: v || '1.0', type: 'post', dataType: 'json', data
        });
        return {ret: (r && r.ret) || [], data: (r && r.data) || null};
    } catch (e) {
        return {
            __err: 'MTOP_ERROR',
            ret: (e && e.ret) || [String((e && e.message) || e)],
            retJson: (e && e.retJson) || null
        };
    }
}
"""

RISK_MARKERS = (
    "RGV587",
    "FAIL_SYS_USER_VALIDATE",
    "FAIL_SYS_TRAFFIC_LIMIT",
    "FAIL_SYS_ILLEGAL_ACCESS",
    "USER_VALIDATE",
    "baxia",
    "FAIL_SYS_SM_",
)
TOKEN_MARKERS = (
    "FAIL_SYS_TOKEN_EXOIRED",
    "FAIL_SYS_TOKEN_EXPIRED",
    "FAIL_SYS_TOKEN_EMPTY",
    "TOKEN_EXOIRED",
    "TOKEN_EMPTY",
    "FAIL_SYS_SESSION_EXPIRED",
)


def _ret_text(result: dict) -> str:
    ret = result.get("ret") or []
    if isinstance(ret, str):
        return ret
    return " ".join(str(item) for item in ret)


def classify(result: dict) -> None:
    """把一次调用结果分类，正常返回则什么都不做。"""
    if result.get("__err") == "NO_MTOP":
        raise TokenExpired("页面里没有 mtop 库（可能被重定向或页面未加载完）")
    text = _ret_text(result)
    if not text:
        return
    if "SUCCESS" in text:
        return
    if any(marker in text for marker in RISK_MARKERS):
        raise RiskControl(text)
    if "TIMEOUT::" in text or "接口超时" in text:
        raise SessionStale(text)
    if any(marker in text for marker in TOKEN_MARKERS):
        raise TokenExpired(text)
    if "FAIL_SYS_" in text or "FAIL_BIZ_" in text:
        raise ApiError(text)
    raise ApiError(text)


def _short_launch_error(message: str) -> str:
    lowered = message.lower()
    if "target page, context or browser has been closed" in lowered:
        return "该账号的浏览器 profile 已被其它 Edge 窗口占用（同一个 profile 只能开一个）"
    if "processsingleton" in lowered or "profile" in lowered and "in use" in lowered:
        return "浏览器 profile 正在被占用"
    return message.splitlines()[0][:160]


def _kill_pid(pid: int) -> bool:
    if pid == os.getpid():
        return False
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                timeout=5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        else:
            os.kill(pid, signal.SIGTERM)
        return True
    except Exception:  # noqa: BLE001
        return False


def _kill_profile_browsers_win(profile: Path) -> int:
    marker = str(profile.resolve()).lower()
    try:
        listing = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "Get-CimInstance Win32_Process | "
                "Where-Object { $_.Name -match '^(msedge|chrome|chromium)\\.exe$' } | "
                "Select-Object ProcessId, CommandLine | ConvertTo-Json -Compress",
            ],
            capture_output=True,
            text=True,
            timeout=8,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:  # noqa: BLE001
        return 0
    raw = (listing.stdout or "").strip()
    if not raw:
        return 0
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return 0
    if isinstance(data, dict):
        data = [data]
    killed = 0
    for item in data:
        cmd = str(item.get("CommandLine") or "").lower()
        pid = item.get("ProcessId")
        if not pid or marker not in cmd:
            continue
        if _kill_pid(int(pid)):
            killed += 1
    return killed


def _kill_profile_browsers(profile: Path) -> int:
    """清掉还占着这个 profile 的浏览器进程。

    服务被强杀（launchd -k、崩溃、终端关掉）时，Playwright 来不及关浏览器，
    残留进程会一直锁着 profile，之后每次抓取都报「profile 被占用」。
    只杀命令行里写明这一份 user-data-dir 的进程，不碰用户自己的浏览器。
    """
    if os.name == "nt":
        return _kill_profile_browsers_win(profile)
    marker = f"--user-data-dir={profile}"
    try:
        listing = subprocess.run(
            ["ps", "-ax", "-o", "pid=,command="],
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout
    except Exception:  # noqa: BLE001
        return 0
    killed = 0
    for line in listing.splitlines():
        line = line.strip()
        if marker not in line:
            continue
        pid_text = line.split(None, 1)[0]
        if not pid_text.isdigit():
            continue
        if _kill_pid(int(pid_text)):
            killed += 1
    return killed


class BrowserHub:
    """进程内唯一的浏览器管理器：一个账号一个持久化上下文。"""

    def __init__(self) -> None:
        self._pw = None
        self._contexts: dict[str, Any] = {}
        self._pages: dict[str, Any] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        # 整轮扫描的串行锁：多个关注同时触发时，不能让它们抢同一个页面
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._last_call: dict[str, float] = {}
        self._warmed: set[str] = set()
        # 命中风控后的冷却截止时间（monotonic），避免调度器每 5 分钟继续撞网关
        self._cooldown_until: dict[str, float] = {}
        self._profile_locks: dict[str, Any] = {}
        # 每个账号当前上下文的（是否无头, 是否可见），请求不一致时重建
        self._modes: dict[str, tuple[bool, bool]] = {}
        # 最近一次私信实际用的页面形态（mobile | desktop），用于审计
        self._chat_mode: dict[str, str] = {}
        # 自动重建浏览器的时间，避免一轮监听里每个会话都重启
        self._last_revive: dict[str, float] = {}

    def session_lock(self, account: str) -> asyncio.Lock:
        return self._session_locks.setdefault(account, asyncio.Lock())

    def start_cooldown(self, account: str, seconds: int) -> None:
        self._cooldown_until[account] = time.monotonic() + max(0, seconds)

    def clear_cooldown(self, account: str) -> None:
        self._cooldown_until.pop(account, None)

    def cooldown_remaining(self, account: str) -> float:
        """冷却还剩多少秒（0 表示没冷却），给 pipeline/web 做前置拦截。"""
        return max(0.0, self._cooldown_until.get(account, 0.0) - time.monotonic())

    # ------------------------------------------------------------------ 生命周期
    async def _ensure_playwright(self):
        if self._pw is None:
            from playwright.async_api import async_playwright

            self._pw = await async_playwright().start()
        return self._pw

    async def context(
        self,
        account: str,
        *,
        headless: Optional[bool] = None,
        minimized: Optional[bool] = None,
        mobile: Optional[bool] = None,
    ):
        existing = self._contexts.get(account)
        if existing is not None and not self._context_alive(existing):
            # 用户把扫码窗关掉后，Playwright 上下文已死，不能继续拿来复用
            await self.restart(account)
            existing = None

        if existing is not None and headless is None and minimized is None and mobile is None:
            # 调用方没指定模式：沿用当前窗口。
            # 登录轮询会反复走 page()/login_state()，绝不能把可见扫码窗拆掉重开成无头。
            return existing

        want_headless = RUNTIME.headless if headless is None else headless
        want_minimized = RUNTIME.minimize_browser if minimized is None else minimized
        # 无头抓取走移动端仿真；登录窗口保留桌面形态，方便扫码
        use_mobile = want_headless if mobile is None else mobile
        mode = (want_headless, not want_minimized, use_mobile)

        if existing is not None:
            # 抓取要后台、扫码要可见：调用方明确改模式才重建
            if self._modes.get(account) == mode:
                return existing
            await self.restart(account)

        pw = await self._ensure_playwright()
        profile = PATHS.profiles / account
        profile.mkdir(parents=True, exist_ok=True)
        # 先确认没有第二个 hunter 进程（fcntl 锁），再清掉上一轮被强杀后遗留的浏览器。
        # 顺序不能反：反了会把正在干活的另一个进程的浏览器杀掉。
        self._acquire_profile_lock(account, profile)
        _kill_profile_browsers(profile)
        for stale in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
            try:
                (profile / stale).unlink()
            except FileNotFoundError:
                pass
            except Exception:  # noqa: BLE001
                pass
        await asyncio.sleep(0.3)
        state_file = PATHS.states / f"{account}.json"

        options: dict[str, Any] = {
            "user_data_dir": str(profile),
            "headless": want_headless,
            "viewport": MOBILE_VIEWPORT if use_mobile else DESKTOP_VIEWPORT,
            "locale": "zh-CN",
            "timezone_id": "Asia/Shanghai",
            "args": ["--disable-blink-features=AutomationControlled"],
        }
        if use_mobile:
            options.update(
                {
                    "user_agent": MOBILE_UA,
                    "device_scale_factor": 2.625,
                    "is_mobile": True,
                    "has_touch": True,
                }
            )
        from hunter.goofish.fingerprint import apply_to_options, load_fingerprint

        options = apply_to_options(options, load_fingerprint(account), mobile=use_mobile)
        if RUNTIME.proxy:
            options["proxy"] = {"server": RUNTIME.proxy}
        else:
            # 本机系统代理经常是关掉的 Clash 端口，浏览器会直接 ERR_PROXY_CONNECTION_FAILED
            options["args"].append("--no-proxy-server")
        if not want_headless:
            options["args"].extend(["--window-position=80,80", "--window-size=1440,900"])
        try:
            ctx = await pw.chromium.launch_persistent_context(
                channel=RUNTIME.browser_channel, **options
            )
        except Exception as exc:
            message = str(exc).lower()
            if "channel" in message or "distribution" in message:
                options.pop("channel", None)
                ctx = await pw.chromium.launch_persistent_context(**options)
            elif "processsingleton" in message or ("profile" in message and "in use" in message):
                # 端口进程没了但浏览器还挂着：清干净后再拉一次
                _kill_profile_browsers(profile)
                await asyncio.sleep(2.0)
                try:
                    ctx = await pw.chromium.launch_persistent_context(
                        channel=RUNTIME.browser_channel, **options
                    )
                except Exception as retry_exc:  # noqa: BLE001
                    self._release_profile_lock(account)
                    raise RuntimeError(
                        f"浏览器启动失败（{account}）：{_short_launch_error(str(retry_exc))}。"
                        "已尝试清理残留浏览器仍不成功，请手动关掉占用该 profile 的 Edge。"
                    ) from retry_exc
            else:
                self._release_profile_lock(account)
                reason = _short_launch_error(str(exc))
                raise RuntimeError(
                    f"浏览器启动失败（{account}）：{reason}。"
                    "如果另一个 hunter 进程或 Web 服务正在使用同一账号，请先停掉它。"
                ) from exc

        if use_mobile:
            await ctx.add_init_script(INIT_SCRIPT)

        # 持久化目录本身会保存 cookie；这里再补一次导入的登录态（跨机器迁移也靠它）
        if state_file.exists():
            try:
                snapshot = json.loads(state_file.read_text(encoding="utf-8"))
                cookies = snapshot.get("cookies") if isinstance(snapshot, dict) else snapshot
                if cookies:
                    # 只补 profile 里缺的 cookie，绝不用旧快照覆盖浏览器刚刷新的 _m_h5_tk。
                    # 旧实现每次启动都整份覆盖，过期 token 会把好会话打回 TIMEOUT。
                    current = await ctx.cookies()
                    have = {(c.get("name"), c.get("domain")) for c in current}
                    missing = [
                        c for c in cookies
                        if c.get("name") and (c.get("name"), c.get("domain")) not in have
                    ]
                    if missing:
                        await ctx.add_cookies(missing)
            except Exception:  # noqa: BLE001
                pass

        self._contexts[account] = ctx
        self._locks.setdefault(account, asyncio.Lock())
        self._modes[account] = mode
        if want_minimized and not want_headless:
            # 先快速试两次，缩短窗口闪现；页面就绪后在 ensure_login 里再确保一次
            await self.minimize(account, attempts=2)
        elif not want_headless:
            await self.raise_window(account)
        return ctx

    async def raise_window(self, account: str) -> bool:
        """把扫码窗口从最小化/后台拉到前台。Windows 上尤其容易被其它窗口挡住。"""
        ctx = self._contexts.get(account)
        if ctx is None:
            return False
        try:
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            await page.bring_to_front()
            cdp = await ctx.new_cdp_session(page)
            try:
                info = await cdp.send("Browser.getWindowForTarget")
                window_id = info["windowId"]
                await cdp.send(
                    "Browser.setWindowBounds",
                    {"windowId": window_id, "bounds": {"windowState": "normal"}},
                )
            finally:
                await cdp.detach()
            return True
        except Exception:  # noqa: BLE001
            return False

    async def minimize(self, account: str, attempts: int = 6) -> bool:
        """把窗口最小化到 Dock：抓取照常跑，屏幕和焦点都不被占用。

        macOS 上命令行窗口位置参数无效（实测会被系统拉回屏内）；
        窗口刚建好时 CDP 的 setWindowBounds 也可能被忽略，所以重试几次。
        """
        ctx = self._contexts.get(account)
        if ctx is None:
            return False
        for _ in range(max(1, attempts)):
            try:
                page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                cdp = await ctx.new_cdp_session(page)
                try:
                    info = await cdp.send("Browser.getWindowForTarget")
                    window_id = info["windowId"]
                    await cdp.send(
                        "Browser.setWindowBounds",
                        {"windowId": window_id, "bounds": {"windowState": "minimized"}},
                    )
                    await asyncio.sleep(0.3)
                    state = await cdp.send("Browser.getWindowBounds", {"windowId": window_id})
                    if (state.get("bounds") or {}).get("windowState") == "minimized":
                        # 标记成后台模式，后续抓取直接复用这个已收起的窗口
                        headless_flag, mobile_flag = self._modes.get(account, (False, True))[:2]
                        self._modes[account] = (headless_flag, False, mobile_flag)
                        return True
                finally:
                    await cdp.detach()
            except Exception:  # noqa: BLE001
                # 窗口收不起来不该影响抓取，下一轮再试
                pass
            await asyncio.sleep(0.4)
        return False

    async def restart(self, account: str) -> None:
        """关掉卡死的上下文，下一次调用会重新拉起浏览器并加载页面。"""
        ctx = self._contexts.pop(account, None)
        self._pages.pop(account, None)
        self._modes.pop(account, None)
        self._chat_mode.pop(account, None)
        self._warmed.discard(account)
        if ctx is not None:
            try:
                await ctx.close()
            except Exception:  # noqa: BLE001
                pass
        self._release_profile_lock(account)
        print(f"[session] 已重建 {account} 的浏览器会话")

    async def revive_session(self, account: str) -> dict:
        """cookie 还在但页面跳登录时，自动做一遍「打开登录窗口」里不需要扫码的那部分。

        实测：点设置里的「打开登录窗口」即使不扫码也能恢复，是因为这一步会关掉卡死的
        无头上下文、用桌面形态重新拉起浏览器并回首页。登录态并没过期。
        """
        last = self._last_revive.get(account, 0.0)
        if time.monotonic() - last < 20 and self.window_alive(account):
            return await self.login_state(account)
        self._last_revive[account] = time.monotonic()
        BUS.emit("info", f"会话页跳到登录，正在重建浏览器（{account}）…", account=account)
        await self.restart(account)
        await self.context(account, headless=False, minimized=True, mobile=False)
        try:
            await self.goto_home(account)
        except Exception as exc:  # noqa: BLE001
            return {"logged_in": False, "detail": f"重建后打开首页失败：{exc}"}
        state = await self.login_state(account)
        if state.get("logged_in"):
            try:
                await self.save_state(account)
            except Exception:  # noqa: BLE001
                pass
            await self.minimize(account)
            BUS.emit("ok", f"浏览器已重建，登录态仍有效（{account}）", account=account)
            return state
        BUS.emit("warn", f"重建后仍未登录（{account}），需要重新扫码", account=account)
        return state

    def _context_alive(self, ctx: Any) -> bool:
        if ctx is None:
            return False
        try:
            pages = list(ctx.pages)
            if not pages:
                return False
            return any(not page.is_closed() for page in pages)
        except Exception:  # noqa: BLE001
            return False

    def window_alive(self, account: str) -> bool:
        return self._context_alive(self._contexts.get(account))

    async def page(self, account: str):
        ctx = self._contexts.get(account)
        if ctx is None or not self._context_alive(ctx):
            if ctx is not None:
                await self.restart(account)
            ctx = await self.context(account)
        page = self._pages.get(account)
        if page is None or page.is_closed():
            try:
                page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            except Exception:  # noqa: BLE001
                # 缓存里的上下文已经失效（浏览器被系统关掉/崩溃），重建一次
                await self.restart(account)
                ctx = await self.context(account)
                page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            self._pages[account] = page
        return page

    async def _linger(self, page, *, min_s: float = 1.0, max_s: float = 2.0) -> None:
        """首页/搜索页停一下再轻滚，别一打开就打接口。"""
        await asyncio.sleep(random.uniform(min_s, max_s))
        try:
            await page.evaluate(SCROLL_JS)
        except Exception:  # noqa: BLE001
            pass
        await asyncio.sleep(random.uniform(0.6, 1.2))

    async def goto_home(self, account: str) -> None:
        page = await self.page(account)
        await page.goto(HOME, wait_until="domcontentloaded", timeout=45_000)
        await self._linger(page)

    def _acquire_profile_lock(self, account: str, profile: Path) -> None:
        """同一账号的浏览器 profile 不能被两个进程同时打开。"""
        try:
            import fcntl
        except ImportError:
            return
        handle = (profile / ".hunter.lock").open("w")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            handle.close()
            # 上次进程被强杀时浏览器可能还活着占着 profile，先清掉再试
            if _kill_profile_browsers(profile):
                for _ in range(6):
                    time.sleep(0.5)
                    handle = (profile / ".hunter.lock").open("w")
                    try:
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except OSError:
                        handle.close()
                        continue
                    self._profile_locks[account] = handle
                    return
            raise RuntimeError(
                f"账号 {account} 的浏览器正被另一个进程占用。"
                "请先停掉另一个 hunter 进程，或只保留 Web 服务在运行。"
            ) from exc
        self._profile_locks[account] = handle

    def _release_profile_lock(self, account: str) -> None:
        handle = self._profile_locks.pop(account, None)
        if handle is None:
            return
        try:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_UN)
        except Exception:  # noqa: BLE001
            pass
        handle.close()

    async def close(self, account: Optional[str] = None) -> None:
        if account:
            ctx = self._contexts.pop(account, None)
            self._pages.pop(account, None)
            self._modes.pop(account, None)
            self._warmed.discard(account)
            if ctx:
                await ctx.close()
            _kill_profile_browsers(PATHS.profiles / account)
            self._release_profile_lock(account)
            return
        for name in list(self._contexts):
            await self.close(name)
        if self._pw is not None:
            await self._pw.stop()
            self._pw = None

    # ------------------------------------------------------------------ 登录态
    async def login_state(self, account: str) -> dict:
        if not self.window_alive(account):
            return {
                "logged_in": False,
                "window_closed": True,
                "detail": "浏览器窗口已关闭",
            }
        page = await self.page(account)
        try:
            cookies = await page.context.cookies()
        except Exception:
            return {"logged_in": False, "detail": "页面不可用"}
        names = {cookie.get("name") for cookie in cookies}
        logged_in = "unb" in names and "_m_h5_tk" in names
        return {
            "logged_in": logged_in,
            "cookies": len(cookies),
            "detail": "已登录" if logged_in else "缺少 unb / _m_h5_tk，需要扫码登录",
        }

    async def ensure_login(self, account: str, *, keyword: Optional[str] = None) -> None:
        remaining = self._cooldown_until.get(account, 0.0) - time.monotonic()
        if remaining > 0:
            raise RiskControl(f"风控冷却中，还需约 {int(remaining // 60) + 1} 分钟")
        page = await self.page(account)
        if not str(page.url).startswith(HOME.rstrip("/")):
            await self.goto_home(account)
        state = await self.login_state(account)
        if not state["logged_in"]:
            await self.goto_home(account)
            state = await self.login_state(account)
            if not state["logged_in"]:
                raise LoginRequired(state["detail"])
        ready = await page.evaluate("() => !!(window.lib && typeof window.lib.mtop === 'function')")
        if not ready:
            await page.reload(wait_until="domcontentloaded", timeout=45_000)
            await asyncio.sleep(random.uniform(1.0, 2.0))
            ready = await page.evaluate("() => !!(window.lib && typeof window.lib.mtop === 'function')")
            if not ready:
                raise LoginRequired("页面没有加载出 mtop 运行库")
        await self.warmup(account, keyword=keyword)

    async def warmup(self, account: str, *, keyword: Optional[str] = None) -> None:
        """让页面自己发一次搜索请求，给 mtop 会话「通电」。

        实测：无头浏览器冷启动时直接调 window.lib.mtop.request 会被网关回
        TIMEOUT::接口超时；先让闲鱼页面自己完成一次搜索（它带的签名/安全头是齐的），
        之后同一页面里的直调就会变成 SUCCESS。这一步每个上下文只需做一次。
        """
        if account in self._warmed:
            return
        page = await self.page(account)
        if not str(page.url).startswith(HOME.rstrip("/")):
            await self.goto_home(account)
        else:
            await self._linger(page, min_s=0.6, max_s=1.2)
        target = SEARCH_PAGE.format(keyword=quote(keyword or "iphone"))
        try:
            async with page.expect_response(
                lambda response: (
                    SEARCH_RESPONSE_FRAGMENT in response.url
                    and response.request.method == "POST"
                ),
                timeout=30_000,
            ):
                await page.goto(target, wait_until="domcontentloaded", timeout=45_000)
        except Exception as exc:  # noqa: BLE001
            if str(page.url).startswith(("https://passport.", "https://login.")):
                raise LoginRequired("预热时被跳转到登录页，登录态已失效") from exc
            raise LoginRequired(f"预热失败：页面没有发出搜索请求（{exc}）") from exc
        await self._linger(page, min_s=0.8, max_s=1.6)
        if "passport.goofish.com" in page.url or "login.taobao.com" in page.url:
            raise LoginRequired("预热时被跳转到登录页，登录态已失效")
        mode = self._modes.get(account)
        if mode and len(mode) >= 3 and mode[2]:
            from hunter.goofish.fingerprint import capture_and_save

            await capture_and_save(page, account, mobile=True)
        self._warmed.add(account)
        print(f"[session] {account} 已预热（关键词 {keyword or 'iphone'}）")

    def _search_response(self, response) -> bool:
        return (
            SEARCH_RESPONSE_FRAGMENT in response.url
            and response.request.method == "POST"
        )

    async def page_search(
        self,
        account: str,
        keyword: str,
        *,
        personal_only: bool = False,
        free_shipping: bool = False,
        page_no: int = 1,
    ) -> dict:
        """页面驱动的搜索：导航 + 拦截响应，不依赖页面内直调的签名环境。"""
        page = await self.page(account)
        if not str(page.url).startswith(HOME.rstrip("/")):
            await self.goto_home(account)
        target = SEARCH_PAGE.format(keyword=quote(keyword))
        latest: Optional[dict] = None
        try:
            async with page.expect_response(self._search_response, timeout=30_000) as info:
                await page.goto(target, wait_until="domcontentloaded", timeout=45_000)
            latest = await (await info.value).json()
        except Exception as exc:  # noqa: BLE001
            if "passport" in page.url or "login" in page.url:
                raise LoginRequired("搜索页被跳转到登录，登录态已失效") from exc
            raise ApiError(f"页面搜索失败：{exc}") from exc

        ret_text = " ".join(str(item) for item in (latest.get("ret") or []))
        if any(marker in ret_text for marker in RISK_MARKERS):
            self._cooldown_until[account] = time.monotonic() + RUNTIME.cooldown_sec
            raise RiskControl(ret_text)

        await self._linger(page, min_s=1.0, max_s=1.8)
        if personal_only:
            filtered = await self._click_filter(page, "个人闲置")
            if filtered:
                latest = filtered
        if free_shipping:
            filtered = await self._click_filter(page, "包邮")
            if filtered:
                latest = filtered

        for _ in range(max(0, page_no - 1)):
            try:
                async with page.expect_response(self._search_response, timeout=30_000) as info:
                    await page.locator(NEXT_PAGE_SELECTOR).first.click(timeout=8_000)
                latest = await (await info.value).json()
            except Exception:  # noqa: BLE001
                break
            await asyncio.sleep(random.uniform(0.8, 1.4))
        return latest or {}

    async def _click_filter(self, page, label: str) -> Optional[dict]:
        try:
            chip = page.get_by_text(label, exact=True).first
            if not await chip.count():
                return None
            async with page.expect_response(self._search_response, timeout=20_000) as info:
                await chip.click(timeout=5_000)
            await asyncio.sleep(random.uniform(1.0, 2.0))
            return await (await info.value).json()
        except Exception:  # noqa: BLE001
            return None

    async def page_detail(self, account: str, item_id: str, *, wait_ms: int = 30_000) -> Optional[dict]:
        """页面驱动的详情：为一件商品开一个临时页，拦详情响应后立刻关掉。

        wait_ms 只影响「等详情响应」这一步：复核已下架商品时调小，别让一个死链
        把整轮扫描拖住。
        """
        ctx = await self.context(account)
        await self._throttle(account)
        # 详情是整页导航，比接口调用重得多：再压一段随机间隔，模拟真人翻页，
        # 也避免连续 open/close 临时页被识别成脚本。
        await asyncio.sleep(random.uniform(0.8, 2.0))
        page = await ctx.new_page()
        payload: Optional[dict] = None
        try:
            async with page.expect_response(
                lambda r: DETAIL_RESPONSE_FRAGMENT in r.url and r.request.method == "POST",
                timeout=wait_ms,
            ) as info:
                await page.goto(
                    f"https://www.goofish.com/item?id={item_id}",
                    wait_until="domcontentloaded",
                    timeout=45_000,
                )
            payload = await (await info.value).json()
        except Exception:  # noqa: BLE001
            if "passport" in page.url or "/login" in page.url:
                raise LoginRequired("商品页被跳转到登录，登录态已失效")
            return None
        finally:
            try:
                await page.close()
            except Exception:  # noqa: BLE001
                pass

        # 详情也会返回风控/验证页：不能当普通失败继续打下一条
        ret_text = " ".join(str(item) for item in ((payload or {}).get("ret") or []))
        if any(marker in ret_text for marker in RISK_MARKERS):
            self._cooldown_until[account] = time.monotonic() + RUNTIME.cooldown_sec
            raise RiskControl(ret_text)
        return payload

    # ------------------------------------------------------------------ 私信（写操作）
    async def _chat_context(self, account: str, mode: str):
        """返回 (context, 实际形态, 是否临时切到了桌面)。"""
        if mode == "desktop":
            ctx = await self.context(account, headless=False, minimized=False, mobile=False)
            return ctx, "desktop", RUNTIME.headless
        ctx = await self.context(account)
        flags = self._modes.get(account) or (RUNTIME.headless, True, True)
        return ctx, ("mobile" if flags[2] else "desktop"), False

    async def _detect_chat_wall(self, account: str, page) -> None:
        for selector in CHAT_CAPTCHA_SELECTORS:
            try:
                locator = page.locator(selector)
                if await locator.count() and await locator.first.is_visible():
                    self.start_cooldown(account, RUNTIME.cooldown_sec)
                    raise RiskControl(f"会话页出现验证码/安全验证（{selector}）")
            except RiskControl:
                raise
            except Exception:  # noqa: BLE001
                continue

        text = ""
        try:
            text = await page.inner_text("body")
        except Exception:  # noqa: BLE001
            pass
        if any(marker in text for marker in CHAT_RISK_MARKERS):
            self.start_cooldown(account, RUNTIME.cooldown_sec)
            raise RiskControl("会话页提示需要安全验证/访问过于频繁")
        if any(marker in text for marker in CHAT_LOGIN_MARKERS):
            raise LoginRequired("会话页要求登录，登录态可能已失效")

    async def _find_chat_input(self, page, timeout_ms: int):
        deadline = time.monotonic() + timeout_ms / 1000
        while time.monotonic() < deadline:
            for selector in CHAT_INPUT_SELECTORS:
                try:
                    locator = page.locator(selector)
                    count = await locator.count()
                    for index in range(min(count, 3)):
                        item = locator.nth(index)
                        if await item.is_visible():
                            return item, selector
                except Exception:  # noqa: BLE001
                    continue
            try:
                locator = page.get_by_placeholder(CHAT_INPUT_PLACEHOLDER)
                if await locator.count():
                    item = locator.first
                    if await item.is_visible():
                        return item, "placeholder"
            except Exception:  # noqa: BLE001
                pass
            await asyncio.sleep(0.5)
        return None, ""

    async def _chat_send_button(self, page, timeout_ms: int = 5_000):
        """发送按钮在输入文字前是 disabled 的，要等它变可用再返回。"""
        deadline = time.monotonic() + timeout_ms / 1000
        while time.monotonic() < deadline:
            for selector in CHAT_SEND_SELECTORS:
                try:
                    locator = page.locator(selector)
                    count = await locator.count()
                    for index in range(min(count, 4)):
                        item = locator.nth(index)
                        if await item.is_visible() and await item.is_enabled():
                            return item, selector
                except Exception:  # noqa: BLE001
                    continue
            await asyncio.sleep(0.3)
        return None, ""

    async def _read_chat_input(self, locator) -> str:
        try:
            return await locator.input_value()
        except Exception:  # noqa: BLE001
            try:
                return await locator.inner_text()
            except Exception:  # noqa: BLE001
                return ""

    async def _await_sent(self, page, text: str, input_locator, timeout_ms: int) -> bool:
        """发送成功的判定：输入框被清空 + 消息文本出现在会话里，两者都成立才算。"""
        deadline = time.monotonic() + timeout_ms / 1000
        cleared = False
        while time.monotonic() < deadline:
            current = await self._read_chat_input(input_locator)
            if not current.strip():
                cleared = True
                break
            await asyncio.sleep(0.5)
        if not cleared:
            return False
        needle = (text or "").strip()[:12]
        if not needle:
            return True
        while time.monotonic() < deadline:
            try:
                if await page.get_by_text(needle, exact=False).count():
                    return True
            except Exception:  # noqa: BLE001
                pass
            await asyncio.sleep(0.5)
        return False

    async def _screenshot(self, page, item_id: str, prefix: str) -> str:
        try:
            PATHS.ensure()
            name = f"{prefix}_{item_id}_{int(time.time() * 1000)}.png"
            await page.screenshot(path=str(PATHS.shots / name), timeout=8_000)
            return name
        except Exception:  # noqa: BLE001
            return ""

    async def _probe_chat_dom(self, page) -> dict:
        """探测用：把输入框/按钮的候选选择器与页面片段抓出来，不点任何东西。"""
        report: dict[str, Any] = {
            "inputs": [], "buttons": [], "textarea_count": 0, "editable_count": 0,
            "body_text_head": "", "iframe_srcs": [],
        }
        for selector in CHAT_INPUT_SELECTORS:
            entry: dict[str, Any] = {"selector": selector, "count": -1, "visible": False, "html": ""}
            try:
                locator = page.locator(selector)
                entry["count"] = await locator.count()
                if entry["count"]:
                    item = locator.first
                    entry["visible"] = await item.is_visible()
                    entry["html"] = (await item.evaluate("el => el.outerHTML"))[:240]
            except Exception:  # noqa: BLE001
                pass
            report["inputs"].append(entry)
        for selector in CHAT_SEND_SELECTORS:
            entry = {"selector": selector, "count": -1, "visible": False, "enabled": False, "html": ""}
            try:
                locator = page.locator(selector)
                entry["count"] = await locator.count()
                if entry["count"]:
                    item = locator.first
                    entry["visible"] = await item.is_visible()
                    entry["enabled"] = await item.is_enabled()
                    entry["html"] = (await item.evaluate("el => el.outerHTML"))[:240]
            except Exception:  # noqa: BLE001
                pass
            report["buttons"].append(entry)
        try:
            report["textarea_count"] = await page.locator("textarea").count()
            report["editable_count"] = await page.locator("[contenteditable='true']").count()
            report["body_text_head"] = (await page.inner_text("body"))[:400]
            report["iframe_srcs"] = await page.eval_on_selector_all(
                "iframe", "els => els.map(e => e.src)"
            )
        except Exception:  # noqa: BLE001
            pass
        return report

    async def send_chat(
        self,
        account: str,
        item_id: str,
        seller_id: str,
        text: str,
        *,
        mode: str = "auto",
        dry_run: bool = False,
        pace_sec: float = 4.0,
    ) -> dict:
        """在临时页里把一句话发进会话，并回读确认。dry_run 只填不发。"""
        remaining = self.cooldown_remaining(account)
        if remaining > 0:
            raise RiskControl(f"风控冷却中，还需约 {int(remaining // 60) + 1} 分钟")

        state = await self.login_state(account)
        if not state.get("logged_in"):
            await self.goto_home(account)
            state = await self.login_state(account)
            if not state.get("logged_in"):
                raise LoginRequired(state.get("detail") or "登录态已失效")

        ctx, used_mode, switched = await self._chat_context(account, mode)
        self._chat_mode[account] = used_mode
        await self._throttle(account)
        page = await ctx.new_page()
        url = CHAT_URL.format(item_id=item_id, seller_id=seller_id)
        started = time.monotonic()
        selectors = {"input": "", "send": ""}
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=45_000)
            await asyncio.sleep(random.uniform(2.0, 3.5))
            if "passport" in page.url or "/login" in page.url:
                raise LoginRequired("会话页被跳转到登录，登录态已失效")
            await self._detect_chat_wall(account, page)

            input_locator, input_selector = await self._find_chat_input(page, 12_000)
            if input_locator is None:
                probe = await self._probe_chat_dom(page)
                raise ChatPageUnusable("会话页没有可用的输入框", reason="no_input", probe=probe)
            selectors["input"] = input_selector

            await input_locator.click()
            try:
                await input_locator.fill(text)
            except Exception:  # noqa: BLE001
                pass
            current = await self._read_chat_input(input_locator)
            if text.strip() not in current:
                await input_locator.click()
                await page.keyboard.press("Control+A")
                await page.keyboard.press("Backspace")
                await page.keyboard.type(text, delay=40)

            if dry_run:
                return {
                    "ok": True, "confirmed": False, "dry_run": True, "mode": used_mode,
                    "selectors": selectors, "url": url, "final_url": page.url,
                    "screenshot": await self._screenshot(page, item_id, "chat-probe"),
                    "network_ret": "", "elapsed_ms": int((time.monotonic() - started) * 1000),
                    "probe": await self._probe_chat_dom(page),
                }

            # 软节流：只在真正发送前等，降低风控概率
            await asyncio.sleep(max(0.5, pace_sec) + random.uniform(0, 1.0))

            button, button_selector = await self._chat_send_button(page)
            selectors["send"] = button_selector
            clicked = False
            if button is not None:
                try:
                    await button.click(timeout=5_000)
                    clicked = True
                except Exception:  # noqa: BLE001
                    clicked = False
            if not clicked:
                await page.keyboard.press("Enter")

            confirmed = await self._await_sent(page, text, input_locator, 12_000)
            return {
                "ok": True, "confirmed": confirmed, "dry_run": False, "mode": used_mode,
                "selectors": selectors, "url": url, "final_url": page.url,
                "screenshot": await self._screenshot(page, item_id, "contact"),
                "network_ret": "", "elapsed_ms": int((time.monotonic() - started) * 1000),
            }
        finally:
            try:
                await page.close()
            except Exception:  # noqa: BLE001
                pass
            if switched:
                # 临时切过桌面窗：用完立刻回滚，别让后续扫描静默跑在桌面 UA 上
                await self.restart(account)

    # ------------------------------------------------------------------ 会话监听（只读）
    async def _settle_im_page(self, page, linger: tuple[float, float]) -> None:
        await asyncio.sleep(random.uniform(*linger))
        if not _is_login_url(page.url):
            return
        # SSO 有时会先落到登录再跳回来，多等几秒再判定失效
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline and _is_login_url(page.url):
            await asyncio.sleep(0.6)

    async def _goto_im(self, account: str, url: str, linger: tuple[float, float]):
        ctx = await self.context(account)
        page = await ctx.new_page()
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=45_000)
            await self._settle_im_page(page, linger)
            return page
        except Exception:
            try:
                await page.close()
            except Exception:  # noqa: BLE001
                pass
            raise

    async def _close_page(self, page) -> None:
        if page is None:
            return
        try:
            await page.close()
        except Exception:  # noqa: BLE001
            pass

    async def _open_im_page(
        self,
        account: str,
        url: str,
        linger: tuple[float, float],
        *,
        login_message: str = "会话页被跳转到登录，登录态已失效",
    ):
        """打开 IM 页。被踢到登录时自动重建浏览器，避免把仍有效的登录态误判成过期。"""
        page = await self._goto_im(account, url, linger)
        login_exc: Optional[LoginRequired] = None
        if _is_login_url(page.url):
            login_exc = LoginRequired(login_message)
        else:
            try:
                await self._detect_chat_wall(account, page)
            except LoginRequired as exc:
                login_exc = exc
            except Exception:
                await self._close_page(page)
                raise
        if login_exc is None:
            return page

        await self._close_page(page)
        state = await self.revive_session(account)
        if not state.get("logged_in"):
            raise LoginRequired(state.get("detail") or str(login_exc))
        page = await self._goto_im(account, url, linger)
        try:
            if _is_login_url(page.url):
                raise LoginRequired(login_message)
            await self._detect_chat_wall(account, page)
            return page
        except Exception:
            await self._close_page(page)
            raise

    async def _ensure_im_login(self, account: str) -> None:
        state = await self.login_state(account)
        if state.get("logged_in"):
            return
        await self.goto_home(account)
        state = await self.login_state(account)
        if not state.get("logged_in"):
            raise LoginRequired(state.get("detail") or "登录态已失效")

    async def read_im_inbox(self, account: str) -> list[dict]:
        """打开会话列表页并抓取会话概览。只读：只导航、只 evaluate，绝不点击发送。

        返回 [{nick, last_message, seller_id, item_id, unread}]。
        风控/登录墙抛出对应异常；抓不到返回空列表，由上层记一次页面失败。
        """
        remaining = self.cooldown_remaining(account)
        if remaining > 0:
            raise RiskControl(f"风控冷却中，还需约 {int(remaining // 60) + 1} 分钟")
        await self._ensure_im_login(account)

        page = await self._open_im_page(
            account, IM_INBOX_URL, (2.0, 3.5),
            login_message="会话列表页被跳转到登录，登录态已失效",
        )
        try:
            raw = await page.evaluate(JS_EXTRACT_IM_LIST)
            if not raw:
                return []
            try:
                data = json.loads(raw) if isinstance(raw, str) else raw
            except (json.JSONDecodeError, TypeError):
                return []
            return data if isinstance(data, list) else []
        finally:
            await self._close_page(page)

    async def read_im_conversation(self, account: str, item_id: str, seller_id: str) -> list[dict]:
        """打开某个会话页并抓取消息气泡。只读，不填字不发送。

        返回 [{direction: seller|me, text}]，最多 80 条。
        """
        await self._ensure_im_login(account)
        url = CHAT_URL.format(item_id=item_id, seller_id=seller_id)
        page = await self._open_im_page(
            account, url, (1.5, 2.8),
            login_message="会话页被跳转到登录，登录态已失效",
        )
        try:
            raw = await page.evaluate(JS_EXTRACT_IM_MESSAGES)
            if not raw:
                return []
            try:
                data = json.loads(raw) if isinstance(raw, str) else raw
            except (json.JSONDecodeError, TypeError):
                return []
            return data if isinstance(data, list) else []
        finally:
            await self._close_page(page)

    async def save_state(self, account: str) -> Path:
        ctx = await self.context(account)
        PATHS.ensure()
        target = PATHS.states / f"{account}.json"
        await ctx.storage_state(path=str(target))
        return target

    async def import_state(self, account: str, snapshot_path: str) -> int:
        """导入浏览器扩展导出的快照（cookies 数组或完整增强快照）。"""
        raw = json.loads(Path(snapshot_path).read_text(encoding="utf-8"))
        cookies = raw.get("cookies", raw if isinstance(raw, list) else [])
        normalized = []
        for cookie in cookies:
            item = {
                "name": cookie["name"],
                "value": cookie["value"],
                "domain": cookie.get("domain") or ".goofish.com",
                "path": cookie.get("path") or "/",
            }
            if cookie.get("expires"):
                item["expires"] = float(cookie["expires"])
            if cookie.get("httpOnly") is not None:
                item["httpOnly"] = bool(cookie["httpOnly"])
            if cookie.get("secure") is not None:
                item["secure"] = bool(cookie["secure"])
            item["sameSite"] = cookie.get("sameSite") or "Lax"
            normalized.append(item)
        ctx = await self.context(account)
        await ctx.add_cookies(normalized)
        PATHS.ensure()
        preserved = {
            "cookies": normalized,
            "env": raw.get("env") if isinstance(raw, dict) else None,
            "meta": raw.get("meta") if isinstance(raw, dict) else None,
        }
        (PATHS.states / f"{account}.json").write_text(
            json.dumps({k: v for k, v in preserved.items() if v}, ensure_ascii=False, indent=1),
            encoding="utf-8",
        )
        from hunter.goofish.fingerprint import fingerprint_from_snapshot, is_mobile_fingerprint, save_fingerprint

        fingerprint = fingerprint_from_snapshot(raw if isinstance(raw, dict) else {})
        if fingerprint and is_mobile_fingerprint(fingerprint):
            save_fingerprint(account, fingerprint)
        return len(normalized)

    # ------------------------------------------------------------------ mtop 调用
    async def soft_call(self, account: str, api: str, data: dict) -> Optional[dict]:
        """只试一次：超时/风控就当没有，不重建浏览器、不设冷却。

        用于卖家主页这类「有最好、没有也能继续」的补充数据，不能因为它
        把整轮扫描停掉或把浏览器的搜索页关掉。
        """
        try:
            page = await self.page(account)
            async with self._locks[account]:
                await self._throttle(account)
                result = await page.evaluate(CALL_JS, {"api": api, "data": data})
            classify(result)
            return result
        except Exception:  # noqa: BLE001
            return None

    async def call(self, account: str, api: str, data: dict, *, retries: int = 1) -> dict:
        for attempt in range(retries + 1):
            try:
                page = await self.page(account)
                async with self._locks[account]:
                    await self._throttle(account)
                    result = await page.evaluate(CALL_JS, {"api": api, "data": data})
                classify(result)
                self._cooldown_until.pop(account, None)
                return result
            except SessionStale:
                await self.restart(account)
                await asyncio.sleep(2.0)
                if attempt >= retries:
                    raise SessionStale(
                        "接口连续超时，已重建浏览器；直调通道暂不可用"
                    )
                try:
                    await self.ensure_login(account)
                except Exception:  # noqa: BLE001
                    pass
            except TokenExpired:
                await self._refresh_token(account, page)
                self._warmed.discard(account)
                if attempt >= retries:
                    raise
            except (ApiError, RiskControl, LoginRequired):
                raise
        raise ApiError("mtop 调用未返回结果")

    async def _throttle(self, account: str) -> None:
        last = self._last_call.get(account, 0.0)
        wait = RUNTIME.call_interval - (time.monotonic() - last)
        if wait > 0:
            await asyncio.sleep(wait + random.uniform(0, 0.15))
        self._last_call[account] = time.monotonic()

    async def _refresh_token(self, account: str, page) -> None:
        await asyncio.sleep(random.uniform(0.6, 1.2))
        try:
            if str(page.url).startswith(HOME.rstrip("/")):
                await page.reload(wait_until="domcontentloaded", timeout=30_000)
            else:
                await page.goto(HOME, wait_until="domcontentloaded", timeout=30_000)
        except Exception:
            await page.goto(HOME, wait_until="domcontentloaded", timeout=30_000)
        await asyncio.sleep(random.uniform(1.0, 2.0))
        state = await self.login_state(account)
        if not state["logged_in"]:
            raise LoginRequired("刷新后仍未登录")
        self._warmed.discard(account)
        await self.warmup(account)
