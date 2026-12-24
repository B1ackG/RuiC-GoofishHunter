"""可解释的捡漏打分。

核心立场：价格 / 成色 / 卖家才是好不好的关键；规则分先回答「值不值得看」，
AI 只评价这三项（加实拍）并写成一条加减分并进总分。新鲜度只扣不加。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

from hunter.models import MarketStats, ScoreResult, SellerInfo

# ---------------------------------------------------------------- 成色
CONDITION_GRADES: list[tuple[tuple[str, ...], float, str]] = [
    (("全新未拆封", "未拆封"), 1.0, "全新未拆封"),
    (("几乎全新", "99新", "99 新", "仅拆封"), 0.95, "几乎全新"),
    (("全新",), 1.0, "全新"),
    (("95新", "95 新"), 0.82, "95新"),
    (("9成新", "90新", "9 成新"), 0.66, "9成新"),
    (("8成新", "80新", "8 成新"), 0.46, "8成新"),
    (("7成新", "7 成新", "6成新", "5成新"), 0.25, "7成新及以下"),
]

REPAIR_OK = ("无任何维修", "无维修", "未拆修", "无拆修", "全原", "原装无修")
BAD_PATTERNS: list[tuple[str, str, int, bool]] = [
    (r"进水|泡水|水洗|进过水", "进水", 26, True),
    (r"非原装|组装机|拼装机|翻新机|高仿|山寨|黑机|克隆机", "非原装/仿品", 30, True),
    (r"有锁|卡贴|黑解|超雪|激活锁|id\s*锁", "有锁/卡贴机", 30, True),
    (r"主板.{0,4}(修|换)|换过主板|大修", "主板维修", 22, True),
    (r"拆修|维修过|修过|换过屏|换屏|换过电池|更换过|售后修|修过主板", "拆修记录", 13, False),
    (r"暗病|时好时坏|偶尔死机", "功能异常", 20, False),
    (r"无法开机|开不了机|不能开机|开机无反应|黑屏不亮", "无法开机", 26, True),
    (r"仅.{0,4}(?:自提|面交)|只.{0,4}(?:自提|面交|出本地)|本地自提|同城自提|不邮寄|不出外地|外地不出|外地不(?:出|邮|发)", "仅自提", 9, False),
    (r"商家|贩子|工作室|批量|回收|长期收|代拍", "疑似商家", 12, False),
    (r"无锁|可验机|验货宝", "", 0, False),   # 命中也不扣，占位说明这些不是风险
]

# 配件/非整机判定：既要抓住真配件，也不能把「带支架 / 箱说配件齐全 / 送钢化膜」的整机误杀。
# 明确是配件/零件：即使标题里同时出现「屏/显示器」也照判非整机。
ACCESSORY_HARD_RE = re.compile(
    r"屏幕总成|液晶总成|液晶玻璃|驱动板|驱动版|主板|零件|模型机|样机|展示机|空盒|仅包装|"
    r"仅配件|只出配件|不含手机|当配件|坏屏|屏幕坏|屏坏|废品|摄影套装|原装包装"
)
# 整机自带/附赠的配件词：整机语境下（带支架、箱说配件齐全、套装版）不判非整机。
ACCESSORY_SOFT_RE = re.compile(r"套装|包装盒|盒子|配件|支架")
# 线材/充电器/壳膜等单品配件：只要不是「带/送/含/附/赠/全套/箱说…」这种附赠语境，就判非整机。
ACCESSORY_ITEM_RE = re.compile(
    r"手柄|镜头盖|保护壳|手机壳|贴膜|钢化膜|充电器|数据线|收纳|转接头|转接线|转接器|"
    r"转换线|投屏线|hdmi\s*线"
)
_ACCESSORY_INCLUDE_BEFORE_RE = re.compile(
    r"(?:带|送|含|附|赠|加|另送|全套|箱说|配有|配|附送|赠送|包含|有)(?:原装|原盒|原|一套|一个|个|了|着)?\s*$"
)
_ACCESSORY_INCLUDE_AFTER_RE = re.compile(r"^\s*(?:齐全|完整|全|都有|均在|都在)")
_ACCESSORY_INCLUDE_CLAUSE_RE = re.compile(
    r"(?:带|送|含|附|赠|加|另送|全套|箱说|配有|配|附送|赠送|包含|有)"
)
_WHOLE_DEVICE_RE = re.compile(
    r"便携屏|便携显示器|显示器|显示屏|顯示器|顯示屏|屏幕(?!总成)|监视器|笔记本|"
    r"电脑|手机(?!壳)|平板|电视|投影|整机|主机|一体机|(?<!投)屏(?!幕总成|线)"
)
_SPEC_SIGNAL_RE = re.compile(
    r"\d+(?:\.\d+)?\s*(?:寸|cm|厘米|mm)|[234]k(?![a-z])|\d{3,4}\s*p(?![a-z])|"
    r"\d{2,3}\s*(?:hz|赫兹)",
    re.IGNORECASE,
)
_RES_SIGNAL_RE = re.compile(r"[234]k(?![a-z])|\d{3,4}\s*p(?![a-z])", re.IGNORECASE)
_HZ_SIGNAL_RE = re.compile(r"\d{2,3}\s*(?:hz|赫兹)", re.IGNORECASE)


def _looks_like_whole_machine(text: str) -> bool:
    """标题是否具备整机特征：写了屏/显示器等设备词 + 尺寸/分辨率/刷新率。"""
    return bool(_WHOLE_DEVICE_RE.search(text) and _SPEC_SIGNAL_RE.search(text))


def _in_accessory_bundle_context(text: str, start: int, end: int) -> bool:
    """配件词是否出现在「带支架 / 箱说配件齐全 / 送钢化膜 / 带支架+HDMI线」这类附赠语境里。"""
    before = text[max(0, start - 4):start]
    after = text[end:end + 4]
    if _ACCESSORY_INCLUDE_BEFORE_RE.search(before) or _ACCESSORY_INCLUDE_AFTER_RE.search(after):
        return True
    clause_start = max(text.rfind(sep, 0, start) for sep in "，,。.;；!！?？\n")
    clause = text[clause_start + 1:start]
    return bool(_ACCESSORY_INCLUDE_CLAUSE_RE.search(clause))


def is_accessory_title(title: str) -> bool:
    """标题是否在卖配件/零件而不是整机。

    「带支架」「箱说配件齐全」「送钢化膜」是整机描述，不能因为出现配件词就 -45；
    真配件（支架单品、转接线、驱动板、坏屏当配件）仍要拦下。
    """
    text = _fold_spec(title or "")
    if not text:
        return False
    if ACCESSORY_HARD_RE.search(text):
        return True
    if re.search(r"(?:便携屏|便携显示器|显示器|屏幕)(?:专用)?支架", text):
        return True
    for match in ACCESSORY_ITEM_RE.finditer(text):
        if _in_accessory_bundle_context(text, match.start(), match.end()):
            continue
        return True
    whole = _looks_like_whole_machine(text)
    spec_screen = bool(_RES_SIGNAL_RE.search(text) and _HZ_SIGNAL_RE.search(text))
    for match in ACCESSORY_SOFT_RE.finditer(text):
        if _in_accessory_bundle_context(text, match.start(), match.end()):
            continue
        if whole:
            continue
        if match.group(0) == "支架" and spec_screen:
            continue
        return True
    return False


def is_low_price_accessory(
    title: str, price: Optional[float], market: Optional[MarketStats],
) -> bool:
    """价格远低于行情中位数的兜底判定；标题像整机时不再误杀便宜小屏。"""
    if not market or not market.ready or price is None:
        return False
    # 低到不合常理（租赁占位价、配件价）即使写了整机词也不算整机
    if price < 30.0:
        return True
    if price >= (market.median or 0) * 0.45:
        return False
    text = _fold_spec(title or "")
    if re.search(r"\d+\s*\+\s*\d{2,4}|\d{3,4}\s*g(?![a-z0-9])", text, re.IGNORECASE):
        return False
    return not _looks_like_whole_machine(text)

BATTERY_RE = re.compile(r"电池(?:健康|健康度|容量)?\s*[:：]?\s*(\d{2,3})\s*%")
ACCE_RE = re.compile(r"箱说全|全套|原盒|配件齐|原装充电器|带包装")

VERDICT_STRONG = "强烈推荐"
VERDICT_WATCH = "值得看"
VERDICT_HOLD = "观望"
VERDICT_SKIP = "放弃"

# ---------------------------------------------------------------- 权重与阈值
# 评分体系的单一事实来源：改权重只动这里，别在 score_item 里散落魔数。
# 文档见 docs/SCORING.md，测试 tests/test_rules.py::test_breakdown_reconciles_with_score。
BASE_SCORE = 50

# 价格：比同规格下四分位低 25% 吃满 +32，高 37.5% 吃满 -30（每高 1% 扣 0.8）
PRICE_FULL_DISCOUNT = 25.0
PRICE_MAX_BONUS = 32.0
PRICE_MAX_PENALTY = -30.0
PRICE_PENALTY_SLOPE = 0.8

# 品牌/型号货：AI 复核认出品牌型号后，不跟混着白牌/杂牌的 p25 硬比，
# 改按同型号一手价折扣计分：折 25% 算中性，每多折 1% 加 0.8 分（少折同比例扣）。
# 有可信一手价时品牌溢价已经折进价格分；没有一手价时才给小幅品牌识别加分。
BRAND_DISCOUNT_NEUTRAL = 25.0
BRAND_PRICE_SLOPE = 0.8
BRAND_RECOGNIZED_BONUS = 6

# 成色 / 卖家：中性值 0.5，乘一个跨度得到 ±分
CONDITION_NEUTRAL = 0.5
CONDITION_SPAN = 22.0
SELLER_NEUTRAL = 0.5
SELLER_SPAN = 18.0

# 竞争：想要的人多说明抢不过，没人要反而好谈价
DEMAND_CROWDED_AT = 30
DEMAND_CROWDED = -3
DEMAND_COLD_AT = 1
DEMAND_COLD = 2

# 加分项：包邮 / 全套 / 电池健康 / 非国行
EXTRA_FREE_SHIPPING = 2
EXTRA_COMPLETE_SET = 2
EXTRA_BATTERY_GOOD = 2
EXTRA_BATTERY_GOOD_AT = 95
EXTRA_BATTERY_BAD = -6
EXTRA_BATTERY_BAD_AT = 85
EXTRA_NON_MAINLAND = -4

# 属性匹配：少数没写轻扣；写了别的值 / 一项都没命中不进商品库
MATCH_ABSENT_EACH = -8
MATCH_ABSENT_CAP = -16
MATCH_WRONG = -30
MATCH_NOTE_BANNED = -25
MATCH_HIDE_STATES = frozenset({"conflict", "miss"})

# AI 复核：只评价格/成色/卖家/实拍，写成一条加减分并进总分
AI_DELTA_MIN = -20
AI_DELTA_MAX = 12

# 非整机（配件、空盒、驱动板…）直接重罚
ACCESSORY_PENALTY = -45

# 封顶：分数是 0–100，硬约束再压一道
CONDITION_LOW_AT = 0.35          # ≤7 成新
CAP_CONDITION_LOW = 60
CONDITION_MID_AT = 0.5           # ≤8 成新
CAP_CONDITION_MID = 74
CAP_MATCH_WRONG = 45             # 不是这台机器，不进推荐位
CAP_HARD = 35                    # 硬伤 / 排除词 / 配件

# 分档：≥80 强烈推荐，65–79 值得看，50–64 观望，<50 放弃
VERDICT_STRONG_AT = 80
VERDICT_WATCH_AT = 65
VERDICT_HOLD_AT = 50

# 拆分展示顺序：前端按这个顺序画条形图
BREAKDOWN_ORDER = (
    "价格", "成色", "卖家", "新鲜度", "竞争", "加分项", "品牌", "风险", "匹配", "非整机", "AI", "封顶",
)


def _fold_keyword_text(text: str) -> str:
    """小写，并把全角加号收成 ASCII，方便对上闲鱼标题里的 E＋。"""
    return (text or "").replace("＋", "+").lower()


_INCH_RE = re.compile(r"英\s*寸|英吋|吋")
_LABEL_RANGE_RE = re.compile(r"^\d+(?:\.\d+)?\s*[-~—至]\s*\d+(?:\.\d+)?\s*[a-z寸]*$")


def _fold_spec(text: str) -> str:
    """规格归一化：英寸/吋→寸，并吃掉「16 寸」「95 新」中间的空格。

    闲鱼标题里 16 英寸 / 16寸 / 16 寸 混着写，不折一下会把同一台机器当成缺属性。
    只吃「数字 + 单位」之间的空格，别把「x200 pro」连成「x200pro」。
    """
    folded = _INCH_RE.sub("寸", _fold_keyword_text(text))
    folded = re.sub(r"(?<=\d)[ \t]+(?=寸|新)", "", folded)
    return re.sub(r"[ \t]+", " ", folded).strip()


_EXCLUDE_PREFIXES = ("不要", "别", "非")


def keyword_tokens(keyword: str) -> list[str]:
    return [token for token in re.split(r"\s+", _fold_keyword_text(keyword).strip()) if token]


_ATTRIBUTE_SPLIT = re.compile(r"[\s,，、]+")


def attribute_tokens(attributes: str) -> list[str]:
    """商品属性：空格/逗号/顿号分隔；先按分隔符切开再折规格，免得把「x200 pro」连起来。"""
    parts = [part for part in _ATTRIBUTE_SPLIT.split(_fold_keyword_text(attributes)) if part]
    return [folded for folded in (_fold_spec(part) for part in parts) if folded]


def search_text(product_name: str, attributes: str) -> str:
    """闲鱼搜索词 = 商品名 + 商品属性；按 token 去重，避免「vivo vivo x200」。"""
    parts = f"{product_name or ''} {attributes or ''}".split()
    return " ".join(dict.fromkeys(parts))


def _attribute_haystack(title: str, desc: str = "", labels: Optional[dict[str, str]] = None) -> str:
    """标题 + 描述 + 标签值；平台那种「14.1-16英寸」的区间标签不算，否则 15.6 寸会假命中 16 寸。"""
    parts = [_fold_spec(title or ""), _fold_spec(desc or "")]
    if labels:
        for value in labels.values():
            text = _fold_spec(str(value or ""))
            if text and not _LABEL_RANGE_RE.match(text):
                parts.append(text)
    return "\n".join(part for part in parts if part)


# 规格型属性按数值比，而不是按字面比：写了别的值才是真不匹配
_SIZE_TOKEN = re.compile(r"(\d{1,2}(?:\.\d+)?)寸$")
_HZ_TOKEN = re.compile(r"(\d{2,4})hz$")
_K_TOKEN = re.compile(r"(\d(?:\.\d+)?)k$")
_SPEC_TOKEN = re.compile(r"(\d{1,3})\+(\d{2,4})$")
_STORE_TOKEN = re.compile(r"(\d{2,4})(?:gb|tb|g|t)$")

_SIZE_RE = re.compile(r"(\d{1,2}(?:\.\d+)?)\s*寸")
_HZ_RE = re.compile(r"(\d{2,4})\s*hz")
_K_RE = re.compile(r"(\d(?:\.\d+)?)\s*k(?![a-z])")
_LOWRES_RE = re.compile(r"1080p|1920\s*[*x×]\s*1080|1k(?![a-z])")
_RAM_ROM_RE = re.compile(r"(\d{1,3})\s*g?\s*\+\s*(\d{2,4})\s*[gt]?(?![a-z0-9])")
_STORE_RE = re.compile(r"(\d{2,4})\s*(?:gb|tb|g|t)(?![a-z0-9])")

# 初筛容差：15.6 / 16.1 常按 16 寸卖，2.5K 常标成 2K。只决定进不进复核队列，
# 不算最终判定；AI 复核必须按实际规格重判，假命中直接按 conflict 处理。
SIZE_TOLERANCE = 0.6
RESOLUTION_TOLERANCE = 0.5


def _spec_state(haystack: str, token: str) -> Optional[str]:
    """返回 hit / absent / conflict；不是规格型属性则返回 None。

    hit = 写了对得上的值；conflict = 写了同一维度的别的值；absent = 压根没提。
    「没写」和「写错了」必须分开：前者可能只是懒得写，后者是另一台机器。
    """
    match = _SIZE_TOKEN.match(token)
    if match:
        want = float(match.group(1))
        found = [float(value) for value in _SIZE_RE.findall(haystack)]
        if any(abs(value - want) <= SIZE_TOLERANCE for value in found):
            return "hit"
        return "conflict" if found else "absent"

    match = _HZ_TOKEN.match(token)
    if match:
        want = int(match.group(1))
        found = [int(value) for value in _HZ_RE.findall(haystack)]
        # 刷新率高于要求算满足（关注 144Hz，165/180/240Hz 都是这台机器）；
        # 只有写了刷新率但都低于要求才算不符。
        if any(value >= want for value in found):
            return "hit"
        return "conflict" if found else "absent"

    match = _K_TOKEN.match(token)
    if match:
        want = float(match.group(1))
        found = [float(value) for value in _K_RE.findall(haystack)]
        if any(abs(value - want) <= RESOLUTION_TOLERANCE for value in found):
            return "hit"
        if found or _LOWRES_RE.search(haystack):
            return "conflict"
        return "absent"

    match = _SPEC_TOKEN.match(token)
    if match:
        want = (int(match.group(1)), int(match.group(2)))
        found = [(int(ram), int(rom)) for ram, rom in _RAM_ROM_RE.findall(haystack)]
        if want in found:
            return "hit"
        return "conflict" if found else "absent"

    match = _STORE_TOKEN.match(token)
    if match:
        want = int(match.group(1))
        found = [int(value) for value in _STORE_RE.findall(haystack)]
        if want in found:
            return "hit"
        return "conflict" if found else "absent"

    return None


_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _loose_hit(haystack: str, token: str) -> bool:
    """兜底：用户常把属性连写（iphone15pro / 机械键盘三模Gasket）。

    先试去掉空格的整串子串，再对长中文串看 2 字切片的覆盖率，
    避免「词都对、只是没打空格」被当成缺属性。
    """
    if " " not in token and token in haystack.replace(" ", ""):
        return True
    if len(token) >= 5 and _CJK_RE.search(token):
        grams = {token[index:index + 2] for index in range(len(token) - 1)}
        hits = sum(1 for gram in grams if gram in haystack)
        return hits / len(grams) >= 0.75
    return False


@dataclass
class AttributeMatch:
    """属性逐项匹配结果，顺序与用户填的属性一致。"""

    states: dict[str, str] = field(default_factory=dict)   # token -> hit / absent / conflict

    @property
    def tokens(self) -> list[str]:
        return list(self.states)

    @property
    def hit(self) -> list[str]:
        return [token for token, state in self.states.items() if state == "hit"]

    @property
    def absent(self) -> list[str]:
        return [token for token, state in self.states.items() if state == "absent"]

    @property
    def conflict(self) -> list[str]:
        return [token for token, state in self.states.items() if state == "conflict"]

    @property
    def missing(self) -> list[str]:
        return [token for token, state in self.states.items() if state != "hit"]

    @property
    def ok(self) -> bool:
        return not self.missing

    @property
    def wrong(self) -> bool:
        """不是这台机器：写了别的值，或关注属性一项都没命中。

        「漏写」只扣分仍显示；「写错 / 全未命中」不进商品库，防止货不对板。
        属性为空的关注不判定。
        """
        return self.hide

    @property
    def hide(self) -> bool:
        """商品库不显示：规格冲突，或填了属性却一项都没命中。"""
        if not self.states:
            return False
        return bool(self.conflict) or not self.hit

    @property
    def state(self) -> str:
        """ok / absent / conflict / miss；没填属性视为 ok。"""
        if not self.states:
            return "ok"
        if self.conflict:
            return "conflict"
        if not self.hit:
            return "miss"
        if self.absent:
            return "absent"
        return "ok"


def match_attributes(title: str, attributes: str, desc: str = "",
                     labels: Optional[dict[str, str]] = None) -> AttributeMatch:
    tokens = attribute_tokens(attributes)
    if not tokens:
        return AttributeMatch()
    haystack = _attribute_haystack(title, desc, labels)
    states: dict[str, str] = {}
    for token in tokens:
        if token in haystack:
            states[token] = "hit"
            continue
        state = _spec_state(haystack, token)
        if state in (None, "absent") and _loose_hit(haystack, token):
            state = "hit"
        states[token] = state or "absent"
    return AttributeMatch(states)


def apply_ai_match(match: AttributeMatch, ai_match: Optional[str]) -> AttributeMatch:
    """把 AI 对属性的终判盖到初筛结果上。conflict / miss 直接按不匹配处理。

    没填属性的关注不覆盖。absent / ok 仍走规则分（漏写只扣分）。
    """
    state = (ai_match or "").strip().lower()
    if state not in MATCH_HIDE_STATES or not match.states:
        return match
    states = dict(match.states)
    if state == "conflict":
        if not any(value == "conflict" for value in states.values()):
            for token, value in states.items():
                if value == "hit":
                    states[token] = "conflict"
                    break
            else:
                first = next(iter(states))
                states[first] = "conflict"
        return AttributeMatch(states)
    return AttributeMatch({token: "absent" for token in states})


def attribute_missing(title: str, attributes: str, desc: str = "",
                      labels: Optional[dict[str, str]] = None) -> list[str]:
    return match_attributes(title, attributes, desc, labels).missing


def attributes_hit(title: str, attributes: str, note: str = "",
                   desc: str = "", labels: Optional[dict[str, str]] = None) -> bool:
    """属性全部命中，且标题不含备注排除词。"""
    if attribute_missing(title, attributes, desc, labels):
        return False
    banned = exclude_tokens(note)
    haystack = _fold_spec(title)
    return not any(token in haystack for token in banned)


def exclude_tokens(note: str) -> list[str]:
    """备注里的排除词：丢掉词头「不要 / 别 / 非」，剥一次最长前缀。"""
    tokens: list[str] = []
    for raw in re.split(r"[\s,，、]+", _fold_spec(note)):
        if not raw:
            continue
        token = raw
        for prefix in _EXCLUDE_PREFIXES:
            if token.startswith(prefix) and token != prefix:
                token = token[len(prefix):]
                break
        if token:
            tokens.append(token)
    return tokens


def title_hits_keyword(title: str, keyword: str, note: str = "") -> bool:
    """标题是否命中关注：关键词须全中，备注排除词出现任一则未命中。

    关键词和备注都空时视为命中（不过滤、不扣分）。
    """
    haystack = _fold_keyword_text(title)
    tokens = keyword_tokens(keyword)
    if tokens and not all(token in haystack for token in tokens):
        return False
    banned = exclude_tokens(note)
    if any(token in haystack for token in banned):
        return False
    return True


def condition_grade(labels: dict[str, str], desc: str = "") -> tuple[float, str]:
    label_text = (labels.get("成色") or "").strip()
    haystack = f"{label_text} {desc[:120]}"
    for keys, grade, name in CONDITION_GRADES:
        if any(key in haystack for key in keys):
            return grade, name
    if label_text:
        return 0.6, label_text
    return 0.55, "未标注成色"


NEGATION_PREFIX = re.compile(r"[无未没不]|非商家|不是商家|个人非|谢绝|勿")
NEGATION_SUFFIX = re.compile(r"^.{0,4}(?:勿扰|勿来|别来|谢绝|勿拍|滚)")
SHIPPING_WORDS = re.compile(r"包邮|可邮|支持邮寄|发快递|顺丰|快递发货")


def _risk_scan(text: str) -> tuple[list[str], int, bool]:
    """扫风险词，但「无拆修 / 未进水 / 二手贩子勿扰」这类否定句不算风险。"""
    flags: list[str] = []
    penalty = 0
    hard = False
    for pattern, label, weight, is_hard in BAD_PATTERNS:
        if not label:
            continue
        hit = False
        for match in re.finditer(pattern, text, re.IGNORECASE):
            prefix = text[max(0, match.start() - 4):match.start()]
            suffix = text[match.end():match.end() + 6]
            if NEGATION_PREFIX.search(prefix) or NEGATION_SUFFIX.search(suffix):
                continue
            # 「同城也可自提」但明确支持邮寄的，不算仅自提
            if label == "仅自提" and SHIPPING_WORDS.search(text):
                continue
            hit = True
            break
        if hit:
            flags.append(label)
            penalty += weight
            hard = hard or is_hard
    return flags, penalty, hard


def seller_trust(seller: Optional[SellerInfo], item_count_hint: Optional[int] = None) -> tuple[float, list[str]]:
    if seller is None:
        return 0.5, ["卖家信息缺失"]
    notes: list[str] = []
    score = 0.5
    level = seller.credit_level
    if level is not None:
        score = {6: 0.92, 5: 0.84, 4: 0.74, 3: 0.52}.get(level, 0.55)
        if seller.credit_text:
            notes.append(seller.credit_text)
    if seller.zhima:
        score += 0.06
    if seller.real_name:
        score += 0.04
    if seller.reg_days is not None:
        if seller.reg_days >= 1200:
            score += 0.06
            notes.append(f"注册 {seller.reg_days / 365:.1f} 年")
        elif seller.reg_days < 90:
            score -= 0.16
            notes.append("新注册账号")
    if seller.reply_ratio is not None and seller.reply_ratio >= 80:
        score += 0.04
    many_items = item_count_hint if item_count_hint is not None else seller.item_count
    if many_items is not None and many_items >= 150:
        score -= 0.6
        notes.append(f"在售 {many_items} 件，像商家")
    elif many_items is not None and many_items >= 80:
        score -= 0.4
        notes.append(f"在售 {many_items} 件，像商家")
    return max(0.0, min(1.0, score)), notes


# 闲鱼二手手机行情：3 天后首轮买家已经扫过，7 天没出手说明价格没优势，
# 30 天以上基本是挑剩的老库存。新鲜度只扣不加——新上架不一定是好东西，
# 加分会盖过价格/成色/卖家。最多扣 45：再往下扣会把老货全压到 0 分、
# 彼此失去区分度；「30 天以上不推荐」交给年龄封顶表达（见 _finalize）。
FRESHNESS_MAX_BONUS = 0
FRESHNESS_MAX_PENALTY = -45
FRESHNESS_CURVE: list[tuple[float, int]] = [
    (72, 0),                   # 3 天内：中性，不加分
    (168, -10),                # 3–7 天：首轮买家已经扫过
    (336, -25),                # 7–14 天：热度窗口过去
    (504, -33),                # 14–21 天：两周没出手，多半是价格没优势
    (720, -38),                # 21–30 天：快满一个月，折价空间被磨掉
    (1440, -42),               # 30–60 天：老库存，除非大降价
    (2160, -44),               # 60–90 天：两个多月没卖掉
]

# 挂了 30 天以上：分数封顶 45（放弃），但 0–45 之间仍按价格/成色排先后
STALE_AFTER_HOURS = 720
CAP_STALE = 45


def _freshness_points(publish_at: Optional[str]) -> tuple[int, Optional[float]]:
    """发布越久扣得越狠：3 天内中性，超过 90 天扣满 -45。不加分。"""
    if not publish_at:
        return 0, None
    try:
        published = datetime.fromisoformat(publish_at)
    except ValueError:
        return 0, None
    hours = (datetime.now() - published).total_seconds() / 3600
    if hours < 0:
        return 0, 0.0
    points = next(
        (value for limit, value in FRESHNESS_CURVE if hours <= limit),
        FRESHNESS_MAX_PENALTY,
    )
    return max(FRESHNESS_MAX_PENALTY, min(FRESHNESS_MAX_BONUS, points)), hours


def _finalize(raw: float, *, grade: float, match: AttributeMatch, hard: bool,
              age_hours: Optional[float] = None) -> tuple[int, list[str]]:
    """统一封顶：0–100 → 成色 → 挂太久 → 属性 → 硬伤，取最严的一条。

    返回 (最终分, 封顶说明)；说明只写真正压低了分数的条件。
    封顶差额由调用方记进 breakdown["封顶"]，这样明细逐项相加能还原总分。
    """
    notes: list[str] = []
    final = int(max(0, min(100, round(raw))))
    if raw > 100:
        notes.append("各维度加分合计超过 100，按 100 计")
    elif raw < 0:
        notes.append("各维度扣分合计低于 0，按 0 计")

    caps: list[tuple[int, str]] = []
    if grade <= CONDITION_LOW_AT:
        caps.append((CAP_CONDITION_LOW, f"成色 7 成新及以下，封顶 {CAP_CONDITION_LOW}"))
    elif grade <= CONDITION_MID_AT:
        caps.append((CAP_CONDITION_MID, f"成色 8 成新，封顶 {CAP_CONDITION_MID}"))
    if age_hours is not None and age_hours > STALE_AFTER_HOURS:
        caps.append((CAP_STALE, f"挂了 30 天以上，封顶 {CAP_STALE}"))
    if match.wrong:
        caps.append((CAP_MATCH_WRONG, f"商品不是同一台机器，封顶 {CAP_MATCH_WRONG}"))
    if hard:
        caps.append((CAP_HARD, f"有硬伤（进水/非原装/配件/排除词等），封顶 {CAP_HARD}"))
    for cap, note in caps:
        if final > cap:
            final = cap
            notes.append(note)
    return final, notes


def brand_price_points(discount: Optional[float]) -> Optional[float]:
    """品牌型号按同型号一手价折扣折算价格分（与全市场 p25 价格分取较高者）。

    折 25% 中性；折 65% 吃满 +32；高于一手价约 12.5% 吃满 -30。
    """
    if discount is None:
        return None
    return max(
        PRICE_MAX_PENALTY,
        min(PRICE_MAX_BONUS, (float(discount) - BRAND_DISCOUNT_NEUTRAL) * BRAND_PRICE_SLOPE),
    )


def clamp_ai_delta(value: Optional[float], hard: bool = False) -> int:
    """AI 加减分裁到 [-20, +12]；硬伤时只保留 0 或负数，封顶交给 _finalize。"""
    if value is None:
        return 0
    try:
        delta = int(round(float(value)))
    except (TypeError, ValueError):
        return 0
    delta = max(AI_DELTA_MIN, min(AI_DELTA_MAX, delta))
    if hard:
        return min(0, delta)
    return delta


def score_item(
    *,
    title: str,
    price: Optional[float],
    market: MarketStats,
    labels: Optional[dict[str, str]] = None,
    desc: str = "",
    seller: Optional[SellerInfo] = None,
    publish_at: Optional[str] = None,
    want_cnt: Optional[int] = None,
    transport_fee: Optional[float] = None,
    keyword: str = "",
    note: str = "",
    spec: str = "",
    ai_delta: int = 0,
    ai_hard: bool = False,
    ai_match: Optional[str] = None,
    ai_brand: Optional[dict] = None,
) -> ScoreResult:
    labels = labels or {}
    reasons: list[str] = []
    flags: list[str] = []
    breakdown: dict[str, float] = {}
    brand = ai_brand if isinstance(ai_brand, dict) else {}
    brand_model = str(brand.get("model") or "").strip()
    brand_discount = brand.get("discount_pct")
    brand_bonus = 0

    # 属性匹配先算：规则只做初筛；AI 复核给出 conflict/miss 时覆盖终判。
    match = apply_ai_match(match_attributes(title, keyword, desc, labels), ai_match)

    # 1) 价格偏离（权重最大）
    discount = market.discount_pct(price)
    if match.conflict:
        breakdown["价格"] = 0
        discount = None      # 行情是别的规格算出来的，这个折扣没有意义
        reasons.append(
            "商品属性写了别的值（" + "、".join(match.conflict[:3]) + "），价格不与行情比价"
        )
    elif discount is None or not market.ready:
        breakdown["价格"] = 0
        reasons.append(f"市场样本不足（{market.basis}），价格暂时无法比较")
    elif discount >= 0:
        points = min(PRICE_MAX_BONUS, discount / PRICE_FULL_DISCOUNT * PRICE_MAX_BONUS)
        breakdown["价格"] = round(points, 1)
        reasons.append(
            f"比{market.basis.split(' · ')[0]} 下四分位低 {discount:.1f}%"
            f"（¥{price:,.0f} vs ¥{market.p25:,.0f}）"
        )
    else:
        points = max(PRICE_MAX_PENALTY, discount * PRICE_PENALTY_SLOPE)
        breakdown["价格"] = round(points, 1)
        reasons.append(f"比下四分位高 {abs(discount):.1f}%，不是捡漏价")

    # 1.1) 品牌/型号基准：AI 认出品牌型号后，不拿混着白牌/杂牌的 p25 压它；
    #      有可信一手价就按同型号折扣重算价格分（与市场基准取较高者），否则给小额品牌识别加分。
    if brand_model and not match.hide:
        brand_points = brand_price_points(brand_discount)
        if brand_points is not None:
            if not market.ready or brand_points > breakdown["价格"]:
                breakdown["价格"] = round(brand_points, 1)
                reasons.append(
                    f"AI 识别品牌型号「{brand_model}」，按同型号一手价折 {float(brand_discount):.1f}% 计分"
                    f"（不跟杂牌下四分位比）"
                )
            else:
                reasons.append(
                    f"AI 识别品牌型号「{brand_model}」，一手价折 {float(brand_discount):.1f}%，"
                    f"价格分取市场基准与品牌基准较高者"
                )
        else:
            brand_bonus = BRAND_RECOGNIZED_BONUS
            reasons.append(
                f"AI 识别品牌型号「{brand_model}」，但没拿到可信一手价，按品牌识别 +{BRAND_RECOGNIZED_BONUS}"
            )

    # 2) 成色
    grade, grade_name = condition_grade(labels, desc)
    breakdown["成色"] = round((grade - CONDITION_NEUTRAL) * CONDITION_SPAN, 1)
    if grade >= 0.9:
        reasons.append(f"成色标注「{grade_name}」")
    elif grade <= 0.46:
        reasons.append(f"成色只有「{grade_name}」，后续折价空间大")

    # 3) 卖家
    trust, seller_notes = seller_trust(seller)
    breakdown["卖家"] = round((trust - SELLER_NEUTRAL) * SELLER_SPAN, 1)
    if trust >= 0.8:
        reasons.append("卖家画像像个人：" + "、".join(seller_notes or ["信用极好"]))
    elif trust <= 0.35:
        reasons.append("卖家可信度偏低：" + "、".join(seller_notes or ["信息不足"]))

    # 4) 新鲜度 / 竞争度
    fresh_points, age_hours = _freshness_points(publish_at)
    breakdown["新鲜度"] = fresh_points
    if age_hours is not None:
        days = max(1, int(age_hours // 24))
        if age_hours > 2160:
            flags.append("挂了 90 天以上")
            reasons.append(f"发布已 {days} 天，挂了 90 天以上，按无人问津处理")
        elif age_hours > 1440:
            flags.append("挂了 60 天以上")
            reasons.append(f"发布已 {days} 天，两个多月没卖掉，价格大概率没跟上行情")
        elif age_hours > 720:
            flags.append("挂了 30 天以上")
            reasons.append(f"发布已 {days} 天，按老库存处理，除非大降价")
        elif age_hours > 504:
            flags.append("挂了 21 天以上")
            reasons.append(f"发布已 {days} 天，三周没出手，继续压价空间有限")
        elif age_hours > 336:
            flags.append("挂了 14 天以上")
            reasons.append(f"发布已 {days} 天，挂太久，议价空间已被磨掉")
        elif age_hours > 168:
            reasons.append(f"发布已 {days} 天，热度窗口基本过去")
        elif age_hours > 72:
            reasons.append(f"发布已 {days} 天，新鲜度下滑")

    demand_points = 0
    if want_cnt is not None:
        if want_cnt >= DEMAND_CROWDED_AT:
            demand_points = DEMAND_CROWDED
            reasons.append(f"{want_cnt} 人想要，抢的人多")
        elif want_cnt <= DEMAND_COLD_AT:
            demand_points = DEMAND_COLD
    breakdown["竞争"] = demand_points

    # 5) 赠品与邮费
    extras = 0
    if transport_fee == 0:
        extras += EXTRA_FREE_SHIPPING
        flags.append("包邮")
    if ACCE_RE.search(desc or ""):
        extras += EXTRA_COMPLETE_SET
        reasons.append("描述里有全套/原盒等完整度信息")
    battery = BATTERY_RE.search(desc or "")
    if battery:
        health = int(battery.group(1))
        if health >= EXTRA_BATTERY_GOOD_AT:
            extras += EXTRA_BATTERY_GOOD
            reasons.append(f"电池健康 {health}%")
        elif health < EXTRA_BATTERY_BAD_AT:
            extras += EXTRA_BATTERY_BAD
            flags.append(f"电池{health}%偏低")
    version = labels.get("版本", "")
    if version and "国行" not in version:
        extras += EXTRA_NON_MAINLAND
        flags.append(f"{version}")
    breakdown["加分项"] = extras
    if brand_bonus:
        breakdown["品牌"] = brand_bonus

    # 6) 风险
    haystack = (
        f"{title} {desc} {labels.get('拆修和功能', '')} "
        f"{labels.get('成色', '')} {labels.get('版本', '')}"
    )
    risk_flags, risk_penalty, hard = _risk_scan(haystack)
    repair_label = labels.get("拆修和功能", "")
    if repair_label and any(word in repair_label for word in REPAIR_OK):
        risk_penalty = max(0, risk_penalty - 4)
        reasons.append(f"拆修情况：{repair_label}")
    for flag in risk_flags:
        if flag not in flags:
            flags.append(flag)
    breakdown["风险"] = -risk_penalty
    if risk_flags:
        reasons.append("风险信号：" + "、".join(risk_flags))

    # 7) 配件 / 非整机
    if is_accessory_title(title) or is_low_price_accessory(title, price, market):
        if "疑似配件/非整机" not in flags:
            flags.append("疑似配件/非整机")
        breakdown["非整机"] = ACCESSORY_PENALTY
        hard = True

    # 8) 商品属性（名称只用于搜索，不参与判定）
    #    漏写 -8/项（上限 -16）；写了别的值 / 一项都没命中 -30，不进商品库。
    banned_hits = [token for token in exclude_tokens(note) if token in _fold_spec(title)]
    if banned_hits:
        flags.append("含排除词")
        reasons.append("标题包含备注排除词：" + "、".join(banned_hits[:3]))
        breakdown["匹配"] = MATCH_NOTE_BANNED
        hard = True          # 用户明确排除的东西，不该只是扣点分了事
    elif match.conflict:
        breakdown["匹配"] = MATCH_WRONG
        flags.append("规格冲突：" + "、".join(match.conflict[:3]))
        reasons.append("商品属性写了别的值：" + "、".join(match.conflict[:4]))
        if (ai_match or "").strip().lower() == "conflict":
            flags.append("AI 确认属性不符")
            reasons.append("AI 复核认定规格与关注属性不符（含假命中）")
    elif match.hide:
        breakdown["匹配"] = MATCH_WRONG
        flags.append("属性全未命中：" + "、".join(match.absent[:3]))
        reasons.append("关注属性一项都没命中：" + "、".join(match.absent[:4]))
        if (ai_match or "").strip().lower() == "miss":
            flags.append("AI 确认属性不符")
            reasons.append("AI 复核认定关注属性一项都对不上")
    elif match.absent:
        breakdown["匹配"] = max(MATCH_ABSENT_CAP, MATCH_ABSENT_EACH * len(match.absent))
        flags.append("属性未写：" + "、".join(match.absent[:3]))
        reasons.append("商品属性没提：" + "、".join(match.absent[:4]))

    # 9) AI 加减分：只在复核过且未过期时传入，规则重算时原样带上
    if ai_hard:
        hard = True
        flags.append("AI 确认硬伤")
        reasons.append("AI 从描述或实拍确认有硬伤")
    delta = clamp_ai_delta(ai_delta, hard=ai_hard)
    if delta:
        breakdown["AI"] = delta
        reasons.append(f"AI 对价格/成色/卖家修正 {delta:+d}")

    # 汇总：基础分 + 各维度，一次性封顶；封顶差额单独记一行，保证明细能加回总分
    raw = BASE_SCORE + sum(breakdown.values())
    final, cap_notes = _finalize(raw, grade=grade, match=match, hard=hard, age_hours=age_hours)
    if abs(final - raw) >= 1:
        breakdown["封顶"] = round(final - raw, 1)
    reasons.extend(cap_notes)

    if hard:
        verdict = VERDICT_SKIP
    elif final >= VERDICT_STRONG_AT:
        verdict = VERDICT_STRONG
    elif final >= VERDICT_WATCH_AT:
        verdict = VERDICT_WATCH
    elif final >= VERDICT_HOLD_AT:
        verdict = VERDICT_HOLD
    else:
        verdict = VERDICT_SKIP

    return ScoreResult(
        score=final,
        verdict=verdict,
        reasons=reasons,
        flags=flags,
        breakdown=breakdown,
        market=market,
        spec_key=spec or market.spec_key,
        discount_pct=discount,
        match_state=match.state,
    )
