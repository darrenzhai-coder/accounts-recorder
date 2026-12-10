# -*- coding: utf-8 -*-
"""分类决策 Agent 的测试（契约 §2.3）。

用例里的商户/商品串全部取自真实数据：`26.9/` 的微信 xlsx（59 行）与支付宝 csv（189 行），
以及成品 `2025-9账单/zfk九月份记账账单.xlsx` 的三张分类 sheet。
"""
from __future__ import annotations

import inspect
from datetime import datetime

import pytest

from ledger import decide, model
from ledger.rules import Rule, load_learned, pick_category

WECHAT = model.SOURCE_WECHAT
ALIPAY = model.SOURCE_ALIPAY

STUDY = "学杂费"
SHOP = "购物"
LIFE = "生活支出（含吃饭喝水洗衣服出行）"
OTHER = "其他"


def T(source: str, when: str, direction: str, amount: float, *,
      trade_type: str = "", counterparty: str = "", product: str = "",
      pay_method: str = "", status: str = "支付成功", order_no: str = "",
      merchant_no: str = "", note: str = "", raw_index: int = 1,
      source_file: str = "") -> model.Txn:
    """按契约构造一条 Txn（只用于测试，不依赖 data-plane 的 loaders）。"""
    stamp = datetime.strptime(when, "%Y-%m-%d %H:%M:%S")
    return model.Txn(
        txn_id=model.make_txn_id(source, stamp, amount, counterparty, product, raw_index),
        source=source, time=stamp, direction=direction, amount=amount,
        trade_type=trade_type, counterparty=counterparty, product=product,
        pay_method=pay_method, status=status, order_no=order_no,
        merchant_no=merchant_no, note=note, raw_index=raw_index,
        source_file=source_file,
    )


def _build(rows: list[model.Txn], *, source: str = WECHAT,
           path: str = "26.9/wx.xlsx") -> model.SourceFile:
    return model.SourceFile(path=path, source=source, rows=list(rows), header_row_index=18)


# 真实数据样本 → 期望分类
REAL_CASES = [
    # ---- 学杂费 ----
    (T(WECHAT, "2025-09-11 14:14:01", "支出", 25.10, trade_type="商户消费",
       counterparty="京东", product="京东-订单编号336795822763",
       note="杭电教材（自己买）"), STUDY),
    (T(WECHAT, "2026-09-01 11:48:10", "支出", 10.0, trade_type="商户消费",
       counterparty="杭州深度求索", product="DeepSeek-API服务(139******46)"), OTHER),
    # ---- 购物 ----
    (T(WECHAT, "2026-09-27 12:46:12", "支出", 13.0, trade_type="商户消费",
       counterparty="拼多多", product="商户单号XP1926092712101957461712001356"), SHOP),
    (T(WECHAT, "2025-09-22 22:35:41", "支出", 1.0, trade_type="商户消费",
       counterparty="京东", product="京东-订单编号337605737485"), SHOP),
    (T(ALIPAY, "2026-09-10 10:30:00", "支出", 100.0, trade_type="运动户外",
       counterparty="/", product=""), SHOP),
    # ---- 生活支出：吃饭喝水洗衣出行 ----
    (T(WECHAT, "2026-09-30 13:29:15", "支出", 8.0, trade_type="商户消费",
       counterparty="蜜雪冰城", product="蜜雪冰城947454店"), LIFE),
    (T(WECHAT, "2026-09-20 15:58:08", "支出", 22.65, trade_type="商户消费",
       counterparty="luckin coffee", product="订单付款"), LIFE),
    (T(ALIPAY, "2026-09-12 11:56:15", "支出", 15.0, trade_type="餐饮美食",
       counterparty="电子科大信工学院食堂",
       product="杭州电子科技大学信息工程学院_食堂"), LIFE),
    (T(ALIPAY, "2026-09-11 17:41:54", "支出", 12.0, trade_type="教育培训",
       counterparty="杭州电子科技大学信息工程学院",
       product="杭州电子科技大学信息工程学院_食堂_pos"), LIFE),
    (T(WECHAT, "2026-09-30 13:44:57", "支出", 30.0, trade_type="商户消费",
       counterparty="杭州电子科技大学", product="一卡通充值"), LIFE),
    (T(ALIPAY, "2026-09-25 17:45:00", "支出", 87.5, trade_type="餐饮美食",
       counterparty="shh***@163.com", product=""), LIFE),
    (T(WECHAT, "2026-09-28 23:35:09", "支出", 1.8, trade_type="商户消费",
       counterparty="广州骑安", product="单车"), LIFE),
    (T(WECHAT, "2026-09-29 16:14:28", "支出", 2.0, trade_type="商户消费",
       counterparty="杭州电子科技大学（后勤洗衣收费）", product="佰途洗衣机订单"), LIFE),
    (T(WECHAT, "2026-09-30 16:28:57", "支出", 5.0, trade_type="商户消费",
       counterparty="吾悦广场", product="拱墅停车场浙A1023D"), LIFE),
    (T(WECHAT, "2026-09-25 12:47:21", "支出", 6.99, trade_type="商户消费",
       counterparty="美团", product="团购-美团App-26092811100300001308113698633061"), LIFE),
    (T(ALIPAY, "2026-09-28 21:46:58", "支出", 0.11, trade_type="生活服务",
       counterparty="慧生活798", product="饮水机设备消费"), LIFE),
    # ---- 其他：数字服务 / 投资理财 / 无依据兜底 ----
    (T(ALIPAY, "2026-09-30 15:35:00", "支出", 39.9, trade_type="其他",
       counterparty="xyg***@service.aliyun.com", product=""), OTHER),
    (T(ALIPAY, "2026-09-28 11:03:00", "支出", 10.0, trade_type="投资理财",
       counterparty="yue***@csfunds.com.cn", product=""), OTHER),
    (T(ALIPAY, "2026-09-14 12:53:00", "支出", 33.0, trade_type="其他",
       counterparty="139******95", product=""), OTHER),
]


@pytest.mark.parametrize("txn,expected", REAL_CASES,
                         ids=[f"{t.counterparty or t.trade_type}->{c}" for t, c in REAL_CASES])
def test_real_merchant_samples_are_classified(txn, expected):
    agent = decide.DecisionAgent(list(model.DEFAULT_TAXONOMY))
    decision = agent.decide_one(txn)
    assert decision.category == expected, (
        f"{txn.counterparty}/{txn.product} 应为 {expected}，实际 {decision.category}："
        f"{decision.reason}")


def test_reason_and_candidates_are_explainable():
    txn = next(t for t, c in REAL_CASES if c == STUDY)
    decision = decide.DecisionAgent(list(model.DEFAULT_TAXONOMY)).decide_one(txn)
    assert set(decision.to_dict()) == {"category", "confidence", "reason", "candidates"}
    assert "教材" in decision.reason
    assert 2 <= len(decision.candidates) <= 3
    scores = [score for _, score in decision.candidates]
    assert scores == sorted(scores, reverse=True)
    assert decision.candidates[0][0] == decision.category
    assert all(0.0 <= score <= 5.0 for _, score in decision.candidates)


def test_single_strong_rule_reaches_high_confidence():
    txn = T(WECHAT, "2025-09-14 12:37:54", "支出", 30.0, trade_type="商户消费",
            counterparty="教育部教育考试院", product="第252次CET考试费")
    decision = decide.DecisionAgent(list(model.DEFAULT_TAXONOMY)).decide_one(txn)
    assert decision.category == STUDY
    assert decision.confidence >= 0.8


def test_fallback_is_low_confidence_and_flagged():
    agent = decide.DecisionAgent(list(model.DEFAULT_TAXONOMY))
    txn = T(ALIPAY, "2026-09-03 15:34:00", "支出", 39.18, trade_type="其他",
            counterparty="dir***@antfinus.onmicrosoft.com")
    agent.decide([txn])
    assert txn.category == OTHER
    assert txn.confidence < 0.55
    assert model.FLAG_LOW_CONFIDENCE in txn.flags
    assert "兜底" in txn.reason


def test_income_rows_get_category_but_never_expense_rules():
    agent = decide.DecisionAgent(list(model.DEFAULT_TAXONOMY))
    txn = T(WECHAT, "2026-09-17 17:03:53", "收入", 1.0, trade_type="其他",
            counterparty="打开拼多多，领更多现金红包", note="打开拼多多，领更多现金红包")
    agent.decide([txn])
    assert txn.direction == model.DIR_INCOME
    assert txn.category == OTHER          # 收入行不该被「拼多多」拉进购物
    assert txn.confidence < 0.55
    assert model.FLAG_LOW_CONFIDENCE in txn.flags


def test_neutral_rows_keep_their_own_category():
    agent = decide.DecisionAgent(list(model.DEFAULT_TAXONOMY))
    txn = T(ALIPAY, "2026-09-05 18:46:00", "不计收支", 2417.04, trade_type="账户存取")
    agent.decide([txn])
    assert txn.direction == model.DIR_NEUTRAL
    assert txn.category == OTHER
    assert txn.category in model.DEFAULT_TAXONOMY


def test_decide_is_idempotent_and_deterministic():
    txns = [t for t, _ in REAL_CASES]
    baseline = [t.to_dict() for t in txns]

    agent = decide.DecisionAgent(list(model.DEFAULT_TAXONOMY))
    agent.decide(txns)
    first = [t.to_dict() for t in txns]

    same_agent_again = agent.decide(txns)          # 同一个 agent 再跑一遍
    assert [t.to_dict() for t in same_agent_again] == first

    fresh = [t for t, _ in REAL_CASES]
    decide.DecisionAgent(list(model.DEFAULT_TAXONOMY)).decide(fresh)
    assert [t.to_dict() for t in fresh] == first   # 新 agent 结果一致

    # 原始输入未变 + 标记不累积
    assert len(baseline) == len(first)
    for txn in txns:
        assert txn.flags.count(model.FLAG_LOW_CONFIDENCE) <= 1
        assert len(txn.flags) == len(set(txn.flags))


def test_low_confidence_flag_is_removed_when_confidence_recovers():
    txn = T(ALIPAY, "2026-09-03 15:34:00", "支出", 39.18, trade_type="其他",
            counterparty="dir***@antfinus.onmicrosoft.com")
    agent = decide.DecisionAgent(list(model.DEFAULT_TAXONOMY))
    agent.decide([txn])
    assert model.FLAG_LOW_CONFIDENCE in txn.flags

    # 用户纠正后规则变强：再决策一次，低置信度标记必须被摘掉
    learned = load_learned([{"pattern": "dir***@antfinus", "category": SHOP}])
    strict = decide.DecisionAgent(list(model.DEFAULT_TAXONOMY),
                                  rules=list(decide.rules_mod.default_rules()) + learned)
    strict.decide([txn])
    assert txn.category == SHOP
    assert txn.confidence >= 0.8
    assert model.FLAG_LOW_CONFIDENCE not in txn.flags


def test_categories_are_always_inside_taxonomy():
    agent = decide.DecisionAgent(list(model.DEFAULT_TAXONOMY))
    txns = [t for t, _ in REAL_CASES]
    agent.decide(txns)
    assert all(t.category in agent.taxonomy for t in txns)


def test_pick_category_tolerates_short_learned_names():
    assert pick_category("生活支出", list(model.DEFAULT_TAXONOMY)) == LIFE
    assert pick_category("购物", list(model.DEFAULT_TAXONOMY)) == SHOP
    assert pick_category("不存在的分类", list(model.DEFAULT_TAXONOMY)) == OTHER


def test_learned_rules_are_high_weight():
    learned = load_learned([
        {"txn_id": "a", "pattern": "拼多多平台商户", "category": "购物", "source": "微信"},
        {"txn_id": "b", "pattern": "生活支出", "category": "生活支出", "source": "微信"},
        {"txn_id": "c", "pattern": "", "category": "购物"},          # 无模式 → 丢弃
        {"txn_id": "d", "pattern": "x", "category": "购物"},          # 单字 → 丢弃
        {"txn_id": "e", "pattern": "拼多多平台商户", "category": "购物"},  # 重复 → 去重
    ])
    assert len(learned) == 2
    assert all(r.source == "learned" and r.weight >= 3.0 for r in learned)
    assert all(r.reason for r in learned)

    txn = T(WECHAT, "2025-09-11 14:17:51", "支出", 8.0, trade_type="商户消费",
            counterparty="拼多多平台商户", product="商户单号XP1225091114200981993158008028")
    agent = decide.DecisionAgent(
        list(model.DEFAULT_TAXONOMY),
        rules=list(decide.rules_mod.default_rules()) + learned)
    decision = agent.decide_one(txn)
    assert decision.category == SHOP
    assert decision.confidence >= 0.8
    assert "已学习" in decision.reason


def test_learned_rule_category_is_mapped_into_taxonomy():
    learned = load_learned([{"pattern": "印象校联教育超市", "category": "生活支出"}])
    tax = list(model.DEFAULT_TAXONOMY)
    assert learned[0].category == "生活支出"          # 原始记录保留用户填写的名字
    agent = decide.DecisionAgent(tax, rules=learned)
    txn = T(ALIPAY, "2026-09-19 21:34:53", "支出", 4.5, trade_type="日用百货",
            counterparty="印象校联教育超市", product="条码支付-印象校联-青山湖")
    decision = agent.decide_one(txn)
    assert decision.category == LIFE                   # 决策时映射进 taxonomy
    assert decision.category in tax


def test_explain_summarises_rules_without_network():
    agent = decide.DecisionAgent(list(model.DEFAULT_TAXONOMY))
    info = agent.explain()
    assert info["rules"] == len(decide.rules_mod.default_rules())
    assert info["offline"] is True
    assert info["offline"] is True
    assert info["low_confidence"] == 0.55
    assert set(info["taxonomy"]) == set(model.DEFAULT_TAXONOMY)
    assert info["by_source"].get("builtin", 0) >= 5
    assert sum(info["by_category"].values()) == info["rules"]


def test_decide_one_does_not_touch_input():
    txn = next(t for t, c in REAL_CASES if c == LIFE)
    before = txn.to_dict()
    decide.DecisionAgent(list(model.DEFAULT_TAXONOMY)).decide_one(txn)
    assert txn.to_dict() == before           # decide_one 只算不写


# --------------------------------------------------------------------------
# 规则库自检
# --------------------------------------------------------------------------
def test_default_rules_are_wellformed():
    rules = decide.rules_mod.default_rules()
    assert len(rules) >= 8
    for rule in rules:
        assert rule.category in model.DEFAULT_TAXONOMY, rule.category
        assert rule.reason.strip(), rule
        assert rule.source == "builtin"
        assert rule.weight >= 0.0
        assert rule.keywords or rule.types or rule.amount_min is not None, rule


def test_required_keywords_are_present():
    text = " ".join(k for r in decide.rules_mod.default_rules() for k in r.keywords)
    for needle in ("教材", "书费", "CET", "考试", "保险", "军训", "押金", "打印", "体检",
                   "拼多多", "京东", "淘宝", "天猫", "唯品会", "订单编号", "商户单号",
                   "日用百货", "超市", "印象校联", "运动户外", "文化休闲",
                   "食堂", "餐厅", "蜜雪", "luckin", "咖啡", "水果", "洗衣", "清衣舍",
                   "饮水", "电费", "一卡通", "单车", "滴滴", "停车", "餐饮美食",
                   "交通出行", "医疗健康", "生活服务", "充值缴费", "教育培训",
                   "美团", "深度求索", "DeepSeek", "阿里云", "腾讯云", "投资理财"):
        assert needle.lower() in text.lower(), f"规则库缺少关键词 {needle}"


# --------------------------------------------------------------------------
# 全离线：在线模型 / API Key 能力已按用户要求整体移除
# --------------------------------------------------------------------------
def test_no_online_backend_api_exists():
    """decide 模块里不得再存在任何在线模型入口（不是"关闭"，而是"没有"）。"""
    for name in ("build_llm_backend", "UnavailableLLMBackend", "LLMUnavailableError"):
        assert not hasattr(decide, name), f"decide.{name} 应已移除（工程只在本地跑）"
    for name in ("base_url", "model_name", "api_key", "mode"):
        assert name not in decide.__all__, f"decide.__all__ 不应再导出 {name}"


def test_agent_has_no_llm_attribute_and_explains_offline():
    agent = decide.DecisionAgent(list(model.DEFAULT_TAXONOMY))
    assert not hasattr(agent, "llm"), "DecisionAgent 不应再持有任何在线后端"
    info = agent.explain()
    assert info["offline"] is True
    assert "llm" not in info, "explain() 不应再报告 llm 状态"


def test_settings_has_no_credential_fields():
    """设置模型里不得再有 API Key / Base URL / 模型名 / 在线模式字段。"""
    from ledger import settings as settings_mod

    names = set(settings_mod.Settings().to_dict())
    for banned in ("api_key", "base_url", "model_name", "mode"):
        assert banned not in names, f"Settings 仍带 {banned}"

    # 旧数据库里遗留的同名字段必须在加载时被安全忽略（不能让设置读取崩掉）
    legacy = {"theme": "dark", "api_key": "sk-old", "base_url": "https://old",
              "model_name": "old", "mode": "llm", "freq": "day"}
    loaded = settings_mod.Settings.from_dict(legacy)
    assert loaded.theme == "dark" and loaded.freq == "day"
    assert not hasattr(loaded, "api_key")


def test_decide_module_has_no_network_imports():
    source = inspect.getsource(decide)
    for banned in ("requests", "urllib", "httpx", "aiohttp", "socket", "http.client"):
        assert banned not in source, f"decide.py 不应出现 {banned}"
