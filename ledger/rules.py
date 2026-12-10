# -*- coding: utf-8 -*-
"""分类规则库（契约 §2.3）。

设计原则
--------
1. **可解释**：每条规则都带中文 ``reason``，决策理由直接由它拼出来，
   前端给用户看的就是「命中了哪条规则、命中了什么依据」。
2. **纯离线**：只 import 标准库 + ``ledger.model``；本模块不做任何 I/O。
3. **确定性**：``default_rules()`` 每次返回同样的顺序与内容；打分只看文本与规则本身，
   不依赖时间、随机数、字典迭代顺序之外的任何状态。
4. **具体优先于笼统**：关键词/交易类型命中「商品」「交易对方」时的权重
   （``KEYWORD_WEIGHT`` / ``TYPE_WEIGHT``）高于笼统的交易类型命中。真实数据里
   「教育培训 + 校园食堂 pos」这类行，交易类型是教育培训、商品才是真依据。
5. **方向约束**：带 ``direction`` 的规则只对同方向的交易生效，避免把「拼多多领红包」
   这种收入行误判成购物，或把「教育部教育考试院退款」误判成学杂费支出。

规则库来自真实数据实测（`26.9/` 微信 59 行 + 支付宝 189 行，以及成品
`2025-9账单/zfk九月份记账账单.xlsx` 的 117 行），覆盖的商户/关键词见各条 ``reason``。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

from . import model

# --------------------------------------------------------------------------
# 打分常量：决定置信度区间的标尺（改动会直接影响 Decision.confidence）
# --------------------------------------------------------------------------
KEYWORD_WEIGHT = 1.00   # 「对方+商品+类型+备注」文本里命中关键词
TYPE_WEIGHT = 0.60      # 命中源「交易类型/交易分类」
RULE_SCALE = 0.30       # 单条规则得分 → 置信度贡献的上限
BASE_CONFIDENCE = 0.45  # 兜底/无命中时的基准
SUPPORT_STEP = 0.05     # 每多一条同分类规则的支持
MARGIN_SCALE = 0.075    # 与次优分类的差距贡献
CONFIDENCE_MIN = 0.10
CONFIDENCE_MAX = 0.97

# 学习规则：命中的分类名必须仍在当前分类体系内，否则规则永远打不出来
LEARNED_WEIGHT = 3.0


@dataclass
class Rule:
    """一条分类规则。``keywords`` / ``types`` 命中任一即计一次证据。"""

    category: str
    keywords: tuple[str, ...] = ()
    types: tuple[str, ...] = ()
    amount_min: float | None = None
    amount_max: float | None = None
    direction: str | None = None       # 限定 支出/收入；None 表示不限制
    weight: float = 1.0
    reason: str = ""
    source: str = "builtin"            # builtin | learned | user
    extras: tuple[str, ...] = ()       # 参与关键词匹配的附加 Txn 字段名（默认含备注）

    # ---- 只读工具 --------------------------------------------------------
    def evidence_count(self) -> int:
        return len(self.keywords) + len(self.types)

    def is_strong(self) -> bool:
        """强规则：权重高且至少有一条具体关键词/类型，命中即可给高置信度。"""
        return self.weight >= 1.5 and bool(self.keywords)


# 关键词匹配时默认拼接的字段（含备注：成品把「C语言教材」这类真依据写在备注列）
DEFAULT_TEXT_FIELDS: tuple[str, ...] = ("counterparty", "product", "trade_type", "note")


def txn_text(txn: model.Txn, fields: Sequence[str] = DEFAULT_TEXT_FIELDS) -> str:
    """把交易的若干文本字段拼成小写匹配文本（忽略大小写）。"""
    parts: list[str] = []
    for name in fields:
        value = getattr(txn, name, "")
        text = model.clean_text(value)
        if text:
            parts.append(text)
    return " ".join(parts).lower()


# --------------------------------------------------------------------------
# 内置规则库
# --------------------------------------------------------------------------
_CAT_STUDY = "学杂费"
_CAT_SHOP = "购物"
_CAT_LIFE = "生活支出（含吃饭喝水洗衣服出行）"
_CAT_OTHER = model.FALLBACK_CATEGORY


def default_rules() -> list[Rule]:
    """内置规则库（顺序即优先级/展示顺序；打分本身与顺序无关，除非完全同分）。"""
    return [
        # ---------------- 数字服务 / 兜底：优先级最高，防止误吞 ----------------
        Rule(_CAT_OTHER, keywords=(
            "深度求索", "deepseek", "api服务", "阿里云", "腾讯云", "aliyun", "tencentcloud",
            "投资理财", "csfunds", "基金", "余额宝收益", "账户存取", "花呗",
        ), weight=2.0, reason="规则[其他·数字服务]：命中数字服务/投资理财关键词，归入「其他」"),

        # ------------------------------- 学杂费 -------------------------------
        Rule(_CAT_STUDY, keywords=(
            "教材", "书费", "book", "cet", "考试费", "考试院", "准考证", "报名费", "学籍",
            "学费", "住宿费", "保险费", "保险", "军训", "押金", "体检", "证书", "考证",
            "打印", "复印", "体检费",
        ), weight=2.0, reason="规则[学杂费·学习与考试]：命中教材/书本/考试/证书/打印等关键词"),
        Rule(_CAT_STUDY, types=(
            "教育部教育考试院", "报名费", "学籍",
        ), weight=2.0, reason="规则[学杂费·考试机构]：交易类型为考试/报名机构"),
        Rule(_CAT_STUDY, keywords=(
            "教育部教育考试院", "四六级", "四级考试", "六级考试", "英语等级",
        ), weight=1.8, reason="规则[学杂费·考试机构]：命中教育考试机构关键词"),

        # -------------------------------- 购物 --------------------------------
        Rule(_CAT_SHOP, keywords=(
            "拼多多", "京东", "淘宝", "天猫", "唯品会", "订单编号", "商户单号",
            "日用百货", "印象校联", "教育超市", "运动户外", "文化休闲", "商业服务",
            "便利店", "文具",
        ), weight=0.6, reason="规则[购物·电商与零售]：命中电商平台/订单号/百货零售关键词"),
        Rule(_CAT_SHOP, types=(
            "日用百货", "运动户外", "文化休闲", "商业服务",
        ), weight=0.6, reason="规则[购物·零售类型]：交易类型属于零售/百货消费"),

        # ----------------------------- 生活支出 ------------------------------
        Rule(_CAT_LIFE, keywords=(
            "食堂", "餐厅", "餐饮", "美食", "小吃", "饭店", "牛肉", "拉面", "三明治",
            "奶茶", "蜜雪", "luckin", "coffee", "咖啡", "水果", "水果捞", "美团", "团购",
            "洗衣", "清衣舍", "佰米", "佰途", "饮水", "水控", "直饮", "慧生活",
            "电费", "水费", "充值", "一卡通", "单车", "出行", "滴滴", "骑安", "顺风车",
            "停车", "停车场", "租车", "医疗", "健康", "药店", "生活服务", "超市",
            "交通出行", "维修", "报修", "订水", "订餐", "话费", "燃气",
            # 支付宝的「交易分类」取值同时作为关键词登记：该字段在不同导出批次里
            # 可能落在 trade_type / product / note 任一位置，只用 types 精确匹配会漏。
            "餐饮美食", "医疗健康", "充值缴费", "教育培训",
        ), weight=0.8, reason="规则[生活支出·日常消费]：命中吃饭/喝水/洗衣/出行/缴费等日常关键词"),
        Rule(_CAT_LIFE, types=(
            "餐饮美食", "交通出行", "生活服务", "医疗健康", "充值缴费", "教育培训",
        ), weight=0.6, reason="规则[生活支出·消费类型]：交易类型属于日常消费（含食堂 pos 记的教育培训）"),
        Rule(_CAT_LIFE, keywords=("_食堂",), weight=1.5,
             reason="规则[生活支出·食堂pos]：商品为校园食堂 pos 串（交易类型可能记为教育培训）"),

        # ------------------------- 明确排除的噪声（不计分） --------------------
        Rule(_CAT_OTHER, keywords=(
            "退款", "解冻", "零钱通", "转入零钱通", "提现", "红包",
        ), weight=0.0, reason="规则[其他·资金往来]：退款/提现/零钱通存取属于资金往来，不做消费分类"),
    ]


def builtin_rules() -> list[Rule]:
    """``default_rules`` 的别名（便于调用方语义化书写）。"""
    return default_rules()


# --------------------------------------------------------------------------
# 学习规则（纠正闭环）
# --------------------------------------------------------------------------
def load_learned(corrections: Iterable[Mapping[str, Any]] | None) -> list[Rule]:
    """把用户的纠正记录变成高权重规则（``source='learned'``，weight >= 3.0）。

    ``corrections`` 元素形如::

        {"txn_id": "...", "pattern": "拼多多平台商户", "category": "购物", "source": "微信", "note": ""}

    只有 ``pattern`` 与 ``category`` 都非空的记录才会生成规则；
    生成的规则权重恒为 ``LEARNED_WEIGHT``（>= 3.0），命中即高置信度。
    输出顺序与输入一致（确定性），重复模式只保留第一次出现的分类。
    """
    rules: list[Rule] = []
    seen: set[tuple[str, str]] = set()
    for item in corrections or ():
        if not isinstance(item, Mapping):
            continue
        pattern = model.clean_text(item.get("pattern"))
        category = model.clean_text(item.get("category"))
        if not pattern or not category:
            continue
        if len(pattern) < 2:
            # 单字模式会大面积误命中，丢弃而不是静默降权
            continue
        key = (category, pattern.lower())
        if key in seen:
            continue
        seen.add(key)
        rules.append(Rule(
            category=category,
            keywords=(pattern,),
            weight=LEARNED_WEIGHT,
            reason=f"规则[已学习]：你曾把「{pattern}」归入「{category}」",
            source="learned",
        ))
    return rules


# --------------------------------------------------------------------------
# 辅助
# --------------------------------------------------------------------------
def pick_category(text: str, taxonomy: Sequence[str], fallback: str = model.FALLBACK_CATEGORY) -> str:
    """把一个文本分类名映射到 taxonomy 里真实存在的分类；实在没有则返回 fallback。

    用「精确 → 双向包含 → 互为子串」三级匹配，避免像 ``load_learned`` 那样
    拿到「生活支出」这种短名后规则永远打不出来（真实分类名是
    「生活支出（含吃饭喝水洗衣服出行）」）。
    """
    name = model.clean_text(text)
    if not name:
        return fallback
    for item in taxonomy:
        if item == name:
            return item
    for item in taxonomy:
        if item in name or name in item:
            return item
    return fallback


def category_of(rule: Rule, taxonomy: Sequence[str] | None = None,
                fallback: str = model.FALLBACK_CATEGORY) -> str:
    """规则声明的分类 → 本次运行 taxonomy 里的分类名。"""
    if taxonomy is None:
        return rule.category
    return pick_category(rule.category, taxonomy, fallback=fallback)


def taxonomy_key(taxonomy: Sequence[str]) -> dict[str, int]:
    """分类在 taxonomy 中的序号（用于完全同分时的确定性决胜）。"""
    return {name: i for i, name in enumerate(taxonomy)}


__all__ = [
    "Rule", "default_rules", "builtin_rules", "load_learned",
    "txn_text", "pick_category", "category_of", "taxonomy_key",
    "DEFAULT_TEXT_FIELDS", "KEYWORD_WEIGHT", "TYPE_WEIGHT",
    "LEARNED_WEIGHT", "BASE_CONFIDENCE", "RULE_SCALE",
]
