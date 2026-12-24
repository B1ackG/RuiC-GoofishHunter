"""共享的 httpx 客户端构造：复用 SSLContext，避免每次请求重建证书上下文卡住事件循环。

Windows 上每次 `httpx.AsyncClient()` 都会同步加载一遍 CA 证书（实测单次可到 1～2 秒），
默认还会同时创建直连与代理 transport，重复加载多次；这些同步操作发生在事件循环线程里，
会把网页 API 与 SSE 连接一起卡住。这里只构建一次 SSLContext，所有客户端复用。
"""
from __future__ import annotations

import ssl
import threading
from typing import Any

import certifi
import httpx

_lock = threading.Lock()
_context: ssl.SSLContext | None = None


def shared_ssl_context() -> ssl.SSLContext:
    """进程内共享的 SSLContext；优先用系统证书库，空库时回退 certifi。"""
    global _context
    if _context is None:
        with _lock:
            if _context is None:
                ctx = ssl.create_default_context()
                if not ctx.get_ca_certs():
                    ctx.load_verify_locations(cafile=certifi.where())
                _context = ctx
    return _context


def async_client(**kwargs: Any) -> httpx.AsyncClient:
    """构造 AsyncClient，默认复用共享 SSLContext；显式传 verify 时以调用方为准。"""
    if "verify" not in kwargs:
        kwargs["verify"] = shared_ssl_context()
    return httpx.AsyncClient(**kwargs)
