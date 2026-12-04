"""一手价折扣：折扣率由服务端复算，修正有上限，低置信度不计分。"""
from hunter.scoring import retail


def test_discount_and_bonus_bands():
    assert retail.discount_pct(5000, 2000) == 60.0
    assert retail.discount_pct(5000, 6000) == -20.0
    assert retail.bonus_for(75) == 6
    assert retail.bonus_for(60) == 4
    assert retail.bonus_for(50) == 2
    assert retail.bonus_for(40) == 0
    assert retail.bonus_for(25) == -2
    assert retail.bonus_for(15) == -4
    assert retail.bonus_for(5) == -6
    assert retail.bonus_for(None) == 0


def test_confidence_accepts_percent_and_gates_score():
    info = retail.annotate(
        {"product_model": "X", "product_model_confidence": 90,
         "retail_price": "5,299", "retail_confidence": 80},
        2200,
    )
    assert info["product_model_confidence"] == 0.9
    assert info["retail_confidence"] == 0.8
    assert info["retail_used"] is True
    assert info["retail_discount_pct"] == 58.5


def test_low_confidence_is_displayed_but_not_scored():
    info = retail.annotate(
        {"product_model": "X", "product_model_confidence": 0.4,
         "retail_price": 5000, "retail_confidence": 0.9},
        2000,
    )
    assert info["retail_used"] is False
    assert info["retail_bonus"] == 0
    assert "置信度" in info["retail_note"]


def test_missing_model_is_not_scored():
    info = retail.annotate({"retail_price": 5000, "retail_confidence": 0.9}, 2000)
    assert info["retail_used"] is False
    assert "型号" in info["retail_note"]
    assert info["retail_discount_pct"] == 60.0


def test_price_in_basis_is_extracted_as_fallback():
    """模型把「日常售价约199元」写进口径、数字字段留空时，也要能显示。"""
    info = retail.annotate(
        {"product_model": "狼蛛 S99 三模硅胶键盘", "product_model_confidence": 0.95,
         "retail_price": None,
         "retail_price_basis": "主流电商价（日常售价约199元）",
         "retail_confidence": 0.7},
        55,
    )
    assert info["retail_price"] == 199
    assert info["retail_price_source"] == "basis"
    assert info["retail_discount_pct"] == 72.4
    assert info["retail_used"] is True
    assert info["retail_bonus"] == 6
    assert "口径文字" in info["retail_note"]


def test_basis_without_price_keeps_none():
    info = retail.annotate(
        {"product_model": "X", "product_model_confidence": 0.9,
         "retail_price": None, "retail_price_basis": "没有可靠的一手价",
         "retail_confidence": 0.9},
        2000,
    )
    assert info["retail_price"] is None
    assert info["retail_price_source"] == "none"
    assert info["retail_used"] is False


def test_missing_price_is_not_scored():
    info = retail.annotate(
        {"product_model": "X", "product_model_confidence": 0.9,
         "retail_price": 5000, "retail_confidence": 0.9},
        None,
    )
    assert info["retail_used"] is False
    assert info["retail_discount_pct"] is None
    assert "现价" in info["retail_note"]


def test_year_and_price_parsing():
    info = retail.annotate(
        {"product_model": "X", "product_model_confidence": 0.9,
         "product_year": "2024年", "retail_price": "¥5299 元",
         "retail_confidence": 0.9},
        2200, now_year=2026,
    )
    assert info["product_year"] == 2024
    assert info["retail_price"] == 5299
    assert info["retail_discount_pct"] == 58.5


def test_price_parser_does_not_take_year_or_spec():
    info = retail.annotate(
        {"product_model": "X", "product_model_confidence": 0.9,
         "retail_price": "2024 年发布，12+512 售价 5299 元",
         "retail_confidence": 0.9},
        2200, now_year=2026,
    )
    assert info["retail_price"] == 5299


def test_apply_external_price_marks_web_source():
    info = retail.apply_external_price(
        {"verdict": "watch", "ai_score": 70,
         "product_model": "狼途 GK65", "product_model_confidence": 0.85},
        99.9, "京东自营 ¥99.9", 0.8, 55,
    )
    assert info["retail_price"] == 99.9
    assert info["retail_price_source"] == "web"
    assert info["retail_discount_pct"] == 44.9
    assert info["retail_bonus"] == 0
    assert info["retail_used"] is True
    assert info["retail_note"] == ""


def test_out_of_range_price_and_year_are_dropped():
    info = retail.annotate(
        {"product_model": "X", "product_model_confidence": 0.9,
         "product_year": 1800, "retail_price": 20,
         "retail_confidence": 0.9},
        10,
    )
    assert info["retail_price"] is None
    assert info["product_year"] is None
    assert info["retail_used"] is False
