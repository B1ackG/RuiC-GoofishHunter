"""隔离数据库，不连接闲鱼或真实通知渠道。"""
from dataclasses import replace
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

from hunter import repo
from hunter.db import db, init_db
from hunter.models import ItemCard, ScoreResult, Watch
from hunter.pipeline import Pipeline
from hunter.web import access
from hunter.web.app import app


def seed(item="1001"):
    watch = repo.watch_create(Watch(name="手机", keyword="手机", interval_sec=300))
    repo.item_upsert_card(ItemCard(item_id=item, title="手机", price=500, seller_id="999"))
    repo.score_upsert(item, watch.id, ScoreResult(score=95, verdict="推荐"))
    repo.settings_set({"chat_auto_send_enabled": "1", "contact_enabled": "1",
                       "chat_auto_send_daily_limit": "1", "quiet_hours": "",
                       "notify_channels": "desktop,webhook"})
    return watch


def test_pending_reservation_survives_restart_and_clear(fresh_db):
    first = seed()
    second = seed("1002")
    assert repo.reserve_send("auto:1001", "1001", "999", first.id)
    init_db()
    assert not repo.reserve_send("auto:1001", "1001", "999", first.id)
    assert not repo.reserve_send("auto:1002", "1002", "999", second.id)
    repo.message_add(item_id="1001", request_id="auto:1001", text="你好", status="unconfirmed")
    repo.watch_items_delete(first.id)
    seed()
    assert repo.auto_send_count_since("2000") == 1
    assert [r["item_id"] for r in repo.auto_send_candidates(80, 10)] == ["1002"]


def test_legacy_audit_backfill(fresh_db):
    watch = seed()
    repo.message_add(item_id="1001", request_id="auto:1001:123", text="你好", status="sent")
    with db() as conn:
        conn.execute("DROP TABLE send_ledger")
        conn.execute("DELETE FROM settings WHERE key='ledger_backfill_v1'")
    init_db()
    repo.watch_delete(watch.id)
    assert repo.auto_send_count_since("2000") == 1


def test_pause_before_click(fresh_db):
    watch = seed()
    assert repo.reserve_send("auto:1001", "1001", "999", watch.id)
    repo.watch_update(watch.id, {"enabled": False})
    assert not repo.reserve_send("auto:1001", "1001", "999", watch.id, check_only=True)
    other = seed("1002")
    repo.watch_update(other.id, {"enabled": False})
    assert not repo.auto_send_candidates(85, 10)


def due_now():
    with db() as conn:
        conn.execute("UPDATE alerts SET due_at='2000' WHERE ok=0 AND due_at IS NOT NULL")


async def test_ai_fallback_then_retry_only_failed_channel(fresh_db, monkeypatch):
    watch = seed()
    pipeline = Pipeline(hub=None)
    send = AsyncMock(side_effect=[{"desktop": True, "webhook": False}, {"webhook": True}])
    monkeypatch.setattr("hunter.pipeline.send", send)
    repo.claim_alert("1001", watch.id, 500, 95, defer=True)
    await pipeline.retry_alerts()
    send.assert_not_called()
    due_now()
    await pipeline.retry_alerts()
    assert "AI 尚未复核" in send.call_args.args[0]
    assert not repo.alert_exists("1001", watch.id, 500)
    due_now()
    await pipeline.retry_alerts()
    assert send.call_args.args[2]["notify_channels"] == "webhook"
    assert repo.alert_exists("1001", watch.id, 500)
    await pipeline.retry_alerts()
    assert send.await_count == 2


async def test_failed_alert_retry_budget(fresh_db, monkeypatch):
    watch = seed()
    pipeline = Pipeline(hub=None)
    send = AsyncMock(return_value={"desktop": False})
    monkeypatch.setattr("hunter.pipeline.send", send)
    repo.alert_add("1001", watch.id, 500, 95, "desktop", False, {})
    assert not repo.alert_exists("1001", watch.id, 500)
    for _ in range(6):
        due_now()
        await pipeline.retry_alerts()
    assert send.await_count == 3


def test_access_and_secret_roundtrip(fresh_db, monkeypatch):
    monkeypatch.delenv("HUNTER_WEB_PASSWORD", raising=False)
    client = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 1234))
    url = "/api/settings"
    repo.settings_set({"webhook_url": "https://example.invalid/private"})
    assert client.get(url, headers={"Host": "example.invalid"}).status_code == 403
    assert client.put(url, headers={"Origin": "https://example.invalid"}).status_code == 403
    value = client.get(url).json()["webhook_url"]
    assert value == "••••••"
    assert client.put(url, json={"values": {"webhook_url": value}}).status_code == 200
    assert repo.settings_get("webhook_url").endswith("/private")
    monkeypatch.setattr(access, "RUNTIME", replace(access.RUNTIME, host="0.0.0.0"))
    assert client.get(url).status_code == 503
    monkeypatch.setenv("HUNTER_WEB_PASSWORD", "temporary-test-pass")
    assert client.get(url).status_code == 401
    assert client.get(url, auth=("hunter", "temporary-test-pass")).status_code == 200


def test_stale_candidates_are_not_contacted(fresh_db):
    seed()
    with db() as conn:
        conn.execute("UPDATE items SET last_seen_at='2000-01-01T00:00:00'")
    assert not repo.auto_send_candidates(85, 10)


async def test_message_confirmation_requires_new_outgoing_text(monkeypatch):
    from hunter.goofish.session import BrowserHub

    hub = BrowserHub()
    page = AsyncMock()
    page.evaluate.return_value = '[{"direction":"seller","text":"same"},{"direction":"me","text":"same"}]'
    assert await hub._outgoing_count(page, "same") == 1
    assert await hub._outgoing_count(page, "same extended") == 0
    locator = AsyncMock()
    locator.input_value.return_value = ""
    assert await hub._await_sent(page, "same", locator, 100, 0)
    monkeypatch.setattr("hunter.goofish.session.asyncio.sleep", AsyncMock())
    assert not await hub._await_sent(page, "same", locator, 5, 1)


async def test_retry_waits_through_quiet_hours(fresh_db, monkeypatch):
    watch = seed()
    pipeline = Pipeline(hub=None)
    send = AsyncMock(return_value={"desktop": True})
    monkeypatch.setattr("hunter.pipeline.send", send)
    repo.alert_add("1001", watch.id, 500, 95, "desktop", False, {})
    due_now()
    monkeypatch.setattr("hunter.pipeline.in_quiet_hours", lambda _: True)
    await pipeline.retry_alerts()
    send.assert_not_called()
    assert not repo.alert_exists("1001", watch.id, 500)
    due_now()
    monkeypatch.setattr("hunter.pipeline.in_quiet_hours", lambda _: False)
    await pipeline.retry_alerts()
    assert repo.alert_exists("1001", watch.id, 500)
