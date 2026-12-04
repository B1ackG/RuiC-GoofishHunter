"""一手价（全新参考价）与折扣率。

AI 复核会先从标题/描述/实拍图认出型号，再给出该型号同配置的全新一手价。
这一层负责把模型的自由输出收敛成可复算的折扣率，并折算成一个很小的 AI 分修正。

为什么要单独一层：

- 一手价来自模型知识，可能过时或认错型号，不能直接当事实用；
- 折扣率必须由服务端拿「现价」重算，避免模型心算出错；
- 修正必须有上限，不能盖过成色、风险、卖家这些更硬的信号。

规则分不依赖这一层：没配 AI key 或认不出型号时，一切照旧。
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Optional

# 型号和一手价都要足够有把握，才允许影响分数
MIN_CONFIDENCE = 0.55
MIN_RETAIL_PRICE = 50.0
MAX_RETAIL_PRICE = 200_000.0
MIN_BONUS = -6

# 折扣越深修正越高；刻意压得很轻，只做旁证。
# 老机型天然折得深，所以 50–70% 也只给 +2/+4，不给满分。
BONUS_BANDS: tuple[tuple[float, int], ...] = (
    (70.0, 6),
    (60.0, 4),
    (50.0, 2),
    (35.0, 0),
    (20.0, -2),
    (10.0, -4),
)

_UNKNOWN = {
    "", "null", "none", "n/a", "na", "-",
    "未知", "未知型号", "型号未知", "无法确定", "无法识别", "未识别", "不确定", "不详",
}


def _text(value: Any, limit: int) -> str:
    if value is None:
        return ""
    text = re.sub(r"\s+", " ", str(value)).strip()
    return "" if text.lower() in _UNKNOWN else text[:limit]


def _number(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    match = re.search(r"-?\d+(?:\.\d+)?", str(value).replace(",", "").replace("，", ""))
    return float(match.group()) if match else None


def _confidence(value: Any) -> float:
    number = _number(value)
    if number is None:
        return 0.0
    # 兼容模型把 0.8 写成 80 的情况
    if 1.0 < number <= 100.0:
        number /= 100.0
    return max(0.0, min(1.0, number))


def _price(value: Any) -> Optional[float]:
    """从「¥5,299」「5299 元」「约 5299（2024 年发布）」里取价格。

    先找带货币标记的数字，再退回最大数字：避免把年份或「12+512」当成价格。
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).replace(",", "").replace("，", "")
    for pattern in (r"[¥￥]\s*(\d+(?:\.\d+)?)", r"(\d+(?:\.\d+)?)\s*(?:元|块|rmb|cny)"):
        match = re.search(pattern, text, re.I)
        if match:
            return float(match.group(1))
    numbers = [float(number) for number in re.findall(r"\d+(?:\.\d+)?", text)]
    return max(numbers) if numbers else None


def _year(value: Any, now_year: Optional[int] = None) -> Optional[int]:
    number = _number(value)
    if number is None:
        return None
    year = int(number)
    latest = (now_year or datetime.now().year) + 1
    return year if 1990 <= year <= latest else None


def discount_pct(retail_price: Optional[float], price: Optional[float]) -> Optional[float]:
    """(一手价 - 现价) / 一手价；负值表示卖家标价高过全新价。"""
    retail_value = _number(retail_price)
    price_value = _number(price)
    if not retail_value or retail_value <= 0 or not price_value or price_value <= 0:
        return None
    return round((retail_value - price_value) / retail_value * 100, 1)


def bonus_for(discount: Optional[float]) -> int:
    """把折扣率折成 AI 分修正；没有折扣率不修正。"""
    if discount is None:
        return 0
    for threshold, bonus in BONUS_BANDS:
        if discount >= threshold:
            return bonus
    return MIN_BONUS


def coerce_price(value: Any) -> Optional[float]:
    """给「联网查价」这类外部结果复用同一套价格解析。"""
    return _price(value)


def coerce_confidence(value: Any) -> float:
    return _confidence(value)


def apply_external_price(payload: dict, price: Optional[float], basis: str,
                         confidence: float, current_price: Optional[float], *,
                         source: str = "web") -> dict:
    """把联网/手动得到的一手价合并进已有 AI 结论，重新算折扣与修正分。"""
    updated = dict(payload)
    updated["retail_price"] = price
    updated["retail_price_basis"] = (basis or "").strip()[:160] or "联网查价（公开报价）"
    updated["retail_confidence"] = confidence
    return annotate(updated, current_price, source_override=source)


def annotate(payload: dict, price: Optional[float], *,
             now_year: Optional[int] = None,
             source_override: str = "") -> dict:
    """从模型输出里提取一手价信息，并算出折扣率与修正分。

    返回的字段会原样并入 llm_json，前端据此展示；`retail_used=False` 表示
    这次的一手价只展示、不计分（型号缺失、置信度不足或算不出折扣）。

    模型偶尔会把价格只写进 `retail_price_basis`（例如「日常售价约199元」），
    数字字段却留空；这里会从口径文字里兜底提取，并标出来源。
    """
    model = _text(payload.get("product_model"), 80)
    model_conf = _confidence(payload.get("product_model_confidence"))
    year = _year(payload.get("product_year"), now_year)
    basis = _text(payload.get("retail_price_basis"), 120)

    retail = _price(payload.get("retail_price"))
    source = "field" if retail is not None else ""
    if retail is not None and not (MIN_RETAIL_PRICE <= retail <= MAX_RETAIL_PRICE):
        retail = None
        source = ""
    if retail is None and basis:
        candidate = _price(basis)
        if candidate is not None and MIN_RETAIL_PRICE <= candidate <= MAX_RETAIL_PRICE:
            retail = candidate
            source = "basis"
    if source_override:
        source = source_override
    if not basis and retail is not None:
        basis = "AI 估算"

    retail_conf = _confidence(payload.get("retail_confidence"))

    discount = discount_pct(retail, price)
    confidence = min(model_conf, retail_conf)
    used = bool(model and retail and discount is not None and confidence >= MIN_CONFIDENCE)
    bonus = bonus_for(discount) if used else 0

    note = ""
    if retail is not None:
        if not model:
            note = "没识别出具体型号，一手价未计入评分"
        elif discount is None:
            note = "没有现价，算不出折扣率"
        elif confidence < MIN_CONFIDENCE:
            note = f"型号/价格置信度只有 {confidence * 100:.0f}%，未计入评分"
        elif source == "basis":
            note = "一手价取自口径文字"
    elif source == "" and payload.get("retail_price") is not None:
        note = "一手价格式不合理，已忽略"

    return {
        "product_model": model,
        "product_model_confidence": round(model_conf, 2),
        "product_year": year,
        "retail_price": round(retail, 1) if retail is not None else None,
        "retail_price_basis": basis,
        "retail_price_source": source or "none",
        "retail_confidence": round(retail_conf, 2),
        "retail_discount_pct": discount,
        "retail_bonus": bonus,
        "retail_used": used,
        "retail_note": note,
    }
