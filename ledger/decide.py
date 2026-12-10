# -*- coding: utf-8 -*-
"""分类决策 Agent（契约 §2.3）。

- 纯离线、确定性、幂等：同一批 ``Txn`` 反复 ``decide()`` 结果完全一致。
- 可解释：``Decision.reason`` 说明命中了哪条规则的什么依据，
  ``Decision.candidates`` 给出按得分排序的候选分类（前 2~3 个），前端可直接展示。
- 低置信度：``confidence < low_confidence``（默认 0.55）时追加
  ``model.FLAG_LOW_CONFIDENCE``；收入/不计收支行也给分类（默认「其他」），
  但方向字段不变，因此不会进入支出统计。
- **全离线**：本模块只 import 标准库 + ``ledger.model`` / ``ledger.rules``。
  工程**不提供**任何在线模型或 API Key 能力（按用户要求移除），因此不存在
  "被配置成联网"的可能。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from . import model, rules as rules_mod
from .rules import Rule

log = logging.getLogger("ledger.decide")

# 参与关键词匹配的字段（与 rules.DEFAULT_TEXT_FIELDS 一致）
TEXT_FIELDS: tuple[str, ...] = rules_mod.DEFAULT_TEXT_FIELDS

# 收入方向的兜底理由（不写订单号/账号，避免敏感信息进日志与界面）
INCOME_TYPES: tuple[str, ...] = (
    "转账", "群收款", "红包", "退款", "收款", "转入", "返还", "收入",
)


@dataclass
class Decision:
    """单条交易的分类决策结果。"""

    category: str
    confidence: float                  # 0~1
    reason: str
    candidates: list[tuple[str, float]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "confidence": round(self.confidence, 3),
            "reason": self.reason,
            "candidates": [[c, round(s, 3)] for c, s in self.candidates],
        }


# --------------------------------------------------------------------------
# 打分
# --------------------------------------------------------------------------
def _amount_in_window(txn: model.Txn, rule: Rule) -> bool:
    if rule.amount_min is not None and txn.amount < rule.amount_min:
        return False
    if rule.amount_max is not None and txn.amount > rule.amount_max:
        return False
    return True


def rule_evidence(txn: model.Txn, rule: Rule) -> tuple[int, int, int, list[str]]:
    """返回 ``(fired, kw_hits, total, matched)``。

    - ``fired``：命中的证据条数（关键词 + 类型 + 金额窗口 + 方向）。
    - ``kw_hits``：其中关键词命中数（比类型命中更有说服力）。
    - ``total``：规则声明的证据总数（含未命中的关键词；关键词列表是「或」语义，
      所以未命中的关键词**不**应拉低得分）。
    - ``matched``：命中的关键词文本，用于拼可解释的理由。
    """
    text = rules_mod.txn_text(txn, TEXT_FIELDS)
    kw_total = 0
    kw_hits = 0
    fired = 0
    matched: list[str] = []

    for kw in rule.keywords:
        needle = model.clean_text(kw).lower()
        if not needle:
            continue
        kw_total += 1
        if needle in text:
            kw_hits += 1
            fired += 1
            matched.append(needle)

    type_total = 0
    for tp in rule.types:
        needle = model.clean_text(tp)
        if not needle:
            continue
        type_total += 1
        if needle == txn.trade_type.strip():
            fired += 1
            matched.append(f"类型={needle}")

    if rule.amount_min is not None or rule.amount_max is not None:
        if _amount_in_window(txn, rule):
            fired += 1

    if rule.direction:
        if txn.direction != rule.direction:
            # 方向不符：整条规则作废（收入行不该被「拼多多」判成购物）
            return 0, 0, kw_total + type_total, []
        fired += 1

    return fired, kw_hits, kw_total + type_total, matched


def _rule_score(txn: model.Txn, rule: Rule) -> tuple[float, list[str]]:
    """单条规则得分。

    ``score = 证据饱和度 × 具体度 × 规则权重``

    - 证据饱和度 ``kw/(kw+0.5)``：1 个关键词 = 0.667，2 个 = 0.80，3 个 = 0.857。
    - 具体度：关键词表越长的规则越笼统，得分略降（最多 −20%）。

    **这里刻意不做 ``kw_hits / kw_total`` 的比例惩罚。** ``keywords`` 是「或」语义
    （见 ``rule_evidence`` 文档）：命中 3/21 条意味着拿到了 3 条独立证据，而不是
    "只有 3/21 可信"。用比例惩罚会让**覆盖面越全的规则反而越不自信**，与设计相悖——
    该缺陷曾导致「单一强规则命中」只能拿到 0.71 置信度、低于契约要求的 0.8。
    """
    fired, kw_hits, kw_total, matched = rule_evidence(txn, rule)
    if fired <= 0 or rule.weight <= 0:
        return 0.0, []
    keyword_factor = (0.55 + 0.45 * (kw_hits / (kw_hits + 0.5))) if kw_hits else 0.60
    specificity = max(0.8, 1.0 - 0.004 * max(0, kw_total - 5))
    score = keyword_factor * specificity * rule.weight
    if score <= 0:
        return 0.0, []
    return score, matched


# --------------------------------------------------------------------------
# 规则预编译：``clean_text`` / ``lower`` / taxonomy 映射只做一次
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class _CompiledRule:
    """规则关键词/类型的归一化结果（``DecisionAgent`` 构造时一次算好）。"""

    rule: Rule
    keywords: tuple[str, ...]          # 已 clean_text + lower，且非空
    types: tuple[str, ...]             # 已 clean_text，且非空
    category: str                      # 已映射到当前 taxonomy


def _compile_rule(rule: Rule, taxonomy: Sequence[str] | None,
                  fallback: str) -> _CompiledRule:
    """把一条规则的关键词/类型/taxonomy 分类预计算成只读结构。"""
    keywords = tuple(
        needle for needle in (model.clean_text(kw).lower() for kw in rule.keywords)
        if needle
    )
    types = tuple(
        needle for needle in (model.clean_text(tp) for tp in rule.types)
        if needle
    )
    return _CompiledRule(
        rule=rule,
        keywords=keywords,
        types=types,
        category=rules_mod.category_of(rule, taxonomy, fallback=fallback),
    )


def _score_compiled(txn: model.Txn, compiled: _CompiledRule,
                    text: str, trade_type: str) -> tuple[float, list[str], int]:
    """与 :func:`_rule_score` 等价，但复用预归一化规则和交易文本。

    返回 ``(score, matched, kw_hits)``：``kw_hits`` 是关键词命中数，
    直接供调用方计算证据数，避免再跑一遍 ``rule_evidence``。
    """
    rule = compiled.rule
    kw_hits = 0
    fired = 0
    matched: list[str] = []

    for needle in compiled.keywords:
        if needle in text:
            kw_hits += 1
            fired += 1
            matched.append(needle)

    for needle in compiled.types:
        if needle == trade_type:
            fired += 1
            matched.append(f"类型={needle}")

    if rule.amount_min is not None or rule.amount_max is not None:
        if _amount_in_window(txn, rule):
            fired += 1

    if rule.direction:
        if txn.direction != rule.direction:
            return 0.0, [], 0
        fired += 1

    if fired <= 0 or rule.weight <= 0:
        return 0.0, [], kw_hits

    keyword_factor = (0.55 + 0.45 * (kw_hits / (kw_hits + 0.5))) if kw_hits else 0.60
    kw_total = len(compiled.keywords) + len(compiled.types)
    specificity = max(0.8, 1.0 - 0.004 * max(0, kw_total - 5))
    score = keyword_factor * specificity * rule.weight
    if score <= 0:
        return 0.0, [], kw_hits
    return score, matched, kw_hits


# --------------------------------------------------------------------------
# 决策主体
# --------------------------------------------------------------------------
class DecisionAgent:
    """纯离线规则决策主体：本工程不提供任何联网能力。"""

    def __init__(self, taxonomy: Sequence[str], rules: list[Rule] | None = None,
                 low_confidence: float = 0.55) -> None:
        names = [model.clean_text(x) for x in (taxonomy or [])]
        self.taxonomy: list[str] = [n for n in names if n] or list(model.DEFAULT_TAXONOMY)
        self.rules: list[Rule] = list(rules) if rules is not None else rules_mod.default_rules()
        self.low_confidence = float(low_confidence)
        self._order = rules_mod.taxonomy_key(self.taxonomy)
        # 规则与 taxonomy 在构造后视为只读：关键词/类型归一化、分类映射只算一次
        self._fallback = self._fallback_category()
        self._compiled_rules: tuple[_CompiledRule, ...] = tuple(
            _compile_rule(rule, self.taxonomy, self._fallback)
            for rule in self.rules
        )

    # ---- 对外 ------------------------------------------------------------
    def decide_one(self, txn: model.Txn) -> Decision:
        """给一条交易打分并返回决策（**不**修改 txn）。"""
        return self._decide_by_rules(txn)

    def decide(self, txns: list[model.Txn]) -> list[model.Txn]:
        """就地写入 ``category/confidence/reason/candidates``（幂等）。

        收入与不计收支行同样会拿到分类（默认「其他」），方向字段不变，
        因此不会进入 ``RunResult.category_totals`` 的支出统计。
        """
        for txn in txns:
            self._apply(txn, self._decide_by_rules(txn))
        return txns

    def explain(self) -> dict:
        """规则条数与可解释性摘要（给前端「为什么这么分」面板）。"""
        by_cat: dict[str, int] = {}
        by_source: dict[str, int] = {}
        for rule in self.rules:
            cat = rules_mod.category_of(rule, self.taxonomy, fallback=rule.category)
            by_cat[cat] = by_cat.get(cat, 0) + 1
            by_source[rule.source] = by_source.get(rule.source, 0) + 1
        return {
            "rules": len(self.rules),
            "by_category": by_cat,
            "by_source": by_source,
            "keywords": sum(len(r.keywords) for r in self.rules),
            "taxonomy": list(self.taxonomy),
            "low_confidence": self.low_confidence,
            # 本工程只在本地跑：没有在线模型、没有凭据字段、没有出站网络调用
            "offline": True,
        }

    # ---- 内部 ------------------------------------------------------------
    def _apply(self, txn: model.Txn, decision: Decision) -> None:
        txn.category = decision.category
        txn.confidence = round(decision.confidence, 4)
        txn.reason = decision.reason
        txn.candidates = [(c, round(s, 4)) for c, s in decision.candidates]
        low = decision.confidence < self.low_confidence
        if low:
            # 先移除再追加：重复 decide() 不会累积重复标记（幂等）
            while model.FLAG_LOW_CONFIDENCE in txn.flags:
                txn.flags.remove(model.FLAG_LOW_CONFIDENCE)
            txn.flags.append(model.FLAG_LOW_CONFIDENCE)
        elif model.FLAG_LOW_CONFIDENCE in txn.flags:
            txn.flags.remove(model.FLAG_LOW_CONFIDENCE)

    def _decide_by_rules(self, txn: model.Txn) -> Decision:
        fallback = self._fallback
        by_category: dict[str, float] = {}
        support: dict[str, int] = {}
        best_rule: dict[str, tuple[float, Rule, list[str], int]] = {}
        # 每条交易只拼一次匹配文本；原先每条规则都要重新拼一遍
        text = rules_mod.txn_text(txn, TEXT_FIELDS)
        trade_type = (txn.trade_type or "").strip()

        for compiled in self._compiled_rules:
            rule = compiled.rule
            if txn.direction != model.DIR_EXPENSE and rule.keywords:
                # 收入/不计收支行：任何带「消费关键词」的规则都不参与打分。
                # 否则「打开拼多多，领更多现金红包」（收入）会被判成购物。
                continue
            score, matched, kw_hits = _score_compiled(txn, compiled, text, trade_type)
            if score <= 0:
                continue
            # 证据数 = 关键词命中 + 「交易类型/交易分类」精确命中。
            # 早期实现只数关键词，于是纯类型命中的条目（如支付宝 交易分类=日用百货）
            # 拿不到证据分，被判 0.542 并贴「低置信度」，而同类支出行是 0.706 ——
            # 同一类交易、同一个依据，置信度却差一档，复核队列被无谓撑大。
            hits = kw_hits + sum(
                1 for needle in compiled.types if needle == trade_type)
            cat = compiled.category
            if cat not in by_category:
                by_category[cat] = score
                support[cat] = 1
                best_rule[cat] = (score, rule, matched, hits)
                continue
            support[cat] += 1
            if score > best_rule[cat][0]:
                by_category[cat] = score
                best_rule[cat] = (score, rule, matched, hits)

        candidates = self._rank(by_category, fallback)
        if not candidates or candidates[0][1] <= 0:
            return self._fallback_decision(txn, fallback, candidates)

        top_cat, top_score = candidates[0]
        runner_score = candidates[1][1] if len(candidates) > 1 else 0.0
        _, rule, matched, best_hits = best_rule[top_cat]
        confidence = self._confidence(top_score, runner_score, support.get(top_cat, 1),
                                      hits=best_hits)
        return Decision(
            category=top_cat,
            confidence=confidence,
            reason=self._reason(top_cat, rule, matched, txn),
            candidates=candidates,
        )

    def _rank(self, by_category: Mapping[str, float], fallback: str
              ) -> list[tuple[str, float]]:
        """按得分降序排候选；完全同分时用 taxonomy 顺序、再按名称决胜（确定性）。"""
        items = list(by_category.items())
        items.sort(key=lambda kv: (-kv[1], self._order.get(kv[0], len(self._order)), kv[0]))
        ranked = [(cat, round(score, 4)) for cat, score in items[:3]]
        if len(ranked) == 1 and ranked[0][0] != fallback:
            ranked.append((fallback, 0.0))
        return ranked

    def _confidence(self, top: float, runner: float, support: int,
                    hits: int = 0) -> float:
        """置信度标定（契约 §2.3）。

        标定目标（左侧为情形，右侧为期望区间）：

        - 无任何规则命中（兜底）        → < 0.55，会被标记「低置信度」
        - 单个具体证据、无竞争          → ≈ 0.66–0.80
        - 单一强规则多证据命中          → ≥ 0.85
        - 存在接近的竞争分类            → 明显下降（< 0.7）

        ``hits`` = 关键词命中数 + 交易类型精确命中数（两者都是独立证据）。
        早期实现只数关键词，且另有一个 ``slow_burn`` 项专门惩罚 ``support <= 1``，
        恰好打击了「单一强规则」这一最该自信的情形，均已修正。
        """
        if top <= 0:
            # 兜底：远低于阈值 0.55，保证会进入复核队列
            return round(rules_mod.BASE_CONFIDENCE * 0.8, 4)
        evidence = min(1.0, 0.66 + 0.17 * max(0, hits - 1)) if hits else 0.30
        height = max(0.0, min(1.0, top / 1.2))
        separation = max(0.0, min(1.0, (top - runner) / top))
        support_bonus = min(1.0, max(0, support - 1) / 2.0)
        value = (0.26 + 0.34 * evidence + 0.20 * height
                 + 0.12 * separation + 0.04 * support_bonus)
        return max(rules_mod.CONFIDENCE_MIN,
                   min(rules_mod.CONFIDENCE_MAX, round(value, 4)))

    def _reason(self, category: str, rule: Rule, matched: list[str],
                txn: model.Txn) -> str:
        mark = self._primary_evidence(matched)
        why = rule.reason or f"规则[{rule.source}]：命中「{rule.category}」"
        if mark:
            return f"{category}：{why}（依据：{mark}）"
        return f"{category}：{why}"

    def _primary_evidence(self, matched: list[str]) -> str:
        """挑一个最有说服力的命中依据（长关键词优先），且绝不回显超长订单号。"""
        if not matched:
            return ""
        ordered = sorted(matched, key=lambda s: (-len(s), s))
        for token in ordered:
            if "类型=" in token:
                return token
        token = ordered[0]
        if token.isdigit() and len(token) > 8:
            return "金额/文本特征"
        return token if len(token) <= 24 else token[:24] + "…"

    def _fallback_category(self) -> str:
        return rules_mod.pick_category(model.FALLBACK_CATEGORY, self.taxonomy,
                                       fallback=self.taxonomy[-1])

    def _fallback_decision(self, txn: model.Txn, fallback: str,
                           candidates: list[tuple[str, float]]) -> Decision:
        if txn.direction == model.DIR_INCOME:
            reason = f"{fallback}：收入行，不参与支出统计，归入兜底分类"
        elif txn.direction == model.DIR_NEUTRAL:
            reason = f"{fallback}：不计收支行，不参与支出统计，归入兜底分类"
        else:
            reason = f"{fallback}：无规则命中，兜底分类"
        return Decision(
            category=fallback,
            confidence=self._confidence(0.0, 0.0, 0),
            reason=reason,
            candidates=candidates or [(fallback, 0.0)],
        )


# --------------------------------------------------------------------------
# 本工程**不提供**任何在线模型 / API Key 能力（按用户要求移除）
# --------------------------------------------------------------------------
# 原先此处有 build_llm_backend / UnavailableLLMBackend / LLMUnavailableError
# 三个骨架对象，以及 Settings 上的 mode / base_url / model_name / api_key 四个字段。
# 用户要求「工程只在本地跑」，因此整条在线路径已删除：
#   · 分类完全由本模块的离线规则库决定；
#   · 设置里不再有任何凭据字段，也就不存在"密钥泄露"这条风险面；
#   · 服务端不再对外提供 /api/settings/test-llm 之类的连通性测试接口。
# 这不是"默认关闭"，而是"没有这个能力"——避免留一个开关让人误以为可以打开。


__all__ = [
    "Decision", "DecisionAgent",
    "rule_evidence", "TEXT_FIELDS", "INCOME_TYPES",
]
