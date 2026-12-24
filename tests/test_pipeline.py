"""流水线集成测试：用假接口跑完整一轮，锁住「搜索→去重→详情→打分→入库」的契约。"""
import asyncio

import pytest

from hunter import repo
from hunter.models import ItemCard, ItemDetail, MarketStats, ScoreResult, SellerInfo, Watch
from hunter.pipeline import Pipeline


class FakeHub:
    def __init__(self):
        self.calls = 0

    def session_lock(self, account):
        import asyncio
        return asyncio.Lock()

    async def ensure_login(self, account, keyword=None):
        self.calls += 1

    async def soft_call(self, account, api, data):
        return None

    async def close(self, account=None):
        return None


class FakeAPI:
    def __init__(self, cards):
        self.cards = cards
        self.detail_calls = 0

    async def search_page(self, query, page=1):
        return self.cards if page == 1 else []

    async def detail(self, item_id):
        self.detail_calls += 1
        return ItemDetail(
            item_id=item_id,
            title=f"vivo X200 Pro 16+512 {item_id}",
            price=2200.0,
            desc="个人自用，全套箱说全，电池健康 96%，无拆修，包邮",
            labels={"成色": "几乎全新", "存储容量": "512GB", "运行内存": "16GB", "版本": "大陆国行"},
            want_cnt=2,
            browse_cnt=30,
            transport_fee=0,
            seller=SellerInfo(seller_id="9001", nick="个人玩家", credit_level=6,
                              credit_text="卖家信用极好", reg_days=1800, item_count=5,
                              reply_ratio=95, zhima=True, real_name=True),
        )

    async def seller_head(self, seller_id):
        return SellerInfo(seller_id=seller_id, credit_text="卖家信用极好", credit_level=6)

    async def seller_profile(self, seller_id, pages=2):
        return None

    async def detail_probe(self, item_id):
        return await self.detail(item_id), "SUCCESS::调用成功"


def _card(item_id, price):
    return ItemCard(item_id=item_id, title=f"vivo X200 Pro 16+512 {item_id}", price=price,
                    price_display=f"¥{price:.0f}", seller_id="encrypted", seller_nick="个人玩家",
                    area="江苏", want_cnt=2, link=f"https://www.goofish.com/item?id={item_id}")


def test_collect_searches_name_plus_attributes(fresh_db):
    watch = repo.watch_create(Watch(name="vivo X200 Pro", keyword="16+512 国行", pages=1))

    class Recorder(FakeAPI):
        def __init__(self, cards):
            super().__init__(cards)
            self.queries = []

        async def search_page(self, query, page=1):
            self.queries.append(query)
            return self.cards if page == 1 else []

    api = Recorder([_card("1001", 2200)])
    cards = asyncio.run(Pipeline(hub=FakeHub())._collect(api, watch))
    assert len(cards) == 1
    assert api.queries[0].keyword == "vivo X200 Pro 16+512 国行"


def test_pipeline_end_to_end(fresh_db, monkeypatch):
    monkeypatch.setattr("hunter.pipeline.GoofishAPI", lambda hub, account: FakeAPI([]))
    watch = repo.watch_create(Watch(name="vivo", keyword="vivo x200 pro", pages=1,
                                    interval_sec=300, min_score=60, notify=False))

    # 先造一点历史价格，让市场基准成立
    for index, price in enumerate([2400, 2500, 2600, 2550]):
        item_id = f"seed-{index}"
        repo.item_upsert_card(_card(item_id, price))
        repo.snapshot_add(item_id, watch.id, price, 1)

    cards = [_card("1001", 2200), _card("1002", 3000)]
    pipeline = Pipeline(hub=FakeHub())
    monkeypatch.setattr("hunter.pipeline.GoofishAPI", lambda hub, account: FakeAPI(cards))

    result = asyncio.run(pipeline.run_watch(watch.id))
    assert result["status"] == "ok"
    assert result["found"] == 2
    assert result["new"] == 2
    assert result["scored"] == 2

    cheap = repo.score_get("1001", watch.id)
    pricey = repo.score_get("1002", watch.id)
    assert cheap and cheap["score"] > pricey["score"]
    assert cheap["discount_pct"] > 0

    item = repo.item_get("1001")
    assert item["spec_key"] == "16+512"
    assert item["labels_json"]["成色"] == "几乎全新"
    assert item["seller_id"] == "9001"      # 详情里的数字 ID 覆盖了列表里的加密 ID
    assert repo.snapshot_seen_in_watch("1001", watch.id)

    # 第二轮：同一批商品、价格没变 → 不抓详情，但用缓存按当前中位价重算规则分
    second_api = FakeAPI(cards)
    monkeypatch.setattr("hunter.pipeline.GoofishAPI", lambda hub, account: second_api)
    result2 = asyncio.run(pipeline.run_watch(watch.id))
    assert result2["new"] == 0
    assert result2["scored"] == 2
    assert second_api.detail_calls == 0


def test_pipeline_does_not_adjudicate_during_scan(fresh_db, monkeypatch):
    repo.settings_set({"llm_auto": "1"})
    calls = []

    async def fake_adjudicate(**kwargs):
        calls.append(kwargs["title"])
        return {"ai_delta": 2, "confidence": 0.7, "summary": "值得聊",
                "missing_info": [], "risks": [], "ask_seller": "电池健康？", "condition": "成色好"}

    monkeypatch.setattr("hunter.pipeline.llm.adjudicate", fake_adjudicate)
    monkeypatch.setattr("hunter.pipeline.llm.enabled", lambda settings: True)

    watch = repo.watch_create(Watch(name="vivo", keyword="vivo x200 pro", pages=1,
                                    interval_sec=300, min_score=60, notify=False, use_llm=True))
    for index, price in enumerate([2400, 2500, 2600, 2550]):
        item_id = f"seed-{index}"
        repo.item_upsert_card(_card(item_id, price))
        repo.snapshot_add(item_id, watch.id, price, 1)

    cards = [_card("1001", 2200)]
    pipeline = Pipeline(hub=FakeHub())
    monkeypatch.setattr("hunter.pipeline.GoofishAPI", lambda hub, account: FakeAPI(cards))
    result = asyncio.run(pipeline.run_watch(watch.id))
    assert result["status"] == "ok"
    assert calls == []
    assert not (repo.score_get("1001", watch.id) or {}).get("llm")

    idle = asyncio.run(pipeline.adjudicate_idle())
    assert idle.get("ok") == 1
    assert calls
    assert repo.score_get("1001", watch.id)["llm"]["ai_delta"] == 2


def test_pipeline_backfills_missing_llm_when_idle(fresh_db, monkeypatch):
    repo.settings_set({"llm_auto": "1"})
    monkeypatch.setattr("hunter.pipeline.llm.enabled", lambda settings: False)
    watch = repo.watch_create(Watch(name="vivo", keyword="vivo x200 pro", pages=1,
                                    interval_sec=300, min_score=60, notify=False, use_llm=True))
    for index, price in enumerate([2400, 2500, 2600, 2550]):
        item_id = f"seed-{index}"
        repo.item_upsert_card(_card(item_id, price))
        repo.snapshot_add(item_id, watch.id, price, 1)

    cards = [_card("1001", 2200)]
    pipeline = Pipeline(hub=FakeHub())
    monkeypatch.setattr("hunter.pipeline.GoofishAPI", lambda hub, account: FakeAPI(cards))
    first = asyncio.run(pipeline.run_watch(watch.id))
    assert first["scored"] == 1
    assert not repo.score_get("1001", watch.id).get("llm")

    calls = []

    async def fake_adjudicate(**kwargs):
        calls.append(kwargs["title"])
        return {"ai_delta": 6, "confidence": 0.8, "summary": "买",
                "missing_info": [], "risks": [], "ask_seller": "能否验机", "condition": "几乎全新"}

    monkeypatch.setattr("hunter.pipeline.llm.enabled", lambda settings: True)
    monkeypatch.setattr("hunter.pipeline.llm.adjudicate", fake_adjudicate)
    second = asyncio.run(pipeline.run_watch(watch.id))
    assert second["scored"] == 1
    assert calls == []
    idle = asyncio.run(pipeline.adjudicate_idle())
    assert idle.get("ok") == 1
    assert calls
    assert repo.score_get("1001", watch.id)["llm"]["ai_delta"] == 6


def test_pipeline_marks_login_failure(fresh_db, monkeypatch):
    watch = repo.watch_create(Watch(name="vivo", keyword="vivo x200 pro"))

    class ExpiredHub(FakeHub):
        async def ensure_login(self, account, keyword=None):
            from hunter.goofish.errors import LoginRequired

            raise LoginRequired("cookies expired")

    pipeline = Pipeline(hub=ExpiredHub())
    result = asyncio.run(pipeline.run_watch(watch.id))
    assert result["status"] == "login"
    account = repo.account_get_by_name("default")
    assert account and account["status"] == "login"
    runs = repo.runs_list(1)
    assert runs[0]["status"] == "login"


# --------------------------------------------------------------------------- 在售状态
def test_pipeline_sweeps_sold_items_out_of_library(fresh_db, monkeypatch):
    """搜索结果里消失的旧商品会被回详情复核，确认已售/下架后从商品库收起。"""
    watch = repo.watch_create(Watch(name="vivo", keyword="vivo x200 pro", pages=1,
                                    interval_sec=300, notify=False))
    for index, price in enumerate([2400, 2500, 2600, 2550]):
        item_id = f"old-{index}"
        repo.item_upsert_card(_card(item_id, price))
        repo.score_upsert(item_id, watch.id, ScoreResult(score=90 - index, verdict="值得看"))

    class GoneAPI(FakeAPI):
        def __init__(self, cards, gone_ids):
            super().__init__(cards)
            self.gone_ids = set(gone_ids)

        async def detail_probe(self, item_id):
            status = "已售出" if item_id in self.gone_ids else "在线"
            return ItemDetail(item_id=item_id, status=status), "SUCCESS::调用成功"

    api = GoneAPI([_card("1001", 2200)], gone_ids={"old-0", "old-1"})
    pipeline = Pipeline(hub=FakeHub())
    monkeypatch.setattr("hunter.pipeline.GoofishAPI", lambda hub, account: api)

    result = asyncio.run(pipeline.run_watch(watch.id))
    assert result["status"] == "ok"
    assert result["gone"] == 2
    assert repo.item_get("old-0")["sold_at"]
    assert repo.item_get("old-1")["sold_reason"] == "已售出"
    assert repo.item_get("old-2")["sold_at"] is None
    active = [row["item_id"] for row in repo.items_list(watch_id=watch.id, limit=20)]
    assert "old-0" not in active and "old-1" not in active


def test_recheck_aborts_on_risk_and_cools_down(fresh_db):
    """复核撞到风控时必须立刻停手、进冷却，不能一条条继续打。"""
    repo.account_ensure("default")

    class RiskHub:
        def __init__(self):
            self.cooled = None

        def session_lock(self, account):
            return asyncio.Lock()

        async def ensure_login(self, account, keyword=None):
            from hunter.goofish.errors import RiskControl

            raise RiskControl("RGV587_ERROR::SM::哎哟喂,被挤爆啦")

        def start_cooldown(self, account, seconds):
            self.cooled = (account, seconds)

    hub = RiskHub()
    pipeline = Pipeline(hub=hub)
    result = asyncio.run(pipeline.recheck_status(limit=5))
    assert result["error"] == "risk"
    assert hub.cooled and hub.cooled[0] == "default" and hub.cooled[1] > 0
    account = repo.account_get_by_name("default")
    assert account["status"] == "risk"


def test_pipeline_skips_item_sold_in_detail(fresh_db, monkeypatch):
    watch = repo.watch_create(Watch(name="vivo", keyword="vivo x200 pro", pages=1,
                                    interval_sec=300, notify=False))
    for index, price in enumerate([2400, 2500, 2600, 2550]):
        repo.item_upsert_card(_card(f"seed-{index}", price))

    class SoldAPI(FakeAPI):
        async def detail(self, item_id):
            detail = await super().detail(item_id)
            detail.status = "已售出"
            return detail

    pipeline = Pipeline(hub=FakeHub())
    monkeypatch.setattr("hunter.pipeline.GoofishAPI", lambda hub, account: SoldAPI([_card("1001", 2200)]))

    result = asyncio.run(pipeline.run_watch(watch.id))
    assert result["status"] == "ok"
    assert result["scored"] == 0
    item = repo.item_get("1001")
    assert item["sold_at"] and item["sold_reason"] == "已售出"
    assert repo.score_get("1001", watch.id) is None


# --------------------------------------------------------------------------- AI 复核
def test_ai_review_is_manual_by_default(fresh_db, monkeypatch):
    calls = []

    async def fake_adjudicate(**kwargs):
        calls.append(kwargs["title"])
        return {"ai_delta": 6, "confidence": 0.8}

    monkeypatch.setattr("hunter.pipeline.llm.enabled", lambda settings: True)
    monkeypatch.setattr("hunter.pipeline.llm.adjudicate", fake_adjudicate)
    watch = repo.watch_create(Watch(name="vivo", keyword="vivo x200 pro", pages=1,
                                    interval_sec=300, notify=False, use_llm=True))
    for index, price in enumerate([2400, 2500, 2600, 2550]):
        repo.item_upsert_card(_card(f"seed-{index}", price))

    pipeline = Pipeline(hub=FakeHub())
    monkeypatch.setattr("hunter.pipeline.GoofishAPI", lambda hub, account: FakeAPI([_card("1001", 2200)]))
    asyncio.run(pipeline.run_watch(watch.id))
    assert calls == []
    assert not (repo.score_get("1001", watch.id) or {}).get("llm")
    idle = asyncio.run(pipeline.adjudicate_idle())
    assert idle.get("skipped") and idle.get("reason") == "disabled"
    assert calls == []


def test_manual_adjudicate_single_item(fresh_db, monkeypatch):
    watch = repo.watch_create(Watch(name="vivo", keyword="vivo x200 pro", interval_sec=300))
    repo.item_upsert_card(_card("1001", 2200))
    # 带市场统计：scores 表只有 median/p25，没有 p75，手动复核要能容忍
    repo.score_upsert("1001", watch.id, ScoreResult(
        score=82, verdict="强烈推荐", market=MarketStats(count=60, median=247.0, p25=199.75)))
    calls = []

    async def fake_adjudicate(**kwargs):
        calls.append(kwargs["price"])
        return {"ai_delta": 6, "confidence": 0.8, "summary": "值得",
                "missing_info": [], "risks": [], "ask_seller": "能验机吗", "condition": "好"}

    monkeypatch.setattr("hunter.pipeline.llm.enabled", lambda settings: True)
    monkeypatch.setattr("hunter.pipeline.llm.adjudicate", fake_adjudicate)
    pipeline = Pipeline(hub=FakeHub())
    result = asyncio.run(pipeline.adjudicate_item("1001"))
    assert result["llm"]["ai_delta"] == 6
    assert result["watch_id"] == watch.id
    assert calls == [2200]
    assert repo.score_get("1001", watch.id)["llm"]["ai_delta"] == 6


def test_ai_attr_conflict_hides_false_size_hit(fresh_db, monkeypatch):
    watch = repo.watch_create(Watch(name="屏", keyword="16寸 2k 144hz", interval_sec=300))
    repo.item_upsert_card(ItemCard(
        item_id="1001", title="15.6寸 2K 144Hz 便携屏", price=2400.0,
        price_display="¥2400", seller_id="9001", seller_nick="小明", area="江苏",
    ))
    repo.score_upsert("1001", watch.id, ScoreResult(score=70, verdict="值得看", match_state="ok"))

    async def fake_adjudicate(**kwargs):
        assert kwargs.get("attributes") == "16寸 2k 144hz"
        return {
            "ai_delta": -12, "attr_match": "conflict", "attr_note": "15.6 不是 16 寸",
            "confidence": 0.9, "summary": "尺寸不对",
        }

    monkeypatch.setattr("hunter.pipeline.llm.enabled", lambda settings: True)
    monkeypatch.setattr("hunter.pipeline.llm.adjudicate", fake_adjudicate)
    result = asyncio.run(Pipeline(hub=FakeHub()).adjudicate_item("1001"))
    assert result["llm"]["attr_match"] == "conflict"
    row = repo.score_get("1001", watch.id)
    assert row["match_state"] == "conflict"
    assert repo.items_list(watch_id=watch.id) == []


def test_adjudicate_followup_persists_and_passes_history(fresh_db, monkeypatch):
    watch = repo.watch_create(Watch(name="vivo", keyword="vivo x200 pro", interval_sec=300))
    repo.item_upsert_card(_card("1001", 2200))
    repo.score_upsert("1001", watch.id, ScoreResult(score=80, verdict="值得看"))
    calls = []

    async def fake_adjudicate(**kwargs):
        calls.append(kwargs)
        return {"ai_delta": 6, "confidence": 0.9, "summary": "卖家回复可信，可以聊",
                "ask_seller": "能约验机吗"}

    monkeypatch.setattr("hunter.pipeline.llm.enabled", lambda settings: True)
    monkeypatch.setattr("hunter.pipeline.llm.adjudicate", fake_adjudicate)
    pipeline = Pipeline(hub=FakeHub())

    first = asyncio.run(pipeline.adjudicate_followup("1001", "无拆修，电池 92%", watch.id))
    assert first["llm"]["ai_delta"] == 6
    assert [row["role"] for row in first["followups"]] == ["seller", "ai"]
    assert calls[0]["seller_reply"] == "无拆修，电池 92%"
    assert calls[0]["history"] == []

    second = asyncio.run(pipeline.adjudicate_followup("1001", "可以验机", watch.id))
    assert len(second["followups"]) == 4
    # 历史里包含上一轮复核（AI）+ 第一轮卖家回复 + AI 回答
    assert [row["role"] for row in calls[1]["history"]] == ["ai", "seller", "ai"]
    assert repo.score_get("1001", watch.id)["llm"]["ai_delta"] == 6


def test_adjudicate_followup_rejects_empty_text(fresh_db):
    pipeline = Pipeline(hub=FakeHub())
    assert "不能为空" in asyncio.run(pipeline.adjudicate_followup("1001", "   "))["error"]


def test_manual_adjudicate_requires_ai_key(fresh_db, monkeypatch):
    monkeypatch.setattr("hunter.pipeline.llm.enabled", lambda settings: False)
    watch = repo.watch_create(Watch(name="vivo", keyword="vivo x200 pro", interval_sec=300))
    repo.item_upsert_card(_card("1001", 2200))
    repo.score_upsert("1001", watch.id, ScoreResult(score=82, verdict="强烈推荐"))
    pipeline = Pipeline(hub=FakeHub())
    result = asyncio.run(pipeline.adjudicate_item("1001"))
    assert "AI 未启用" in result["error"]


def test_manual_adjudicate_passes_market_track_and_competitors(fresh_db, monkeypatch):
    watch = repo.watch_create(Watch(name="vivo", keyword="vivo x200 pro", interval_sec=300))
    repo.item_upsert_card(_card("1001", 2200))
    repo.item_set_spec("1001", "16+512")
    repo.snapshot_add("1001", watch.id, 2200, 5)
    for index, price in enumerate((2400, 2500, 2600, 2700)):
        item_id = f"seed-{index}"
        repo.item_upsert_card(_card(item_id, price))
        repo.item_set_spec(item_id, "16+512")
        repo.snapshot_add(item_id, watch.id, price, 1)
    repo.score_upsert("1001", watch.id, ScoreResult(
        score=82, verdict="强烈推荐",
        market=MarketStats(count=5, median=2600, p25=2400, p75=2800, minimum=2200,
                           maximum=3000, basis="同规格 512G · 5 个样本"),
    ))
    seen = {}

    async def fake_adjudicate(**kwargs):
        seen.update(kwargs)
        return {"ai_delta": 0, "confidence": 0.7}

    monkeypatch.setattr("hunter.pipeline.llm.enabled", lambda settings: True)
    monkeypatch.setattr("hunter.pipeline.llm.adjudicate", fake_adjudicate)
    result = asyncio.run(Pipeline(hub=FakeHub()).adjudicate_item("1001"))
    assert result["llm"]["ai_delta"] == 0
    assert seen["market"].p75 == 2800 and seen["market"].basis.startswith("同规格")
    assert seen["track"]["samples"] == 1
    assert len(seen["competitors"]) == 4
    assert seen["item"]["item_id"] == "1001"


def test_manual_adjudicate_passes_watch_criteria_and_seller_profile(fresh_db, monkeypatch):
    watch = repo.watch_create(Watch(
        name="vivo", keyword="vivo x200 pro", interval_sec=300,
        ai_criteria="必须满足：国行无锁\n一票否决：进水",
    ))
    repo.item_upsert_card(_card("1001", 2200))
    repo.score_upsert("1001", watch.id, ScoreResult(score=82, verdict="强烈推荐"))
    repo.seller_upsert(SellerInfo(seller_id="encrypted", nick="个人玩家", credit_text="卖家信用极好"))

    class ProfileAPI(FakeAPI):
        async def seller_profile(self, seller_id, pages=2):
            return {
                "listings": [{"title": "同款已售", "price": 2100, "status": "已售"}],
                "ratings": [{"feedback": "成色相符", "rate": 1, "rate_text": "好评", "role": "评价了卖家"}],
                "summary": "抽样在售 0 / 已售 1",
                "seller_rate": "1/1",
                "buyer_rate": "",
            }

    seen = {}

    async def fake_adjudicate(**kwargs):
        seen.update(kwargs)
        return {"ai_delta": 0, "confidence": 0.7}

    monkeypatch.setattr("hunter.pipeline.llm.enabled", lambda settings: True)
    monkeypatch.setattr("hunter.pipeline.llm.adjudicate", fake_adjudicate)
    monkeypatch.setattr("hunter.pipeline.GoofishAPI", lambda hub, account: ProfileAPI([]))
    result = asyncio.run(Pipeline(hub=FakeHub()).adjudicate_item("1001"))
    assert result["llm"]["ai_delta"] == 0
    assert seen["criteria"].startswith("必须满足")
    assert seen["seller"].profile_summary.startswith("抽样")
    cached = repo.seller_get("encrypted")
    assert "同款已售" in (cached.get("profile_json") or "")


def test_batch_adjudicate_skips_fresh_and_reviews_stale(fresh_db, monkeypatch):
    watch = repo.watch_create(Watch(name="vivo", keyword="vivo x200 pro", interval_sec=300))
    for item_id in ("fresh", "stale"):
        repo.item_upsert_card(_card(item_id, 2200))
        repo.score_upsert(item_id, watch.id, ScoreResult(score=80, verdict="值得看"))
        repo.score_set_llm(item_id, watch.id, {"ai_delta": 4, "confidence": 0.8})
    repo.llm_mark_stale("stale")
    calls = []

    async def fake_adjudicate(**kwargs):
        calls.append(kwargs["item"]["item_id"])
        return {"ai_delta": 0, "confidence": 0.6}

    monkeypatch.setattr("hunter.pipeline.llm.enabled", lambda settings: True)
    monkeypatch.setattr("hunter.pipeline.llm.adjudicate", fake_adjudicate)

    async def run():
        result = await Pipeline(hub=FakeHub()).adjudicate_batch(
            ["fresh", "stale", "missing"], limit=8
        )
        await asyncio.sleep(0.9)
        return result

    result = asyncio.run(run())
    assert result["started"] is True and result["queued"] == 1
    assert calls == ["stale"]
    row = repo.score_get("stale", watch.id)
    assert row["llm_ai_score"] == 0 and row["llm_stale"] is False


def test_adjudicate_idle_only_reviews_enabled_watches(fresh_db, monkeypatch):
    repo.settings_set({"llm_auto": "1"})
    running = repo.watch_create(Watch(name="running", keyword="vivo x200 pro",
                                      interval_sec=300, notify=False, use_llm=True))
    paused = repo.watch_create(Watch(name="paused", keyword="vivo x200 pro",
                                     interval_sec=300, notify=False, use_llm=True))
    repo.watch_update(paused.id, {"enabled": False})
    repo.item_upsert_card(_card("keep", 2200))
    repo.item_upsert_card(_card("skip", 2100))
    repo.score_upsert("keep", running.id, ScoreResult(score=80, verdict="值得看"))
    repo.score_upsert("skip", paused.id, ScoreResult(score=95, verdict="强烈推荐"))
    calls = []

    async def fake_adjudicate(**kwargs):
        calls.append(kwargs["item"]["item_id"])
        return {"ai_delta": 2, "confidence": 0.7}

    monkeypatch.setattr("hunter.pipeline.llm.enabled", lambda settings: True)
    monkeypatch.setattr("hunter.pipeline.llm.adjudicate", fake_adjudicate)
    result = asyncio.run(Pipeline(hub=FakeHub()).adjudicate_idle())
    assert result.get("ok") == 1
    assert calls == ["keep"]
    assert repo.score_get("keep", running.id)["llm"]["ai_delta"] == 2
    assert not (repo.score_get("skip", paused.id) or {}).get("llm")


def test_adjudicate_idle_reviews_all_scores(fresh_db, monkeypatch):
    """自动复核改为全部复核：低分商品也要送 AI，不再只挑 ≥60 的头部。"""
    repo.settings_set({"llm_auto": "1"})
    watch = repo.watch_create(Watch(name="all", keyword="vivo x200 pro",
                                    interval_sec=300, notify=False, use_llm=True))
    for item_id, score in (("high", 80), ("low", 30)):
        repo.item_upsert_card(_card(item_id, 2200))
        repo.score_upsert(item_id, watch.id, ScoreResult(
            score=score, verdict="值得看" if score >= 60 else "放弃",
        ))
    calls = []

    async def fake_adjudicate(**kwargs):
        calls.append(kwargs["item"]["item_id"])
        return {"ai_delta": 2, "confidence": 0.7}

    monkeypatch.setattr("hunter.pipeline.llm.enabled", lambda settings: True)
    monkeypatch.setattr("hunter.pipeline.llm.adjudicate", fake_adjudicate)
    result = asyncio.run(Pipeline(hub=FakeHub()).adjudicate_idle())
    assert result.get("queued") == 2
    assert set(calls) == {"high", "low"}
    assert repo.score_get("low", watch.id)["llm"]["ai_delta"] == 2


def test_adjudicate_idle_skips_when_scanning(fresh_db, monkeypatch):
    repo.settings_set({"llm_auto": "1"})
    monkeypatch.setattr("hunter.pipeline.llm.enabled", lambda settings: True)
    watch = repo.watch_create(Watch(name="vivo", keyword="vivo x200 pro", interval_sec=300))
    repo.item_upsert_card(_card("1001", 2200))
    repo.score_upsert("1001", watch.id, ScoreResult(score=80, verdict="值得看"))
    pipeline = Pipeline(hub=FakeHub())
    pipeline._running.add(watch.id)
    result = asyncio.run(pipeline.adjudicate_idle())
    assert result.get("skipped") and result.get("reason") == "busy"


def test_adjudicate_idle_yields_when_scan_starts(fresh_db, monkeypatch):
    repo.settings_set({"llm_auto": "1"})
    watch = repo.watch_create(Watch(name="vivo", keyword="vivo x200 pro", interval_sec=300,
                                    notify=False, use_llm=True))
    for item_id, score in (("high", 90), ("mid", 80)):
        repo.item_upsert_card(_card(item_id, 2200))
        repo.score_upsert(item_id, watch.id, ScoreResult(score=score, verdict="值得看"))
    calls = []
    pipeline = Pipeline(hub=FakeHub())

    async def fake_adjudicate(**kwargs):
        calls.append(kwargs["item"]["item_id"])
        pipeline._running.add(watch.id)
        return {"ai_delta": 2, "confidence": 0.7}

    monkeypatch.setattr("hunter.pipeline.llm.enabled", lambda settings: True)
    monkeypatch.setattr("hunter.pipeline.llm.adjudicate", fake_adjudicate)
    result = asyncio.run(pipeline.adjudicate_idle())
    assert calls == ["high"]
    assert result.get("ok") == 1
    assert result.get("deferred") >= 1
    assert repo.score_get("high", watch.id)["llm"]["ai_delta"] == 2
    assert not (repo.score_get("mid", watch.id) or {}).get("llm")


def test_batch_adjudicate_no_candidates(fresh_db, monkeypatch):
    monkeypatch.setattr("hunter.pipeline.llm.enabled", lambda settings: True)
    watch = repo.watch_create(Watch(name="vivo", keyword="vivo x200 pro", interval_sec=300))
    repo.item_upsert_card(_card("1001", 2200))
    repo.score_upsert("1001", watch.id, ScoreResult(score=80, verdict="值得看"))
    repo.score_set_llm("1001", watch.id, {"ai_delta": 4, "confidence": 0.8})
    result = asyncio.run(Pipeline(hub=FakeHub()).adjudicate_batch(["1001"]))
    assert result["started"] is False and result["queued"] == 0


# --------------------------------------------------------------------------- 风控止损
def test_score_all_stops_immediately_on_risk(fresh_db):
    from hunter.goofish.errors import RiskControl

    watch = repo.watch_create(Watch(name="vivo", keyword="vivo x200 pro", interval_sec=300))
    cards = [_card(f"c{index}", 2000 + index) for index in range(3)]
    for card in cards:
        repo.item_upsert_card(card)

    class RiskAPI(FakeAPI):
        def __init__(self, cards):
            super().__init__(cards)
            self.calls = 0

        async def detail(self, item_id):
            self.calls += 1
            if self.calls == 2:
                raise RiskControl("RGV587")
            return await super().detail(item_id)

    api = RiskAPI(cards)
    with pytest.raises(RiskControl):
        asyncio.run(Pipeline(hub=FakeHub())._score_all(
            api, watch, cards, {card.item_id for card in cards}, []
        ))
    assert api.calls == 2


def test_score_all_rescores_cached_without_network(fresh_db):
    watch = repo.watch_create(Watch(name="vivo", keyword="vivo x200 pro", interval_sec=300))
    card = _card("1001", 2200)
    repo.item_upsert_card(card)
    repo.snapshot_add("1001", watch.id, 2200, 1)
    repo.score_upsert(
        "1001", watch.id,
        ScoreResult(score=50, verdict="观望", market=MarketStats(count=5, median=100)),
    )

    class CountingAPI(FakeAPI):
        def __init__(self, cards):
            super().__init__(cards)
            self.head_calls = 0

        async def seller_head(self, seller_id):
            self.head_calls += 1
            return await super().seller_head(seller_id)

    api = CountingAPI([card])
    results = asyncio.run(Pipeline(hub=FakeHub())._score_all(
        api, watch, [card], set(), [(2400.0, "16+512"), (2500.0, "16+512"),
                                    (2600.0, "16+512"), (2550.0, "16+512")],
    ))
    assert api.detail_calls == 0
    assert api.head_calls == 0
    assert results
    row = repo.score_get("1001", watch.id)
    assert row["score"] != 50
    assert row["market_median"] == 2525.0


def test_run_watch_risk_backoff_persists(fresh_db):
    from datetime import datetime, timedelta

    from hunter.goofish.errors import RiskControl

    watch = repo.watch_create(Watch(name="vivo", keyword="vivo x200 pro", interval_sec=300))

    class RiskHub(FakeHub):
        def __init__(self):
            super().__init__()
            self.logins = 0

        async def ensure_login(self, account, keyword=None):
            self.logins += 1
            raise RiskControl("RGV587 被挤爆啦")

    pipeline = Pipeline(hub=RiskHub())
    first = asyncio.run(pipeline.run_watch(watch.id))
    assert first["status"] == "risk"
    account = repo.account_get_by_name("default")
    assert account["risk_strikes"] == 1 and account["cooldown_until"]

    second = asyncio.run(pipeline.run_watch(watch.id))
    assert second.get("skipped") and second.get("reason") == "cooldown"
    account = repo.account_get_by_name("default")
    assert account["risk_strikes"] == 1
    assert pipeline.hub.logins == 1
    updated = repo.watch_get(watch.id)
    assert datetime.fromisoformat(updated.next_run_at) > datetime.now() + timedelta(seconds=60)

    with repo.db() as conn:
        conn.execute(
            "UPDATE accounts SET cooldown_until = ? WHERE name = ?",
            ((datetime.now() - timedelta(seconds=5)).isoformat(timespec="seconds"), "default"),
        )
    third = asyncio.run(pipeline.run_watch(watch.id))
    assert third["status"] == "risk"
    account = repo.account_get_by_name("default")
    assert account["risk_strikes"] == 2
    assert "60 分钟" in third["error"]
    assert repo.account_cooldown_remaining("default") > 3000
    assert pipeline.hub.logins == 2

    repo.account_risk_clear("default")
    assert repo.account_get_by_name("default")["risk_strikes"] == 0


def test_recheck_skips_during_cooldown_without_strike(fresh_db):
    repo.account_ensure("default")
    repo.account_risk_bump("default", base_sec=900)

    class ProbeHub(FakeHub):
        async def ensure_login(self, account, keyword=None):
            raise AssertionError("冷却期内不应再打网关")

    result = asyncio.run(Pipeline(hub=ProbeHub()).recheck_status(limit=5))
    assert result.get("skipped") and result.get("reason") == "cooldown"
    assert repo.account_get_by_name("default")["risk_strikes"] == 1


def test_defer_if_cooling_postpones_watch(fresh_db):
    from datetime import datetime, timedelta

    watch = repo.watch_create(Watch(name="vivo", keyword="vivo x200 pro", interval_sec=300))
    repo.account_ensure("default")
    repo.account_risk_bump("default", base_sec=900)
    pipeline = Pipeline(hub=FakeHub())
    assert pipeline.defer_if_cooling(watch) is True
    updated = repo.watch_get(watch.id)
    assert datetime.fromisoformat(updated.next_run_at) > datetime.now() + timedelta(seconds=800)


def test_detail_does_not_fall_back_to_mtop(fresh_db):
    from hunter.goofish.api import GoofishAPI

    class Hub:
        def __init__(self):
            self.direct = 0

        async def page_detail(self, account, item_id, wait_ms=30_000):
            return None

        async def call(self, *args, **kwargs):
            self.direct += 1
            raise AssertionError("detail should not fall back to mtop")

    hub = Hub()
    result = asyncio.run(GoofishAPI(hub, "default").detail("1001"))
    assert result is None
    assert hub.direct == 0
    # 打开页面前先记账：预算要能看见这次调用
    from hunter.goofish import budget

    assert budget.used_today("detail", "default") == 1


def test_api_stops_at_detail_budget(fresh_db, monkeypatch):
    from hunter.goofish import budget
    from hunter.goofish.api import GoofishAPI
    from hunter.goofish.errors import BudgetExhausted

    monkeypatch.setattr(budget, "daily_limit", lambda kind, override=None: 1)

    class Hub:
        async def page_detail(self, account, item_id, wait_ms=30_000):
            return None

    api = GoofishAPI(Hub(), "default")
    assert asyncio.run(api.detail("1")) is None
    with pytest.raises(BudgetExhausted):
        asyncio.run(api.detail("2"))


# --------------------------------------------------------------------------- 评分队列
def _cards(count, start=1000):
    return [_card(str(start + index), 2200 + index) for index in range(count)]


def test_score_all_caps_round_and_keeps_backlog(fresh_db):
    """每轮只抓 per_round_details 条详情，剩下的排队，不一次性打几十个页面。"""
    repo.settings_set({"per_round_details": "5"})
    watch = repo.watch_create(Watch(name="vivo", keyword="vivo x200 pro", interval_sec=300))
    cards = _cards(12)
    for card in cards:
        repo.item_upsert_card(card)

    api = FakeAPI(cards)
    scored = asyncio.run(Pipeline(hub=FakeHub())._score_all(
        api, watch, cards, {card.item_id for card in cards}, []))
    assert api.detail_calls == 5
    assert len(scored) == 5
    assert repo.queue_counts(watch.id)["pending"] == 7
    # 没轮到的条目不能先拿列表卡片凑一个分出来：没验证过的东西不该出现在推荐里
    unscored = [card.item_id for card in cards if repo.score_get(card.item_id, watch.id) is None]
    assert len(unscored) == 7

    second = FakeAPI(cards)
    asyncio.run(Pipeline(hub=FakeHub())._score_all(second, watch, cards, set(), []))
    assert second.detail_calls == 5
    assert repo.queue_counts(watch.id)["pending"] == 2


def test_risk_does_not_catch_up_on_next_round(fresh_db):
    """雪球的直接解药：冷却结束后的第一轮仍然只做 5 条，不是把积压一次补完。"""
    from hunter.goofish.errors import RiskControl

    repo.settings_set({"per_round_details": "5"})
    watch = repo.watch_create(Watch(name="vivo", keyword="vivo x200 pro", interval_sec=300))
    cards = _cards(20)
    for card in cards:
        repo.item_upsert_card(card)

    class RiskAPI(FakeAPI):
        def __init__(self, cards):
            super().__init__(cards)
            self.calls = 0

        async def detail(self, item_id):
            self.calls += 1
            if self.calls == 3:
                raise RiskControl("RGV587")
            return await super().detail(item_id)

    api = RiskAPI(cards)
    with pytest.raises(RiskControl):
        asyncio.run(Pipeline(hub=FakeHub())._score_all(
            api, watch, cards, {card.item_id for card in cards}, []))
    assert api.calls == 3
    # 已完成的 2 条离开队列，被打断的 1 条和没轮到的 17 条都还在排队
    assert repo.queue_counts(watch.id)["pending"] == 18

    after = FakeAPI(cards)
    asyncio.run(Pipeline(hub=FakeHub())._score_all(after, watch, cards, set(), []))
    assert after.detail_calls == 5


def test_queue_priority_prefers_the_cheap_one(fresh_db):
    from hunter.goofish import parsers

    repo.settings_set({"per_round_details": "1"})
    watch = repo.watch_create(Watch(name="vivo", keyword="vivo x200 pro", interval_sec=300))
    bucket = parsers.storage_bucket("16+512")
    samples = [(1900.0, bucket), (2000.0, bucket), (2100.0, bucket), (2200.0, bucket)]
    cheap, pricey = _card("cheap", 1500), _card("pricey", 2400)
    for card in (cheap, pricey):
        repo.item_upsert_card(card)

    api = FakeAPI([cheap, pricey])
    asyncio.run(Pipeline(hub=FakeHub())._score_all(
        api, watch, [cheap, pricey], {"cheap", "pricey"}, samples))
    assert api.detail_calls == 1
    assert repo.score_get("cheap", watch.id) is not None
    assert repo.score_get("pricey", watch.id) is None


def test_queue_prunes_items_that_left_the_search_results(fresh_db):
    watch = repo.watch_create(Watch(name="vivo", keyword="vivo x200 pro", interval_sec=300))
    cards = _cards(3)
    for card in cards:
        repo.item_upsert_card(card)
        repo.queue_enqueue(watch.id, card.item_id)

    assert repo.queue_prune(watch.id, {cards[0].item_id}) == 2
    assert repo.queue_pick(watch.id, limit=10) == [cards[0].item_id]
    assert repo.queue_counts(watch.id) == {"pending": 1, "skipped": 2}


def test_queue_fail_gives_up_after_three_attempts(fresh_db):
    watch = repo.watch_create(Watch(name="vivo", keyword="vivo x200 pro", interval_sec=300))
    repo.queue_enqueue(watch.id, "1001")
    assert repo.queue_fail(watch.id, "1001", "detail timeout") == "pending"
    assert repo.queue_fail(watch.id, "1001", "detail timeout") == "pending"
    assert repo.queue_fail(watch.id, "1001", "detail timeout") == "skipped"
    # 放弃之后不该再占用每轮的详情额度
    assert repo.queue_pick(watch.id, limit=10) == []


def test_enqueue_skips_abandoned_item_until_price_drops(fresh_db):
    watch = repo.watch_create(Watch(name="vivo", keyword="vivo x200 pro", interval_sec=300))
    card = _card("1001", 2200)
    repo.item_upsert_card(card)
    repo.queue_enqueue(watch.id, "1001")
    for _ in range(3):
        repo.queue_fail(watch.id, "1001", "detail timeout")

    pipeline = Pipeline(hub=FakeHub())
    # 放弃就是放弃：下一轮不能偷偷把它放回来，否则「三次上限」是假的
    assert pipeline._enqueue(watch, [card], set(), [], 4) == 0
    # 但降价值得再看一眼
    assert pipeline._enqueue(watch, [card], {"1001"}, [], 4) == 1


def test_run_watch_reports_backlog_instead_of_scoring_everything(fresh_db, monkeypatch):
    repo.settings_set({"per_round_details": "3", "status_check_budget": "0"})
    watch = repo.watch_create(Watch(name="vivo", keyword="vivo x200 pro", pages=1,
                                    interval_sec=300, notify=False))
    for index, price in enumerate([2400, 2500, 2600, 2550]):
        item_id = f"seed-{index}"
        repo.item_upsert_card(_card(item_id, price))
        repo.snapshot_add(item_id, watch.id, price, 1)

    cards = _cards(6, start=2000)
    pipeline = Pipeline(hub=FakeHub())
    monkeypatch.setattr("hunter.pipeline.GoofishAPI", lambda hub, account: FakeAPI(cards))
    result = asyncio.run(pipeline.run_watch(watch.id))
    assert result["status"] == "ok"
    assert result["scored"] == 3
    assert result["deferred"] == 3
    assert repo.queue_counts(watch.id)["pending"] == 3


# --------------------------------------------------------------------------- 告警：只看合成分
def _notify_fixture(watch, item_id, price, score=80):
    repo.item_upsert_card(_card(item_id, price))
    repo.score_upsert(item_id, watch.id, ScoreResult(score=score, verdict="强烈推荐"))
    item = repo.item_get(item_id)
    payload = {"score": score, "verdict": "强烈推荐", "reasons": [], "flags": [],
             "breakdown": {}, "discount_pct": None, "market_median": None, "market_count": 0}
    return {"item": item, "score": payload}


def test_notify_sends_when_merged_score_passes(fresh_db, monkeypatch):
    watch = repo.watch_create(Watch(name="vivo", keyword="vivo x200 pro", interval_sec=300,
                                    min_score=60, notify=True))
    entry = _notify_fixture(watch, "1001", 2200, score=80)
    calls = []

    async def fake_send(title, body, settings):
        calls.append(title)
        return {"console": True}

    monkeypatch.setattr("hunter.pipeline.send", fake_send)
    sent = asyncio.run(Pipeline(hub=FakeHub())._notify(watch, [entry]))
    assert len(sent) == 1 and len(calls) == 1


def test_notify_skips_when_merged_score_below_min(fresh_db, monkeypatch):
    watch = repo.watch_create(Watch(name="vivo", keyword="vivo x200 pro", interval_sec=300,
                                    min_score=60, notify=True))
    entry = _notify_fixture(watch, "1002", 2100, score=40)
    calls = []

    async def fake_send(title, body, settings):
        calls.append(title)
        return {"console": True}

    monkeypatch.setattr("hunter.pipeline.send", fake_send)
    sent = asyncio.run(Pipeline(hub=FakeHub())._notify(watch, [entry]))
    assert sent == [] and calls == []


def _scan_watch(monkeypatch, *, llm_auto, min_score=70, notify=True, use_llm=True):
    repo.settings_set({"llm_auto": "1" if llm_auto else "0", "quiet_hours": ""})
    monkeypatch.setattr("hunter.pipeline.llm.enabled", lambda settings: True)
    watch = repo.watch_create(Watch(
        name="vivo", keyword="vivo x200 pro", pages=1, interval_sec=300,
        min_score=min_score, notify=notify, use_llm=use_llm,
    ))
    for index, price in enumerate([2400, 2500, 2600, 2550]):
        item_id = f"seed-{index}"
        repo.item_upsert_card(_card(item_id, price))
        repo.snapshot_add(item_id, watch.id, price, 1)
    pipeline = Pipeline(hub=FakeHub())
    monkeypatch.setattr("hunter.pipeline.GoofishAPI", lambda hub, account: FakeAPI([_card("1001", 2200)]))
    return watch, pipeline


def test_scan_defers_notify_when_auto_llm_on(fresh_db, monkeypatch):
    watch, pipeline = _scan_watch(monkeypatch, llm_auto=True)
    calls = []

    async def fake_send(title, body, settings):
        calls.append(title)
        return {"desktop": True}

    monkeypatch.setattr("hunter.pipeline.send", fake_send)
    result = asyncio.run(pipeline.run_watch(watch.id))
    assert result["status"] == "ok"
    assert result["scored"] == 1
    assert result["alerted"] == 0
    assert calls == []
    assert not repo.alert_exists("1001", watch.id, 2200)


def test_scan_notifies_immediately_when_auto_llm_off(fresh_db, monkeypatch):
    watch, pipeline = _scan_watch(monkeypatch, llm_auto=False, min_score=60)
    calls = []

    async def fake_send(title, body, settings):
        calls.append(title)
        return {"desktop": True}

    monkeypatch.setattr("hunter.pipeline.send", fake_send)
    result = asyncio.run(pipeline.run_watch(watch.id))
    assert result["status"] == "ok"
    assert result["alerted"] == 1
    assert calls
    assert repo.alert_exists("1001", watch.id, 2200)


def test_idle_ai_notifies_when_merged_score_still_passes(fresh_db, monkeypatch):
    watch, pipeline = _scan_watch(monkeypatch, llm_auto=True, min_score=70)
    calls = []

    async def fake_send(title, body, settings):
        calls.append(title)
        return {"desktop": True}

    async def fake_adjudicate(**kwargs):
        return {"ai_delta": 4, "confidence": 0.8, "summary": "值得聊",
                "missing_info": [], "risks": [], "ask_seller": "能验机吗", "condition": "好"}

    monkeypatch.setattr("hunter.pipeline.send", fake_send)
    monkeypatch.setattr("hunter.pipeline.llm.adjudicate", fake_adjudicate)
    asyncio.run(pipeline.run_watch(watch.id))
    assert calls == []
    idle = asyncio.run(pipeline.adjudicate_idle())
    assert idle.get("ok") == 1
    assert calls
    row = repo.score_get("1001", watch.id)
    assert row["score"] >= 70
    assert repo.alert_exists("1001", watch.id, 2200)

    sent_again = asyncio.run(pipeline._notify(watch, [{
        "item": repo.item_get("1001"),
        "score": {"score": row["score"], "verdict": row["verdict"], "reasons": [], "flags": []},
    }]))
    assert sent_again == []
    assert len(calls) == 1


def test_idle_ai_skips_notify_when_score_drops_below_min(fresh_db, monkeypatch):
    watch, pipeline = _scan_watch(monkeypatch, llm_auto=True, min_score=70)
    calls = []

    async def fake_send(title, body, settings):
        calls.append(title)
        return {"desktop": True}

    async def fake_adjudicate(**kwargs):
        return {"ai_delta": -20, "hard": True, "confidence": 0.9, "summary": "硬伤",
                "missing_info": [], "risks": ["进水"], "ask_seller": "", "condition": "差"}

    monkeypatch.setattr("hunter.pipeline.send", fake_send)
    monkeypatch.setattr("hunter.pipeline.llm.adjudicate", fake_adjudicate)
    asyncio.run(pipeline.run_watch(watch.id))
    idle = asyncio.run(pipeline.adjudicate_idle())
    assert idle.get("ok") == 1
    assert repo.score_get("1001", watch.id)["score"] < 70
    assert calls == []
    assert not repo.alert_exists("1001", watch.id, 2200)


def test_manual_adjudicate_notifies_when_score_passes(fresh_db, monkeypatch):
    repo.settings_set({"quiet_hours": ""})
    watch = repo.watch_create(Watch(name="vivo", keyword="vivo x200 pro", interval_sec=300,
                                    min_score=60, notify=True, use_llm=True))
    detail = asyncio.run(FakeAPI([]).detail("1001"))
    repo.item_upsert_card(_card("1001", 2200), detail)
    repo.score_upsert("1001", watch.id, ScoreResult(
        score=82, verdict="强烈推荐",
        market=MarketStats(count=60, median=2500, p25=2400, p75=2600)))
    calls = []

    async def fake_send(title, body, settings):
        calls.append(title)
        return {"desktop": True}

    async def fake_adjudicate(**kwargs):
        return {"ai_delta": 6, "confidence": 0.8, "summary": "值得",
                "missing_info": [], "risks": [], "ask_seller": "能验机吗", "condition": "好"}

    monkeypatch.setattr("hunter.pipeline.send", fake_send)
    monkeypatch.setattr("hunter.pipeline.llm.enabled", lambda settings: True)
    monkeypatch.setattr("hunter.pipeline.llm.adjudicate", fake_adjudicate)
    result = asyncio.run(Pipeline(hub=FakeHub()).adjudicate_item("1001"))
    assert result["llm"]["ai_delta"] == 6
    assert (result.get("score") or {}).get("score", 0) >= 60
    assert calls
    assert repo.alert_exists("1001", watch.id, 2200)


def test_web_price_fallback_fills_missing_retail(monkeypatch):
    from hunter.scoring import llm, websearch

    pipeline = Pipeline(hub=FakeHub())
    payload = {
        "ai_delta": 4, "ai_delta_base": 4,
        "product_model": "狼途 GK65", "product_model_confidence": 0.85,
        "retail_price": None, "retail_confidence": 0.2,
    }

    async def fake_search(query, settings, **kwargs):
        assert "狼途 GK65" in query
        return [{"title": "狼途 GK65", "url": "https://item.jd.com/1",
                 "snippet": "京东自营 99.9 元"}]

    async def fake_extract(**kwargs):
        return {"retail_price": 99.9, "retail_price_basis": "京东自营 ¥99.9",
                "retail_confidence": 0.8, "source_url": "https://item.jd.com/1"}

    monkeypatch.setattr(websearch, "enabled", lambda settings: True)
    monkeypatch.setattr(websearch, "search", fake_search)
    monkeypatch.setattr(llm, "extract_retail_price", fake_extract)
    messages = []
    monkeypatch.setattr(
        "hunter.pipeline.BUS.emit",
        lambda level, message, **fields: messages.append(message),
    )

    result = asyncio.run(pipeline._web_price_fallback(
        payload, {"item_id": "1", "title": "狼途 GK65 三模键盘", "price": 55}, {},
    ))
    assert result["retail_price"] == 99.9
    assert result["retail_discount_pct"] == 44.9
    assert result["retail_bonus"] == 0
    assert result["retail_used"] is True
    assert result["retail_price_source"] == "web"
    assert result["retail_price_url"] == "https://item.jd.com/1"
    assert result["ai_delta_base"] == 4
    assert result["ai_delta"] == 4
    assert messages and "联网查价" in messages[0]


def test_web_price_fallback_keeps_payload_when_search_fails(monkeypatch):
    from hunter.scoring import websearch

    pipeline = Pipeline(hub=FakeHub())
    payload = {"ai_delta": 4, "product_model": "狼途 GK65",
               "product_model_confidence": 0.85, "retail_price": None}

    async def boom(query, settings, **kwargs):
        raise RuntimeError("search down")

    monkeypatch.setattr(websearch, "enabled", lambda settings: True)
    monkeypatch.setattr(websearch, "search", boom)

    result = asyncio.run(pipeline._web_price_fallback(
        payload, {"item_id": "1", "title": "狼途 GK65", "price": 55}, {},
    ))
    assert result["retail_price"] is None
    assert result["ai_delta"] == 4


def test_web_price_fallback_skips_accessory(monkeypatch):
    from hunter.scoring import websearch

    pipeline = Pipeline(hub=FakeHub())
    payload = {"ai_delta": 4, "product_model": "iPhone 15 保护壳",
               "product_model_confidence": 0.9, "retail_price": None}
    called = {"n": 0}

    async def fake_search(query, settings, **kwargs):
        called["n"] += 1
        return []

    monkeypatch.setattr(websearch, "enabled", lambda settings: True)
    monkeypatch.setattr(websearch, "search", fake_search)

    result = asyncio.run(pipeline._web_price_fallback(
        payload, {"item_id": "1", "title": "iPhone 15 保护壳 全新", "price": 20}, {},
    ))
    assert result["retail_price"] is None
    assert called["n"] == 0
