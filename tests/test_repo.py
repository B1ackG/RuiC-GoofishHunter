"""数据层测试：全局去重、快照只在变价时记、评分按关注隔离。"""
from datetime import datetime, timedelta

from hunter import db as dbmod
from hunter import repo
from hunter.models import ItemCard, ScoreResult, MarketStats, Watch


def _watch(name="vivo"):
    return repo.watch_create(Watch(name=name, keyword="vivo x200 pro", interval_sec=300))


def _card(item_id="1001", price=2400.0, title="vivo X200 Pro 16+512"):
    return ItemCard(item_id=item_id, title=title, price=price, price_display=f"¥{price:.0f}",
                    seller_id="s1", seller_nick="小明", area="江苏", want_cnt=3)


def test_watch_crud(fresh_db):
    watch = _watch()
    assert watch.id
    assert repo.watch_get(watch.id).name == "vivo"
    repo.watch_update(watch.id, {"min_score": 75, "enabled": False, "min_price": 1500,
                                "ai_criteria": "必须国行"})
    updated = repo.watch_get(watch.id)
    assert updated.min_score == 75 and updated.enabled is False
    assert updated.min_price == 1500
    assert updated.ai_criteria == "必须国行"
    repo.watch_update(watch.id, {"min_price": None, "note": ""})
    updated = repo.watch_get(watch.id)
    assert updated.min_price is None and updated.note == ""
    repo.watch_delete(watch.id)
    assert repo.watch_get(watch.id) is None


def test_item_is_globally_deduped(fresh_db):
    watch = _watch()
    assert repo.item_upsert_card(_card()) is True
    assert repo.item_upsert_card(_card()) is False
    assert repo.items_count() == 1
    assert repo.snapshot_seen_in_watch("1001", watch.id) is False
    repo.snapshot_add("1001", watch.id, 2400, 3)
    assert repo.snapshot_seen_in_watch("1001", watch.id) is True


def test_market_prices_only_include_watch_items(fresh_db):
    watch = _watch()
    repo.item_upsert_card(_card("1001", 2400))
    repo.item_upsert_card(_card("1002", 2600))
    repo.snapshot_add("1001", watch.id, 2400, 1)
    repo.snapshot_add("1002", watch.id, 2600, 1)
    prices = repo.market_prices(watch.id)
    assert sorted(price for price, _ in prices) == [2400.0, 2600.0]


def test_market_prices_skip_title_mismatch(fresh_db):
    watch = _watch()
    repo.item_upsert_card(_card("1001", 2400))
    repo.item_upsert_card(_card("1002", 99, title="充电器 通用"))
    repo.snapshot_add("1001", watch.id, 2400, 1)
    repo.snapshot_add("1002", watch.id, 99, 1)
    prices = repo.market_prices(watch.id)
    assert [price for price, _ in prices] == [2400.0]


def test_market_prices_include_attribute_hit_in_desc(fresh_db):
    watch = _watch()
    repo.watch_update(watch.id, {"keyword": "16+512 国行"})
    repo.item_upsert_card(_card("1001", 2400, title="vivo X200 Pro 16+512"))
    repo.item_upsert_card(_card("1002", 99, title="vivo X200 Pro 16+512 配件"))
    with repo.db() as conn:
        conn.execute("UPDATE items SET desc = '国行在保，个人自用' WHERE item_id = '1001'")
    repo.snapshot_add("1001", watch.id, 2400, 1)
    repo.snapshot_add("1002", watch.id, 99, 1)
    prices = repo.market_prices(watch.id)
    assert [price for price, _ in prices] == [2400.0]


def test_market_prices_skip_note_exclusions(fresh_db):
    watch = _watch()
    repo.watch_update(watch.id, {"note": "不要套装 不要配件"})
    repo.item_upsert_card(_card("1001", 2400))
    repo.item_upsert_card(_card("1002", 99, title="vivo X200 Pro 摄影套装"))
    repo.snapshot_add("1001", watch.id, 2400, 1)
    repo.snapshot_add("1002", watch.id, 99, 1)
    prices = repo.market_prices(watch.id)
    assert [price for price, _ in prices] == [2400.0]


def test_market_prices_skip_ai_attr_mismatch(fresh_db):
    watch = repo.watch_create(Watch(name="屏", keyword="16寸 2k 144hz", interval_sec=300))
    repo.item_upsert_card(_card("ok", 400, title="16寸 2K 144Hz 便携屏"))
    repo.item_upsert_card(_card("fake", 99, title="15.6寸 2K 144Hz 便携屏"))
    repo.snapshot_add("ok", watch.id, 400, 1)
    repo.snapshot_add("fake", watch.id, 99, 1)
    assert sorted(price for price, _ in repo.market_prices(watch.id)) == [99.0, 400.0]

    repo.score_upsert("fake", watch.id, ScoreResult(
        score=40, verdict="放弃", match_state="conflict",
    ))
    assert [price for price, _ in repo.market_prices(watch.id)] == [400.0]


def test_scores_are_isolated_per_watch(fresh_db):
    w1, w2 = _watch("a"), _watch("b")
    repo.item_upsert_card(_card())
    repo.score_upsert("1001", w1.id, ScoreResult(score=88, verdict="强烈推荐",
                                                 market=MarketStats(count=5, median=2600)))
    repo.score_upsert("1001", w2.id, ScoreResult(score=40, verdict="观望",
                                                 market=MarketStats(count=2, median=3000)))
    rows = repo.items_list(watch_id=w1.id, limit=10)
    assert len(rows) == 1 and rows[0]["score"] == 88
    assert repo.score_get("1001", w2.id)["score"] == 40


def test_items_list_orders_by_score(fresh_db):
    watch = _watch()
    for item_id, score in (("1001", 50), ("1002", 90), ("1003", 70)):
        repo.item_upsert_card(_card(item_id))
        repo.score_upsert(item_id, watch.id, ScoreResult(score=score, verdict="观望"))
    rows = repo.items_list(watch_id=watch.id, limit=10)
    assert [row["score"] for row in rows] == [90, 70, 50]


def test_items_list_orders_by_publish_time(fresh_db):
    watch = _watch()
    plan = (("old-pub", "2026-11-01T10:00:00"), ("new-pub", "2026-11-20T10:00:00"), ("no-pub", None))
    for item_id, publish_at in plan:
        repo.item_upsert_card(ItemCard(item_id=item_id, title=item_id, price=2000,
                                       seller_id="s1", publish_at=publish_at))
        repo.score_upsert(item_id, watch.id, ScoreResult(score=80, verdict="值得看"))
    # 没发布时间的按「第一次被发现」兜底，这里把它压到最早，验证不会插到最前
    with repo.db() as conn:
        conn.execute("UPDATE items SET first_seen_at = '2026-10-01T10:00:00' WHERE item_id = 'no-pub'")

    rows = repo.items_list(watch_id=watch.id, order="publish", limit=10)
    assert [row["item_id"] for row in rows] == ["new-pub", "old-pub", "no-pub"]


def test_feedback_roundtrip(fresh_db):
    repo.item_upsert_card(_card())
    repo.item_set_feedback("1001", "good", "已聊，卖家爽快")
    item = repo.item_get("1001")
    assert item["feedback"] == "good"
    assert item["feedback_note"] == "已聊，卖家爽快"


def test_overview_counts(fresh_db):
    watch = _watch()
    repo.item_upsert_card(_card())
    repo.score_upsert("1001", watch.id, ScoreResult(score=80, verdict="值得看"))
    stats = repo.overview_stats()
    assert stats["total_items"] == 1
    assert stats["active_watches"] == 1
    assert stats["by_verdict"]["值得看"] == 1


def test_scores_pending_llm_skips_success_and_keeps_errors(fresh_db):
    watch = _watch()
    for item_id, score in (("low", 40), ("empty", 80), ("ok", 90), ("err", 70)):
        repo.item_upsert_card(_card(item_id))
        repo.score_upsert(item_id, watch.id, ScoreResult(score=score, verdict="值得看"))
    repo.score_set_llm("ok", watch.id, {"ai_delta": -8, "summary": "漏液"})
    repo.score_set_llm("err", watch.id, {"error": "HTTP 400: thinking", "prompt_version": "x"})
    pending = repo.scores_pending_llm(watch.id, min_score=60, limit=8)
    assert [row["item_id"] for row in pending] == ["empty"]
    # 报错刚发生：冷却期内不重试，避免每个闲时循环反复烧 token
    with dbmod.db() as conn:
        conn.execute(
            "UPDATE scores SET llm_at = ? WHERE item_id = 'err'",
            ((datetime.now() - timedelta(minutes=repo.LLM_ERROR_RETRY_MINUTES + 1))
             .isoformat(timespec="seconds"),),
        )
    pending = repo.scores_pending_llm(watch.id, min_score=60, limit=8)
    assert [row["item_id"] for row in pending] == ["empty", "err"]
    # 默认 min_score=0：低分商品也排队，自动复核不再被 60 分门槛卡死
    assert [row["item_id"] for row in repo.scores_pending_llm(watch.id, limit=8)] == [
        "empty", "err", "low",
    ]


# --------------------------------------------------------------------------- 在售状态
def test_sold_items_are_hidden_from_library_and_market(fresh_db):
    watch = _watch()
    repo.item_upsert_card(_card("1001", 2400))
    repo.item_upsert_card(_card("1002", 2600))
    for item_id, price in (("1001", 2400), ("1002", 2600)):
        repo.snapshot_add(item_id, watch.id, price, 1)
        repo.score_upsert(item_id, watch.id, ScoreResult(score=70, verdict="值得看"))

    repo.item_mark_sold("1001", "已售出", source="auto")

    active = repo.items_list(watch_id=watch.id, limit=10)
    assert [row["item_id"] for row in active] == ["1002"]
    assert len(repo.items_list(watch_id=watch.id, limit=10, include_gone=True)) == 2
    assert repo.items_count(watch_id=watch.id, include_gone=False) == 1
    assert repo.items_count(watch_id=watch.id) == 2

    # 已售商品的成交价不能拉低在售行情
    assert [price for price, _ in repo.market_prices(watch.id)] == [2600.0]

    stats = repo.overview_stats()
    assert stats["active_items"] == 1 and stats["sold_items"] == 1
    assert stats["best"]["title"] == _card("1002").title


def test_reappearing_item_clears_auto_sold_but_keeps_manual(fresh_db):
    repo.item_upsert_card(_card("1001"))
    repo.item_mark_sold("1001", "已售出", source="auto")
    repo.item_upsert_card(_card("1001"))
    assert repo.item_get("1001")["sold_at"] is None

    repo.item_mark_sold("1001", "已售出", source="manual")
    repo.item_upsert_card(_card("1001"))
    item = repo.item_get("1001")
    assert item["sold_at"] and item["sold_source"] == "manual"

    # 人工恢复必须能清掉人工标记（自动复核遇到人工标记则不动）
    repo.item_mark_active("1001")
    assert repo.item_get("1001")["sold_at"] is None


def test_status_candidates_skip_checked_items(fresh_db):
    watch = _watch()
    repo.item_upsert_card(_card("1001"))
    repo.score_upsert("1001", watch.id, ScoreResult(score=88, verdict="强烈推荐"))

    rows = repo.items_status_candidates(watch_id=watch.id, ttl_hours=12)
    assert [row["item_id"] for row in rows] == ["1001"]

    repo.item_status_update("1001", status="在线")
    assert repo.items_status_candidates(watch_id=watch.id, ttl_hours=12) == []


def test_deal_feedback_hides_item_and_cancel_restores(fresh_db):
    """人工标「已成交」= 不在售：从商品库收起；取消标记后回到在售。"""
    watch = _watch()
    repo.item_upsert_card(_card("1001"))
    repo.score_upsert("1001", watch.id, ScoreResult(score=88, verdict="强烈推荐"))

    repo.item_set_feedback("1001", "deal")
    item = repo.item_get("1001")
    assert item["sold_at"]
    assert item["sold_reason"] == "已成交"
    assert item["sold_source"] == "feedback"
    assert repo.items_list(watch_id=watch.id) == []

    repo.item_set_feedback("1001", "")
    item = repo.item_get("1001")
    assert item["sold_at"] is None and item["feedback"] is None
    assert len(repo.items_list(watch_id=watch.id)) == 1


def test_clearing_deal_keeps_platform_sold_state(fresh_db):
    """平台已判定的已售/下架，不会因为取消成交标记而被恢复。"""
    repo.item_upsert_card(_card("1001"))
    repo.item_status_update("1001", gone_reason="已下架", status="已下架", source="auto")
    repo.item_set_feedback("1001", "deal")
    assert repo.item_get("1001")["sold_source"] == "auto"

    repo.item_set_feedback("1001", "")
    item = repo.item_get("1001")
    assert item["sold_at"] and item["sold_source"] == "auto"


def test_existing_deal_feedback_is_backfilled_on_init(fresh_db):
    """老库里手标成交、但没有 sold_at 的记录，启动时补成不在售。"""
    from hunter.db import init_db

    repo.item_upsert_card(_card("1001"))
    with repo.db() as conn:
        conn.execute(
            "UPDATE items SET feedback = 'deal', feedback_at = ? WHERE item_id = ?",
            ("2026-11-20T10:00:00", "1001"),
        )
    assert repo.item_get("1001")["sold_at"] is None

    init_db()
    item = repo.item_get("1001")
    assert item["sold_at"] == "2026-11-20T10:00:00"
    assert item["sold_reason"] == "已成交"
    assert item["sold_source"] == "feedback"


# --------------------------------------------------------------------------- 消息审计
def test_messages_audit_and_idempotency(fresh_db):
    first = repo.message_add(
        item_id="1001", text="你好，还在吗？", status="sent", account="default",
        seller_id="9001", seller_nick="小明", request_id="req-1", raw={"ok": True},
    )
    assert first

    # 同一个 request_id 只允许落一条
    assert repo.message_add(
        item_id="1001", text="你好，还在吗？", status="sent", account="default",
        seller_id="9001", request_id="req-1",
    ) is None

    rows = repo.messages_for_item("1001")
    assert len(rows) == 1
    assert rows[0]["raw"] == {"ok": True}
    assert repo.message_by_request("req-1")["text"] == "你好，还在吗？"
    assert repo.message_last_sent_at("default") == rows[0]["created_at"]

    # 不带 request_id 的（脚本/失败重试）可以有多条
    repo.message_add(item_id="1001", text="第二条", status="failed", account="default")
    assert len(repo.messages_for_item("1001")) == 2
    assert repo.messages_for_item("1001")[0]["text"] == "第二条"


def test_card_refresh_keeps_detail_images(fresh_db):
    from hunter.models import ItemDetail

    repo.item_upsert_card(ItemCard(item_id="1001", title="t", price=100, pic="https://img/a.jpg"))
    repo.item_apply_detail(ItemDetail(item_id="1001", images=[
        "https://img/a.jpg", "https://img/b.jpg", "https://img/c.jpg",
    ]))
    assert len(repo.item_get("1001")["pics_json"]) == 3

    # 列表卡只有一张封面，不能把详情里的另外两张覆盖掉
    repo.item_upsert_card(ItemCard(item_id="1001", title="t", price=100, pic="https://img/a.jpg"))
    assert len(repo.item_get("1001")["pics_json"]) == 3


def test_followups_roundtrip(fresh_db):
    repo.followup_add("1001", 1, "seller", "无拆修，电池 92%")
    repo.followup_add("1001", 1, "ai", "回复可信，但没答屏幕", {"verdict": "watch"})
    repo.followup_add("1001", 2, "seller", "别的关注下的回复")

    rows = repo.followups_for_item("1001", 1)
    assert [row["role"] for row in rows] == ["seller", "ai"]
    assert rows[1]["payload"]["verdict"] == "watch"
    assert len(repo.followups_for_item("1001")) == 3


def test_backfill_marks_legacy_sold_status_once(fresh_db):
    repo.item_upsert_card(_card("1001"))
    with repo.db() as conn:
        conn.execute(
            "UPDATE items SET status = '卖掉了', status_checked_at = '2026-11-25T10:00:00', "
            "sold_at = NULL WHERE item_id = '1001'"
        )
        conn.execute("DELETE FROM settings WHERE key = 'sold_status_backfill_v1'")
        assert dbmod._backfill_sold_status(conn) == 1

    item = repo.item_get("1001")
    assert item["sold_at"] == "2026-11-25T10:00:00"
    assert item["sold_reason"] == "已售出" and item["sold_source"] == "auto"
    assert repo.items_list(min_score=0) == []

    # 只补一次：用户手动恢复在售后，重启不能又标回已售
    with repo.db() as conn:
        conn.execute(
            "UPDATE items SET sold_at = NULL, sold_reason = NULL, sold_source = NULL "
            "WHERE item_id = '1001'"
        )
        assert dbmod._backfill_sold_status(conn) == 0
    assert repo.item_get("1001")["sold_at"] is None


def test_watch_items_clear_keeps_shared_items(fresh_db):
    w1 = _watch("a")
    w2 = _watch("b")
    repo.item_upsert_card(_card("only-a", 2400))
    repo.item_upsert_card(_card("shared", 2500))
    repo.score_upsert("only-a", w1.id, ScoreResult(score=80, verdict="值得看"))
    repo.score_upsert("shared", w1.id, ScoreResult(score=70, verdict="观望"))
    repo.score_upsert("shared", w2.id, ScoreResult(score=90, verdict="强烈推荐"))
    repo.snapshot_add("only-a", w1.id, 2400, 1)
    repo.snapshot_add("shared", w1.id, 2500, 1)
    repo.snapshot_add("shared", w2.id, 2500, 1)

    assert repo.watch_items_summary(w1.id) == {"items": 2, "exclusive": 1, "shared": 1}

    result = repo.watch_items_delete(w1.id)
    assert result["deleted_items"] == 1
    assert result["kept_shared"] == 1
    assert result["deleted_links"] >= 3

    assert repo.item_get("only-a") is None
    assert repo.item_get("shared") is not None
    assert repo.score_get("shared", w1.id) is None
    assert repo.score_get("shared", w2.id)["score"] == 90
    assert repo.watch_items_summary(w1.id)["items"] == 0

    with repo.db() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM snapshots WHERE watch_id = ?", (w1.id,)
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM snapshots WHERE watch_id = ?", (w2.id,)
        ).fetchone()[0] == 1


def test_watch_delete_clears_items_and_keeps_shared(fresh_db):
    w1 = _watch("a")
    w2 = _watch("b")
    repo.item_upsert_card(_card("only-a", 2400))
    repo.item_upsert_card(_card("shared", 2500))
    repo.score_upsert("only-a", w1.id, ScoreResult(score=80, verdict="值得看"))
    repo.score_upsert("shared", w1.id, ScoreResult(score=70, verdict="观望"))
    repo.score_upsert("shared", w2.id, ScoreResult(score=90, verdict="强烈推荐"))
    repo.snapshot_add("only-a", w1.id, 2400, 1)
    repo.snapshot_add("shared", w1.id, 2500, 1)
    repo.snapshot_add("shared", w2.id, 2500, 1)

    result = repo.watch_delete(w1.id)
    assert result["deleted"] == 1
    assert result["deleted_items"] == 1
    assert result["kept_shared"] == 1
    assert result["deleted_links"] >= 3
    assert repo.watch_get(w1.id) is None
    assert repo.item_get("only-a") is None
    assert repo.item_get("shared") is not None
    assert repo.score_get("shared", w1.id) is None
    assert repo.score_get("shared", w2.id)["score"] == 90
    with repo.db() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM snapshots WHERE watch_id = ?", (w1.id,)
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM snapshots WHERE watch_id = ?", (w2.id,)
        ).fetchone()[0] == 1


def test_watch_items_clear_handles_empty_watch(fresh_db):
    watch = _watch()
    assert repo.watch_items_summary(watch.id) == {"items": 0, "exclusive": 0, "shared": 0}
    assert repo.watch_items_delete(watch.id)["deleted_items"] == 0


def test_watch_items_prune_unmatched_keeps_global_and_shared(fresh_db):
    w1 = _watch("a")
    w2 = _watch("b")
    titles = {
        "old": "vivo X200 Pro 16+512 国行",
        "keep": "vivo X200 Pro 12+256 国行",
        "shared": "vivo X200 Pro 16+512 国行",
    }
    for item_id, title in titles.items():
        repo.item_upsert_card(_card(item_id, 2400, title))
        repo.snapshot_add(item_id, w1.id, 2400, 1)
        repo.score_upsert(item_id, w1.id, ScoreResult(score=80, verdict="值得看"))
    repo.score_upsert("shared", w2.id, ScoreResult(score=90, verdict="强烈推荐"))

    result = repo.watch_items_prune_unmatched(w1.id, "12+256 国行")
    assert result == {
        "removed": 2, "removed_links": 4, "deleted_items": 1, "kept_shared": 1,
    }

    # 本关注里不匹配的关联被移除；匹配的保留
    assert repo.score_get("old", w1.id) is None
    assert repo.score_get("shared", w1.id) is None
    assert repo.score_get("keep", w1.id)["score"] == 80
    # 共享商品在其他关注下不受影响；独占旧商品从 items 删除
    assert repo.score_get("shared", w2.id)["score"] == 90
    assert repo.item_get("old") is None
    assert repo.item_get("shared") is not None
    assert repo.watch_items_summary(w1.id) == {"items": 1, "exclusive": 1, "shared": 0}


def test_watch_items_prune_unmatched_noop_without_attributes(fresh_db):
    watch = _watch()
    repo.item_upsert_card(_card("1001"))
    repo.score_upsert("1001", watch.id, ScoreResult(score=80, verdict="值得看"))

    assert repo.watch_items_prune_unmatched(watch.id, "") == {
        "removed": 0, "removed_links": 0, "deleted_items": 0, "kept_shared": 0,
    }
    assert repo.score_get("1001", watch.id)["score"] == 80


# --------------------------------------------------------------------------- 风控退避 / 复核预算
def test_account_risk_backoff_follows_sequence_and_clears(fresh_db):
    repo.account_ensure("default")
    assert repo.account_risk_bump("default", base_sec=900) == (900, 1)
    assert repo.account_risk_bump("default", base_sec=900) == (3600, 2)
    assert repo.account_risk_bump("default", base_sec=900) == (14400, 3)
    assert repo.account_risk_bump("default", base_sec=900) == (43200, 4)
    assert repo.account_risk_bump("default", base_sec=900) == (43200, 5)

    assert repo.account_cooldown_remaining("default") > 800
    assert repo.account_get_by_name("default")["status"] == "risk"

    repo.account_risk_clear("default")
    account = repo.account_get_by_name("default")
    assert account["risk_strikes"] == 0 and account["cooldown_until"] is None
    assert repo.account_cooldown_remaining("default") == 0


def test_watches_postpone_account_pushes_due_watches(fresh_db):
    watch = _watch()
    repo.account_ensure("default")
    assert repo.watches_postpone_account("default", 900) >= 1
    updated = repo.watch_get(watch.id)
    assert datetime.fromisoformat(updated.next_run_at) > datetime.now() + timedelta(seconds=800)
    assert repo.watches_postpone_account("default", 0) == 0


def test_restore_runtime_cooldowns_skips_expired(fresh_db):
    repo.account_ensure("default")
    repo.account_risk_bump("default", base_sec=900)
    restored = []
    assert repo.restore_runtime_cooldowns(lambda name, sec: restored.append((name, sec))) == 1
    assert restored[0][0] == "default" and restored[0][1] > 800

    with repo.db() as conn:
        conn.execute(
            "UPDATE accounts SET cooldown_until = ? WHERE name = ?",
            ((datetime.now() - timedelta(seconds=5)).isoformat(timespec="seconds"), "default"),
        )
    restored.clear()
    assert repo.restore_runtime_cooldowns(lambda name, sec: restored.append((name, sec))) == 0
    assert restored == []


def test_recheck_usage_is_summed_per_day(fresh_db):
    repo.recheck_add("default", 10)
    repo.recheck_add("default", 5)
    repo.recheck_add("other", 3)
    assert repo.recheck_used_today() == 18
    assert repo.recheck_used_today("default") == 15
    assert repo.recheck_used_today("nobody") == 0


# --------------------------------------------------------------------------- AI 复核数据层
def _score(item_id, watch_id, score=80, verdict="值得看"):
    repo.score_upsert(item_id, watch_id, ScoreResult(score=score, verdict=verdict))


def _llm(item_id, watch_id, *, ai_delta=4, confidence=0.8, **extra):
    payload = {"ai_delta": ai_delta, "confidence": confidence, "prompt_version": "hunter-adj-8"}
    payload.update(extra)
    repo.score_set_llm(item_id, watch_id, payload)


def test_market_competitors_only_same_bucket(fresh_db):
    watch = _watch()
    for item_id, price, spec in (("a", 2000, "16+512"), ("b", 1500, "16+256"),
                                 ("c", 2200, "16+512"), ("self", 2100, "16+512")):
        repo.item_upsert_card(_card(item_id, price))
        repo.item_set_spec(item_id, spec)
        repo.snapshot_add(item_id, watch.id, price, 1)
    repo.item_mark_sold("c", "已售出", source="manual")

    rows = repo.market_competitors(watch.id, spec_key="16+512", exclude_item_id="self", limit=6)
    assert [row["item_id"] for row in rows] == ["a"]


def test_market_competitors_respects_days(fresh_db):
    watch = _watch()
    repo.item_upsert_card(_card("old", 1800))
    repo.item_set_spec("old", "16+512")
    repo.snapshot_add("old", watch.id, 1800, 1)
    with repo.db() as conn:
        conn.execute("UPDATE snapshots SET seen_at = '2020-01-01T00:00:00' WHERE item_id = 'old'")
    assert repo.market_competitors(watch.id, spec_key="16+512") == []


def test_market_competitors_even_spread(fresh_db):
    watch = _watch()
    for index in range(20):
        item_id = f"c{index:02d}"
        price = 1000 + index * 100
        repo.item_upsert_card(_card(item_id, price))
        repo.item_set_spec(item_id, "16+512")
        repo.snapshot_add(item_id, watch.id, price, 1)
    rows = repo.market_competitors(watch.id, spec_key="16+512", limit=6)
    prices = [row["price"] for row in rows]
    assert len(prices) == 6
    assert prices[0] == 1000 and prices[-1] == 2900


def test_price_track_compresses_drops(fresh_db):
    repo.item_upsert_card(_card("1001", 2200))
    with repo.db() as conn:
        for price, seen in ((2600, "2026-11-01T10:00:00"), (2400, "2026-11-10T10:00:00"),
                            (2200, "2026-11-20T10:00:00")):
            conn.execute(
                "INSERT INTO snapshots(item_id, watch_id, price, want_cnt, seen_at) VALUES (?,?,?,?,?)",
                ("1001", 1, price, 3, seen),
            )
    track = repo.price_track("1001")
    assert track["samples"] == 3
    assert track["first_price"] == 2600 and track["current_price"] == 2200
    assert track["min_price"] == 2200 and track["max_price"] == 2600
    assert track["drop_count"] == 2 and track["rise_count"] == 0
    assert track["points"][0]["price"] == 2600


def test_price_track_empty(fresh_db):
    repo.item_upsert_card(_card("1001", 2200))
    assert repo.price_track("1001")["samples"] == 0


def test_price_change_marks_llm_stale_and_same_price_keeps_fresh(fresh_db):
    watch = _watch()
    repo.item_upsert_card(_card("1001", 2400))
    _score("1001", watch.id)
    _llm("1001", watch.id)
    assert repo.score_get("1001", watch.id)["llm_stale"] is False

    # 价格没变、只有想要人数变了：不能作废
    repo.item_upsert_card(ItemCard(item_id="1001", title="vivo X200 Pro 16+512", price=2400,
                                   seller_id="s1", seller_nick="小明", area="江苏", want_cnt=99))
    assert repo.score_get("1001", watch.id)["llm_stale"] is False

    repo.item_upsert_card(_card("1001", 2300))
    assert repo.score_get("1001", watch.id)["llm_stale"] is True


def test_detail_change_marks_stale_but_heat_does_not(fresh_db):
    from hunter.models import ItemDetail

    watch = _watch()
    repo.item_upsert_card(_card("1001"))
    detail = ItemDetail(item_id="1001", title="vivo X200 Pro 16+512", price=2400,
                        desc="无拆修，屏幕完好", labels={"成色": "几乎全新"})
    repo.item_apply_detail(detail)
    _score("1001", watch.id)
    _llm("1001", watch.id)

    # 同样的详情 + 热度变化：不作废
    repo.item_apply_detail(ItemDetail(item_id="1001", title="vivo X200 Pro 16+512", price=2400,
                                      desc="无拆修，屏幕完好", labels={"成色": "几乎全新"},
                                      want_cnt=50, browse_cnt=900, collect_cnt=20))
    assert repo.score_get("1001", watch.id)["llm_stale"] is False

    repo.item_apply_detail(ItemDetail(item_id="1001", title="vivo X200 Pro 16+512", price=2400,
                                      desc="无拆修，屏幕完好，但换过电池", labels={"成色": "几乎全新"}))
    assert repo.score_get("1001", watch.id)["llm_stale"] is True


def test_seller_credit_change_marks_stale(fresh_db):
    from hunter.models import SellerInfo

    watch = _watch()
    repo.item_upsert_card(_card("1001"))
    _score("1001", watch.id)
    _llm("1001", watch.id)
    base = dict(seller_id="s1", nick="小明", credit_level=5, credit_text="信用极好",
                item_count=10, reply_ratio=80, good_ratio=98)
    repo.seller_upsert(SellerInfo(**base))
    assert repo.score_get("1001", watch.id)["llm_stale"] is False

    repo.seller_upsert(SellerInfo(**{**base, "item_count": 12}))
    assert repo.score_get("1001", watch.id)["llm_stale"] is False

    repo.seller_upsert(SellerInfo(**{**base, "credit_text": "信用较差"}))
    assert repo.score_get("1001", watch.id)["llm_stale"] is True


def test_seller_upsert_keeps_profile_json(fresh_db):
    from hunter.models import SellerInfo

    repo.seller_upsert(SellerInfo(
        seller_id="s1", nick="小明", credit_text="信用极好",
        listings=[{"title": "vivo", "price": 2200, "status": "在售"}],
        profile_summary="抽样在售 1 / 已售 0",
    ))
    repo.seller_upsert(SellerInfo(seller_id="s1", nick="小明改名", credit_text="信用极好"))
    cached = repo.seller_get("s1")
    assert cached["nick"] == "小明改名"
    assert "vivo" in (cached.get("profile_json") or "")
    assert cached["profile"]["summary"].startswith("抽样")


def test_watch_criteria_change_marks_stale(fresh_db):
    watch = _watch()
    repo.item_upsert_card(_card("1001"))
    _score("1001", watch.id)
    _llm("1001", watch.id)
    assert repo.score_get("1001", watch.id)["llm_stale"] is False
    repo.watch_update(watch.id, {"ai_criteria": "必须国行无锁"})
    assert repo.score_get("1001", watch.id)["llm_stale"] is True


def test_score_set_llm_clears_stale_and_error_keeps_previous(fresh_db):
    watch = _watch()
    repo.item_upsert_card(_card("1001"))
    _score("1001", watch.id)
    _llm("1001", watch.id, ai_delta=8, confidence=0.9)
    repo.llm_mark_stale("1001")
    assert repo.score_get("1001", watch.id)["llm_stale"] is True

    _llm("1001", watch.id, ai_delta=6, confidence=0.7)
    row = repo.score_get("1001", watch.id)
    assert row["llm_stale"] is False and row["llm_ai_score"] == 6

    # 失败不该把上一份加减分清掉
    repo.score_set_llm("1001", watch.id, {"error": "HTTP 500"})
    row = repo.score_get("1001", watch.id)
    assert row["llm_ai_score"] == 6 and row["llm"]["error"] == "HTTP 500"


def test_score_upsert_persists_market_and_shift_marks_stale(fresh_db):
    watch = _watch()
    repo.item_upsert_card(_card("1001"))
    repo.score_upsert("1001", watch.id, ScoreResult(
        score=80, verdict="值得看",
        market=MarketStats(count=5, median=2600, p25=2400, p75=2800, minimum=2200,
                           maximum=3000, basis="同规格 512G · 5 个样本"),
    ))
    _llm("1001", watch.id)
    row = repo.score_get("1001", watch.id)
    assert row["market_p75"] == 2800 and row["market_basis"].startswith("同规格")

    # 小幅波动不作废
    repo.score_upsert("1001", watch.id, ScoreResult(
        score=80, verdict="值得看", market=MarketStats(count=5, median=2620, p25=2400, p75=2800)))
    assert repo.score_get("1001", watch.id)["llm_stale"] is False

    # 基准明显漂移 → 旧结论过期
    repo.score_upsert("1001", watch.id, ScoreResult(
        score=80, verdict="值得看", market=MarketStats(count=6, median=3000, p25=2400, p75=3200)))
    assert repo.score_get("1001", watch.id)["llm_stale"] is True


def test_items_list_hides_mismatch_and_filters_ai(fresh_db):
    watch = _watch()
    repo.item_upsert_card(_card("ok", 2000))
    repo.score_upsert("ok", watch.id, ScoreResult(score=80, verdict="值得看", match_state="ok"))
    _llm("ok", watch.id, ai_delta=4)

    repo.item_upsert_card(_card("absent", 2000))
    repo.score_upsert("absent", watch.id, ScoreResult(score=70, verdict="值得看", match_state="absent"))

    repo.item_upsert_card(_card("plain", 2000))
    repo.score_upsert("plain", watch.id, ScoreResult(score=90, verdict="强烈推荐", match_state="ok"))

    repo.item_upsert_card(_card("conflict", 2000))
    repo.score_upsert("conflict", watch.id, ScoreResult(score=40, verdict="放弃", match_state="conflict"))

    repo.item_upsert_card(_card("miss", 2000))
    repo.score_upsert("miss", watch.id, ScoreResult(score=30, verdict="放弃", match_state="miss"))

    rows = repo.items_list(watch_id=watch.id, order="score", limit=10)
    assert [row["item_id"] for row in rows] == ["plain", "ok", "absent"]

    assert [row["item_id"] for row in repo.items_list(watch_id=watch.id, ai="none")] == ["plain", "absent"]
    assert [row["item_id"] for row in repo.items_list(watch_id=watch.id, ai="done")] == ["ok"]
    assert repo.items_count(watch.id, ai="done") == 1

    repo.llm_mark_stale("ok")
    assert [row["item_id"] for row in repo.items_list(watch_id=watch.id, ai="stale")] == ["ok"]


def test_pending_llm_all_skips_disabled_watch_and_use_llm_off(fresh_db):
    auto = _watch("auto")
    paused = repo.watch_create(Watch(name="paused", keyword="vivo x200 pro", interval_sec=300))
    silent = repo.watch_create(Watch(name="silent", keyword="vivo x200 pro", interval_sec=300,
                                     use_llm=False))
    repo.watch_update(paused.id, {"enabled": False})
    for watch, item_id, score in (
        (auto, "keep", 90),
        (paused, "off", 95),
        (silent, "nollm", 88),
    ):
        repo.item_upsert_card(_card(item_id))
        repo.score_upsert(item_id, watch.id, ScoreResult(score=score, verdict="值得看"))
    pending = repo.scores_pending_llm_all(min_score=60, limit=8)
    assert [row["item_id"] for row in pending] == ["keep"]
    assert repo.scores_pending_llm_all(min_score=60, limit=8, watch_ids=[]) == []
    assert [row["item_id"] for row in repo.scores_pending_llm_all(
        min_score=60, limit=8, watch_ids=[paused.id, silent.id],
    )] == []
    assert [row["item_id"] for row in repo.scores_pending_llm_all(
        min_score=60, limit=8, watch_ids=[auto.id],
    )] == ["keep"]


def test_pending_llm_skips_stale_rows(fresh_db):
    watch = _watch()
    repo.item_upsert_card(_card("1001"))
    _score("1001", watch.id, score=80)
    _llm("1001", watch.id, ai_delta=4)
    assert repo.scores_pending_llm(watch.id, min_score=60) == []

    # 结论过期不自动重跑，留给用户手动复核
    repo.llm_mark_stale("1001")
    assert repo.scores_pending_llm(watch.id, min_score=60) == []
    assert repo.scores_pending_llm_all(min_score=60, watch_ids=[watch.id]) == []


def test_migration_backfills_retail_price_from_basis(fresh_db):
    """旧结论把价格只写在口径文字里：迁移后商品库能直接显示一手价。"""
    from hunter.db import init_db

    watch = _watch()
    repo.item_upsert_card(_card("1001", price=55.0, title="狼蛛 S99 键盘"))
    repo.score_upsert("1001", watch.id, ScoreResult(score=79, verdict="值得看"))
    repo.score_set_llm("1001", watch.id, {
        "verdict": "buy", "confidence": 0.8, "ai_score": 79, "ai_delta": 4,
        "product_model": "狼蛛 S99 三模硅胶键盘",
        "product_model_confidence": 0.95, "product_year": 2024,
        "retail_price": None,
        "retail_price_basis": "主流电商价（日常售价约199元）",
        "retail_confidence": 0.7,
        "prompt_version": "hunter-adj-5",
    })
    with repo.db() as conn:
        # fresh_db 已经跑过一次初始化；删掉标记，模拟升级到本版本后的首次启动
        conn.execute("DELETE FROM settings WHERE key = 'retail_backfill_v1'")
    init_db()

    row = repo.score_get("1001", watch.id)
    assert row["llm"]["retail_price"] == 199
    assert row["llm"]["retail_price_source"] == "basis"
    assert row["llm"]["retail_discount_pct"] == 72.4
    assert row["llm"]["retail_bonus"] == 6
    assert row["llm_ai_score"] == 85


def test_legacy_search_provider_switches_to_deepseek(fresh_db, monkeypatch):
    """旧库默认博查但没配搜索 Key：升级后自动切到 DeepSeek 官方搜索。"""
    from hunter.db import init_db

    monkeypatch.delenv("HUNTER_SEARCH_API_KEY", raising=False)

    repo.settings_set({"search_provider": "bocha", "search_api_key": ""})
    with repo.db() as conn:
        conn.execute("DELETE FROM settings WHERE key = 'search_provider_migrated_v1'")
    init_db()
    assert repo.settings_all()["search_provider"] == "deepseek"

    repo.settings_set({"search_provider": "bocha", "search_api_key": "bocha-key"})
    with repo.db() as conn:
        conn.execute("DELETE FROM settings WHERE key = 'search_provider_migrated_v1'")
    init_db()
    assert repo.settings_all()["search_provider"] == "bocha"

    repo.settings_set({"search_provider": "bocha", "search_api_key": ""})
    with repo.db() as conn:
        conn.execute("DELETE FROM settings WHERE key = 'search_provider_migrated_v1'")
    monkeypatch.setenv("HUNTER_SEARCH_API_KEY", "env-key")
    init_db()
    assert repo.settings_all()["search_provider"] == "bocha"


def test_migration_backfills_llm_columns_and_expires_old_prompt(fresh_db):
    import json

    from hunter.db import init_db

    with repo.db() as conn:
        conn.execute(
            """INSERT INTO scores(item_id, watch_id, score, verdict, llm_json, scored_at)
               VALUES (?,?,?,?,?,?)""",
            ("legacy", 1, 77, "值得看",
             json.dumps({"verdict": "buy", "confidence": 0.9, "prompt_version": "hunter-adj-0"}),
             "2026-11-01T10:00:00"),
        )
        # 模拟从旧 prompt 版本升级：只有版本变化的那一次才作废旧结论
        conn.execute(
            "INSERT OR REPLACE INTO settings(key, value) VALUES ('llm_prompt_version', 'hunter-adj-0')"
        )
    init_db()
    row = repo.score_get("legacy", 1)
    assert row["llm_verdict"] == "buy" and row["llm_confidence"] == 0.9
    assert row["llm_stale"] is True
