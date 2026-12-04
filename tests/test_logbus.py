"""日志总线的控制台编码兜底：GBK 控制台不能因为 ¥ 之类字符把请求打挂。"""
from hunter.logbus import LogBus


def test_emit_survives_gbk_console(monkeypatch):
    bus = LogBus()
    printed: list[str] = []

    def fake_print(line, *args, **kwargs):
        if "¥" in line:
            raise UnicodeEncodeError("gbk", line, 0, 1, "illegal multibyte sequence")
        printed.append(line)

    monkeypatch.setattr("builtins.print", fake_print)
    event = bus.emit("ok", "联网查价：狼途 GK65 → ¥99.9")

    # 事件和 JSONL 日志保留原文；只有控制台输出降级成 GBK 安全字符
    assert event["msg"] == "联网查价：狼途 GK65 → ¥99.9"
    assert printed and "?" in printed[-1]
