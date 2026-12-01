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
