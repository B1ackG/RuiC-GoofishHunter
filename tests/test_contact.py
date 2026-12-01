"""一键发私信：成功、幂等、并发守卫与风控映射。全部用 FakeHub，不启动浏览器。"""
import asyncio

import pytest

from hunter import repo
from hunter.goofish.errors import ChatPageUnusable, LoginRequired, RiskControl
from hunter.models import ItemCard
from hunter.pipeline import Pipeline


def _card(item_id="1001", seller_id="9001", price=2200.0):
    return ItemCard(item_id=item_id, title="vivo X200 Pro 16+512", price=price,
                    price_display=f"¥{price:.0f}", seller_id=seller_id,
                    seller_nick="小明", area="江苏")


class FakeChatHub:
    def __init__(self, outcome="sent"):
        self.outcome = outcome
        self.calls = []
        self.cooldowns = []

    def session_lock(self, account):
        return asyncio.Lock()

    async def ensure_login(self, account, keyword=None):
        return None

    def cooldown_remaining(self, account):
        return 0.0

    def start_cooldown(self, account, seconds):
        self.cooldowns.append((account, seconds))

    async def send_chat(self, account, item_id, seller_id, text, **kwargs):
        self.calls.append({"account": account, "item_id": item_id, "seller_id": seller_id,
                           "text": text, **kwargs})
        if self.outcome == "risk":
            raise RiskControl("RGV587_ERROR::SM")
        if self.outcome == "login":
            raise LoginRequired("cookies expired")
        if self.outcome == "no_input":
            raise ChatPageUnusable("会话页没有可用的输入框", reason="no_input",
                                   probe={"inputs": [{"selector": "textarea", "count": 0}]})
        if self.outcome == "unconfirmed":
            return {"ok": True, "confirmed": False, "mode": "mobile", "selectors": {},
                    "url": "https://www.goofish.com/im?itemId=1001&peerUserId=9001",
                    "screenshot": "s.png"}
        return {"ok": True, "confirmed": True, "mode": "mobile",
                "selectors": {"input": "textarea", "send": "button"},
                "url": "https://www.goofish.com/im?itemId=1001&peerUserId=9001",
                "final_url": "https://www.goofish.com/im?itemId=1001&peerUserId=9001",
                "screenshot": "s.png"}


@pytest.fixture()
def contact_item(fresh_db):
    repo.settings_set({"contact_enabled": "1", "contact_pace_sec": "0.5"})
    repo.item_upsert_card(_card())
    repo.account_ensure("default")
    return "1001"


async def test_send_message_success_and_audit(contact_item):
    hub = FakeChatHub()
    pipeline = Pipeline(hub=hub)
    result = await pipeline.send_message(contact_item, "你好，还在吗？", request_id="req-ok")
    assert result["ok"] is True

    rows = repo.messages_for_item(contact_item)
    assert len(rows) == 1 and rows[0]["status"] == "sent"
    assert rows[0]["seller_id"] == "9001"
    assert rows[0]["text"] == "你好，还在吗？"
    assert rows[0]["mode"] == "mobile"
    assert rows[0]["screenshot"] == "s.png"
    assert rows[0]["raw"]["selectors"]["input"] == "textarea"
    assert len(hub.calls) == 1


async def test_send_message_disabled_writes_nothing(contact_item):
    repo.settings_set({"contact_enabled": "0"})
    pipeline = Pipeline(hub=FakeChatHub())
    result = await pipeline.send_message(contact_item, "你好")
    assert result["code"] == "disabled"
    assert repo.messages_for_item(contact_item) == []


async def test_send_message_missing_item(fresh_db):
    repo.settings_set({"contact_enabled": "1"})
    result = await Pipeline(hub=FakeChatHub()).send_message("nope", "你好")
    assert result["code"] == "item_missing"


async def test_send_message_rejects_encrypted_seller_id(fresh_db):
    repo.settings_set({"contact_enabled": "1"})
    repo.item_upsert_card(_card(seller_id="encryptedABC"))
    result = await Pipeline(hub=FakeChatHub()).send_message("1001", "你好")
    assert result["code"] == "no_seller"
    assert "加密 ID" in result["error"]
    assert repo.messages_for_item("1001") == []


async def test_send_message_during_cooldown_does_not_strike(contact_item):
    repo.account_risk_bump("default", base_sec=900)
    hub = FakeChatHub()
    result = await Pipeline(hub=hub).send_message(contact_item, "你好")
    assert result["code"] == "risk"
    assert "冷却" in result["error"]
    assert hub.calls == []
    assert hub.cooldowns == []
    assert repo.account_get_by_name("default")["risk_strikes"] == 1


async def test_send_message_risk_cools_down(contact_item):
    hub = FakeChatHub(outcome="risk")
    result = await Pipeline(hub=hub).send_message(contact_item, "你好")
    assert result["code"] == "risk"
    assert hub.cooldowns and hub.cooldowns[0][0] == "default"
    assert repo.account_get_by_name("default")["status"] == "risk"
    rows = repo.messages_for_item(contact_item)
    assert rows[0]["status"] == "failed" and rows[0]["reason"] == "risk"


async def test_send_message_login_marks_expired(contact_item):
    result = await Pipeline(hub=FakeChatHub(outcome="login")).send_message(contact_item, "你好")
    assert result["code"] == "login"
    assert repo.account_get_by_name("default")["status"] == "expired"
    assert repo.messages_for_item(contact_item)[0]["reason"] == "login"


async def test_send_message_no_input_keeps_probe(contact_item):
    result = await Pipeline(hub=FakeChatHub(outcome="no_input")).send_message(contact_item, "你好")
    assert result["code"] == "no_input"
    row = repo.messages_for_item(contact_item)[0]
    assert row["status"] == "failed"
    assert row["raw"]["probe"]["inputs"][0]["count"] == 0


async def test_send_message_unconfirmed_is_not_retried(contact_item):
    hub = FakeChatHub(outcome="unconfirmed")
    result = await Pipeline(hub=hub).send_message(contact_item, "你好")
    assert result["ok"] is False and result["code"] == "unconfirmed"
    assert len(hub.calls) == 1
    assert repo.messages_for_item(contact_item)[0]["status"] == "unconfirmed"


async def test_send_message_blocks_double_click(contact_item):
    class SlowHub(FakeChatHub):
        def __init__(self):
            super().__init__()
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def send_chat(self, *args, **kwargs):
            self.started.set()
            await self.release.wait()
            return await super().send_chat(*args, **kwargs)

    hub = SlowHub()
    pipeline = Pipeline(hub=hub)
    first = asyncio.create_task(pipeline.send_message(contact_item, "你好", request_id="a"))
    await hub.started.wait()
    second = await pipeline.send_message(contact_item, "你好", request_id="b")
    assert second["code"] == "busy"
    hub.release.set()
    assert (await first)["ok"] is True
    assert len(hub.calls) == 1


async def test_send_message_replays_same_request_id(contact_item):
    hub = FakeChatHub()
    pipeline = Pipeline(hub=hub)
    first = await pipeline.send_message(contact_item, "你好", request_id="same")
    second = await pipeline.send_message(contact_item, "你好", request_id="same")
    assert first["ok"] is True
    assert second["duplicate"] is True and second["ok"] is True
    assert len(hub.calls) == 1
    assert len(repo.messages_for_item(contact_item)) == 1


async def test_send_message_busy_while_scanning(contact_item):
    pipeline = Pipeline(hub=FakeChatHub())
    pipeline._running.add(1)
    result = await pipeline.send_message(contact_item, "你好")
    assert result["code"] == "busy"
    assert repo.messages_for_item(contact_item) == []


async def test_send_message_length_guard(contact_item):
    repo.settings_set({"contact_max_len": "5"})
    hub = FakeChatHub()
    pipeline = Pipeline(hub=hub)
    assert (await pipeline.send_message(contact_item, "六个字符超过上限"))["code"] == "too_long"
    assert (await pipeline.send_message(contact_item, "   "))["code"] == "empty"
    assert hub.calls == []