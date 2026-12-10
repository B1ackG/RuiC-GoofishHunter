"""通知文案测试：一条推送必须能让人立刻做决定。"""
import asyncio

from hunter.notify import digest_text, format_alert, in_quiet_hours, send
from hunter import notify as notify_mod


def test_alert_contains_price_market_and_question():
    item = {
        "item_id": "1001",
        "title": "个人自用 vivo X200 Pro 16+512 几乎全新",
        "price": 2200,
        "area": "江苏",
        "seller_nick": "小明",
        "labels_json": {"成色": "几乎全新", "拆修和功能": "无任何维修"},
        "link": "https://www.goofish.com/item?id=1001",
    }
    score = {
        "score": 88,
        "verdict": "强烈推荐",
        "market_median": 2699,
        "discount_pct": 18.5,
        "reasons": ["比同规格 512G 中位价低 18.5%"],
        "flags": ["包邮"],
        "llm": {"ask_seller": "电池健康还有多少？", "summary": "值得聊", "ai_delta": 6},
    }
    title, body = format_alert(item, score)
    assert "88分" in title
    assert "¥2,200" in body
    assert "中位 ¥2,699" in body
    assert "低 19%" in body or "低 18%" in body
    assert "几乎全新" in body
    assert "电池健康还有多少" in body
    assert "AI 加减：+6" in body
    assert "goofish.com/item" in body


def test_digest_lists_candidates():
    alerts = [
        {"score": {"score": 90}, "item": {"price": 2200, "title": "A"}},
        {"score": {"score": 70}, "item": {"price": 2600, "title": "B"}},
    ]
    title, body = digest_text(alerts)
    assert "2 条" in title
    assert "90分" in body and "70分" in body


def test_quiet_hours_parsing_is_defensive():
    assert in_quiet_hours("") is False
    assert in_quiet_hours("not-a-range") is False
    # 全天区间
    assert in_quiet_hours("00:00-23:59") is True


def test_desktop_channel_skipped_off_windows(monkeypatch):
    monkeypatch.setattr(notify_mod, "os", type("OS", (), {"name": "posix"})())
    result = asyncio.run(send("标题", "正文", {"notify_channels": "desktop"}))
    assert result == {"desktop": False}


def test_desktop_channel_does_not_open_http(monkeypatch):
    monkeypatch.setattr(notify_mod, "_send_desktop", lambda *args, **kwargs: True)

    async def boom(*args, **kwargs):
        raise AssertionError("desktop 渠道不该走 httpx")

    monkeypatch.setattr(notify_mod.httpx, "AsyncClient", boom)
    result = asyncio.run(send("标题", "https://www.goofish.com/item?id=1",
                              {"notify_channels": "desktop"}))
    assert result == {"desktop": True}


def test_desktop_toast_beeps_and_calls_powershell(monkeypatch):
    monkeypatch.setattr(notify_mod.os, "name", "nt")
    beeps = []
    runs = []
    monkeypatch.setattr(notify_mod, "_beep", lambda: beeps.append(True) or True)

    class Completed:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(*args, **kwargs):
        runs.append(args[0])
        return Completed()

    monkeypatch.setattr(notify_mod.subprocess, "run", fake_run)
    assert notify_mod._send_desktop(
        "【80分·强烈推荐】vivo",
        "值\nhttps://www.goofish.com/item?id=1001",
    ) is True
    assert beeps and runs
    command = runs[0]
    assert command[0].lower() == "powershell"
    assert "LoadXml" in command[-1]
    assert "ToastNotification" in command[-1]


def test_desktop_success_requires_toast(monkeypatch):
    monkeypatch.setattr(notify_mod.os, "name", "nt")
    monkeypatch.setattr(notify_mod, "_beep", lambda: True)
    monkeypatch.setattr(notify_mod, "_show_windows_toast", lambda *args: False)
    assert notify_mod._send_desktop("标题", "正文") is False


def test_toast_xml_includes_launch_and_escapes():
    xml = notify_mod._toast_xml("a < b", "line\nhttps://x.test/?q=1&y=2",
                                "https://x.test/?q=1&y=2")
    assert "a &lt; b" in xml
    assert 'activationType="protocol"' in xml
    assert "q=1&amp;y=2" in xml
    assert 'audio silent="true"' in xml
