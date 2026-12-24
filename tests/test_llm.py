"""AI 复核：DeepSeek 默认 thinking 不能把 content 吃空，失败要落库而不是静默丢掉。"""
import asyncio

import httpx

from hunter.models import ItemDetail, MarketStats, ScoreResult, SellerInfo
from hunter.scoring import llm


def test_parse_json_strips_fences():
    assert llm.parse_json('```json\n{"verdict":"skip"}\n```')["verdict"] == "skip"


def test_message_text_falls_back_to_reasoning():
    payload = {"choices": [{"message": {"content": "", "reasoning_content": '{"verdict":"watch"}'}}]}
    assert llm._message_text(payload) == '{"verdict":"watch"}'


def test_deepseek_request_disables_thinking():
    body = llm.build_request("deepseek-flash", "hello", "https://api.deepseek.com")
    assert body["thinking"] == {"type": "disabled"}
    assert body["response_format"] == {"type": "json_object"}
    assert body["max_tokens"] >= 1024


def test_non_deepseek_request_stays_compatible():
    body = llm.build_request("gpt-4o-mini", "hello", "https://api.openai.com/v1")
    assert "thinking" not in body
    assert "response_format" not in body


def test_market_desc_tolerates_missing_p75():
    """手动复核从 scores 表反推 MarketStats，表里没有 p75，不能因此炸掉。"""
    market = MarketStats(count=60, median=247.0, p25=199.75, basis="同存储 256G")
    desc = llm._market_desc(market)
    assert "中位 ¥247" in desc
    assert "四分位" not in desc

    prompt = llm.build_prompt(
        title="便携屏", price=200, detail=None, seller=None, market=market,
        result=ScoreResult(score=37, verdict="放弃"),
    )
    assert "中位 ¥247" in prompt


class _FakeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.text = ""

    def raise_for_status(self):
        if self.status_code >= 400:
            request = httpx.Request("POST", "https://api.deepseek.com/chat/completions")
            raise httpx.HTTPStatusError("bad", request=request, response=httpx.Response(self.status_code, request=request))

    def json(self):
        return self._payload


class _FakeClient:
    last_body = None

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def post(self, url, json=None, headers=None):
        _FakeClient.last_body = json
        return _FakeResponse({
            "choices": [{"message": {"content": '{"ai_delta":-8,"hard":true,"confidence":0.9,"summary":"漏液","missing_info":[],"risks":[],"ask_seller":"能通电吗","condition":"面板坏了"}'}}],
        })


def test_adjudicate_writes_json_and_disables_thinking(monkeypatch):
    monkeypatch.setattr(httpx, "AsyncClient", _FakeClient)
    settings = {
        "llm_enabled": "1",
        "llm_api_key": "sk-test",
        "llm_base_url": "https://api.deepseek.com",
        "llm_model": "deepseek-flash",
    }
    payload = asyncio.run(llm.adjudicate(
        title="漏液屏",
        price=200,
        detail=None,
        seller=None,
        market=MarketStats(),
        result=ScoreResult(score=80, verdict="强烈推荐"),
        settings=settings,
    ))
    assert payload["ai_delta"] == -8
    assert payload["hard"] is True
    assert _FakeClient.last_body["thinking"] == {"type": "disabled"}


def test_adjudicate_saves_parse_error(monkeypatch):
    class EmptyClient(_FakeClient):
        async def post(self, url, json=None, headers=None):
            return _FakeResponse({"choices": [{"message": {"content": "", "reasoning_content": "先想一想"}}]})

    monkeypatch.setattr(httpx, "AsyncClient", EmptyClient)
    payload = asyncio.run(llm.adjudicate(
        title="x",
        price=1,
        detail=None,
        seller=None,
        market=MarketStats(),
        result=ScoreResult(score=80, verdict="值得看"),
        settings={"llm_enabled": "1", "llm_api_key": "sk-test", "llm_base_url": "https://api.deepseek.com"},
    ))
    assert payload["error"] == "模型没返回合法 JSON"
    assert "raw" in payload


# --------------------------------------------------------------------------- prompt v2
def _full_prompt(**overrides):
    detail = ItemDetail(
        item_id="1001", title="vivo X200 Pro 16+512", price=2200, original_price=4999,
        desc="自用一年，无拆修，屏幕完好。" * 10,
        labels={"成色": "几乎全新", "拆修和功能": "无拆修", "版本": "国行", "存储容量": "512G"},
    )
    seller = SellerInfo(
        seller_id="s1", nick="小明", credit_text="信用极好", reg_days=1400, item_count=12,
        sold_count=30, reply_ratio=92, good_ratio=99.2, rate_total=88, city="江苏", zhima=1,
    )
    market = MarketStats(count=9, median=2600, p25=2400, p75=2800, minimum=2200,
                         maximum=3000, basis="同规格 512G · 9 个样本")
    result = ScoreResult(score=88, verdict="强烈推荐", reasons=["比中位低 15%", "成色好"],
                         flags=["包邮"], breakdown={"价格": 23.5, "成色": 9.9, "风险": -2},
                         market=market, spec_key="16+512", discount_pct=15.4)
    kwargs = dict(
        title="vivo X200 Pro 16+512", price=2200, detail=detail, seller=seller,
        market=market, result=result,
        item={"item_id": "1001", "title": "vivo X200 Pro", "price": 2200,
              "browse_cnt": 1200, "collect_cnt": 56, "want_cnt": 12,
              "publish_at": "2026-11-01T10:00:00", "area": "江苏", "transport_fee": 0},
        track={"samples": 3, "first_price": 2600, "current_price": 2200, "min_price": 2200,
               "max_price": 2600, "drop_count": 2, "rise_count": 0, "list_days": 22,
               "want_from": 3, "want_to": 12,
               "points": [{"day": "11-01", "price": 2600}, {"day": "11-20", "price": 2200}]},
        competitors=[
            {"price": 2400, "spec_key": "16+512", "labels": {"成色": "几乎全新"},
             "want_cnt": 8, "publish_at": "2026-11-10T00:00:00", "seller_nick": "阿强",
             "title": "同款 512G 便携屏"},
            {"price": 2600, "spec_key": "16+512", "labels": {}, "want_cnt": 3,
             "publish_at": "2026-11-05T00:00:00", "seller_nick": "小李", "title": "X200 Pro"},
        ],
    )
    kwargs.update(overrides)
    return llm.build_prompt(**kwargs)


def test_prompt_contains_all_sections_and_deep_fields():
    prompt = _full_prompt()
    for section in ("【商品】", "【卖家】", "【市场口径】", "【同规格竞品】", "【价格轨迹】",
                    "【热度】", "【规则分】", "【关注属性】", "【描述】"):
        assert section in prompt
    assert "好评率 99%" in prompt and "88 条评价" in prompt and "已售 30 件" in prompt
    assert "¥2,400" in prompt and "同款 512G" in prompt
    assert "降价 2 次" in prompt and "想要 3→12" in prompt
    assert "浏览 1200" in prompt and "想要/浏览 1.0%" in prompt
    assert "国行" in prompt and "包邮" in prompt


def test_prompt_omits_empty_sections():
    prompt = llm.build_prompt(
        title="x", price=100, detail=None, seller=None, market=MarketStats(),
        result=ScoreResult(score=40, verdict="观望"), competitors=[], track=None,
    )
    assert "无同规格竞品" in prompt
    assert "还没有价格轨迹" in prompt


def test_prompt_budget_trims_competitors_before_desc():
    competitors = [
        {"price": 1000 + index, "spec_key": "16+512", "labels": {"成色": "几乎全新"},
         "want_cnt": index, "publish_at": "2026-11-01T00:00:00", "seller_nick": "卖家",
         "title": "很长的竞品标题用来占预算" * 2}
        for index in range(8)
    ]
    # 规则理由很长时把 prompt 顶过预算：先牺牲竞品，再压描述
    fat = ScoreResult(
        score=88, verdict="强烈推荐", reasons=["理由" * 300] * 6,
        flags=["包邮"], breakdown={"价格": 23.5}, market=MarketStats(count=9, median=2600),
    )
    prompt = _full_prompt(detail=ItemDetail(item_id="1001", desc="长描述" * 800),
                          competitors=competitors, result=fat)
    assert len(prompt) <= llm.MAX_PROMPT_CHARS
    assert "（竞品过多，已省略）" in prompt


def test_prompt_version_is_v10():
    assert llm.PROMPT_VERSION == "hunter-adj-10"
    assert "按最严重的一条定档" in llm.SYSTEM
    assert "禁止用小幅负数敷衍" in llm.SYSTEM
    assert "attr_match" in llm.SYSTEM
    assert "假命中" in llm.SYSTEM
    assert "品牌型号与杂牌分开看" in llm.SYSTEM
    assert "不要拿混着白牌/杂牌的" in llm.SYSTEM
    # 缺图/信息不全默认 0～-3，只有实锤才 -8 以下；高刷高于要求算满足
    assert "禁止因为缺图或信息少就给 -8～-14" in llm.SYSTEM
    assert "刷新率高于关注值算满足" in llm.SYSTEM


def test_brand_signal_requires_confidence_and_rejects_white_label():
    base = {"product_model": "ARZOPA G1C 16.1英寸 2K 144Hz",
            "product_model_confidence": 0.7,
            "retail_used": True, "retail_discount_pct": 56.2}
    signal = llm.brand_signal(base)
    assert signal == {"model": "ARZOPA G1C 16.1英寸 2K 144Hz",
                      "model_confidence": 0.7, "discount_pct": 56.2}
    # 置信度不够 / 白牌 / DIY 组装屏 / 空型号都不算品牌
    assert llm.brand_signal({**base, "product_model_confidence": 0.4}) is None
    for model in ("无品牌 15.6寸 2K 便携显示器", "16寸 2K（白牌公模）",
                  "京东方 16寸（DIY/组装屏）", "未知型号", ""):
        assert llm.brand_signal({**base, "product_model": model}) is None


def test_brand_signal_ignores_stale_error_and_unused_retail():
    payload = {"product_model": "六维鲨 G16Q2", "product_model_confidence": 0.95,
               "retail_used": True, "retail_discount_pct": 46.1}
    assert llm.brand_signal(payload, stale=True) is None
    assert llm.brand_signal({**payload, "error": "timeout"}) is None
    assert llm.brand_signal(None) is None
    # 一手价置信度不足（retail_used=False）时只保留品牌识别，不带折扣
    unused = llm.brand_signal({**payload, "retail_used": False})
    assert unused["discount_pct"] is None
    assert unused["model"] == "六维鲨 G16Q2"


def test_prompt_asks_for_model_and_retail_price():
    prompt = _full_prompt()
    assert "【一手价】" in prompt
    assert "product_model" in prompt and "retail_price" in prompt
    assert "retail_confidence" in prompt
    assert "ai_delta" in prompt
    assert "attr_match" in prompt
    assert "原价（卖家填，不可信）" in prompt
    assert "数字字段就不能是 null" in prompt


def test_retail_discount_is_computed_from_price():
    payload = llm.normalize_payload(
        {"ai_delta": 4, "confidence": 0.8,
         "product_model": "vivo X200 Pro 16+512",
         "product_model_confidence": 0.9,
         "product_year": 2024,
         "retail_price": "¥5,299",
         "retail_price_basis": "官方首发价",
         "retail_confidence": 0.8},
        model="m", price=2200,
    )
    assert payload["retail_price"] == 5299
    assert payload["retail_discount_pct"] == 58.5
    assert payload["retail_bonus"] == 2
    assert payload["retail_used"] is True
    assert payload["ai_delta_base"] == 4
    assert payload["ai_delta"] == 6


def test_retail_discount_ignored_when_confidence_low():
    payload = llm.normalize_payload(
        {"ai_delta": 4,
         "product_model": "某机", "product_model_confidence": 0.3,
         "retail_price": 5000, "retail_confidence": 0.9},
        model="m", price=2000,
    )
    assert payload["retail_discount_pct"] == 60.0
    assert payload["retail_bonus"] == 0
    assert payload["retail_used"] is False
    assert "置信度" in payload["retail_note"]
    assert payload["ai_delta"] == 4


def test_retail_missing_price_keeps_ai_delta():
    payload = llm.normalize_payload(
        {"ai_delta": 4}, model="m", price=2000,
    )
    assert payload["retail_price"] is None
    assert payload["retail_discount_pct"] is None
    assert payload["retail_bonus"] == 0
    assert payload["retail_used"] is False
    assert payload["ai_delta"] == 4


def test_retail_above_asking_price_penalizes():
    payload = llm.normalize_payload(
        {"ai_delta": 0,
         "product_model": "iPhone 15 128G", "product_model_confidence": 0.9,
         "retail_price": 2000, "retail_confidence": 0.9},
        model="m", price=2200,
    )
    assert payload["retail_discount_pct"] == -10.0
    assert payload["retail_bonus"] == -6
    assert payload["ai_delta"] == -6


def test_retail_price_out_of_range_is_ignored():
    payload = llm.normalize_payload(
        {"ai_delta": 2,
         "product_model": "x", "product_model_confidence": 0.9,
         "retail_price": 20, "retail_confidence": 0.9},
        model="m", price=100,
    )
    assert payload["retail_price"] is None
    assert payload["retail_bonus"] == 0


def test_retail_without_ai_delta_does_not_crash():
    payload = llm.normalize_payload(
        {"product_model": "x", "product_model_confidence": 0.9,
         "retail_price": 1000, "retail_confidence": 0.9},
        model="m", price=400,
    )
    assert payload["ai_delta"] is None
    assert payload["retail_discount_pct"] == 60.0
    assert payload["retail_bonus"] == 4


def test_retail_bonus_clamps_ai_delta():
    payload = llm.normalize_payload(
        {"ai_delta": 10,
         "product_model": "x", "product_model_confidence": 0.9,
         "retail_price": 10000, "retail_confidence": 0.9},
        model="m", price=1000,
    )
    assert payload["retail_discount_pct"] == 90.0
    assert payload["retail_bonus"] == 6
    assert payload["ai_delta"] == 12


def test_prompt_includes_criteria_and_seller_story():
    seller = SellerInfo(
        seller_id="s1", nick="小明", credit_text="信用极好",
        listings=[{"title": "vivo X200 Pro", "price": 2200, "status": "在售"}],
        ratings=[{"feedback": "成色相符", "rate": 1, "rate_text": "好评", "role": "评价了卖家"}],
        profile_summary="抽样在售 1 / 已售 0\n近期评价：评价了卖家好评：成色相符",
    )
    prompt = llm.build_prompt(
        title="x", price=100, detail=None, seller=seller, market=MarketStats(),
        result=ScoreResult(score=70, verdict="值得看"),
        criteria="必须满足：国行无锁\n一票否决：进水",
    )
    assert "【本关注标准】" in prompt
    assert "必须满足：国行无锁" in prompt
    assert "抽样在售 1" in prompt
    assert "成色相符" in prompt


def test_prompt_empty_criteria_uses_default():
    prompt = llm.build_prompt(
        title="x", price=100, detail=None, seller=None, market=MarketStats(),
        result=ScoreResult(score=40, verdict="观望"),
    )
    assert "没有单独标准" in prompt


def test_prompt_mentions_images_and_seller_history():
    prompt = llm.build_prompt(
        title="x", price=100, detail=None, seller=None, market=MarketStats(),
        result=ScoreResult(score=60, verdict="观望"),
        images=["data:image/jpeg;base64,AAA"],
        seller_reply="无拆修，电池 92%",
        history=[{"role": "seller", "text": "还在的"},
                 {"role": "ai", "text": "上一轮结论", "payload": {"summary": "值得问"}}],
    )
    assert "【实拍图】" in prompt and "共 1 张实拍图" in prompt
    assert "卖家（新回复）：无拆修，电池 92%" in prompt
    assert "卖家：还在的" in prompt and "你上一轮：值得问" in prompt
    assert "image_findings" in prompt and "reply_analysis" in prompt


def test_request_includes_image_parts():
    body = llm.build_request("m", "hello", "https://api.deepseek.com",
                             images=["data:image/jpeg;base64,AAA"])
    content = body["messages"][1]["content"]
    assert isinstance(content, list)
    assert content[0] == {"type": "text", "text": "hello"}
    assert content[1]["type"] == "image_url"
    assert content[1]["image_url"]["url"].startswith("data:image/jpeg")


def test_normalize_image_fields():
    payload = llm.normalize_payload(
        {"ai_delta": 0, "image_findings": ["边缘有磕碰", "边缘有磕碰", ""],
         "reply_analysis": "  卖家回避了拆修问题  "},
        model="m",
    )
    assert payload["image_findings"] == ["边缘有磕碰"]
    assert payload["reply_analysis"] == "卖家回避了拆修问题"


def test_adjudicate_falls_back_to_text_when_vision_rejected(monkeypatch):
    calls = {"n": 0}

    class VisionUnsupported(_FakeClient):
        async def post(self, url, json=None, headers=None):
            calls["n"] += 1
            if calls["n"] == 1:
                return _FakeResponse({"error": "image not supported"}, status=400)
            return _FakeResponse({"choices": [{"message": {
                "content": '{"ai_delta":0,"confidence":0.7}'
            }}]})

    monkeypatch.setattr(httpx, "AsyncClient", VisionUnsupported)
    payload = asyncio.run(llm.adjudicate(
        title="x", price=100, detail=None, seller=None, market=MarketStats(),
        result=ScoreResult(score=70, verdict="值得看"),
        settings={"llm_enabled": "1", "llm_api_key": "sk-test",
                  "llm_base_url": "https://api.deepseek.com"},
        images=["data:image/jpeg;base64,AAA"],
    ))
    assert calls["n"] == 2
    assert payload["ai_delta"] == 0
    assert payload["vision_fallback"] is True
    assert payload["images_used"] == 0


# --------------------------------------------------------------------------- 强校验
def test_normalize_clamps_confidence_and_ai_delta():
    payload = llm.normalize_payload(
        {"ai_delta": 40, "confidence": 1.7, "missing_info": [], "risks": []},
        model="m",
    )
    assert payload["confidence"] == 1.0 and payload["ai_delta"] == 12

    low = llm.normalize_payload({"ai_delta": -99, "confidence": -3}, model="m")
    assert low["confidence"] == 0.0 and low["ai_delta"] == -20


def test_normalize_attr_match_and_override():
    payload = llm.normalize_payload(
        {"ai_delta": -12, "attr_match": "conflict", "attr_note": "15.6 不是 16 寸"},
        model="m",
    )
    assert payload["attr_match"] == "conflict"
    assert payload["attr_note"] == "15.6 不是 16 寸"
    assert llm.attr_override(payload) == "conflict"

    junk = llm.normalize_payload({"ai_delta": 0, "attr_match": "maybe"}, model="m")
    assert junk["attr_match"] == "ok"
    assert llm.attr_override(junk) is None
    assert llm.attr_override(payload, stale=True) is None


def test_prompt_lists_watch_attributes():
    prompt = _full_prompt(attributes="16寸 2k 144hz")
    assert "16寸" in prompt and "2k" in prompt
    assert "只是初筛容差" in prompt


def test_normalize_rejects_missing_ai_delta():
    payload = llm.normalize_payload({"confidence": 0.5}, model="m")
    assert payload["ai_delta"] is None
    assert "ai_delta" in payload["error"]


def test_normalize_list_cleanup():
    payload = llm.normalize_payload(
        {"ai_delta": -8, "confidence": 0.8,
         "risks": ["漏液", "漏液", "", "  换过屏  "], "missing_info": "不是列表"},
        model="m",
    )
    assert payload["ai_delta"] == -8
    assert payload["risks"] == ["漏液", "换过屏"]
    assert payload["missing_info"] == []


def test_adjudicate_errors_without_ai_delta(monkeypatch):
    class PlainClient(_FakeClient):
        async def post(self, url, json=None, headers=None):
            return _FakeResponse({"choices": [{"message": {
                "content": '{"confidence":0.6,"summary":"再看看"}'
            }}]})

    monkeypatch.setattr(httpx, "AsyncClient", PlainClient)
    payload = asyncio.run(llm.adjudicate(
        title="x", price=100, detail=None, seller=None, market=MarketStats(),
        result=ScoreResult(score=70, verdict="值得看"),
        settings={"llm_enabled": "1", "llm_api_key": "sk-test",
                  "llm_base_url": "https://api.deepseek.com"},
    ))
    assert payload["ai_delta"] is None
    assert "ai_delta" in payload["error"]


def test_adjudicate_retries_once_on_timeout(monkeypatch):
    calls = {"n": 0}

    class FlakyClient(_FakeClient):
        async def post(self, url, json=None, headers=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise httpx.TimeoutException("slow")
            return _FakeResponse({"choices": [{"message": {
                "content": '{"ai_delta":6,"confidence":0.9}'
            }}]})

    monkeypatch.setattr(httpx, "AsyncClient", FlakyClient)
    payload = asyncio.run(llm.adjudicate(
        title="x", price=100, detail=None, seller=None, market=MarketStats(),
        result=ScoreResult(score=80, verdict="值得看"),
        settings={"llm_enabled": "1", "llm_api_key": "sk-test",
                  "llm_base_url": "https://api.deepseek.com"},
    ))
    assert calls["n"] == 2
    assert payload["ai_delta"] == 6


def test_extract_retail_price_from_search_results(monkeypatch):
    class PriceClient(_FakeClient):
        async def post(self, url, json=None, headers=None):
            _FakeClient.last_body = json
            return _FakeResponse({"choices": [{"message": {
                "content": '{"retail_price":"¥99.9","retail_price_basis":"京东自营 ¥99.9",'
                           '"retail_confidence":0.8,"source_url":"https://item.jd.com/1"}'
            }}]})

    monkeypatch.setattr(httpx, "AsyncClient", PriceClient)
    found = asyncio.run(llm.extract_retail_price(
        model_name="狼途 GK65",
        title="狼途 LANGTU GK65 三模机械键盘 65键",
        price=55,
        results=[{"title": "狼途 GK65", "url": "https://item.jd.com/1",
                  "snippet": "京东自营 99.9 元"}],
        settings={"llm_enabled": "1", "llm_api_key": "sk-test",
                  "llm_base_url": "https://api.deepseek.com", "llm_model": "deepseek-flash"},
    ))
    assert found["retail_price"] == 99.9
    assert found["retail_confidence"] == 0.8
    assert found["source_url"] == "https://item.jd.com/1"
    assert "京东自营" in found["retail_price_basis"]
    assert _FakeClient.last_body["thinking"] == {"type": "disabled"}
    assert _FakeClient.last_body["response_format"] == {"type": "json_object"}


def test_extract_retail_price_rejects_null_or_out_of_range(monkeypatch):
    class NullClient(_FakeClient):
        async def post(self, url, json=None, headers=None):
            return _FakeResponse({"choices": [{"message": {
                "content": '{"retail_price": null, "retail_confidence": 0.9}'
            }}]})

    monkeypatch.setattr(httpx, "AsyncClient", NullClient)
    assert asyncio.run(llm.extract_retail_price(
        model_name="X", results=[{"title": "x", "url": "", "snippet": "x"}],
        settings={"llm_enabled": "1", "llm_api_key": "sk-test"},
    )) is None

    class CheapClient(_FakeClient):
        async def post(self, url, json=None, headers=None):
            return _FakeResponse({"choices": [{"message": {
                "content": '{"retail_price": 19, "retail_confidence": 0.9}'
            }}]})

    monkeypatch.setattr(httpx, "AsyncClient", CheapClient)
    assert asyncio.run(llm.extract_retail_price(
        model_name="X", results=[{"title": "x", "url": "", "snippet": "x"}],
        settings={"llm_enabled": "1", "llm_api_key": "sk-test"},
    )) is None


def test_generate_criteria_disables_thinking(monkeypatch):
    class CriteriaClient(_FakeClient):
        async def post(self, url, json=None, headers=None):
            _FakeClient.last_body = json
            return _FakeResponse({"choices": [{"message": {
                "content": "必须满足：国行。一票否决：进水。可以妥协：原装配件。问卖家：能否验机。"
            }}]})

    monkeypatch.setattr(httpx, "AsyncClient", CriteriaClient)
    text = asyncio.run(llm.generate_criteria(
        name="vivo X200 Pro", keyword="16+512 国行", note="不要官翻",
        settings={"llm_enabled": "1", "llm_api_key": "sk-test",
                  "llm_base_url": "https://api.deepseek.com"},
    ))
    assert "一票否决" in text
    assert _FakeClient.last_body["thinking"] == {"type": "disabled"}
    assert _FakeClient.last_body.get("response_format") is None
