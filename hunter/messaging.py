"""AI 私聊话术：给高分商品的开场白 + 卖家回复的建议草稿。

设计要点（模仿 BossHunter 的 ai/greeter + monitor._generate_auto_reply，但更克制）：
- 只生成文本，**不在这里发送**。真实发送只走 Pipeline.send_message，且默认关。
- 复用 scoring/llm.py 的 OpenAI 兼容调用（同一个 base_url / key / model），不引入新依赖。
- 买家视角：像真实买家在手机上打字，问成色/瑕疵/价格，不吹不编，字数克制。
- AI 失败返回 None，绝不阻断调用方；风格/长度可经 settings 调整。

本模块刻意不写数据库——落库在 pipeline 层完成，方便测试和无副作用预览。
"""
from __future__ import annotations

import asyncio
import json
import re
from typing import Any, Optional

import httpx

from hunter.scoring import llm

# 话术上限，比 contact_max_len 更严一点，留出人工编辑空间
MAX_GREETING_CHARS = 300
MAX_REPLY_CHARS = 300

GREETING_SYSTEM = """你是一个二手数码产品的老买家，正在闲鱼上和卖家私聊。
你发的每一句话都要像真人在手机上打字：简短、口语、具体，一句话说完就停。
绝对不要写推销腔、行业金句、口号，不要总结，不要替对方做决定。
只输出要发送的消息正文，不要加引号、解释或任何标记。"""

GREETING_TEMPLATE = """请写一条给闲鱼卖家的开场白，目的是核实这台机器值不值得买。

【商品】
标题：{title}
标价：¥{price}｜地区：{area}
成色：{condition}｜拆修：{repair}｜规格：{spec}
描述：{desc}

【卖家】
{profile}

【行情参考】
{market}

【AI 复核意见】
{verdict}
{criteria}

要求：
1. 40-90 字，最多 3 个短句；像买家随口问的，不要客套堆砌。
2. 优先问一个最影响成交的具体点（成色/拆修/是否原装/配件/最低价），别一次问一堆。
3. 有市场价依据且明显偏低时，可以克制地提一句「预算」或「心理价」，但不要劈头盖脸砍价、不要断言对方有问题。
4. 不要用「您好」开头之后的长篇自我介绍，不要说「方便聊聊吗」这类空话。
5. 不得捏造我没有的经历，不得编造商品没有的参数；只引用上面给出的信息。
{style_line}
只输出消息正文。"""

REPLY_SYSTEM = GREETING_SYSTEM

REPLY_TEMPLATE = """请根据卖家最新的回复，帮我写一条自然、简短的回复。

【我在看的商品】
标题：{title}
标价：¥{price}

【目前聊天记录】（我 = 我，卖家 = 对方）
{conversation}

要求：
1. 30-100 字，最多 3 句，像真人接着上文自然回复。
2. 针对卖家最后一句话的核心意思回应：问明白了就确认、约交易；含糊其辞就再追问一个关键点；报价/成色有疑点就礼貌核实。
3. 不重复自己之前说过的话，不主动透露过多个人信息，不轻易答应转账/脱离平台。
4. 语气平和，不卑不亢，可以砍价但要克制，不要咄咄逼人。
5. 不得捏造事实或答应没有商量过的事。
{style_line}
只输出消息正文。"""


def _clean(text: str, limit: int) -> str:
    """去掉模型爱加的引号/代码块/前缀，压到字数上限。"""
    text = (text or "").strip()
    text = re.sub(r"^```(?:\w+)?\s*|\s*```$", "", text, flags=re.MULTILINE).strip()
    # 去掉整行包裹的引号
    if len(text) >= 2 and text[0] in "\"'“”" and text[-1] in "\"'“”":
        text = text[1:-1].strip()
    # 去掉常见的「回复：」前缀
    text = re.sub(r"^(回复|消息|草稿|建议)\s*[:：]\s*", "", text).strip()
    # 压空白行
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text[:limit].strip()


def _style_line(settings: dict[str, str]) -> str:
    style = (settings.get("chat_reply_style") or "").strip()
    return f"6. 用户额外偏好：{style[:200]}" if style else ""


def _market_text(raw: Any) -> str:
    if not isinstance(raw, dict):
        return "（暂无行情）"
    bits = []
    if raw.get("median"):
        bits.append(f"同规格中位 ¥{raw['median']:,.0f}")
    if raw.get("count"):
        bits.append(f"样本 {raw['count']} 条")
    if raw.get("basis"):
        bits.append(str(raw["basis"])[:60])
    return "；".join(bits) or "（暂无行情）"


def _verdict_text(llm_json: Any, verdict: Any) -> str:
    if not isinstance(llm_json, dict):
        return f"规则结论：{verdict or '未知'}"
    bits = []
    if llm_json.get("verdict"):
        bits.append({"buy": "值得买", "watch": "再观察", "skip": "放弃"}.get(
            str(llm_json["verdict"]), str(llm_json["verdict"])))
    if llm_json.get("summary"):
        bits.append(str(llm_json["summary"])[:80])
    if llm_json.get("missing_info"):
        miss = llm_json["missing_info"]
        if isinstance(miss, list) and miss:
            bits.append("建议核实：" + "、".join(str(m)[:40] for m in miss[:3]))
    return "；".join(bits) or f"规则结论：{verdict or '未知'}"


async def _ask(prompt: str, settings: dict[str, str], *, max_tokens: int = 500) -> Optional[str]:
    """走项目已有的 LLM 网关。失败返回 None，不抛异常。"""
    if not llm.enabled(settings):
        return None
    base_url = (settings.get("llm_base_url") or "https://api.deepseek.com").rstrip("/")
    model = settings.get("llm_model") or "deepseek-flash"
    body: dict[str, Any] = {
        "model": model,
        "temperature": 0.6,
        "max_tokens": max_tokens,
        "messages": [
            {"role": "system", "content": GREETING_SYSTEM},
            {"role": "user", "content": prompt},
        ],
    }
    if llm.is_official_deepseek(base_url):
        body["thinking"] = {"type": "disabled"}
    headers = {
        "Authorization": f"Bearer {llm._api_key(settings)}",
        "Content-Type": "application/json",
    }
    try:
        async with httpx.AsyncClient(timeout=llm.LLM_TIMEOUT) as client:
            payload = await llm._post(client, f"{base_url}/chat/completions", body, headers)
        return llm._message_text(payload) or None
    except Exception:  # noqa: BLE001 - 话术失败不阻断
        return None


async def generate_greeting(
    *,
    item: dict,
    score: Optional[dict] = None,
    seller: Optional[dict] = None,
    settings: dict[str, str],
) -> Optional[str]:
    """给一个高分商品生成开场白。item 来自 repo.auto_send_candidates。"""
    # 固定模板优先：非空时直接返回，不调 AI
    template = (settings.get("chat_greeting_template") or "").strip()
    if template:
        return _clean(template, MAX_GREETING_CHARS)

    llm_json = None
    if score and score.get("llm_json"):
        try:
            llm_json = json.loads(score["llm_json"])
        except (json.JSONDecodeError, TypeError):
            pass

    labels = {}
    if item.get("labels_json"):
        try:
            labels = json.loads(item["labels_json"]) if isinstance(item["labels_json"], str) else item["labels_json"]
        except (json.JSONDecodeError, TypeError):
            labels = {}

    market = None
    if score:
        market = {
            "median": score.get("market_median"),
            "count": score.get("market_count"),
            "basis": score.get("market_basis"),
        }

    profile_bits = []
    if seller:
        for key in ("nick", "reg_days", "sold_count", "good_ratio", "reply_ratio"):
            if seller.get(key) not in (None, ""):
                profile_bits.append(f"{key}={seller[key]}")
    profile = "；".join(profile_bits) or "（暂无卖家画像）"

    criteria = (settings.get("chat_reply_style") or "").strip()

    prompt = GREETING_TEMPLATE.format(
        title=(item.get("title") or "")[:120],
        price=item.get("price") if item.get("price") is not None else "未知",
        area=item.get("area") or "未知",
        condition=labels.get("成色", "未知"),
        repair=labels.get("拆修和功能", "未知"),
        spec=item.get("spec_key") or "未知",
        desc=(item.get("desc") or "")[:600] or "（无描述）",
        profile=profile,
        market=_market_text(market),
        verdict=_verdict_text(llm_json, (score or {}).get("llm_verdict")),
        criteria=f"本关注标准：{criteria[:300]}" if criteria else "",
        style_line=_style_line(settings),
    )
    text = await _ask(prompt, settings, max_tokens=500)
    return _clean(text, MAX_GREETING_CHARS) if text else None


async def generate_reply_suggestion(
    *,
    item: dict,
    conversation: list[dict],
    settings: dict[str, str],
) -> Optional[str]:
    """根据聊天记录生成回复建议草稿（不发送）。conversation 是 [{role,text}]。"""
    lines = []
    for msg in conversation[-12:]:
        role = "我" if str(msg.get("direction") or msg.get("role")) in ("me", "ai", "sent") else "卖家"
        text = re.sub(r"\s+", " ", str(msg.get("text") or "")).strip()[:200]
        if text:
            lines.append(f"{role}: {text}")
    conv_text = "\n".join(lines) or "（暂无聊天记录）"

    prompt = REPLY_TEMPLATE.format(
        title=(item.get("title") or "")[:120],
        price=item.get("price") if item.get("price") is not None else "未知",
        conversation=conv_text,
        style_line=_style_line(settings),
    )
    text = await _ask(prompt, settings, max_tokens=500)
    return _clean(text, MAX_REPLY_CHARS) if text else None
