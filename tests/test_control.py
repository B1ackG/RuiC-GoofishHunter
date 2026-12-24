"""本机重启：只检查拼出来的命令，绝不真的拉起进程。"""
import socket
import subprocess
import sys
import types

from hunter.web import control


def test_serve_argv_uses_current_interpreter():
    argv = control.serve_argv(7801)
    assert argv[:4] == [sys.executable, "-u", "-m", "hunter"]
    assert argv[-2:] == ["--port", "7801"]


def test_spawn_successor_starts_helper(monkeypatch):
    captured = {}

    def fake_popen(**kwargs):
        captured.update(kwargs)
        return "proc"

    monkeypatch.setattr(control, "_popen", fake_popen)
    assert control.spawn_successor(7801) == "proc"
    assert captured["args"][0] == sys.executable
    assert captured["args"][1] == "-c"
    assert captured["args"][2] == control.HELPER
    assert captured["args"][3] == "7801"
    if sys.platform == "win32":
        assert captured["creationflags"] & subprocess.DETACHED_PROCESS
        assert captured["close_fds"] is False
    else:
        assert captured["start_new_session"] is True


def test_run_server_binds_socket_before_serving(monkeypatch):
    captured = {}

    class FakeConfig:
        def __init__(self, app, **kwargs):
            captured["kwargs"] = kwargs

        def bind_socket(self):
            captured["bound"] = True

            class FakeSock:
                def set_inheritable(self, flag):
                    captured["inheritable"] = flag

            return FakeSock()

    class FakeServer:
        def __init__(self, config):
            self.started = True

        def run(self, sockets=None):
            captured["sockets"] = sockets

    monkeypatch.setitem(sys.modules, "uvicorn", types.SimpleNamespace(
        Config=FakeConfig, Server=FakeServer,
    ))
    monkeypatch.setitem(sys.modules, "uvicorn.config", types.SimpleNamespace(STARTUP_FAILURE=3))
    control.run_server(object(), host="127.0.0.1", port=3000)
    assert captured["bound"] is True
    assert captured["inheritable"] is False
    assert captured["sockets"] and len(captured["sockets"]) == 1
    assert captured["sockets"][0].__class__.__name__ == "FakeSock"
    if sys.platform == "win32":
        assert captured["kwargs"]["http"] == "h11"


def test_port_is_open_detects_bound_socket():
    from hunter.web.app import port_is_open

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    port = sock.getsockname()[1]
    try:
        assert port_is_open("127.0.0.1", port) is True
        assert port_is_open("127.0.0.1", 1) is False
    finally:
        sock.close()


async def test_scheduler_starts_after_listen_timeout(monkeypatch):
    from hunter.web import app as webapp

    calls = []

    async def fake_start():
        calls.append("start")

    monkeypatch.setattr(webapp.SCHEDULER, "start", fake_start)
    monkeypatch.setattr(webapp, "port_is_open", lambda *a, **k: False)
    await webapp.start_scheduler_when_listening(timeout=0.15)
    assert calls == ["start"]


async def test_scheduler_starts_once_port_opens(monkeypatch):
    from hunter.web import app as webapp

    calls = []

    async def fake_start():
        calls.append("start")

    monkeypatch.setattr(webapp.SCHEDULER, "start", fake_start)
    monkeypatch.setattr(webapp, "port_is_open", lambda *a, **k: True)
    await webapp.start_scheduler_when_listening(timeout=2)
    assert calls == ["start"]
