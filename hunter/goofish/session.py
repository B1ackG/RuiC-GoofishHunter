"""浏览器会话：不是去「点页面」，而是把浏览器当成一台带签名的 API 网关。

为什么这么绕：
- 裸 HTTP 直连 mtop 会被风控拦（实测 ret = RGV587_ERROR::SM）；
- 但页面里的 `window.lib.mtop.request` 自带签名与安全头，能在页面内直接拿到 JSON；
- 于是每个账号只维持一个后台页面，搜索/详情/卖家全部走页面内 mtop 调用，
  不为每件商品开详情页、不点筛选按钮，这是整条链路能跑快的关键。
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import random
import re
import signal
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Optional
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
# 注意：列表 DOM 里只有昵称/摘要，没有 itemId / peerUserId，所以这里只作兜底展示，
# 真正的 ID 从页面自身的 IM WebSocket 帧里解析（见 _parse_im_conversations）。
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
    const rows = Array.from(document.querySelectorAll(
        '[class*="conversation-item"], li[role=listitem], div[role=listitem], ' +
        '[class*="conversation"], [class*="session"], [class*="chat-list"] li, ' +
        '[class*="msg-list"] li, [class*="im-list"] li'
    ));
    for (const row of rows) {
        try {
            const nick = pickText(row, ['.name-text', '[class*="nick"]', '[class*="name"]', 'h3', 'h4']);
            const last = pickText(row, ['.last-msg-text', '[class*="last-msg"]', '[class*="message"]', '[class*="desc"]']);
            if (!nick && !last) continue;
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

# 单个会话的完整消息：WS 帧拿不到时的 DOM 兜底。
# 只读消息区（#msg-list-container），绝不把整页文案当成消息，避免把界面文字当卖家回复。
JS_EXTRACT_IM_MESSAGES = r"""
(() => {
    const out = [];
    const root = document.querySelector('#msg-list-container') || document.querySelector('[class*="message-list"]');
    if (!root) return JSON.stringify(out);
    const nodes = Array.from(root.querySelectorAll(
        '.ant-list-item, [class*="message-item"], [class*="msg-item"], [class*="bubble"]'
    ));
    const mid = (window.innerWidth || 0) / 2;
    for (const el of nodes) {
        try {
            const text = (el.innerText || el.textContent || '').trim();
            if (!text || text.length > 400) continue;
            const cls = String(el.className || '').toLowerCase();
            let isMe = /self|mine|outgoing|right|my-/.test(cls);
            if (!isMe) {
                const rect = el.getBoundingClientRect();
                isMe = rect.width > 0 && (rect.left + rect.width / 2) > mid;
            }
            out.push({direction: isMe ? 'me' : 'seller', text: text.slice(0, 400)});
        } catch (e) {}
    }
    return JSON.stringify(out.slice(-80));
})()
"""


# ---------------------------------------------------------------- IM WebSocket 帧解析（只读）
# 闲鱼 IM 的会话列表与消息历史由 wss://wss-goofish.dingtalk.com 推送，JSON 结构实测：
#   列表：body.userConvs[].singleChatUserConversation
#         .singleChatConversation.extension.{itemId,itemSellerId,extUserId,itemTitle}
#         .singleChatConversation.{pairFirst,pairSecond,cid}
#         .lastMessage.message.content.custom.summary / .sender.uid / .createAt
#   消息：body.userMessageModels[].message.{content.custom.summary, sender.uid, createAt, messageId}
# 比 DOM 稳，而且能拿到数字 ID（列表 DOM 里没有）。


def _im_conversations_payload(payload: object) -> list:
    if not isinstance(payload, dict):
        return []
    body = payload.get("body")
    if not isinstance(body, dict):
        return []
    convs = body.get("userConvs")
    return convs if isinstance(convs, list) else []


def _im_messages_payload(payload: object) -> list:
    if not isinstance(payload, dict):
        return []
    body = payload.get("body")
    if not isinstance(body, dict):
        return []
    models = body.get("userMessageModels")
    return models if isinstance(models, list) else []


def _im_text_of(message: dict) -> str:
    """取一条 IM 消息的文本：优先 summary，其次解码 custom.data 里的 text。"""
    content = message.get("content") or {}
    custom = content.get("custom") if isinstance(content, dict) else None
    if not isinstance(custom, dict):
        return ""
    text = str(custom.get("summary") or "").strip()
    if text:
        return text
    data = custom.get("data")
    if not isinstance(data, str) or not data:
        return ""
    try:
        padded = data + "=" * (-len(data) % 4)
        decoded = json.loads(base64.b64decode(padded).decode("utf-8"))
    except Exception:  # noqa: BLE001
        return ""
    if not isinstance(decoded, dict):
        return ""
    return str(((decoded.get("text") or {}) if isinstance(decoded.get("text"), dict) else {}).get("text") or "").strip()


def _parse_im_conversations(payload: object) -> list[dict]:
    """把 userConvs 帧解析成 [{item_id, seller_id, nick, title, last_message, unread, ts, cid}]。"""
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for entry in _im_conversations_payload(payload):
        if not isinstance(entry, dict):
            continue
        sc = entry.get("singleChatUserConversation") or {}
        if not isinstance(sc, dict):
            continue
        conv = sc.get("singleChatConversation") or {}
        if not isinstance(conv, dict):
            continue
        ext = conv.get("extension") if isinstance(conv.get("extension"), dict) else {}
        last_msg = ((sc.get("lastMessage") or {}).get("message") or {})
        if not isinstance(last_msg, dict):
            last_msg = {}
        last_ext = last_msg.get("extension") if isinstance(last_msg.get("extension"), dict) else {}

        me = str(ext.get("extUserId") or "").strip()
        pair_first = str(conv.get("pairFirst") or "").split("@")[0]
        pair_second = str(conv.get("pairSecond") or "").split("@")[0]
        # 「对方」= 不是自己的那一方。itemSellerId 只作兜底：
        # 如果这个会话是别人来问我自己挂的宝贝，itemSellerId 就是我，用它会把方向搞反。
        if me:
            if pair_first and pair_first != me:
                seller_id = pair_first
            elif pair_second and pair_second != me:
                seller_id = pair_second
            else:
                seller_id = ""
        else:
            seller_id = str(ext.get("itemSellerId") or "").strip() or pair_first or pair_second
        item_id = str(ext.get("itemId") or "").strip()
        if not item_id.isdigit() or not seller_id.isdigit():
            # 系统通知 / 无商品的会话，无法关联到商品，跳过
            continue
        key = (item_id, seller_id)
        if key in seen:
            continue
        seen.add(key)

        sender = str((last_msg.get("sender") or {}).get("uid") or "").split("@")[0]
        nick = ""
        if sender and sender != me:
            # reminderTitle 是最后一条消息发送者的昵称；只有对方发的才是卖家昵称
            nick = str(last_ext.get("reminderTitle") or "").strip()
        text = _im_text_of(last_msg)
        try:
            unread = int(sc.get("redPoint") or 0)
        except (TypeError, ValueError):
            unread = 0
        try:
            ts = int(sc.get("modifyTime") or 0)
        except (TypeError, ValueError):
            ts = 0
        out.append({
            "nick": nick[:60],
            "last_message": text[:300],
            "seller_id": seller_id,
            "item_id": item_id,
            "title": str(ext.get("itemTitle") or "").strip()[:120],
            "unread": unread,
            "ts": ts,
            "cid": str(conv.get("cid") or "").split("@")[0],
            "last_sender": sender,
            "last_message_id": str(last_msg.get("messageId") or ""),
        })
    out.sort(key=lambda row: row.get("ts") or 0, reverse=True)
    return out


def _parse_im_messages(payload: object, peer_id: str) -> list[dict]:
    """把 userMessageModels 帧解析成 [{direction, text, ts, message_id}]，按时间正序。"""
    peer = str(peer_id or "").strip()
    out: list[dict] = []
    seen: set[str] = set()
    for model in _im_messages_payload(payload):
        if not isinstance(model, dict):
            continue
        msg = model.get("message") or {}
        if not isinstance(msg, dict):
            continue
        text = _im_text_of(msg)
        if not text:
            continue
        message_id = str(msg.get("messageId") or "")
        if message_id and message_id in seen:
            continue
        if message_id:
            seen.add(message_id)
        sender = str((msg.get("sender") or {}).get("uid") or "").split("@")[0]
        try:
            ts = int(msg.get("createAt") or 0)
        except (TypeError, ValueError):
            ts = 0
        out.append({
            "direction": "seller" if sender and sender == peer else "me",
            "text": text[:400],
            "ts": ts,
            "message_id": message_id,
        })
    out.sort(key=lambda row: row.get("ts") or 0)
    return out


class _WsFrameCollector:
    """挂在 page 上的只读 WS 帧收集器：只解析 JSON 帧，不改页面状态。"""

    def __init__(self) -> None:
        self.payloads: list[dict] = []

    def attach(self, page) -> None:
        try:
            page.on("websocket", self._on_ws)
        except Exception:  # noqa: BLE001
            pass

    def _on_ws(self, ws) -> None:
        def on_frame(payload) -> None:
            try:
                text = payload.decode("utf-8", "ignore") if isinstance(payload, bytes) else str(payload)
            except Exception:  # noqa: BLE001
                return
            if not text.startswith("{") or len(text) > 4_000_000:
                return
            try:
                data = json.loads(text)
            except (json.JSONDecodeError, TypeError):
                return
            if isinstance(data, dict):
                self.payloads.append(data)

        try:
            ws.on("framereceived", on_frame)
        except Exception:  # noqa: BLE001
            pass

    async def wait_for(self, predicate, timeout: float = 20.0):
        """等到第一个满足 predicate 的 JSON 帧；超时返回 None。"""
        deadline = time.monotonic() + max(1.0, timeout)
        while time.monotonic() < deadline:
            for payload in list(self.payloads):
                try:
                    if predicate(payload):
                        return payload
                except Exception:  # noqa: BLE001
                    continue
            await asyncio.sleep(0.35)
        return None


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
# 页面级风控文案：只在会话区文本里出现这些整句才判定拦截。
# 不能用「验证码」这类词——卖家聊天里就可能出现，会误伤。
PAGE_RISK_MARKERS = ("请完成验证", "访问受限", "当前环境异常", "操作过于频繁", "被挤爆了")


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

# 注入脚本绝不能抛：Playwright 会把它当成渲染进程崩溃（Target crashed）。
# 新版 Edge 上 navigator.webdriver / plugins 经常是不可配置的。
INIT_SCRIPT = """
(() => {
    const hide = (target, key, value) => {
        try { Object.defineProperty(target, key, {get: () => value}); } catch (e) {}
    };
    hide(navigator, 'webdriver', undefined);
    hide(navigator, 'plugins', [1, 2, 3, 4, 5]);
    hide(navigator, 'languages', ['zh-CN', 'zh', 'en-US', 'en']);
    hide(navigator, 'maxTouchPoints', 5);
    try { window.chrome = {runtime: {}, loadTimes: function() {}, csi: function() {}}; } catch (e) {}
    try {
        const permissions = window.navigator.permissions;
        const originalQuery = permissions && permissions.query;
        if (typeof originalQuery === 'function') {
            permissions.query = (parameters) => (
                parameters && parameters.name === 'notifications'
                    ? Promise.resolve({state: Notification.permission})
                    : originalQuery.call(permissions, parameters)
            );
        }
    } catch (e) {}
})();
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


def _chrome_window_args(*, want_headless: bool, want_minimized: bool) -> list[str]:
    """有头窗的位置/状态。后台窗必须 start-minimized，不能先出现在屏内再收。"""
    if want_headless:
        return []
    args = ["--window-size=1440,900"]
    if want_minimized:
        args.append("--start-minimized")
    else:
        args.append("--window-position=80,80")
    return args


def _list_profile_browser_pids_win(profile: Path) -> list[int]:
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
        return []
    raw = (listing.stdout or "").strip()
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return []
    if isinstance(data, dict):
        data = [data]
    pids: list[int] = []
    for item in data:
        cmd = str(item.get("CommandLine") or "").lower()
        pid = item.get("ProcessId")
        if not pid or marker not in cmd:
            continue
        pids.append(int(pid))
    return pids


def _list_profile_browser_pids(profile: Path) -> list[int]:
    if os.name == "nt":
        return _list_profile_browser_pids_win(profile)
    marker = f"--user-data-dir={profile}"
    try:
        listing = subprocess.run(
            ["ps", "-ax", "-o", "pid=,command="],
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout
    except Exception:  # noqa: BLE001
        return []
    pids: list[int] = []
    for line in listing.splitlines():
        line = line.strip()
        if marker not in line:
            continue
        pid_text = line.split(None, 1)[0]
        if pid_text.isdigit():
            pids.append(int(pid_text))
    return pids


def _kill_profile_browsers(profile: Path) -> int:
    """清掉还占着这个 profile 的浏览器进程。

    服务被强杀（launchd -k、崩溃、终端关掉）时，Playwright 来不及关浏览器，
    残留进程会一直锁着 profile，之后每次抓取都报「profile 被占用」。
    只杀命令行里写明这一份 user-data-dir 的进程，不碰用户自己的浏览器。
    """
    killed = 0
    for pid in _list_profile_browser_pids(profile):
        if _kill_pid(pid):
            killed += 1
    return killed


# ShowWindow(SW_SHOWMINNOACTIVE)：最小化且不激活，避免切虚拟桌面
SW_SHOWMINNOACTIVE = 7
HWND_BOTTOM = 1
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010


def _hwnds_for_pids(pids: set[int]) -> list[int]:
    if os.name != "nt" or not pids:
        return []
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    found: list[int] = []
    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _enum(hwnd, _lparam):
        proc = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(proc))
        if int(proc.value) in pids:
            found.append(int(hwnd))
        return True

    callback = enum_proc(_enum)
    user32.EnumWindows(callback, 0)
    return found


def _minimize_hwnds_no_activate(hwnds, *, user32=None) -> int:
    """把窗口收到任务栏，不抢前台、不切虚拟桌面。"""
    if not hwnds:
        return 0
    if user32 is None:
        if os.name != "nt":
            return 0
        import ctypes

        user32 = ctypes.windll.user32
    flags = SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE
    count = 0
    for hwnd in hwnds:
        try:
            user32.ShowWindow(hwnd, SW_SHOWMINNOACTIVE)
            user32.SetWindowPos(hwnd, HWND_BOTTOM, 0, 0, 0, 0, flags)
            count += 1
        except Exception:  # noqa: BLE001
            pass
    return count


def _minimize_profile_windows_win(profile: Path) -> bool:
    pids = set(_list_profile_browser_pids(profile))
    if not pids:
        return False
    hwnds = _hwnds_for_pids(pids)
    return _minimize_hwnds_no_activate(hwnds) > 0


def _is_target_crash(exc: BaseException) -> bool:
    """浏览器渲染进程挂了：不是某一件商品的问题，整份上下文都得重建。"""
    text = str(exc).lower()
    return any(
        token in text
        for token in (
            "target crashed",
            "target closed",
            "page crashed",
            "browser has been closed",
            "context or browser has been closed",
        )
    )


def _safe_page_url(page) -> str:
    try:
        return str(getattr(page, "url", "") or "")
    except Exception:  # noqa: BLE001
        return ""


def _is_home_url(url: str) -> bool:
    return (url or "").split("#")[0].split("?")[0].rstrip("/") == HOME.rstrip("/")


async def _settle_page(page, timeout: float = 3_500) -> None:
    """等页面导航/接口安静下来。

    闲鱼首页对失效 cookie 会先回 200 壳页（带 mtop、地址还是首页），几百毫秒后
    再由前端 JS 跳到 passport 登录页。不等这一跳就检查 page.url / mtop，会把
    过期登录态误判成已登录。已经安静过的页面会立即返回，不会平白多等。
    """
    waiter = getattr(page, "wait_for_load_state", None)
    if waiter is None:
        return
    try:
        await waiter("networkidle", timeout=timeout)
    except Exception:  # noqa: BLE001
        pass


# 桌面端首页即使登录态过期也不会跳走，地址仍是 www.goofish.com，但页面上会
# 挂出登录入口 / 可见的 passport 登录框 iframe。只看 URL 和 cookie 名会把
# 「打开登录窗口」误判成已登录，窗口随即被当成登录成功关掉。
LOGIN_WALL_JS = """
() => {
    const body = document.body;
    if (!body) return '';
    const visible = (el) => {
        try {
            const rect = el.getBoundingClientRect();
            const style = window.getComputedStyle(el);
            return rect.width > 0 && rect.height > 0
                && style.visibility !== 'hidden' && style.display !== 'none'
                && style.opacity !== '0';
        } catch (e) { return false; }
    };
    const text = body.innerText || '';
    if (text.includes('非法访问')) return 'blocked';
    for (const frame of document.querySelectorAll('iframe')) {
        const src = String(frame.src || '');
        if (/passport\\.goofish\\.|login\\.taobao\\.|\\/login/i.test(src) && visible(frame)) {
            return 'login_frame';
        }
    }
    for (const el of document.querySelectorAll('a, button, [role="button"], [class*="nick"]')) {
        if ((el.textContent || '').trim() !== '登录') continue;
        if (visible(el)) return 'login_entry';
    }
    return '';
}
"""


async def _page_login_wall(page) -> str:
    """检查首页 DOM 上的未登录信号；返回 blocked / login_frame / login_entry / 空。"""
    evaluator = getattr(page, "evaluate", None)
    if evaluator is None:
        return ""
    try:
        value = await evaluator(LOGIN_WALL_JS)
    except Exception:  # noqa: BLE001
        return ""
    return value if isinstance(value, str) else ""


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
        # 渲染进程已死、但 Playwright 还握着未 close 的 page 对象
        self._dead_accounts: set[str] = set()
        # 这个上下文里 new_page() 已经 Target crashed，别每条详情再撞一次
        self._new_page_broken: set[str] = set()
        # 等 IM WebSocket 首批帧的超时（秒）：测试里可以调小
        self.im_inbox_ws_timeout = 22.0
        self.im_message_ws_timeout = 18.0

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
        # PowerShell 扫本机全部 Edge 进程会卡住事件循环，网页 /api/health 一起死
        await asyncio.to_thread(_kill_profile_browsers, profile)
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
            "args": [
                "--disable-blink-features=AutomationControlled",
                # Windows + Edge 无头下新开渲染进程很容易 GPU 崩溃（Target crashed）
                "--disable-gpu",
                "--disable-extensions",
            ],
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
        options["args"].extend(
            _chrome_window_args(want_headless=want_headless, want_minimized=want_minimized)
        )
        BUS.emit("info", f"正在启动浏览器（{account}）…")

        async def launch(**kwargs):
            return await asyncio.wait_for(
                pw.chromium.launch_persistent_context(**kwargs),
                timeout=40,
            )

        try:
            ctx = await launch(channel=RUNTIME.browser_channel, **options)
        except asyncio.TimeoutError:
            BUS.emit("warn", f"浏览器启动超时（{account}），清理残留后重试")
            await asyncio.to_thread(_kill_profile_browsers, profile)
            await asyncio.sleep(2.0)
            retry_opts = {
                **options,
                "args": [arg for arg in (options.get("args") or []) if arg != "--disable-gpu"],
            }
            try:
                ctx = await launch(channel=RUNTIME.browser_channel, **retry_opts)
            except Exception as retry_exc:  # noqa: BLE001
                self._release_profile_lock(account)
                raise RuntimeError(
                    f"浏览器启动失败（{account}）：启动超时。"
                    "请先停掉另一个 hunter 进程，并关掉占用该 profile 的 Edge。"
                ) from retry_exc
        except Exception as exc:
            message = str(exc).lower()
            if "channel" in message or "distribution" in message:
                options.pop("channel", None)
                ctx = await launch(**options)
            elif "processsingleton" in message or ("profile" in message and "in use" in message):
                # 端口进程没了但浏览器还挂着：清干净后再拉一次
                await asyncio.to_thread(_kill_profile_browsers, profile)
                await asyncio.sleep(2.0)
                try:
                    ctx = await launch(channel=RUNTIME.browser_channel, **options)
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

        def _on_close(*_args):
            if self._contexts.get(account) is ctx:
                self._dead_accounts.add(account)

        try:
            ctx.on("close", _on_close)
        except Exception:  # noqa: BLE001
            pass
        self._dead_accounts.discard(account)
        self._new_page_broken.discard(account)
        self._contexts[account] = ctx
        self._locks.setdefault(account, asyncio.Lock())
        self._modes[account] = mode
        await self._apply_window_policy(
            account, want_headless=want_headless, want_minimized=want_minimized
        )
        return ctx

    async def _apply_window_policy(
        self, account: str, *, want_headless: bool, want_minimized: bool
    ) -> None:
        """后台有头窗只收起、不抢前台。扫码窗由 interactive_login 自己 raise。"""
        if want_headless:
            return
        if want_minimized:
            await self.minimize(account, attempts=2)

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

    def _mark_minimized(self, account: str) -> None:
        flags = self._modes.get(account) or (False, True, True)
        self._modes[account] = (flags[0], False, flags[2])

    async def minimize(self, account: str, attempts: int = 6) -> bool:
        """把窗口最小化：抓取照常跑，屏幕和焦点都不被占用。

        Windows 上 CDP setWindowBounds(minimized) 会先激活窗口，把用户从
        其他虚拟桌面拽过来，所以走 ShowWindow(SW_SHOWMINNOACTIVE)。
        macOS 上命令行窗口位置参数无效（实测会被系统拉回屏内）；
        窗口刚建好时 CDP 的 setWindowBounds 也可能被忽略，所以重试几次。
        """
        ctx = self._contexts.get(account)
        if ctx is None:
            return False
        profile = PATHS.profiles / account
        if os.name == "nt":
            for _ in range(max(1, attempts)):
                try:
                    ok = await asyncio.to_thread(_minimize_profile_windows_win, profile)
                except Exception:  # noqa: BLE001
                    ok = False
                if ok:
                    self._mark_minimized(account)
                    return True
                await asyncio.sleep(0.4)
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
                        self._mark_minimized(account)
                        return True
                finally:
                    await cdp.detach()
            except Exception:  # noqa: BLE001
                # 窗口收不起来不该影响抓取，下一轮再试
                pass
            await asyncio.sleep(0.4)
        return False

    async def return_to_background(self, account: str) -> None:
        """扫码/救会话完成后，不要把有头窗留给后续抓取。

        默认无头：关掉桌面窗再按 RUNTIME 拉起，避免最小化窗口被 page.goto
        唤醒、把用户从别的虚拟桌面拽回来。调试有头时只收窗、不抢焦点。
        """
        if RUNTIME.headless:
            await self.restart(account)
            try:
                await self.context(account)
            except Exception as exc:  # noqa: BLE001
                BUS.emit("warn", f"后台浏览器尚未拉起（{account}）：{exc}", account=account)
            return
        await self.minimize(account)

    async def restart(self, account: str) -> None:
        """关掉卡死的上下文，下一次调用会重新拉起浏览器并加载页面。"""
        ctx = self._contexts.pop(account, None)
        self._pages.pop(account, None)
        self._modes.pop(account, None)
        self._chat_mode.pop(account, None)
        self._warmed.discard(account)
        self._dead_accounts.discard(account)
        self._new_page_broken.discard(account)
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
            await self.return_to_background(account)
            BUS.emit("ok", f"浏览器已重建，登录态仍有效（{account}）", account=account)
            return state
        BUS.emit("warn", f"重建后仍未登录（{account}），需要重新扫码", account=account)
        return state

    def _context_alive(self, ctx: Any) -> bool:
        if ctx is None:
            return False
        account = next((name for name, stored in self._contexts.items() if stored is ctx), None)
        if account and account in self._dead_accounts:
            return False
        try:
            pages = list(ctx.pages)
            if not pages:
                return False
            return any(not page.is_closed() for page in pages)
        except Exception:  # noqa: BLE001
            if account:
                self._dead_accounts.add(account)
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
            self._watch_page(account, page)
        return page

    def _watch_page(self, account: str, page) -> None:
        def mark_dead(*_args):
            self._dead_accounts.add(account)

        try:
            page.on("crash", mark_dead)
        except Exception:  # noqa: BLE001
            pass

    async def _borrow_page(self, account: str):
        """临时页优先；这个上下文里 new_page 已经崩过，就改用常驻页。

        实测 Windows + Edge 无头：搜索用的常驻页还活着，再 new_page 却会
        Target crashed。常驻页能用时不要重建整份上下文。
        """
        ctx = await self.context(account)
        if account not in self._new_page_broken:
            try:
                return await ctx.new_page(), True
            except Exception as exc:  # noqa: BLE001
                if not _is_target_crash(exc):
                    raise
                self._new_page_broken.add(account)
                BUS.emit("warn", f"浏览器无法新开标签页，改用常驻页（{account}）：{exc}")
                if not self._context_alive(ctx):
                    await self.restart(account)
        page = await self.page(account)
        return page, False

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
            self._dead_accounts.discard(account)
            self._new_page_broken.discard(account)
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
        has_cookies = "unb" in names and "_m_h5_tk" in names
        url = _safe_page_url(page)
        if has_cookies and _is_home_url(url):
            # 首页可能只是「先回来、再被前端踢去登录」的壳页，等跳转落定再看地址
            await _settle_page(page)
            url = _safe_page_url(page)
        result = {"logged_in": False, "cookies": len(cookies), "url": url}
        if not has_cookies:
            return {**result, "detail": "缺少 unb / _m_h5_tk，需要扫码登录"}
        # 只看 cookie 名不够：服务端会话失效后旧 cookie 仍留在浏览器里，
        # 打开闲鱼会被 302 到 passport 登录页（页面没有 mtop 库）。否则扫码窗
        # 会一闪即报「登录成功」，真实扫描又一直报没有 mtop 运行库。
        if _is_login_url(url):
            return {**result, "detail": "页面被跳转到登录页，旧登录态已失效，需要重新扫码登录"}
        if not url.startswith(HOME.rstrip("/")):
            return {**result, "detail": "页面尚未打开闲鱼，无法确认登录态"}
        if _is_home_url(url):
            wall = await _page_login_wall(page)
            if wall == "blocked":
                return {**result, "detail": "页面被闲鱼拦截（非法访问），无法确认登录态"}
            if wall:
                return {**result, "detail": "页面仍显示登录入口，旧登录态已失效，需要重新扫码登录"}
        return {**result, "logged_in": True, "detail": "已登录"}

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
            if _is_login_url(_safe_page_url(page)):
                raise LoginRequired("页面被跳转到登录页，登录态已失效，需要重新扫码登录")
            await page.reload(wait_until="domcontentloaded", timeout=45_000)
            await asyncio.sleep(random.uniform(1.0, 2.0))
            ready = await page.evaluate("() => !!(window.lib && typeof window.lib.mtop === 'function')")
            if not ready:
                if _is_login_url(_safe_page_url(page)):
                    raise LoginRequired("页面被跳转到登录页，登录态已失效，需要重新扫码登录")
                raise LoginRequired("页面没有加载出 mtop 运行库（网络异常或被风控拦截，请稍后重试）")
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
        """页面驱动的详情：在常驻页上导航到商品，拦详情响应。

        不要为每件商品 ctx.new_page()：Windows + Edge 无头下新开渲染进程会直接
        Target crashed，而搜索用的那张常驻页还活着，于是看起来像「每条详情都失败」。
        wait_ms 只影响「等详情响应」这一步：复核已下架商品时调小，别让一个死链
        把整轮扫描拖住。
        """
        await self._throttle(account)
        # 详情是整页导航，比接口调用重得多：再压一段随机间隔，模拟真人翻页。
        await asyncio.sleep(random.uniform(0.8, 2.0))
        payload: Optional[dict] = None
        for attempt in range(2):
            page = await self.page(account)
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
                break
            except Exception as exc:  # noqa: BLE001
                url = _safe_page_url(page)
                if _is_target_crash(exc) and attempt == 0:
                    BUS.emit("warn", f"详情页崩溃，正在重建浏览器后重试 {item_id}")
                    self._dead_accounts.add(account)
                    await self.restart(account)
                    continue
                if "passport" in url or "/login" in url:
                    raise LoginRequired("商品页被跳转到登录，登录态已失效")
                return None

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
            ctx = await self.context(account, headless=False, minimized=True, mobile=False)
            return ctx, "desktop", RUNTIME.headless
        ctx = await self.context(account)
        flags = self._modes.get(account) or (RUNTIME.headless, True, True)
        return ctx, ("mobile" if flags[2] else "desktop"), False

    async def _detect_chat_wall(self, account: str, page) -> None:
        # 注意：闲鱼页面初始化时会短暂注入 baxia 安全 iframe（0x0、display:none），
        # 只按选择器命中会把它误判成验证码，导致监听整轮被风控拦下。
        # 所以必须同时满足「有实际尺寸 + 可见」才算真的验证墙。
        for selector in CHAT_CAPTCHA_SELECTORS:
            try:
                locator = page.locator(selector)
                count = await locator.count()
                for index in range(min(count, 3)):
                    element = locator.nth(index)
                    try:
                        box = await element.bounding_box()
                    except Exception:  # noqa: BLE001
                        continue
                    if not box or box.get("width", 0) < 80 or box.get("height", 0) < 60:
                        continue
                    if not await element.is_visible():
                        continue
                    self.start_cooldown(account, RUNTIME.cooldown_sec)
                    raise RiskControl(
                        f"会话页出现验证码/安全验证（{selector}，"
                        f"{int(box.get('width', 0))}x{int(box.get('height', 0))} @"
                        f"{int(box.get('x', 0))},{int(box.get('y', 0))}，{page.url[:80]}）"
                    )
            except RiskControl:
                raise
            except Exception:  # noqa: BLE001
                continue

        text = ""
        try:
            text = await page.inner_text("body")
        except Exception:  # noqa: BLE001
            pass
        if any(marker in text for marker in PAGE_RISK_MARKERS):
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

    async def _outgoing_count(self, page, text: str) -> int | None:
        try:
            rows = json.loads(await page.evaluate(JS_EXTRACT_IM_MESSAGES))
            return sum(row.get("direction") == "me" and row.get("text") == text.strip()
                       for row in rows)
        except Exception:
            return None

    async def _await_sent(self, page, text: str, input_locator, timeout_ms: int,
                          before: int | None) -> bool:
        if before is None:
            return False
        deadline = time.monotonic() + timeout_ms / 1000
        while time.monotonic() < deadline:
            if not (await self._read_chat_input(input_locator)).strip():
                count = await self._outgoing_count(page, text)
                if count is not None and count > before:
                    return True
            await asyncio.sleep(0.5)
        return False

    async def _screenshot(self, page, item_id: str, prefix: str) -> str:
        if os.getenv("HUNTER_CHAT_SCREENSHOTS") != "1":
            return ""
        try:
            PATHS.ensure()
            safe_id = re.sub(r"[^0-9a-zA-Z_-]", "_", item_id)[:80]
            name = f"{prefix}_{safe_id}_{int(time.time() * 1000)}.png"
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
        before_send: Callable[[], bool] | None = None,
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

        _ctx, used_mode, switched = await self._chat_context(account, mode)
        self._chat_mode[account] = used_mode
        await self._throttle(account)
        page, _owned = await self._borrow_page(account)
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
            before = await self._outgoing_count(page, text)
            if (await self._read_chat_input(input_locator)).strip() != text.strip():
                raise ChatPageUnusable("输入内容不匹配，已取消", reason="input_changed")
            if before_send is not None and not before_send():
                raise ChatPageUnusable("发送条件已变化，已取消", reason="blocked")
            # 点击超时也可能已投递，不再追加一次 Enter。
            if button is not None:
                await button.click(timeout=5_000)
            else:
                await input_locator.press("Enter")
            confirmed = await self._await_sent(page, text, input_locator, 12_000, before)
            return {
                "ok": True, "confirmed": confirmed, "dry_run": False, "mode": used_mode,
                "selectors": selectors, "url": url, "final_url": page.url,
                "screenshot": await self._screenshot(page, item_id, "contact"),
                "network_ret": "", "elapsed_ms": int((time.monotonic() - started) * 1000),
            }
        finally:
            await self._close_page(page)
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

    async def _goto_im(self, account: str, url: str, linger: tuple[float, float], collector: Optional[_WsFrameCollector] = None):
        page, _owned = await self._borrow_page(account)
        # WS 帧在 goto 之后几秒就推送，必须在导航前挂监听，否则会漏掉首批会话列表
        if collector is not None:
            collector.attach(page)
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=45_000)
            await self._settle_im_page(page, linger)
            return page
        except Exception:
            await self._close_page(page)
            raise

    async def _close_page(self, page) -> None:
        if page is None:
            return
        # 常驻搜索页关了，下一轮就只能再 new_page，而那正是 Target crashed 的触发点
        if any(page is cached for cached in self._pages.values()):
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
        collector: Optional[_WsFrameCollector] = None,
    ):
        """打开 IM 页。被踢到登录时自动重建浏览器，避免把仍有效的登录态误判成过期。"""
        page = await self._goto_im(account, url, linger, collector)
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
        page = await self._goto_im(account, url, linger, collector)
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
        """打开会话列表页，只读解析页面自身的 IM WebSocket 帧。

        返回 [{item_id, seller_id, nick, title, last_message, unread, ts, cid}]。
        风控/登录墙抛出对应异常；抓不到返回空列表，由上层记一次页面失败。
        """
        remaining = self.cooldown_remaining(account)
        if remaining > 0:
            raise RiskControl(f"风控冷却中，还需约 {int(remaining // 60) + 1} 分钟")
        await self._ensure_im_login(account)

        collector = _WsFrameCollector()
        page = await self._open_im_page(
            account, IM_INBOX_URL, (2.0, 3.5),
            login_message="会话列表页被跳转到登录，登录态已失效",
            collector=collector,
        )
        try:
            payload = await collector.wait_for(
                lambda data: bool(_im_conversations_payload(data)),
                timeout=self.im_inbox_ws_timeout,
            )
            if payload is None:
                # 没有拿到会话帧：可能是接口改版或页面没同步完，交给上层降级
                return []
            return _parse_im_conversations(payload)
        finally:
            await self._close_page(page)

    async def read_im_conversation(self, account: str, item_id: str, seller_id: str) -> list[dict]:
        """打开某个会话页，只读解析 WS 里的消息历史；WS 拿不到时退回 DOM 气泡。

        返回 [{direction: seller|me, text, ts, message_id}]，按时间正序。
        """
        await self._ensure_im_login(account)
        url = CHAT_URL.format(item_id=item_id, seller_id=seller_id)
        collector = _WsFrameCollector()
        page = await self._open_im_page(
            account, url, (1.5, 2.8),
            login_message="会话页被跳转到登录，登录态已失效",
            collector=collector,
        )
        try:
            payload = await collector.wait_for(
                lambda data: bool(_im_messages_payload(data)),
                timeout=self.im_message_ws_timeout,
            )
            if payload is not None:
                messages = _parse_im_messages(payload, seller_id)
                if messages:
                    return messages
            # 兜底：只读消息区 DOM（不回退整页文本，避免把界面文字当消息）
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
