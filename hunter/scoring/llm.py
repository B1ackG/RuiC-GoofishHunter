"""AI 复核：默认在商品详情里手动触发，输出加减分并进总分。

喂给模型的是商品事实、卖家画像、市场口径、同规格竞品、价格轨迹、热度和规则分。
模型只评价格、成色、卖家和实拍图，给出 ai_delta；不另给 buy/watch/skip 结论。
一手价折扣由服务端折进同一条加减分（见 scoring/retail.py）。

打开「自动复核」后，会在没有扫描、没有评分的闲时逐条复核在跑关注下所有从未复核的在售商品（过期结论留手动复核）。
输出强制 JSON、字段强校验；没配 AI 时规则分照常工作。
"""
from __future__ import annotations

import asyncio
import json
import os
import re
from datetime import datetime
from typing import Any, Optional

import httpx

from hunter import httpclient
from hunter.models import ItemDetail, MarketStats, ScoreResult, SellerInfo
from hunter.scoring import retail, websearch
from hunter.scoring.rules import AI_DELTA_MAX, attribute_tokens, clamp_ai_delta

# v10：AI 负分校准——缺图/信息不全默认 0～-3，只有实锤矛盾或风险才给 -8 以下。
# v9：品牌型号不再拿杂牌 p25 当价格基准，规则按一手价折扣重算价格分。
# v8：规则属性只做初筛；AI 必须重判 attr_match，假命中/不匹配直接藏。
PROMPT_VERSION = "hunter-adj-10"
MAX_TOKENS = 2600
LLM_TIMEOUT = 75
MAX_COMPETITORS = 6
MAX_IMAGES = 5
MAX_DESC_CHARS = 1800
MAX_PROMPT_CHARS = 6000
COMPETITOR_DAYS = 30

SYSTEM = """你是二手数码的老买家兼议价顾问。规则分已经算过价格偏离、成色标签、卖家画像、
新鲜度和字面风险；你只补充规则看不到的部分：描述/实拍里的真实成色、价格是否真划算、
卖家像不像个人、有没有一票否决的硬伤。
不要复述规则分，也不要因为「刚上架」加减分。
规则对商品属性只做初筛（15.6 可能被当成 16 寸、2.5K 当成 2K），你必须按标题、描述、实拍图
逐项重判【关注属性】：实际规格对不上或初筛假命中，attr_match 填 conflict；
刷新率高于关注值算满足（关注 144Hz、实际 165/180/240Hz 是 ok，不是 conflict），低于才算不符。
一项都对不上填 miss。这两种系统会直接从商品库拿掉，不要只靠扣几分。
单纯漏写、看不出写了别的值，才填 absent（漏写不是否决项，不要为漏写加减分）。
没填关注属性则 attr_match 填 ok。
如果用户随消息附了商品实拍图，必须核对图片与文字是否一致（外观、接口、屏幕、拆修痕迹）；
图片看不清或没有图就直说，不要编造型号、成色或瑕疵。
先认机器再估价：从标题、描述和实拍图（包装盒、机身标识、设置页）确认品牌 + 系列 + 代数 + 存储配置，
再给出这个配置在官方渠道/主流电商的全新整机参考价（一手价，人民币）。
认不出型号、拿不准配置或不知道当前一手价，就把 product_model / retail_price 填 null，不要猜；
卖家填的「原价」不可信，二手竞品价、配件价也不能当一手价。
如果口径里写了价格，retail_price 必须填同一个数字；约数也填数字（在口径里注明「约」），
不要只在文字里写价、把数字字段留空。
一手价折扣由系统另算并折进 ai_delta，你在 ai_delta 里不要重复加减折扣。
老机型折得深是正常折旧，新机型接近一手价才说明不划算。
品牌型号与杂牌分开看：如果你认出品牌 + 型号（product_model 置信度 ≥0.55），价格是否划算
看它相对同型号一手价的折扣，不要拿混着白牌/杂牌的「同规格下四分位」当基准；品牌货标价
高于全市场 p25 很正常，不要仅凭这一点给负分或写「价格不划算」。品牌型号的折扣修正和
品牌溢价由系统另算，不要在 ai_delta 里重复给品牌或折扣加分；只有型号造假、白牌冒充品牌、
成色不符、卖家像商家、有硬伤时才扣分。白牌/无品牌/DIY 组装屏不算品牌，仍按杂牌行情判断。
如果附了卖家回复，要判断对方是否正面回答了问题、有没有前后矛盾，并据此更新加减分。
如果【本关注标准】不是「没有单独标准」，必须优先遵守其中的必须满足和一票否决。
ai_delta 是一条总分修正，必须和文字结论同量级：summary/risks/image_findings 已经写得很差，
就不能只给 -4、-6。服务端会裁到 -20～+12。按最严重的一条定档，多条风险就取更负的一档：
- +8～+12：成色好过标注、实拍清楚对得上、价格明显划算、卖家像靠谱个人；
- +3～+7：有额外把握，但不是捡漏；
- 0～-3：信息不足或没有新信息——没实拍、图看不清、关键信息没写、只是还没发现实锤；
  缺图/漏写只列进 missing_info 去问卖家，不要当减分项，默认给 0，最多 -3；
- -4～-7：有轻度疑点但还不是实锤（成色描述略虚、卖家画像一般、需要再确认的点较多），
  文字里也只是「建议再确认」；
- -8～-14：有实锤的明显不该聊——成色名不副实、实拍与描述对不上、卖家明显像商家、
  价格相对同型号一手价明显不划算（品牌型号对照同型号一手价折扣，别拿杂牌 p25 判不划算）、
  标题/描述/图片参数互相打架（例如 1K vs 2K、尺寸对不上）；
- -15～-20：多处实锤风险叠加，或很可能货不对板/暗病，但还没钉死硬伤；
- hard=true：图里或描述能确认进水/大修/有锁/非原装/货不对板。
  参数自相矛盾且能判断不是同一台机器，也算货不对板。
只有出现具体矛盾、实拍证据或明确风险时，才能给到 -8 及以下；只是「图看不清、关键信息缺失、
还没发现实锤」一律 0～-3，禁止因为缺图或信息少就给 -8～-14。
已经列出多条实锤风险、成色对不上或参数打架时，禁止用小幅负数敷衍。
不要为了凑分给大额正分。只输出 JSON，不要任何解释文字。"""

USER_TEMPLATE = """请评估这条闲鱼商品，只输出严格 JSON：
{{
  "ai_delta": -20到12的整数,
  "hard": false,
  "attr_match": "ok|absent|conflict|miss",
  "attr_note": "哪一项对不上或假命中；没问题给空字符串",
  "confidence": 0.0-1.0,
  "product_model": "品牌+系列+代数+存储配置；认不出填 null",
  "product_model_confidence": 0.0-1.0,
  "product_year": 发布年份整数或 null,
  "retail_price": 同配置全新整机一手价（元，整数；约数也填）或 null,
  "retail_price_basis": "一手价口径：官方首发价 / 当前官方价 / 主流电商价 / 估算",
  "retail_confidence": 0.0-1.0,
  "condition": "你对实际成色的一句话判断",
  "image_findings": ["从实拍图里看到的疑点或与描述不一致的地方；没图/没发现给空数组"],
  "reply_analysis": "卖家回复是否可信、有没有回避问题（一句话）；没有回复就给空字符串",
  "missing_info": ["必须问卖家才能确认的信息"],
  "risks": ["描述或图片里可能藏着的风险"],
  "ask_seller": "下一句该问什么（一句话，具体）",
  "summary": "给买家的一句话说明"
}}

【商品】
标题：{title}
标价：¥{price}｜原价（卖家填，不可信）：{original_price}｜运费：{transport_fee}｜地区：{area}
规格：{spec}｜成色：{condition_label}｜拆修：{repair_label}｜版本：{version_label}
发布：{publish_text}

【一手价】
先认型号，再给同配置全新整机价；认不出就填 null，别拿卖家填的原价或二手竞品价顶替。
价格必须填进 retail_price；口径里写了价，数字字段就不能是 null。
折扣率 =（一手价 − 标价）/ 一手价，只作旁证：老机型折得深正常，新机型接近一手价要警惕；
折扣修正由系统折进 ai_delta，不要在 ai_delta 里重复加减。
认出品牌型号时，标价高于全市场下四分位不代表不划算——样本混着白牌/杂牌；
品牌型号按同型号一手价折扣判断，别拿杂牌 p25 压它，也别在 ai_delta 里重复加品牌/折扣分。

【卖家】
{seller_block}

【市场口径】
{market_block}

【同规格竞品】（近 {comp_days} 天在售，最多 {comp_n} 条，按价格从低到高；样本少于 4 条时不要据此改判）
{competitor_block}

【价格轨迹】
{track_block}

【热度】
{heat_block}

【规则分】
{score_block}

【关注属性】
{attr_block}

【本关注标准】
{criteria_block}

【实拍图】
{image_block}

【描述】
{desc_block}

【卖家回复】
{reply_block}
"""


def _api_key(settings: dict[str, str]) -> str:
    return (
        settings.get("llm_api_key")
        or os.getenv("HUNTER_LLM_API_KEY")
        or os.getenv("DEEPSEEK_API_KEY")
        or os.getenv("OPENAI_API_KEY")
        or ""
    )


def enabled(settings: dict[str, str]) -> bool:
    return settings.get("llm_enabled", "1") == "1" and bool(_api_key(settings))


def is_official_deepseek(base_url: str) -> bool:
    return websearch.is_official_deepseek(base_url)


def _message_text(payload: dict) -> str:
    """DeepSeek 默认开 thinking 时，答案可能在 reasoning_content 而 content 为空。"""
    choices = payload.get("choices") or []
    if not choices:
        return ""
    message = choices[0].get("message") or {}
    for key in ("content", "reasoning_content"):
        text = _stringify_content(message.get(key))
        if text:
            return text
    return ""


def _stringify_content(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        parts: list[str] = []
        for part in value:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict) and part.get("text"):
                parts.append(str(part["text"]))
        return "".join(parts).strip()
    return ""


def build_request(model: str, prompt: str, base_url: str,
                  images: Optional[list[str]] = None) -> dict[str, Any]:
    user_content: Any = prompt
    if images:
        user_content = [{"type": "text", "text": prompt}]
        user_content.extend(
            {"type": "image_url", "image_url": {"url": url}}
            for url in images[:MAX_IMAGES]
        )
    body: dict[str, Any] = {
        "model": model,
        "temperature": 0.2,
        "max_tokens": MAX_TOKENS,
        "messages": [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": user_content},
        ],
    }
    # V4 Flash 默认 thinking=high，700 token 会被推理占满，content 经常是空的。
    if is_official_deepseek(base_url):
        body["thinking"] = {"type": "disabled"}
        body["response_format"] = {"type": "json_object"}
    return body


# --------------------------------------------------------------------------- 分块渲染
def _money(value: Any) -> str:
    try:
        return f"{float(value):,.0f}"
    except (TypeError, ValueError):
        return "未知"


def _days_since(value: Any) -> Optional[int]:
    if not value:
        return None
    try:
        return max(0, (datetime.now() - datetime.fromisoformat(str(value))).days)
    except (TypeError, ValueError):
        return None


def _seller_block(seller: Optional[SellerInfo]) -> str:
    if not seller:
        return "未知（没有抓到卖家画像）"
    parts = [seller.nick or "匿名"]
    if seller.credit_text:
        parts.append(seller.credit_text)
    elif seller.credit_level is not None:
        parts.append(f"信用等级 {seller.credit_level}")
    if seller.reg_days is not None:
        parts.append(f"注册 {seller.reg_days / 365:.1f} 年")
    if seller.item_count is not None:
        parts.append(f"在售 {seller.item_count} 件")
    if seller.sold_count is not None:
        parts.append(f"已售 {seller.sold_count} 件")
    if seller.reply_ratio is not None:
        parts.append(f"24h 回复率 {seller.reply_ratio:.0f}%")
    if seller.good_ratio is not None:
        rated = f"（{seller.rate_total} 条评价）" if seller.rate_total else ""
        parts.append(f"好评率 {seller.good_ratio:.0f}%{rated}")
    if seller.zhima:
        parts.append("芝麻认证")
    if seller.real_name:
        parts.append("实人认证")
    if seller.city:
        parts.append(seller.city)
    line = "、".join(parts)
    if seller.tags:
        line += "\n标签：" + "、".join(seller.tags[:4])
    if seller.profile_summary:
        line += "\n" + seller.profile_summary[:800]
    elif seller.listings or seller.ratings:
        from hunter.goofish.parsers import seller_story

        story = seller_story(seller.listings, seller.ratings)
        if story:
            line += "\n" + story[:800]
    return line


def _market_desc(market: MarketStats) -> str:
    if not market.ready:
        return market.basis or "样本不足"
    # 手动复核是从 scores 表反推 MarketStats，历史数据可能没有 p75
    parts = [market.basis] if market.basis else []
    parts.append(f"中位 ¥{market.median:,.0f}")
    if market.p25 is not None and market.p75 is not None:
        parts.append(f"四分位 ¥{market.p25:,.0f}–¥{market.p75:,.0f}")
    return "，".join(parts)


def _market_block(market: MarketStats, price: Optional[float]) -> str:
    lines = [_market_desc(market)]
    if market.count:
        lines.append(f"有效样本 {market.count} 个")
    if market.minimum is not None and market.maximum is not None:
        lines.append(f"区间 ¥{market.minimum:,.0f}–¥{market.maximum:,.0f}")
    if price and market.p25:
        diff = (market.p25 - price) / market.p25 * 100
        trend = "低" if diff >= 0 else "高"
        lines.append(f"现价较下四分位{trend} {abs(diff):.1f}%")
    elif price and market.median:
        diff = (market.median - price) / market.median * 100
        trend = "低" if diff >= 0 else "高"
        lines.append(f"现价较中位{trend} {abs(diff):.1f}%")
    return "｜".join(lines)


def _competitor_block(competitors: Optional[list[dict]], limit: int) -> str:
    rows = [row for row in (competitors or []) if row.get("price")][: max(0, limit)]
    if not rows:
        return "无同规格竞品，别拿它当基准。"
    lines: list[str] = []
    for row in rows:
        labels = row.get("labels") or row.get("labels_json") or {}
        if not isinstance(labels, dict):
            labels = {}
        bits = [f"¥{_money(row.get('price'))}"]
        spec = row.get("spec_key") or ""
        if spec:
            bits.append(spec)
        if labels.get("成色"):
            bits.append(str(labels["成色"]))
        if labels.get("拆修和功能"):
            bits.append(str(labels["拆修和功能"]))
        if row.get("want_cnt") is not None:
            bits.append(f"想要 {row['want_cnt']}")
        days = _days_since(row.get("publish_at"))
        if days is not None:
            bits.append(f"{days} 天前发布")
        if row.get("seller_nick"):
            bits.append(str(row["seller_nick"]))
        title = str(row.get("title") or "").strip()
        if title:
            bits.append(title[:18])
        lines.append("- " + " · ".join(bits))
    return "\n".join(lines)


def _track_block(track: Optional[dict], max_points: Optional[int] = None) -> str:
    if not track or not track.get("samples"):
        return "还没有价格轨迹（只见过一次或没有历史快照）。"
    points = track.get("points") or []
    if max_points:
        points = points[:max_points]
    parts = [
        f"样本 {track['samples']} 次",
        f"首价 ¥{_money(track.get('first_price'))} → 现价 ¥{_money(track.get('current_price'))}",
    ]
    if track.get("min_price") is not None and track.get("max_price") is not None:
        parts.append(f"最低 ¥{_money(track['min_price'])} / 最高 ¥{_money(track['max_price'])}")
    if track.get("drop_count"):
        parts.append(f"降价 {track['drop_count']} 次")
    if track.get("rise_count"):
        parts.append(f"涨价 {track['rise_count']} 次")
    if track.get("list_days") is not None:
        parts.append(f"在售 {track['list_days']} 天")
    if track.get("want_from") is not None and track.get("want_to") is not None:
        parts.append(f"想要 {track['want_from']}→{track['want_to']}")
    line = "｜".join(parts)
    if points:
        trail = " › ".join(f"{point.get('day', '')} ¥{_money(point.get('price'))}" for point in points)
        line += f"\n采样：{trail}"
    return line


def _heat_block(item: Optional[dict]) -> str:
    if not item:
        return "未知"
    parts: list[str] = []
    if item.get("browse_cnt") is not None:
        parts.append(f"浏览 {item['browse_cnt']}")
    if item.get("collect_cnt") is not None:
        parts.append(f"收藏 {item['collect_cnt']}")
    if item.get("want_cnt") is not None:
        parts.append(f"想要 {item['want_cnt']}")
    browse, want = item.get("browse_cnt"), item.get("want_cnt")
    if browse and want:
        parts.append(f"想要/浏览 {want / browse * 100:.1f}%")
    return " · ".join(parts) or "未知"


def _as_json(value: Any, fallback: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return fallback
    return value if value is not None else fallback


def _score_block(result: ScoreResult) -> str:
    parts = [f"规则分 {result.score}（{result.verdict}）"]
    breakdown = _as_json(result.breakdown, {})
    reasons = _as_json(result.reasons, [])
    flags = _as_json(result.flags, [])
    if isinstance(breakdown, dict) and breakdown:
        # 「封顶」是汇总项，别挤掉真正的维度；封顶原因已经在 reasons 里
        dims = [(label, value) for label, value in breakdown.items() if label != "封顶"]
        top = sorted(dims, key=lambda pair: abs(float(pair[1])), reverse=True)[:4]
        parts.append("构成：" + "、".join(f"{label} {value:+.1f}" for label, value in top))
    if isinstance(reasons, list) and reasons:
        parts.append("依据：" + "；".join(str(reason) for reason in reasons[:6]))
    if isinstance(flags, list) and flags:
        parts.append("标记：" + "、".join(str(flag) for flag in flags[:6]))
    parts.append("规则分已含价格/成色标签/卖家/新鲜度/字面风险；属性只是初筛，你必须按实际规格重判 attr_match")
    return "\n".join(parts)


def _attr_block(attributes: str, result: ScoreResult) -> str:
    tokens = attribute_tokens(attributes)
    if not tokens:
        return "本关注没有填商品属性。attr_match 填 ok，attr_note 留空。"
    rule_state = result.match_state or "ok"
    return (
        f"用户要的属性（逐项核对）：{' / '.join(tokens)}\n"
        f"规则初筛 match_state={rule_state}。"
        "15.6/16.1≈16 寸、2.5K≈2K 只是初筛容差，不是终判。"
        "刷新率高于关注值算满足（关注 144Hz、实际 165/180/240Hz 是 ok），低于才算不符。"
        "实际是 15.6 却关注 16 寸、标题 1K 描述 2K、图片规格对不上 → conflict；"
        "一项都对不上 → miss；有命中只是漏写 → absent；确实是这台 → ok。"
    )


def _criteria_block(text: str) -> str:
    cleaned = (text or "").strip()
    if not cleaned:
        return "没有单独标准，按通用二手数码口径判断。"
    return cleaned[:1200]


def _desc_block(text: str, limit: int) -> str:
    text = (text or "").strip()
    if not text:
        return "（无描述）"
    if len(text) <= limit:
        return text
    head = int(limit * 2 / 3)
    tail = max(0, limit - head)
    return f"{text[:head]}\n……\n{text[-tail:]}" if tail else text[:head]


def _image_block(count: int) -> str:
    if count <= 0:
        return "没有可用实拍图（只能依据文字判断，不要把图片里可能有的细节当成已知）。"
    return (
        f"共 {count} 张实拍图已随本条消息附上。逐张核对：外观磕碰/划痕、屏幕与边框、"
        "接口和标签、拆修痕迹、是否与描述一致；看不清的写进 missing_info，不要猜。"
    )


def _reply_block(seller_reply: str, history: Optional[list[dict]]) -> str:
    lines: list[str] = []
    for entry in (history or [])[-8:]:
        role = entry.get("role")
        text = str(entry.get("text") or "").strip()
        if role == "seller" and text:
            lines.append(f"卖家：{text[:300]}")
        elif role == "ai":
            payload = entry.get("payload") or {}
            summary = str(payload.get("summary") or text or "").strip()
            question = str(payload.get("ask_seller") or "").strip()
            if summary or question:
                line = f"你上一轮：{summary[:200]}" if summary else "你上一轮："
                if question:
                    line += f"（当时建议问：{question[:100]}）"
                lines.append(line)
    if seller_reply:
        lines.append(f"卖家（新回复）：{seller_reply[:800]}")
    if not lines:
        return "（还没问过卖家；如果需要，在 ask_seller 里给出第一句）"
    return "\n".join(lines)


def _render(
    *,
    title: str,
    price: Optional[float],
    original_price: Optional[float],
    transport_fee: Optional[float],
    area: str,
    spec: str,
    condition_label: str,
    repair_label: str,
    version_label: str,
    publish_text: str,
    seller_block: str,
    market_block: str,
    competitor_block: str,
    comp_n: int,
    track_block: str,
    heat_block: str,
    score_block: str,
    attr_block: str,
    image_block: str,
    desc_block: str,
    reply_block: str,
    criteria_block: str,
) -> str:
    return USER_TEMPLATE.format(
        title=title,
        price=_money(price),
        original_price=_money(original_price) if original_price else "未知",
        transport_fee="包邮" if transport_fee == 0 else (
            f"¥{_money(transport_fee)}" if transport_fee else "未知"
        ),
        area=area or "未知",
        spec=spec or "未知",
        condition_label=condition_label or "未标注",
        repair_label=repair_label or "未标注",
        version_label=version_label or "未标注",
        publish_text=publish_text,
        seller_block=seller_block,
        market_block=market_block,
        competitor_block=competitor_block,
        comp_days=COMPETITOR_DAYS,
        comp_n=comp_n,
        track_block=track_block,
        heat_block=heat_block,
        score_block=score_block,
        attr_block=attr_block,
        image_block=image_block,
        desc_block=desc_block,
        reply_block=reply_block,
        criteria_block=criteria_block,
    )


def build_prompt(
    *,
    title: str,
    price: Optional[float],
    detail: Optional[ItemDetail],
    seller: Optional[SellerInfo],
    market: MarketStats,
    result: ScoreResult,
    item: Optional[dict] = None,
    track: Optional[dict] = None,
    competitors: Optional[list[dict]] = None,
    competitor_limit: int = MAX_COMPETITORS,
    images: Optional[list[str]] = None,
    seller_reply: str = "",
    history: Optional[list[dict]] = None,
    criteria: str = "",
    attributes: str = "",
) -> str:
    labels = detail.labels if detail else {}
    item = item or {}
    desc_text = (detail.desc if detail else "") or item.get("desc") or ""
    publish_at = item.get("publish_at") or (detail.publish_at if detail else None)
    days = _days_since(publish_at)
    publish_text = (
        f"{days} 天前发布（{str(publish_at)[5:16].replace('T', ' ')}）"
        if days is not None and publish_at else "未知"
    )
    render_args = dict(
        title=(title or item.get("title") or "")[:60],
        price=price if price is not None else item.get("price"),
        original_price=item.get("original_price") or (detail.original_price if detail else None),
        transport_fee=item.get("transport_fee") if item.get("transport_fee") is not None else (
            detail.transport_fee if detail else None
        ),
        area=item.get("area") or (detail.area if detail else "") or "",
        spec=(detail.spec if detail else "") or item.get("spec_key") or "",
        condition_label=labels.get("成色") or "",
        repair_label=labels.get("拆修和功能") or "",
        version_label=labels.get("版本") or "",
        publish_text=publish_text,
        seller_block=_seller_block(seller),
        market_block=_market_block(market, price),
        comp_n=min(len(competitors or []), max(0, competitor_limit)),
        heat_block=_heat_block(item),
        score_block=_score_block(result),
        attr_block=_attr_block(attributes, result),
        image_block=_image_block(min(len(images or []), MAX_IMAGES)),
        reply_block=_reply_block(seller_reply, history),
        criteria_block=_criteria_block(criteria),
    )

    def render(comp_block: str, track_block: Optional[dict], desc_limit: int) -> str:
        return _render(
            **render_args,
            competitor_block=comp_block,
            track_block=_track_block(track_block),
            desc_block=_desc_block(desc_text, desc_limit),
        )

    # 预算不够时的裁剪顺序：竞品 → 描述 → 轨迹 → 硬截断
    competitor_block = _competitor_block(competitors, competitor_limit)
    prompt = render(competitor_block, track, MAX_DESC_CHARS)
    if len(prompt) > MAX_PROMPT_CHARS and competitors:
        competitor_block = _competitor_block(competitors, 2)
        prompt = render(competitor_block, track, MAX_DESC_CHARS)
    if len(prompt) > MAX_PROMPT_CHARS:
        competitor_block = "（竞品过多，已省略）"
        prompt = render(competitor_block, track, MAX_DESC_CHARS)
    if len(prompt) > MAX_PROMPT_CHARS:
        prompt = render(competitor_block, track, 800)
    if len(prompt) > MAX_PROMPT_CHARS:
        prompt = _render(**render_args, competitor_block=competitor_block,
                         track_block=_track_block(track, max_points=4),
                         desc_block=_desc_block(desc_text, 800))
    return prompt[:MAX_PROMPT_CHARS]


def parse_json(text: str) -> Optional[dict]:
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.MULTILINE).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, re.DOTALL)
        if match:
            try:
                return json.loads(match.group())
            except json.JSONDecodeError:
                return None
    return None


# --------------------------------------------------------------------------- 输出强校验
_LIST_FIELDS = ("missing_info", "risks", "image_findings")
_TEXT_FIELDS = ("condition", "ask_seller", "summary", "reply_analysis", "attr_note")
_ATTR_MATCH_STATES = frozenset({"ok", "absent", "conflict", "miss"})
_TRUE = {"1", "true", "yes", "y", "hard", "是", "真"}


def _clamp(value: Any, low: float, high: float, cast=float) -> Optional[float]:
    try:
        number = cast(value)
    except (TypeError, ValueError):
        return None
    return max(low, min(high, number))


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value or "").strip().lower() in _TRUE


def apply_retail_delta(payload: dict) -> dict:
    """把一手折扣 ±6 折进 ai_delta，再裁到 [-20, +12]。"""
    updated = dict(payload)
    hard = bool(updated.get("hard"))
    base = updated.get("ai_delta_base")
    if base is None:
        base = updated.get("ai_delta")
    if base is None:
        updated["ai_delta"] = None
        return updated
    bonus = int(updated.get("retail_bonus") or 0) if updated.get("retail_used") else 0
    updated["ai_delta_base"] = int(base)
    updated["ai_delta"] = clamp_ai_delta(int(base) + bonus, hard=hard)
    return updated


def contribution(payload: Optional[dict], *, stale: bool = False) -> tuple[int, bool]:
    """未过期且带 ai_delta 的复核才并进总分；旧结论（只有 verdict）忽略。"""
    if stale or not payload or payload.get("error"):
        return 0, False
    if payload.get("ai_delta") is None:
        return 0, False
    hard = _as_bool(payload.get("hard"))
    return clamp_ai_delta(payload.get("ai_delta"), hard=hard), hard


def attr_override(payload: Optional[dict], *, stale: bool = False) -> Optional[str]:
    """AI 终判为 conflict/miss 时覆盖规则初筛；过期或失败不覆盖。"""
    if stale or not payload or payload.get("error"):
        return None
    state = str(payload.get("attr_match") or "").strip().lower()
    return state if state in ("conflict", "miss") else None


BRAND_MIN_CONFIDENCE = 0.55
_WHITE_LABEL_RE = re.compile(r"无品牌|白牌|杂牌|公模|diy|组装|山寨|通用|未知", re.IGNORECASE)


def brand_signal(payload: Optional[dict], *, stale: bool = False) -> Optional[dict]:
    """AI 认出的品牌型号信号：型号置信度够、且不是白牌/DIY 才算。

    有可用一手价（retail_used）时带 discount_pct，规则据此按同型号折扣重算价格分；
    没有一手价时 discount_pct 为 None，规则只给小额品牌识别加分。
    过期、报错、低置信度、白牌都不参与，避免 AI 旧结论或杂牌冒充影响分数。
    """
    if stale or not payload or payload.get("error"):
        return None
    model = str(payload.get("product_model") or "").strip()
    if not model or len(model) > 80 or _WHITE_LABEL_RE.search(model):
        return None
    confidence = retail.coerce_confidence(payload.get("product_model_confidence"))
    if confidence < BRAND_MIN_CONFIDENCE:
        return None
    discount: Optional[float] = None
    if payload.get("retail_used") and payload.get("retail_discount_pct") is not None:
        try:
            discount = float(payload.get("retail_discount_pct"))
        except (TypeError, ValueError):
            discount = None
    return {
        "model": model,
        "model_confidence": round(confidence, 2),
        "discount_pct": discount,
    }


def normalize_payload(parsed: dict, *, model: str,
                      price: Optional[float] = None) -> dict:
    """把模型的自由输出收敛成前端和决策层能直接用的结构。"""
    payload = dict(parsed)
    payload.pop("verdict", None)
    payload.pop("invalid_verdict", None)
    payload["confidence"] = _clamp(payload.get("confidence"), 0.0, 1.0) or 0.0
    payload["hard"] = _as_bool(payload.get("hard"))
    attr_match = str(payload.get("attr_match") or "").strip().lower()
    payload["attr_match"] = attr_match if attr_match in _ATTR_MATCH_STATES else "ok"
    raw_delta = payload.get("ai_delta")
    if raw_delta is None and payload.get("ai_score") is not None:
        # 旧模型偶发仍给 0-100 分：映射成加减分，避免整次复核作废
        score = _clamp(payload.get("ai_score"), 0, 100, cast=int)
        raw_delta = 0 if score is None else int(round((score - 50) * AI_DELTA_MAX / 50))
    if raw_delta is None:
        payload["ai_delta"] = None
        payload["error"] = "模型没有返回 ai_delta"
    else:
        payload["ai_delta"] = clamp_ai_delta(raw_delta, hard=payload["hard"])
        payload["ai_delta_base"] = payload["ai_delta"]
        payload.pop("error", None)
    for key in _LIST_FIELDS:
        values = payload.get(key)
        if not isinstance(values, list):
            payload[key] = []
            continue
        seen: list[str] = []
        for value in values:
            text = str(value).strip()[:120]
            if text and text not in seen:
                seen.append(text)
        payload[key] = seen[:8]
    for key in _TEXT_FIELDS:
        if payload.get(key) is not None:
            payload[key] = str(payload[key]).strip()[:300]

    # 一手价与折扣：折扣率由服务端按现价重算，折进同一条 ai_delta。
    retail_info = retail.annotate(payload, price)
    payload.update(retail_info)
    payload = apply_retail_delta(payload)

    payload["prompt_version"] = PROMPT_VERSION
    payload["model"] = model
    return payload


async def _post(client: httpx.AsyncClient, url: str, body: dict, headers: dict) -> dict:
    response = await client.post(url, json=body, headers=headers)
    response.raise_for_status()
    return response.json()


async def adjudicate(
    *,
    title: str,
    price: Optional[float],
    detail: Optional[ItemDetail],
    seller: Optional[SellerInfo],
    market: MarketStats,
    result: ScoreResult,
    settings: dict[str, str],
    item: Optional[dict] = None,
    track: Optional[dict] = None,
    competitors: Optional[list[dict]] = None,
    images: Optional[list[str]] = None,
    seller_reply: str = "",
    history: Optional[list[dict]] = None,
    criteria: str = "",
    attributes: str = "",
) -> Optional[dict[str, Any]]:
    if not enabled(settings):
        return None
    base_url = (settings.get("llm_base_url") or "https://api.deepseek.com").rstrip("/")
    model = settings.get("llm_model") or "deepseek-flash"
    headers = {
        "Authorization": f"Bearer {_api_key(settings)}",
        "Content-Type": "application/json",
    }
    try:
        prompt = build_prompt(
            title=title, price=price, detail=detail, seller=seller, market=market, result=result,
            item=item, track=track, competitors=competitors,
            competitor_limit=max(1, min(int(settings.get("llm_competitor_n") or MAX_COMPETITORS), 8)),
            images=images, seller_reply=seller_reply, history=history, criteria=criteria,
            attributes=attributes,
        )
        sent_images = min(len(images or []), MAX_IMAGES)
        body = build_request(model, prompt, base_url, images=images)
        url = f"{base_url}/chat/completions"
        vision_fallback = ""
        async with httpclient.async_client(timeout=LLM_TIMEOUT) as client:
            try:
                payload = await _post(client, url, body, headers)
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                if images and status in (400, 413, 415, 422):
                    # 模型/网关不支持图片：退回纯文本再问一次，不让整条复核失败
                    vision_fallback = f"HTTP {status}: {(exc.response.text or '')[:160]}"
                    sent_images = 0
                    body = build_request(model, prompt, base_url, images=None)
                    payload = await _post(client, url, body, headers)
                elif status == 429 or status >= 500:
                    await asyncio.sleep(0.6)
                    payload = await _post(client, url, body, headers)
                else:
                    raise
            except (httpx.TimeoutException, httpx.ConnectError):
                await asyncio.sleep(0.6)
                payload = await _post(client, url, body, headers)
        content = _message_text(payload)
        parsed = parse_json(content)
        if not parsed:
            return {
                "error": "模型没返回合法 JSON",
                "prompt_version": PROMPT_VERSION,
                "model": model,
                "images_used": sent_images,
                "raw": content[:300],
            }
        normalized = normalize_payload(
            parsed, model=model,
            price=price if price is not None else (item or {}).get("price"),
        )
        normalized["images_used"] = sent_images
        if vision_fallback:
            normalized["vision_fallback"] = True
            normalized["vision_error"] = vision_fallback
        return normalized
    except httpx.HTTPStatusError as exc:
        detail_text = (exc.response.text or "")[:300]
        return {
            "error": f"HTTP {exc.response.status_code}: {detail_text}",
            "prompt_version": PROMPT_VERSION,
            "model": model,
        }
    except Exception as exc:  # noqa: BLE001 - AI 失败不应该打断采集
        return {"error": f"{type(exc).__name__}: {exc}", "prompt_version": PROMPT_VERSION, "model": model}


PRICE_SYSTEM = """你是比价助手。只根据给出的搜索结果，判断某型号的全新一手价（人民币）。
只采用明确指向该型号/同系列的整机全新价格；配件、二手、其他型号、套装加价都不要。
只认人民币、中国大陆渠道；优先当前到手价/日常售价，不要用首发价、历史最低价或二手价。
优先采信京东自营、天猫官方店、品牌官网；多个来源取最常见或中位数，并在口径里写明。
搜索结果里没有可靠价格就填 null，不要猜。只输出 JSON，不要解释。"""

PRICE_TEMPLATE = """型号：{model}
商品标题：{title}
当前标价：¥{price}（只作上下文，不要把它当成一手价）

搜索结果：
{results}

只输出严格 JSON：
{{
  "retail_price": 数字或 null,
  "retail_price_basis": "来源与口径，例如：京东自营 ¥99.9（2026-12 公开报价）",
  "retail_confidence": 0.0-1.0,
  "source_url": "最可靠结果的链接，没有就空字符串"
}}"""


async def extract_retail_price(*, model_name: str, results: list[dict],
                               settings: dict[str, str], title: str = "",
                               price: Optional[float] = None) -> Optional[dict[str, Any]]:
    """从搜索结果里提取该型号的全新一手价；只返回通过基本校验的价格。"""
    if not enabled(settings) or not results or not model_name.strip():
        return None
    base_url = (settings.get("llm_base_url") or "https://api.deepseek.com").rstrip("/")
    model = settings.get("llm_model") or "deepseek-flash"
    prompt = PRICE_TEMPLATE.format(
        model=model_name.strip()[:120],
        title=(title or "").strip()[:120] or "未知",
        price=_money(price) if price else "未知",
        results=websearch.format_results(results),
    )
    body: dict[str, Any] = {
        "model": model,
        "temperature": 0.1,
        "max_tokens": 600,
        "messages": [
            {"role": "system", "content": PRICE_SYSTEM},
            {"role": "user", "content": prompt},
        ],
    }
    if is_official_deepseek(base_url):
        body["thinking"] = {"type": "disabled"}
        body["response_format"] = {"type": "json_object"}
    headers = {
        "Authorization": f"Bearer {_api_key(settings)}",
        "Content-Type": "application/json",
    }
    async with httpclient.async_client(timeout=LLM_TIMEOUT) as client:
        payload = await _post(client, f"{base_url}/chat/completions", body, headers)
    parsed = parse_json(_message_text(payload))
    if not parsed:
        return None
    value = retail.coerce_price(parsed.get("retail_price"))
    if value is None or not (retail.MIN_RETAIL_PRICE <= value <= retail.MAX_RETAIL_PRICE):
        return None
    confidence = retail.coerce_confidence(parsed.get("retail_confidence"))
    basis = re.sub(r"\s+", " ", str(parsed.get("retail_price_basis") or "")).strip()[:160]
    source_url = str(parsed.get("source_url") or "").strip()[:300]
    if not source_url.startswith(("http://", "https://")):
        source_url = ""
    return {
        "retail_price": round(value, 2),
        "retail_price_basis": basis or "联网查价（公开报价）",
        "retail_confidence": confidence,
        "source_url": source_url,
    }


async def generate_criteria(*, name: str, keyword: str = "", note: str = "",
                            settings: dict[str, str]) -> str:
    """根据关注名/属性/备注生成一份给复核模型用的分析标准，不是 JSON。"""
    if not enabled(settings):
        return ""
    base_url = (settings.get("llm_base_url") or "https://api.deepseek.com").rstrip("/")
    model = settings.get("llm_model") or "deepseek-flash"
    prompt = (
        "你是二手交易分析标准的作者。根据关注名称、商品属性和备注，写一份给复核模型用的"
        "【分析标准】（中文，400–800 字）。必须包含四段：必须满足、一票否决、可以妥协、问卖家什么。"
        "不要 Markdown 标题堆砌，不要 JSON。\n"
        f"关注名：{name}\n"
        f"属性：{keyword or '（无）'}\n"
        f"备注：{note or '（无）'}\n"
    )
    body: dict[str, Any] = {
        "model": model,
        "temperature": 0.4,
        "max_tokens": 1200,
        "messages": [{"role": "user", "content": prompt}],
    }
    if is_official_deepseek(base_url):
        body["thinking"] = {"type": "disabled"}
    headers = {
        "Authorization": f"Bearer {_api_key(settings)}",
        "Content-Type": "application/json",
    }
    async with httpclient.async_client(timeout=LLM_TIMEOUT) as client:
        payload = await _post(client, f"{base_url}/chat/completions", body, headers)
    text = _message_text(payload).strip()
    text = re.sub(r"^```(?:\w+)?\s*|\s*```$", "", text, flags=re.MULTILINE).strip()
    return text[:4000]
