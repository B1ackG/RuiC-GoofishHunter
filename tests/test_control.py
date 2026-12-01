"""本机重启：只检查拼出来的命令，绝不真的拉起进程。"""
import subprocess
import sys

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
    else:
        assert captured["start_new_session"] is True
