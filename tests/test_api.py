"""Web API 契约：AI 排序/筛选、详情扩展字段、批量复核入口。"""
from fastapi.testclient import TestClient

from hunter import repo
from hunter.models import ItemCard, MarketStats, ScoreResult, Watch
from hunter.scoring import llm
from hunter.web.app import PIPELINE, app

client = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))  # 不进上下文管理器：避免触发 lifespan 的调度器


def _watch():
    return repo.watch_create(Watch(name="vivo", keyword="vivo x200 pro", interval_sec=300))


def _seed(item_id, price=2000, spec="16+512", score=80):
    repo.item_upsert_card(ItemCard(item_id=item_id, title=f"商品 {item_id}", price=price,
                                   price_display=f"¥{price:.0f}", seller_id="s1",
                                   seller_nick="小明", area="江苏", want_cnt=3))
    repo.item_set_spec(item_id, spec)
    repo.snapshot_add(item_id, 1, price, 1)
    return score


def test_watch_items_summary_and_clear_endpoint(fresh_db):
    watch = _watch()
    _seed("1001")
    repo.score_upsert("1001", watch.id, ScoreResult(score=80, verdict="值得看"))

    summary = client.get(f"/api/watches/{watch.id}/items/summary")
    assert summary.status_code == 200
    assert summary.json() == {"items": 1, "exclusive": 1, "shared": 0}

    deleted = client.delete(f"/api/watches/{watch.id}/items")
    assert deleted.status_code == 200
    assert deleted.json()["deleted_items"] == 1
    assert repo.item_get("1001") is None


def test_clear_watch_items_rejects_during_scan(fresh_db):
    watch = _watch()
    PIPELINE._running.add(999)
    try:
        response = client.delete(f"/api/watches/{watch.id}/items")
    finally:
        PIPELINE._running.discard(999)
    assert response.status_code == 409
    assert "等这一轮结束" in response.json()["detail"]


def test_clear_watch_items_unknown_watch(fresh_db):
    assert client.get("/api/watches/999/items/summary").status_code == 404
    assert client.delete("/api/watches/999/items").status_code == 404


def test_patch_watch_accepts_fifteen_minute_interval(fresh_db):
    watch = _watch()
    response = client.patch(f"/api/watches/{watch.id}", json={"interval_sec": 900})
    assert response.status_code == 200
    assert response.json()["interval_sec"] == 900


def test_patch_watch_keeps_false_and_clears_prices(fresh_db):
    watch = _watch()
    created = client.patch(f"/api/watches/{watch.id}", json={
        "min_price": 1500, "max_price": 8000, "personal_only": False, "notify": False,
        "note": "只要成色好",
    })
    assert created.status_code == 200
    body = created.json()
    assert body["min_price"] == 1500 and body["max_price"] == 8000
    assert body["personal_only"] is False and body["notify"] is False
    assert body["note"] == "只要成色好"

    cleared = client.patch(f"/api/watches/{watch.id}", json={
        "min_price": None, "max_price": None, "note": "",
    })
    assert cleared.status_code == 200
    body = cleared.json()
    assert body["min_price"] is None and body["max_price"] is None
    assert body["note"] == ""
    assert body["personal_only"] is False


def test_patch_watch_keyword_prunes_unmatched_items(fresh_db):
    watch = _watch()
    for item_id, title in {
        "old": "vivo X200 Pro 16+512 国行",
        "keep": "vivo X200 Pro 12+256 国行",
    }.items():
        repo.item_upsert_card(ItemCard(
            item_id=item_id, title=title, price=2400, price_display="¥2400",
            seller_id="s1", seller_nick="小明", area="江苏", want_cnt=3,
        ))
        repo.score_upsert(item_id, watch.id, ScoreResult(score=80, verdict="值得看"))

    response = client.patch(f"/api/watches/{watch.id}", json={"keyword": "12+256 国行"})
    assert response.status_code == 200
    body = response.json()
    assert body["keyword"] == "12+256 国行"
    assert body["pruned"] == {
        "removed": 1, "removed_links": 1, "deleted_items": 1, "kept_shared": 0,
    }
    assert repo.score_get("old", watch.id) is None
    assert repo.score_get("keep", watch.id)["score"] == 80
    assert repo.item_get("old") is None  # 独占旧商品从商品库删除


def test_patch_watch_without_keyword_change_does_not_prune(fresh_db):
    watch = _watch()
    repo.item_upsert_card(ItemCard(
        item_id="1001", title="vivo X200 Pro 16+512 国行", price=2400,
        price_display="¥2400", seller_id="s1", seller_nick="小明", area="江苏", want_cnt=3,
    ))
    repo.score_upsert("1001", watch.id, ScoreResult(score=80, verdict="值得看"))

    response = client.patch(f"/api/watches/{watch.id}", json={"note": "只要个人"})
    assert response.status_code == 200
    assert "pruned" not in response.json()
    assert repo.score_get("1001", watch.id)["score"] == 80


def test_patch_watch_ai_criteria(fresh_db):
    watch = _watch()
    response = client.patch(f"/api/watches/{watch.id}", json={"ai_criteria": "必须国行"})
    assert response.status_code == 200
    assert response.json()["ai_criteria"] == "必须国行"


def test_generate_criteria_requires_ai_key(fresh_db, monkeypatch):
    monkeypatch.setattr("hunter.web.app.llm.enabled", lambda settings: False)
    response = client.post("/api/watches/generate-criteria", json={
        "name": "vivo X200 Pro", "keyword": "16+512", "note": "",
    })
    assert response.status_code == 400
    assert "AI 未启用" in response.json()["detail"]


def test_health_exposes_prompt_version(fresh_db):
    body = client.get("/api/health").json()
    assert body["prompt_version"] == llm.PROMPT_VERSION
    assert isinstance(body["pid"], int) and body["pid"] > 0
    assert body["restarting"] is False


def test_restart_endpoint_schedules_without_exiting(fresh_db, monkeypatch):
    scheduled = []

    def fake_create_task(coro):
        scheduled.append(True)
        coro.close()
        return None

    monkeypatch.setattr("hunter.web.control._restarting", False)
    monkeypatch.setattr("hunter.web.app.asyncio.create_task", fake_create_task)
    response = client.post("/api/system/restart")
    assert response.status_code == 200
    assert response.json() == {"ok": True, "restarting": True}
    assert scheduled == [True]
    again = client.post("/api/system/restart")
    assert again.json()["restarting"] is True
    assert scheduled == [True]


def test_items_order_score_and_ai_reviewed_filter(fresh_db):
    watch = _watch()
    for item_id, score, delta in (("high", 90, None), ("mid", 70, 4), ("low", 60, None)):
        _seed(item_id)
        repo.score_upsert(item_id, watch.id, ScoreResult(score=score, verdict="值得看"))
        if delta is not None:
            repo.score_set_llm(item_id, watch.id, {"ai_delta": delta, "confidence": 0.8})
    rows = client.get("/api/items", params={"watch_id": watch.id, "order": "score"}).json()["items"]
    assert [row["item_id"] for row in rows] == ["high", "mid", "low"]

    done = client.get("/api/items", params={"watch_id": watch.id, "ai": "done"}).json()
    assert done["total"] == 1 and done["items"][0]["item_id"] == "mid"

    none = client.get("/api/items", params={"watch_id": watch.id, "ai": "none"}).json()
    assert {row["item_id"] for row in none["items"]} == {"high", "low"}

    repo.llm_mark_stale("mid")
    stale = client.get("/api/items", params={"watch_id": watch.id, "ai": "stale"}).json()
    assert stale["total"] == 1 and stale["items"][0]["item_id"] == "mid"


def test_item_detail_exposes_market_track_and_competitors(fresh_db):
    watch = _watch()
    for item_id, price in (("1001", 2200), ("2001", 2400), ("2002", 2600)):
        _seed(item_id, price)
    repo.score_upsert("1001", watch.id, ScoreResult(
        score=82, verdict="强烈推荐", spec_key="16+512",
        market=MarketStats(count=5, median=2600, p25=2400, p75=2800, minimum=2200,
                           maximum=3000, basis="同规格 512G · 5 个样本"),
    ))
    body = client.get("/api/items/1001").json()
    assert body["prompt_version"] == llm.PROMPT_VERSION
    assert body["market"]["p75"] == 2800 and body["market"]["basis"].startswith("同规格")
    assert body["price_track"]["samples"] >= 1
    assert {row["item_id"] for row in body["competitors"]} == {"2001", "2002"}


def test_settings_masks_search_key(fresh_db):
    repo.settings_set({"search_api_key": "sk-search"})
    body = client.get("/api/settings").json()
    assert "search_api_key" not in body
    assert body["has_search_key"] is True

    client.put("/api/settings", json={"values": {"search_api_key": ""}})
    assert repo.settings_all()["search_api_key"] == "sk-search"


def test_notify_test_requires_channel(fresh_db):
    repo.settings_set({"notify_channels": ""})
    response = client.post("/api/notify/test")
    assert response.status_code == 400
    assert "通知渠道" in response.json()["detail"]


def test_notify_test_sends_when_channel_set(fresh_db, monkeypatch):
    repo.settings_set({"notify_channels": "desktop"})
    calls = []

    async def fake_send(title, body, settings):
        calls.append((title, body, settings.get("notify_channels")))
        return {"desktop": True}

    monkeypatch.setattr("hunter.web.app.notify_send", fake_send)
    response = client.post("/api/notify/test")
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["results"] == {"desktop": True}
    assert calls and "试发" in calls[0][0]


def test_items_list_exposes_retail_price(fresh_db):
    """商品库列表直接读 llm.retail_price 展示一手价，不额外查详情。"""
    watch = _watch()
    _seed("1001", 2200)
    repo.score_upsert("1001", watch.id, ScoreResult(score=82, verdict="强烈推荐"))
    repo.score_set_llm("1001", watch.id, {
        "ai_delta": 6, "confidence": 0.8,
        "product_model": "vivo X200 Pro 16+512",
        "retail_price": 5299, "retail_price_basis": "官方首发价",
        "retail_discount_pct": 58.5, "retail_bonus": 2, "retail_used": True,
    })
    rows = client.get("/api/items", params={"watch_id": watch.id}).json()["items"]
    assert rows[0]["llm"]["retail_price"] == 5299
    assert rows[0]["llm"]["retail_discount_pct"] == 58.5


def test_item_detail_exposes_retail_price_fields(fresh_db):
    watch = _watch()
    _seed("1001", 2200)
    repo.score_upsert("1001", watch.id, ScoreResult(score=82, verdict="强烈推荐"))
    repo.score_set_llm("1001", watch.id, {
        "ai_delta": 6, "confidence": 0.8, "ai_delta_base": 4,
        "product_model": "vivo X200 Pro 16+512", "product_year": 2024,
        "retail_price": 5299, "retail_price_basis": "官方首发价",
        "retail_discount_pct": 58.5, "retail_bonus": 2, "retail_used": True,
    })
    body = client.get("/api/items/1001").json()
    llm_row = body["selected_score"]["llm"]
    assert llm_row["product_model"] == "vivo X200 Pro 16+512"
    assert llm_row["retail_price"] == 5299
    assert llm_row["retail_discount_pct"] == 58.5
    assert llm_row["retail_bonus"] == 2
    assert body["selected_score"]["llm_ai_score"] == 6


def test_review_endpoint_requires_ai_key(fresh_db):
    _seed("1001")
    repo.score_upsert("1001", _watch().id, ScoreResult(score=80, verdict="值得看"))
    response = client.post("/api/items/review", json={"item_ids": ["1001"]})
    assert response.status_code == 400
    assert "AI 未启用" in response.json()["detail"]


def test_item_detail_selects_requested_watch_score(fresh_db):
    watch_a = _watch()
    watch_b = repo.watch_create(Watch(name="键盘", keyword="键盘", interval_sec=300))
    _seed("1001")
    repo.score_upsert("1001", watch_a.id, ScoreResult(
        score=60, verdict="观望", market=MarketStats(count=3, median=2000, basis="A")))
    repo.score_upsert("1001", watch_b.id, ScoreResult(
        score=90, verdict="强烈推荐", market=MarketStats(count=5, median=3000, basis="B")))

    body = client.get("/api/items/1001", params={"watch_id": watch_b.id}).json()
    assert body["selected_score"]["watch_id"] == watch_b.id
    assert body["selected_score"]["score"] == 90
    assert body["market"]["median"] == 3000 and body["market"]["basis"] == "B"

    unknown = client.get("/api/items/1001", params={"watch_id": 9999}).json()
    assert unknown["selected_score"] is None
    assert unknown["market"] is None and unknown["competitors"] == []


def test_followup_endpoint_saves_conversation(fresh_db, monkeypatch):
    watch = _watch()
    _seed("1001")
    repo.score_upsert("1001", watch.id, ScoreResult(score=80, verdict="值得看"))

    async def fake_adjudicate(**kwargs):
        return {"verdict": "buy", "confidence": 0.9, "summary": "回复可信",
                "ask_seller": "能验机吗"}

    monkeypatch.setattr("hunter.pipeline.llm.enabled", lambda settings: True)
    monkeypatch.setattr("hunter.pipeline.llm.adjudicate", fake_adjudicate)
    response = client.post("/api/items/1001/followup",
                           json={"text": "无拆修，电池 92%", "watch_id": watch.id})
    assert response.status_code == 200
    body = response.json()
    assert [row["role"] for row in body["followups"]] == ["seller", "ai"]

    detail = client.get("/api/items/1001", params={"watch_id": watch.id}).json()
    assert len(detail["followups"]) == 2
    assert detail["selected_score"]["llm"]["verdict"] == "buy"


def test_followup_endpoint_requires_ai_key(fresh_db):
    watch = _watch()
    _seed("1001")
    repo.score_upsert("1001", watch.id, ScoreResult(score=80, verdict="值得看"))
    response = client.post("/api/items/1001/followup",
                           json={"text": "在吗", "watch_id": watch.id})
    assert response.status_code == 400
    assert "AI 未启用" in response.json()["detail"]


def test_recheck_respects_daily_budget(fresh_db):
    repo.settings_set({"recheck_daily_budget": "2"})
    repo.recheck_add("default", 2)
    response = client.post("/api/items/recheck")
    assert response.status_code == 429
    assert "额度已用完" in response.json()["detail"]


def test_recheck_rejects_during_cooldown(fresh_db):
    repo.account_ensure("default")
    repo.account_risk_bump("default", base_sec=900)
    response = client.post("/api/items/recheck")
    assert response.status_code == 429
    assert "冷却" in response.json()["detail"]


def test_recheck_rejects_while_scanning(fresh_db):
    PIPELINE._running.add(999)
    try:
        response = client.post("/api/items/recheck")
    finally:
        PIPELINE._running.discard(999)
    assert response.status_code == 409
    assert "扫描正在跑" in response.json()["detail"]


def test_recheck_caps_batch_and_returns_remaining(fresh_db, monkeypatch):
    async def fake_recheck(limit=15):
        return {"checked": 0, "gone": 0}

    def fake_create_task(coro):
        coro.close()
        return None

    monkeypatch.setattr(PIPELINE, "recheck_status", fake_recheck)
    monkeypatch.setattr("hunter.web.app.asyncio.create_task", fake_create_task)
    response = client.post("/api/items/recheck", params={"limit": 40})
    body = response.json()
    assert response.status_code == 200
    assert body["queued"] == 15          # 单批硬上限
    assert body["remaining"] == 45       # 默认每日 60
