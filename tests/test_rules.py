"""打分规则测试：好货要高分、硬伤要劝退、贵货不能装便宜。"""
from datetime import datetime, timedelta

from hunter.models import MarketStats, SellerInfo
from hunter.scoring.rules import (
    BASE_SCORE, BREAKDOWN_ORDER, condition_grade, exclude_tokens, match_attributes,
    score_item, search_text, seller_trust, title_hits_keyword,
)


def _market(median=2600.0, count=8):
    return MarketStats(count=count, median=median, p25=2400, p75=2800,
                       minimum=2100, maximum=3200, basis=f"同规格 16+512 · {count} 个样本")


def _seller(**kwargs):
    base = dict(
        seller_id="1", nick="个人玩家", credit_level=6, credit_text="卖家信用极好",
        reg_days=2000, item_count=6, reply_ratio=92, zhima=True, real_name=True,
    )
    base.update(kwargs)
    return SellerInfo(**base)


def test_cheap_almost_new_good_seller_scores_high():
    result = score_item(
        title="vivo X200 Pro 16+512 几乎全新",
        price=2100,
        market=_market(),
        labels={"成色": "几乎全新", "拆修和功能": "无任何维修", "版本": "大陆国行"},
        desc="全套箱说全，电池健康 98%，无拆修",
        seller=_seller(),
        publish_at=None,
        want_cnt=2,
        transport_fee=0,
        keyword="vivo x200 pro",
        spec="16+512",
    )
    assert result.score >= 75, result
    assert result.verdict in {"强烈推荐", "值得看"}
    assert "比同规格 16+512 下四分位低" in " ".join(result.reasons)
    assert result.discount_pct and result.discount_pct > 10


def test_water_damage_is_hard_skip():
    result = score_item(
        title="vivo X200 Pro 进水过",
        price=1200,
        market=_market(),
        labels={"成色": "9成新"},
        desc="之前进过水，现在正常使用",
        seller=_seller(),
        keyword="vivo x200 pro",
    )
    assert "进水" in result.flags
    assert result.verdict == "放弃"


def test_dead_device_is_hard_skip():
    # 「开不了机」是坏机器，和「暗病」这种自述瑕疵不该同档
    result = score_item(
        title="vivo X200 Pro 16+512 无法开机",
        price=900,
        market=_market(),
        labels={"成色": "9成新"},
        desc="屏幕完好，就是开不了机，便宜出",
        seller=_seller(),
        keyword="vivo x200 pro",
    )
    assert "无法开机" in result.flags
    assert result.verdict == "放弃"
    assert result.score <= 35


def test_locked_overseas_model_is_hard_skip():
    result = score_item(
        title="出一台苹果17pro 256G 美版超雪内置卡贴",
        price=4880,
        market=_market(median=6800),
        labels={"成色": "几乎全新", "版本": "海外有锁"},
        desc="全原装，插卡即用，顺丰包邮",
        seller=_seller(),
        keyword="iphone 17 pro",
    )
    assert "有锁/卡贴机" in result.flags
    assert result.verdict == "放弃"
    assert result.score <= 60


def test_accessory_listing_is_hard_skip():
    result = score_item(
        title="全新 vivo X300 Pro 摄影师套装 原装包装",
        price=1100,
        market=_market(median=4100),
        labels={},
        desc="原装包装盒，不含手机",
        seller=_seller(),
        keyword="vivo x300 pro",
    )
    assert "疑似配件/非整机" in result.flags
    assert result.verdict == "放弃"
    assert result.score <= 35


def test_overpriced_scores_low():
    result = score_item(
        title="vivo X200 Pro 16+512",
        price=3400,
        market=_market(),
        labels={"成色": "几乎全新"},
        desc="",
        seller=_seller(),
        keyword="vivo x200 pro",
    )
    assert result.score < 60
    assert "高" in " ".join(result.reasons)


def test_merchant_signals_penalized():
    result = score_item(
        title="vivo X200 Pro 全新未拆封 批量出",
        price=2300,
        market=_market(),
        labels={"成色": "全新未拆封"},
        desc="工作室批量，长期收售",
        seller=_seller(item_count=200),
        keyword="vivo x200 pro",
    )
    assert "疑似商家" in result.flags
    trust, _ = seller_trust(_seller(item_count=200))
    assert trust < 0.6


def test_condition_grade_unknown_is_neutral():
    grade, name = condition_grade({}, "只有一句描述")
    assert grade == 0.55
    assert name == "未标注成色"


def _published(hours: float) -> str:
    return (datetime.now() - timedelta(hours=hours)).isoformat(timespec="seconds")


def test_freshness_curve_bonus_to_capped_penalty():
    cases = [
        (0.5, 0), (20, 0), (60, 0),
        (120, -10), (240, -25), (400, -33), (600, -38), (1000, -42),
    ]
    results = []
    for hours, expected in cases:
        result = score_item(
            title="vivo X200 Pro 16+512", price=2400, market=_market(),
            labels={"成色": "几乎全新"}, seller=_seller(),
            keyword="16+512", publish_at=_published(hours),
        )
        assert result.breakdown["新鲜度"] == expected
        results.append(result)

    assert results[0].breakdown["新鲜度"] == 0
    assert results[-1].score <= results[0].score - 30
    assert results[-1].score < 50              # 挂了 40 天，进不了推荐位
    assert "挂了 30 天以上" in results[-1].flags
    assert "老库存" in " ".join(results[-1].reasons)

    extreme = score_item(
        title="vivo X200 Pro 16+512", price=2400, market=_market(),
        labels={"成色": "几乎全新"}, seller=_seller(),
        keyword="16+512", publish_at=_published(24 * 100),
    )
    assert extreme.breakdown["新鲜度"] == -45   # 最多扣到 -45，不再无限扣
    assert extreme.score <= 45
    assert "挂了 90 天以上" in extreme.flags

    mid = score_item(
        title="vivo X200 Pro 16+512", price=2400, market=_market(),
        labels={"成色": "几乎全新"}, seller=_seller(),
        keyword="16+512", publish_at=_published(24 * 10),
    )
    assert "热度窗口基本过去" in " ".join(mid.reasons)


def test_old_listings_keep_resolution_but_never_recommend():
    def stuck(price):
        return score_item(
            title="vivo X200 Pro 16+512", price=price, market=_market(),
            labels={"成色": "几乎全新"}, seller=_seller(),
            keyword="16+512", publish_at=_published(24 * 100),
        )

    great = stuck(1800)      # 比 p25 低 25%，放以前也会被新鲜度压到 0
    pricey = stuck(2600)     # 比 p25 高 8%，以前是 0 分

    assert 0 < pricey.score < great.score == 45
    assert great.verdict == "放弃" and pricey.verdict == "放弃"
    assert "封顶 45" in " ".join(great.reasons)
    assert "封顶" in great.breakdown


def test_fresh_listing_gets_no_bonus():
    result = score_item(
        title="vivo X200 Pro 16+512 几乎全新",
        price=2100,
        market=_market(),
        labels={"成色": "几乎全新", "拆修和功能": "无任何维修", "版本": "大陆国行"},
        desc="全套箱说全，电池健康 98%，无拆修",
        seller=_seller(),
        publish_at=_published(0.5),
        want_cnt=2,
        transport_fee=0,
        keyword="vivo x200 pro",
        spec="16+512",
    )
    assert result.breakdown.get("新鲜度", 0) == 0
    stale = score_item(
        title="vivo X200 Pro 16+512 几乎全新",
        price=2100,
        market=_market(),
        labels={"成色": "几乎全新", "拆修和功能": "无任何维修", "版本": "大陆国行"},
        desc="全套箱说全，电池健康 98%，无拆修",
        seller=_seller(),
        publish_at=_published(24 * 10),
        want_cnt=2,
        transport_fee=0,
        keyword="vivo x200 pro",
        spec="16+512",
    )
    assert stale.breakdown["新鲜度"] < 0
    assert stale.score < result.score


def test_title_mismatch_penalized():
    matched = score_item(
        title="vivo X200 Pro 12+256", price=2400, market=_market(),
        labels={"成色": "几乎全新"}, seller=_seller(), keyword="vivo x200 pro",
    )
    mismatched = score_item(
        title="小米 15 Ultra 12+256", price=2400, market=_market(),
        labels={"成色": "几乎全新"}, seller=_seller(), keyword="vivo x200 pro",
    )
    assert mismatched.score < matched.score
    assert mismatched.score <= matched.score - 30
    assert mismatched.match_state == "miss"
    assert "属性全未命中" in " ".join(mismatched.flags)
    assert mismatched.breakdown["匹配"] == -30

    # 一项都没命中仍评分（方便排查），但不进商品库；价格信号保留
    cheap_wrong = score_item(
        title="小米 15 Ultra 12+256", price=1800, market=_market(),
        labels={"成色": "几乎全新"}, seller=_seller(), keyword="vivo x200 pro",
    )
    assert cheap_wrong.breakdown["价格"] > 0
    assert cheap_wrong.match_state == "miss"
    assert cheap_wrong.score <= 45


def test_attribute_penalty_separates_absent_from_wrong():
    # 4 个属性里缺 1 个：只是没写，轻扣 -8
    four = score_item(
        title="vivo X200 Pro 16+512", desc="国行，无拆修，个人自用",
        price=2400, market=_market(),
        labels={"成色": "几乎全新"}, seller=_seller(),
        keyword="16+512 国行 无拆修 2K",
    )
    assert four.breakdown["匹配"] == -8
    assert four.match_state == "absent"
    assert "属性未写：2k" in four.flags

    # 只给了这一个属性、还完全没写：一项都没命中，不进商品库
    one = score_item(
        title="vivo X200 Pro 16+512", desc="国行，无拆修，个人自用",
        price=2400, market=_market(),
        labels={"成色": "几乎全新"}, seller=_seller(), keyword="2K",
    )
    assert one.breakdown["匹配"] == -30
    assert one.match_state == "miss"
    assert one.score <= 45

    # 标签值也算命中
    labels_hit = score_item(
        title="vivo X200 Pro", desc="", price=2400, market=_market(),
        labels={"成色": "几乎全新", "版本": "大陆国行"}, seller=_seller(),
        keyword="大陆国行",
    )
    assert "匹配" not in labels_hit.breakdown

    # 没填属性：不扣分、不打标
    empty = score_item(
        title="vivo X200 Pro", desc="", price=2400, market=_market(),
        labels={"成色": "几乎全新"}, seller=_seller(), keyword="",
    )
    assert "匹配" not in empty.breakdown


def test_attribute_wording_variants_count_as_hit():
    # 英寸 / 空格 / 同档尺寸 / 2.5K 都是同一台机器，不该扣分
    variants = [
        ("闪蛇 16 英寸 144Hz 2K 便携屏", "144hz 2k 16寸"),
        ("ARZOPA 16.1英寸144Hz便携显示器 2K", "144hz 2k 16寸"),
        ("16寸2.5K 144Hz高刷便携屏", "144hz 2k 16寸"),
        ("vivo X200 Pro 16G+512G 国行", "16+512 国行"),
        ("iPhone 15 Pro 256G 国行", "iphone15pro"),
        ("机械键盘 三模 gasket 客制化", "机械键盘三模Gasket"),
    ]
    for title, keyword in variants:
        result = score_item(
            title=title, price=2400, market=_market(),
            labels={"成色": "几乎全新"}, seller=_seller(), keyword=keyword,
        )
        assert "匹配" not in result.breakdown, (title, result.breakdown)


def test_spec_conflict_is_hard_and_kills_price_bonus():
    # 1K/60Hz 不是 2K/144Hz：价格不能拿去和 2K 的行情比，也不该进推荐位
    result = score_item(
        title="16寸1K 60hz便携屏，京东方BOE", price=240.0,
        market=_market(median=398.0, count=24),
        labels={"成色": "几乎全新"}, seller=_seller(), keyword="144hz 2k 16寸",
    )
    assert result.breakdown["价格"] == 0
    assert result.breakdown["匹配"] == -30
    assert result.match_state == "conflict"
    assert "规格冲突" in " ".join(result.flags)
    assert result.score <= 45
    assert result.verdict == "放弃"
    assert result.discount_pct is None
    assert "不与行情比价" in " ".join(result.reasons)


def test_label_range_does_not_fake_match():
    # 平台标签「14.1-16英寸」是区间桶，不能让「没写尺寸」的机器算命中 16 寸
    match = match_attributes(
        "便携显示器 2K 144Hz", "16寸", labels={"屏幕尺寸": "14.1-16英寸"},
    )
    assert match.states["16寸"] == "absent"
    assert not match.ok

    result = score_item(
        title="便携显示器 2K 144Hz 14寸", price=2400, market=_market(),
        labels={"成色": "几乎全新", "屏幕尺寸": "14.1-16英寸"},
        seller=_seller(), keyword="144hz 2k 16寸",
    )
    assert result.breakdown["匹配"] < 0
    assert "规格冲突" in " ".join(result.flags)


def test_search_text_combines_name_and_attributes():
    assert search_text("vivo X200 Pro", "16+512 国行") == "vivo X200 Pro 16+512 国行"
    assert search_text("vivo vivo", "vivo 16+512") == "vivo 16+512"
    assert search_text("", "16+512") == "16+512"


def test_title_hits_keyword_requires_every_token():
    assert title_hits_keyword("vivo X200 Pro 16+512", "vivo x200 pro")
    assert not title_hits_keyword("出一台 vivo 充电器", "vivo x200 pro")
    assert not title_hits_keyword("充电器 通用", "vivo x200 pro")
    assert title_hits_keyword("anything", "")
    assert not title_hits_keyword("anything", "ab cd")

    keyword = "捷安特 escape E+"
    assert title_hits_keyword("捷安特 Escape E+ 电助力", keyword)
    assert title_hits_keyword("捷安特ESCAPE E＋ 9成新", keyword)
    assert not title_hits_keyword("捷安特 ATX 山地车", keyword)
    assert not title_hits_keyword("Giant escape 2 公路车", keyword)
    assert not title_hits_keyword("捷安特 escape 2", keyword)


def test_title_hits_keyword_respects_note_exclusions():
    keyword = "捷安特 escape E+"
    assert exclude_tokens("不要套装 不要配件") == ["套装", "配件"]
    assert exclude_tokens("不要非原装") == ["非原装"]
    assert exclude_tokens("不要套装，不要配件、别贴纸") == ["套装", "配件", "贴纸"]

    assert title_hits_keyword("捷安特 Escape E+ 电助力", keyword, "不要套装")
    assert not title_hits_keyword("捷安特 Escape E+ 摄影套装", keyword, "不要套装")
    assert not title_hits_keyword("捷安特 Escape E+ 非原装", keyword, "不要非原装")
    assert title_hits_keyword("捷安特 Escape E+ 原装全套", keyword, "不要非原装")
    assert title_hits_keyword("捷安特 Escape E+ 摄影套装", keyword, "")

    banned = score_item(
        title="vivo X200 Pro 摄影套装", price=2400, market=_market(),
        labels={"成色": "几乎全新"}, seller=_seller(),
        keyword="vivo x200 pro", note="不要套装",
    )
    assert "含排除词" in banned.flags
    assert banned.breakdown["匹配"] == -25


def test_exclude_word_is_hard_not_just_points():
    # 便宜 + 成色好也压不住「用户明确说不要」：命中排除词直接不进推荐位
    result = score_item(
        title="vivo X200 Pro 官换机 全新", price=1800.0,
        market=_market(median=2600.0, count=12),
        labels={"成色": "全新", "拆修和功能": "无任何维修", "版本": "大陆国行"},
        desc="全套箱说全", seller=_seller(), keyword="vivo x200 pro", note="不要官换",
    )
    assert result.breakdown["匹配"] == -25
    assert "含排除词" in result.flags
    assert result.score <= 35
    assert result.verdict == "放弃"


# ---------------------------------------------------------------- 评分体系的整体不变量
def _cases():
    return [
        # 又便宜又新：会顶到 100
        dict(title="vivo X200 Pro 16+512 全新", price=1800.0,
             labels={"成色": "全新", "拆修和功能": "无任何维修", "版本": "大陆国行"},
             desc="全套箱说全，电池健康 98%", seller=_seller(),
             transport_fee=0, keyword="16+512", publish_at=_published(0.5)),
        # 普通同规格：不封顶
        dict(title="vivo X200 Pro 16+512 几乎全新", price=2400.0,
             labels={"成色": "几乎全新"}, desc="", seller=_seller(), keyword="16+512"),
        # 配件：-45 + 硬伤封顶
        dict(title="vivo X200 Pro 摄影套装", price=1100.0,
             labels={}, desc="原装包装盒，不含手机", seller=_seller(), keyword="vivo x200 pro"),
        # 8 成新：封顶 74
        dict(title="vivo X200 Pro 16+512 8成新", price=1800.0,
             labels={"成色": "8成新"}, desc="", seller=_seller(), keyword="16+512"),
        # 规格写错：封顶 45
        dict(title="16寸1K 60hz便携屏", price=240.0,
             labels={"成色": "几乎全新"}, desc="", seller=_seller(), keyword="144hz 2k 16寸"),
        # 老库存：扣到 0 以下
        dict(title="vivo X200 Pro 16+512", price=2400.0,
             labels={"成色": "几乎全新"}, desc="", seller=_seller(), keyword="16+512",
             publish_at=_published(24 * 120)),
    ]


def test_breakdown_reconciles_with_score():
    # 界面上写着「含基础分，逐项相加后取整」，这条测试保证它真的成立
    for case in _cases():
        result = score_item(market=_market(), **case)
        assert abs(BASE_SCORE + sum(result.breakdown.values()) - result.score) <= 1, (
            case["title"], result.breakdown, result.score,
        )


def test_breakdown_keys_are_declared():
    allowed = set(BREAKDOWN_ORDER)
    for case in _cases():
        result = score_item(market=_market(), **case)
        assert set(result.breakdown) <= allowed, (case["title"], result.breakdown)


def test_caps_are_explicit_and_explained():
    accessory = score_item(market=_market(), **{
        "title": "vivo X200 Pro 摄影套装", "price": 1100.0, "labels": {},
        "desc": "原装包装盒，不含手机", "seller": _seller(), "keyword": "vivo x200 pro",
    })
    assert accessory.breakdown["非整机"] == -45
    assert accessory.score == 35
    assert accessory.verdict == "放弃"
    assert "封顶 35" in " ".join(accessory.reasons)
    assert "封顶" in accessory.breakdown

    low_grade = score_item(market=_market(), **{
        "title": "vivo X200 Pro 16+512 8成新", "price": 1800.0,
        "labels": {"成色": "8成新"}, "desc": "", "seller": _seller(), "keyword": "16+512",
    })
    assert low_grade.score <= 74
    assert "封顶 74" in " ".join(low_grade.reasons)

    over = score_item(market=_market(), **{
        "title": "vivo X200 Pro 16+512 全新", "price": 1800.0,
        "labels": {"成色": "全新", "拆修和功能": "无任何维修", "版本": "大陆国行"},
        "desc": "全套箱说全，电池健康 98%", "seller": _seller(),
        "transport_fee": 0, "keyword": "16+512",
    })
    assert over.score == 100
    assert "按 100 计" in " ".join(over.reasons)
    assert over.breakdown["封顶"] < 0


def test_partial_absent_is_not_hidden():
    result = score_item(
        title="vivo X200 Pro 16+512", desc="国行",
        price=2400, market=_market(),
        labels={"成色": "几乎全新"}, seller=_seller(),
        keyword="16+512 2K 144hz",
    )
    assert result.match_state == "absent"
    assert result.breakdown["匹配"] == -16
    assert not any("全未命中" in flag or "规格冲突" in flag for flag in result.flags)


def test_size_tolerance_is_coarse_screen_only():
    # 初筛把 15.6 当成 16 寸，避免还没复核就藏起来
    coarse = match_attributes("15.6寸 2K 144Hz 便携屏", "16寸 2k 144hz")
    assert coarse.states["16寸"] == "hit"
    assert coarse.state == "ok"

    result = score_item(
        title="15.6寸 2K 144Hz 便携屏", price=2400, market=_market(),
        labels={"成色": "几乎全新"}, seller=_seller(), keyword="16寸 2k 144hz",
        ai_match="conflict",
    )
    assert result.match_state == "conflict"
    assert result.breakdown["价格"] == 0
    assert result.breakdown["匹配"] == -30
    assert "AI 确认属性不符" in result.flags
    assert result.score <= 45


def test_ai_miss_hides_false_hits():
    result = score_item(
        title="15.6寸 1080P 60hz 便携屏", price=2400, market=_market(),
        labels={"成色": "几乎全新"}, seller=_seller(), keyword="16寸 2k 144hz",
        ai_match="miss",
    )
    assert result.match_state == "miss"
    assert result.breakdown["匹配"] == -30
    assert "AI 确认属性不符" in result.flags


def test_ai_delta_merges_into_score_and_hard_caps():
    base = score_item(
        title="vivo X200 Pro 16+512", price=2400, market=_market(),
        labels={"成色": "几乎全新"}, seller=_seller(), keyword="16+512",
    )
    boosted = score_item(
        title="vivo X200 Pro 16+512", price=2400, market=_market(),
        labels={"成色": "几乎全新"}, seller=_seller(), keyword="16+512",
        ai_delta=12,
    )
    assert boosted.breakdown["AI"] == 12
    assert abs(boosted.score - min(100, base.score + 12)) <= 1

    hard = score_item(
        title="vivo X200 Pro 16+512", price=2400, market=_market(),
        labels={"成色": "几乎全新"}, seller=_seller(), keyword="16+512",
        ai_delta=12, ai_hard=True,
    )
    assert hard.score <= 35
    assert "AI 确认硬伤" in hard.flags
    assert "AI" not in hard.breakdown or hard.breakdown.get("AI", 0) <= 0


# ---------------------------------------------------------------- 品牌型号基准
def _brand_market():
    # 同规格 p25 被白牌/杂牌拉到 219：品牌货 420 在旧规则里会被直接 -30
    return MarketStats(count=46, median=230.0, p25=219.25, p75=300.0,
                       minimum=150.0, maximum=500.0, basis="同规格 16寸 · 46 个样本")


def test_brand_price_uses_retail_discount_instead_of_pooled_p25():
    """已售品牌货 EMIO X16R：¥420 / 一手价 ¥658（折 36.2%），不该被杂牌 p25 压到 -30。"""
    result = score_item(
        title="便携显示器EMIO X16R 2.5K电竞屏16寸 公司福利", price=420.0,
        market=_brand_market(), labels={"成色": "几乎全新"},
        seller=_seller(), keyword="16寸 2k 144hz",
        ai_brand={"model": "EMIO X16R 16英寸 2.5K 144Hz", "model_confidence": 0.75,
                  "discount_pct": 36.2},
    )
    assert result.breakdown["价格"] == round((36.2 - 25.0) * 0.8, 1)
    assert result.breakdown["价格"] > 0
    assert "品牌" not in result.breakdown          # 一手价已折进价格分，不重复加品牌分
    assert any("品牌型号" in reason and "一手价" in reason for reason in result.reasons)
    assert abs(BASE_SCORE + sum(result.breakdown.values()) - result.score) <= 1


def test_brand_price_never_lower_than_pooled_benchmark():
    # 同一品牌货如果本来就比 p25 便宜（市场基准 +32），品牌基准较低时不往下拉
    result = score_item(
        title="ARZOPA G1C 16寸 2K 144Hz 便携显示器", price=150.0, market=_brand_market(),
        labels={"成色": "几乎全新"}, seller=_seller(), keyword="16寸 2k 144hz",
        ai_brand={"model": "ARZOPA G1C", "model_confidence": 0.7, "discount_pct": 56.2},
    )
    assert result.breakdown["价格"] == 32.0
    assert "取市场基准与品牌基准较高者" in " ".join(result.reasons)


def test_brand_above_retail_stays_penalized():
    # ARZOPA ¥600 高于一手价 ¥528：品牌基准也是 -30，不能救
    result = score_item(
        title="16.1寸 2k 144hz 便携屏", price=600.0, market=_brand_market(),
        labels={"成色": "几乎全新"}, seller=_seller(), keyword="16寸 2k 144hz",
        ai_brand={"model": "ARZOPA 16.1英寸 2K 144Hz", "model_confidence": 0.55,
                  "discount_pct": -13.6},
    )
    assert result.breakdown["价格"] == -30.0
    assert "品牌" not in result.breakdown


def test_brand_without_retail_gets_small_recognition_bonus():
    result = score_item(
        title="闪蛇便携显示器 15.6英寸 2K 144Hz", price=630.0,
        market=_brand_market(), labels={"成色": "几乎全新"},
        seller=_seller(), keyword="15.6寸 2k 144hz",
        ai_brand={"model": "闪蛇 15.6英寸 2K 144Hz", "model_confidence": 0.55,
                  "discount_pct": None},
    )
    assert result.breakdown["价格"] == -30.0
    assert result.breakdown["品牌"] == 6
    assert abs(BASE_SCORE + sum(result.breakdown.values()) - result.score) <= 1


def test_brand_signal_skipped_when_spec_conflict():
    # 规格冲突（15.6 当 16 寸卖）价格分归零、封顶 45，品牌基准不能救
    result = score_item(
        title="ARZOPA 15.6寸 便携显示器", price=350.0, market=_brand_market(),
        labels={"成色": "几乎全新"}, seller=_seller(), keyword="16寸 2k 144hz",
        ai_brand={"model": "ARZOPA 15.6英寸", "model_confidence": 0.6,
                  "discount_pct": 57.3},
        ai_match="conflict",
    )
    assert result.breakdown["价格"] == 0
    assert "品牌" not in result.breakdown
    assert result.score <= 45


# ---------------------------------------------------------------- 已售数据暴露的规则误判
def test_higher_refresh_rate_counts_as_hit():
    # 关注 144Hz，实际 165/240Hz 是更好的屏，不是规格冲突
    result = score_item(
        title="16寸 2K 165Hz 便携屏", price=2400, market=_market(),
        labels={"成色": "几乎全新"}, seller=_seller(), keyword="16寸 2k 144hz",
    )
    assert result.match_state == "ok"
    assert "匹配" not in result.breakdown
    assert "规格冲突" not in " ".join(result.flags)

    # 低于要求才算不符
    low = score_item(
        title="16寸 2K 120Hz 便携屏", price=2400, market=_market(),
        labels={"成色": "几乎全新"}, seller=_seller(), keyword="16寸 2k 144hz",
    )
    assert low.match_state == "conflict"


def test_whole_machine_with_stand_or_bundle_is_not_accessory():
    for title in (
        "16寸144hz 2K便携屏，带支架+HDMI线+手机转接线",
        "白色16寸便携显示器，箱说配件齐全",
        "15.6寸便携屏，2K 144Hz，IPS屏，带支架",
        "13.3寸1080p便携屏，带电源线和HDMI线",
        "支架有点找不到了 2k144hz",
    ):
        result = score_item(
            title=title, price=2400, market=_market(),
            labels={"成色": "几乎全新"}, seller=_seller(), keyword="16寸 2k 144hz",
        )
        assert "疑似配件/非整机" not in result.flags, title
        assert "非整机" not in result.breakdown, title


def test_cheap_small_whole_monitor_not_flagged_as_accessory():
    # 便宜小屏也是整机：写了尺寸/分辨率/刷新率就不再走低价兜底误杀
    result = score_item(
        title="朗宁LN15A 15.6寸便携屏 2K 144Hz", price=183.53,
        market=_market(median=420.0, count=30),
        labels={"成色": "几乎全新"}, seller=_seller(), keyword="16寸 2k 144hz",
    )
    assert "疑似配件/非整机" not in result.flags
    assert "非整机" not in result.breakdown


def test_real_accessories_still_hard_skip():
    for title, price in (
        ("坏屏，当配件卖了 16寸2K 144Hz便携屏", 100.0),
        ("MINI HDMI公转标准HDMI母转接头", 8.0),
        ("绿联Mini HDMI转HDMI线，1米", 23.0),
        ("全新液晶玻璃显示屏21.5-34寸", 9.9),
        ("便携屏支架 16寸2K 144Hz", 50.0),
        ("DIY便携屏 2K 144Hz 驱动板", 60.0),
        ("绿联Mini HDMI转HDMI线，1米，支持4K60Hz", 23.0),
        ("绿联 Mini HDMI 转 HDMI 线，接电脑/便携屏都方便", 38.9),
        ("2K 144Hz高刷投屏器 显卡欺骗器", 40.0),
    ):
        result = score_item(
            title=title, price=price, market=_market(median=420.0, count=30),
            labels={}, seller=_seller(), keyword="16寸 2k 144hz",
        )
        assert "疑似配件/非整机" in result.flags, title


def test_price_penalty_slope_is_softer():
    # 比 p25 高 20%：旧斜率 1.2 扣 -24，新斜率 0.8 只扣 -16
    result = score_item(
        title="vivo X200 Pro 16+512", price=2880, market=_market(),
        labels={"成色": "几乎全新"}, seller=_seller(), keyword="16+512",
    )
    assert result.breakdown["价格"] == -16.0
