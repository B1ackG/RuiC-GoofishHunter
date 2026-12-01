"""传输层异常：把闲鱼的各种 ret 归成四种可处理的情况。"""
from __future__ import annotations


class GoofishError(Exception):
    """所有传输层异常的基类。"""


class LoginRequired(GoofishError):
    """登录态失效，需要重新扫码。"""


class RiskControl(GoofishError):
    """触发闲鱼风控（滑块/验证/限流），继续跑只会更糟，必须停下来。"""


class TokenExpired(GoofishError):
    """mtop token 过期，通常刷新页面即可自愈。"""


class SessionStale(GoofishError):
    """页面会话卡死（典型表现：接口一直 TIMEOUT），需要重建浏览器上下文。"""


class ApiError(GoofishError):
    """业务错误（参数不对、商品下架等），重试没有意义。"""


class ChatPageUnusable(GoofishError):
    """会话页打开了，但没有可用的输入框/发送按钮（选择器失效或移动端被拦）。"""

    def __init__(self, message: str, *, reason: str = "no_input", probe: dict | None = None) -> None:
        super().__init__(message)
        self.reason = reason
        self.probe = probe or {}
