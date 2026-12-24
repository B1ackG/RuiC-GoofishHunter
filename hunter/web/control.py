"""本机服务控制：从网页触发重启。只绑 127.0.0.1。"""
from __future__ import annotations

import os
import subprocess
import sys
from typing import Optional

from hunter.config import PROJECT_ROOT, RUNTIME

_restarting = False
# 测试可替换，避免真的拉起进程或退出
_popen = subprocess.Popen
_exit = os._exit

HELPER = r"""
import os, socket, sys, time
port = int(sys.argv[1])
root = sys.argv[2]
os.chdir(root)
deadline = time.time() + 25
while time.time() < deadline:
    sock = socket.socket()
    sock.settimeout(0.25)
    try:
        busy = sock.connect_ex(("127.0.0.1", port)) == 0
    except OSError:
        busy = True
    finally:
        sock.close()
    if not busy:
        break
    time.sleep(0.2)
os.execv(sys.executable, [sys.executable, "-u", "-m", "hunter", "serve", "--port", str(port)])
"""


def is_restarting() -> bool:
    return _restarting


def mark_restarting() -> bool:
    """第一次调用返回 True；已经在重启中返回 False。"""
    global _restarting
    if _restarting:
        return False
    _restarting = True
    return True


def serve_argv(port: int) -> list[str]:
    return [sys.executable, "-u", "-m", "hunter", "serve", "--port", str(int(port))]


def run_server(app, *, host: str, port: int) -> None:
    """先占端口再进 lifespan，避免 Windows 上 Playwright 抢在 uvicorn bind 前面。"""
    import uvicorn
    from uvicorn.config import STARTUP_FAILURE

    config = uvicorn.Config(
        app,
        host=host,
        port=int(port),
        log_level="info",
        http="h11" if sys.platform == "win32" else "auto",
    )
    sock = config.bind_socket()
    # uvicorn 会把监听 socket 标成可继承；这里改回不可继承，避免重启时
    # 帮手进程 / 新进程 / Playwright 子进程继承旧 socket，导致端口被幽灵监听占住。
    sock.set_inheritable(False)
    server = uvicorn.Server(config)
    try:
        server.run(sockets=[sock])
    except KeyboardInterrupt:
        pass
    if not server.started:
        sys.exit(STARTUP_FAILURE)


def spawn_successor(port: Optional[int] = None) -> object:
    """起一个短命帮手：等旧进程释放端口后再 exec 新的 serve。"""
    listen = int(port or RUNTIME.port)
    kwargs: dict = {
        "args": [sys.executable, "-c", HELPER, str(listen), str(PROJECT_ROOT)],
        "cwd": str(PROJECT_ROOT),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if sys.platform == "win32":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
        no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        kwargs["creationflags"] = flags | no_window
        # 保持 close_fds=False：venv 的 python.exe 转发器依赖继承标准句柄；
        # 监听 socket 已在 run_server 里设为不可继承，不会再被带进子进程。
        kwargs["close_fds"] = False
    else:
        kwargs["start_new_session"] = True
        kwargs["close_fds"] = True
    return _popen(**kwargs)


async def perform_restart(*, port: Optional[int] = None, delay: float = 0.45) -> None:
    import asyncio

    from hunter.web.app import HUB, SCHEDULER

    await asyncio.sleep(delay)
    try:
        await SCHEDULER.stop()
    except Exception:  # noqa: BLE001
        pass
    try:
        await HUB.close()
    except Exception:  # noqa: BLE001
        pass
    spawn_successor(port)
    _exit(0)
