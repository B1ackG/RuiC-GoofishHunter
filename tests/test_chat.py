"""会话监听、AI 建议与自动开场白：全部用 FakeHub / mock，不启动浏览器。"""
import asyncio
import time

import pytest

from hunter import messaging, repo
from hunter.goofish.errors import LoginRequired
from hunter.models import ItemCard, MarketStats, ScoreResult, Watch
from hunter.pipeline import Pipeline


class FakeMonitorHub:
    def __init__(self, inbox=None, conversations=None):
        self.inbox = inbox or []
        self.conversations = conversations or {}
        self.sent = []
        self.cooldowns = []

    def session_lock(self, account):
        return asyncio.Lock()

    def cooldown_remaining(self, account):
        return 0.0

    def start_cooldown(self, account, seconds):
        self.cooldowns.append((account, seconds))

    async def read_im_inbox(self, account):
        return self.inbox

    async def read_im_conversation(self, account, item_id, seller_id):
        return self.conversations.get(item_id, [])

    async def send_chat(self, account, item_id, seller_id, text, **kwargs):
        self.sent.append({"item_id": item_id, "seller_id": seller_id, "text": text, **kwargs})
        return {"ok": True, "confirmed": True, "mode": "mobile", "selectors": {},
                "url": f"https://www.goofish.com/im?itemId={item_id}&peerUserId={seller_id}",
                "screenshot": ""}


def _item(item_id="1001", seller_id="9001", price=2200.0):
    return ItemCard(item_id=item_id, title="vivo X200 Pro 16+512", price=price,
                    price_display=f"¥{price:.0f}", seller_id=seller_id,
                    seller_nick="小明", area="江苏")


def _seed_scored_item(fresh_db, *, item_id="1001", seller_id="9001", score=90, verdict="buy"):
    watch = repo.watch_create(Watch(name="vivo", keyword="vivo x200 pro", interval_sec=300))
    repo.item_upsert_card(_item(item_id=item_id, seller_id=seller_id))
    repo.score_upsert(item_id, watch.id, ScoreResult(score=score, verdict="强烈推荐",
                                                    market=MarketStats(count=5, median=2600)))
    repo.score_set_llm(item_id, watch.id, {"ai_delta": 4, "confidence": 0.8})
    repo.account_ensure("default")
    return watch.id


def test_chat_message_dedup_and_conversation(fresh_db):
    first = repo.chat_message_add(item_id="1001", seller_id="9001", seller_nick="小明",
                                  direction="seller", role="observed", text="在吗",
                                  fingerprint="same", state="new")
    second = repo.chat_message_add(item_id="1001", seller_id="9001", seller_nick="小明",
                                   direction="seller", role="observed", text="在吗",
                                   fingerprint="same", state="new")
    assert first is not None and second is None
    assert repo.chat_unseen_count() == 1
    convs = repo.chat_conversations()
    assert len(convs) == 1
    assert convs[0]["last_text"] == "在吗"
    assert convs[0]["new_count"] == 1
    repo.chat_mark_read("1001")
    assert repo.chat_unseen_count() == 0


def test_suggestion_fingerprint_distinguishes_reply_target(fresh_db):
    a = repo.chat_message_add(item_id="1001", seller_id="9001", direction="me",
                              role="suggestion", text="还在的", reply_to=1)
    b = repo.chat_message_add(item_id="1001", seller_id="9001", direction="me",
                              role="suggestion", text="还在的", reply_to=2)
    assert a is not None and b is not None


def test_auto_send_candidates_filters(fresh_db):
    _seed_scored_item(fresh_db, item_id="1001", seller_id="9001", score=90, verdict="buy")
    _seed_scored_item(fresh_db, item_id="1002", seller_id="9002", score=70, verdict="buy")
    _seed_scored_item(fresh_db, item_id="1003", seller_id="9003", score=95, verdict="skip")
    _seed_scored_item(fresh_db, item_id="1004", seller_id="encrypted", score=99, verdict="buy")

    rows = repo.auto_send_candidates(85, 10)
    assert {row["item_id"] for row in rows} == {"1001", "1003"}
    rows = repo.auto_send_candidates(90, 10)
    assert [row["item_id"] for row in rows] == ["1003", "1001"]


async def test_greeting_template_and_no_key(fresh_db):
    # 无 Key：AI 调用返回 None，不抛异常
    assert await messaging.generate_greeting(item={"title": "x"}, settings={"llm_enabled": "0"}) is None
    assert await messaging.generate_reply_suggestion(
        item={"title": "x"}, conversation=[{"direction": "seller", "text": "在吗"}],
        settings={"llm_enabled": "0"},
    ) is None
    # 固定模板优先，不依赖 AI
    text = await messaging.generate_greeting(
        item={"title": "x"}, settings={"chat_greeting_template": "你好，这台还在吗？"}
    )
    assert text == "你好，这台还在吗？"


async def test_monitor_login_required_marks_expired(fresh_db):
    repo.account_ensure("default")

    class ExpiredHub(FakeMonitorHub):
        async def read_im_inbox(self, account):
            raise LoginRequired("会话列表页被跳转到登录，登录态已失效")

    result = await Pipeline(hub=ExpiredHub()).monitor_replies()
    assert result["skipped"] is True and result["reason"] == "login"
    account = repo.account_get_by_name("default")
    assert account and account["status"] == "expired"


async def test_monitor_clears_expired_after_successful_inbox(fresh_db):
    repo.account_ensure("default")
    account = repo.account_get_by_name("default")
    repo.account_set_status(account["id"], "expired", "会话列表页被跳转到登录")
    hub = FakeMonitorHub(inbox=[])
    result = await Pipeline(hub=hub).monitor_replies()
    assert result.get("skipped") is not True
    assert repo.account_get_by_name("default")["status"] == "ok"


async def test_monitor_baseline_then_new_and_dedup(fresh_db):
    repo.account_ensure("default")
    now_ms = int(time.time() * 1000)

    def conv(text="你好，在吗", mid="m1", ts=None, unread=1):
        return {"item_id": "1001", "seller_id": "9001", "nick": "小明",
                "last_message": text, "last_sender": "9001",
                "last_message_id": mid, "ts": ts or now_ms, "unread": unread}

    hub = FakeMonitorHub(inbox=[conv()])
    pipeline = Pipeline(hub=hub)
    pipeline._deep_read_delay = (0.0, 0.0)

    first = await pipeline.monitor_replies()
    assert first["new"] == 0  # 没联系过、首次见到：只建基线
    rows = repo.chat_messages_for_item("1001")
    assert len(rows) == 1 and rows[0]["state"] == "seen"

    # 同一条不重复入库
    second = await pipeline.monitor_replies()
    assert second["new"] == 0
    assert len(repo.chat_messages_for_item("1001")) == 1

    # 卖家回了新的一句：产生 new
    hub.inbox = [conv(text="最低 1800", mid="m2", ts=now_ms + 5000)]
    third = await pipeline.monitor_replies()
    assert third["new"] == 1
    assert repo.chat_unseen_count() == 1


async def test_monitor_first_reply_for_contacted_item_is_new(fresh_db):
    """我们主动联系过的商品，第一次监听到的卖家回复应该提醒，而不是当历史基线。"""
    repo.account_ensure("default")
    repo.item_upsert_card(_item())
    repo.message_add(item_id="1001", text="你好，这台还在吗", status="sent",
                     seller_id="9001", request_id="r1")
    now_ms = int(time.time() * 1000)
    hub = FakeMonitorHub(inbox=[{
        "item_id": "1001", "seller_id": "9001", "nick": "小明",
        "last_message": "在的", "last_sender": "9001",
        "last_message_id": "m1", "ts": now_ms, "unread": 1,
    }])
    pipeline = Pipeline(hub=hub)
    pipeline._deep_read_delay = (0.0, 0.0)
    result = await pipeline.monitor_replies()
    assert result["new"] == 1
    assert repo.chat_messages_for_item("1001")[0]["state"] == "new"


async def test_monitor_old_history_is_not_notified(fresh_db):
    """联系过但消息是几天前的：当历史基线，不刷屏。"""
    repo.account_ensure("default")
    repo.item_upsert_card(_item())
    repo.message_add(item_id="1001", text="你好", status="sent", seller_id="9001", request_id="r1")
    old_ms = int(time.time() * 1000) - 3 * 24 * 3600 * 1000
    hub = FakeMonitorHub(inbox=[{
        "item_id": "1001", "seller_id": "9001", "nick": "小明",
        "last_message": "好的", "last_sender": "9001",
        "last_message_id": "m1", "ts": old_ms, "unread": 0,
    }])
    pipeline = Pipeline(hub=hub)
    pipeline._deep_read_delay = (0.0, 0.0)
    result = await pipeline.monitor_replies()
    assert result["new"] == 0
    assert repo.chat_messages_for_item("1001")[0]["state"] == "seen"


async def test_monitor_records_my_message_without_notifying(fresh_db):
    """最后一条是我方消息：不提醒，但要入库，会话页才能看到自己发过的话。"""
    repo.account_ensure("default")
    now_ms = int(time.time() * 1000)
    hub = FakeMonitorHub(inbox=[{
        "item_id": "1001", "seller_id": "9001", "nick": "小明",
        "last_message": "在吗？", "last_sender": "1111",
        "last_message_id": "m1", "ts": now_ms, "unread": 0,
    }])
    result = await Pipeline(hub=hub).monitor_replies()
    assert result["new"] == 0
    rows = repo.chat_messages_for_item("1001")
    assert len(rows) == 1
    assert rows[0]["direction"] == "me"
    assert rows[0]["state"] == "seen"
    assert repo.chat_unseen_count() == 0
    # 同一条不重复入库
    again = await Pipeline(hub=hub).monitor_replies()
    assert again["new"] == 0
    assert len(repo.chat_messages_for_item("1001")) == 1


async def test_monitor_deep_read_keeps_my_messages_for_ai(fresh_db, monkeypatch):
    """补全会话上下文时，我方消息也要入库并进入 AI 上下文。"""
    repo.account_ensure("default")
    repo.item_upsert_card(_item())
    now_ms = int(time.time() * 1000)
    # 之前监听到过这个会话，这次卖家新回复才算 new 并触发补全上下文
    import hashlib
    repo.chat_message_add(
        item_id="1001", seller_id="9001", direction="seller", role="observed",
        text="在的",
        fingerprint=hashlib.sha1(b"im|1001|9001|s1").hexdigest(),
        state="seen", raw={"ts": now_ms + 1000, "message_id": "s1"},
    )
    hub = FakeMonitorHub(
        inbox=[{
            "item_id": "1001", "seller_id": "9001", "nick": "小明",
            "last_message": "最低 1800", "last_sender": "9001",
            "last_message_id": "s2", "ts": now_ms + 2000, "unread": 1,
        }],
        conversations={"1001": [
            {"direction": "me", "text": "你好，这台还在吗", "ts": now_ms, "message_id": "m1"},
            {"direction": "seller", "text": "在的", "ts": now_ms + 1000, "message_id": "s1"},
            {"direction": "me", "text": "1800 能出吗", "ts": now_ms + 1500, "message_id": "m2"},
            {"direction": "seller", "text": "最低 1800", "ts": now_ms + 2000, "message_id": "s2"},
        ]},
    )
    pipeline = Pipeline(hub=hub)
    pipeline._deep_read_delay = (0.0, 0.0)
    result = await pipeline.monitor_replies()
    assert result["new"] == 1
    rows = repo.chat_messages_for_item("1001")
    by_dir = {}
    for row in rows:
        by_dir.setdefault(row["direction"], []).append(row["text"])
    assert set(by_dir["me"]) == {"你好，这台还在吗", "1800 能出吗"}
    assert set(by_dir["seller"]) == {"在的", "最低 1800"}
    # 我方消息不产生未读
    assert repo.chat_unseen_count() == 1

    context = pipeline.conversation_context("1001")
    assert [c["direction"] for c in context] == ["me", "seller", "me", "seller"]
    assert [c["text"] for c in context] == ["你好，这台还在吗", "在的", "1800 能出吗", "最低 1800"]


async def test_conversation_context_dedupes_sent_audit_against_observed_me(fresh_db):
    repo.item_upsert_card(_item())
    repo.chat_message_add(item_id="1001", seller_id="9001", direction="me",
                          role="observed", text="你好，这台还在吗", fingerprint="me1",
                          state="seen")
    repo.message_add(item_id="1001", text="你好，这台还在吗", status="sent",
                     seller_id="9001", request_id="r1")
    repo.chat_message_add(item_id="1001", seller_id="9001", direction="seller",
                          role="observed", text="在的", fingerprint="s1", state="seen")
    context = Pipeline(hub=FakeMonitorHub()).conversation_context("1001")
    assert [c["direction"] for c in context] == ["me", "seller"]
    assert [c["text"] for c in context] == ["你好，这台还在吗", "在的"]


async def test_generate_suggestions_merges_sent_history(fresh_db, monkeypatch):
    _seed_scored_item(fresh_db)
    observed = repo.chat_message_add(item_id="1001", seller_id="9001", direction="seller",
                                     role="observed", text="还在吗", fingerprint="o1", state="new")
    repo.message_add(item_id="1001", text="你好，在的", status="sent", seller_id="9001",
                     request_id="r1")
    seen = {}

    async def fake_generate(*, item, conversation, settings):
        seen["conversation"] = conversation
        return "在的，你想问什么？"

    monkeypatch.setattr("hunter.pipeline.generate_reply_suggestion", fake_generate)
    repo.settings_set({"chat_auto_reply_enabled": "1"})
    result = await Pipeline(hub=FakeMonitorHub()).generate_suggestions()
    assert result == {"generated": 1, "failed": 0}
    directions = [entry["direction"] for entry in seen["conversation"]]
    # 同一秒内按插入顺序：先写到的卖家消息在前
    assert directions == ["seller", "me"]
    suggestions = [m for m in repo.chat_messages_for_item("1001") if m["role"] == "suggestion"]
    assert len(suggestions) == 1 and suggestions[0]["reply_to"] == observed
    assert repo.chat_has_suggestion_for(observed)


async def test_auto_send_disabled_then_one_per_cycle(fresh_db):
    _seed_scored_item(fresh_db)
    repo.settings_set({"contact_enabled": "1", "chat_auto_send_enabled": "0"})
    hub = FakeMonitorHub()
    pipeline = Pipeline(hub=hub)
    result = await pipeline.auto_send_greetings()
    assert result["skipped"] is True and hub.sent == []

    repo.settings_set({
        "chat_auto_send_enabled": "1",
        "chat_greeting_template": "你好，这台还在吗？",
        "chat_auto_send_min_score": "85",
        "chat_auto_send_daily_limit": "10",
    })
    result = await pipeline.auto_send_greetings()
    assert result["sent"] == 1
    assert len(hub.sent) == 1
    assert hub.sent[0]["text"] == "你好，这台还在吗？"
    # 已经联系过，下一轮没有候选
    result = await pipeline.auto_send_greetings()
    assert result["sent"] == 0 and result["candidates"] == 0
    assert len(hub.sent) == 1


def test_chat_api_read_endpoints(fresh_db):
    from fastapi.testclient import TestClient
    from hunter.web.app import app

    repo.chat_message_add(item_id="1001", seller_id="9001", seller_nick="小明",
                          direction="seller", role="observed", text="在吗",
                          fingerprint="api1", state="new")
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as client:
        health = client.get("/api/health").json()
        assert health["chat_unseen"] == 1
        convs = client.get("/api/chat/conversations").json()
        assert convs["unseen"] == 1
        assert convs["items"][0]["last_text"] == "在吗"
        read = client.post("/api/chat/mark-read", json={"item_id": "1001"}).json()
        assert read["unseen"] == 0
