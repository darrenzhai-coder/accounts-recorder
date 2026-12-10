# -*- coding: utf-8 -*-
"""Lead 诊断：decide.py 置信度标定与规则关键词缺口。"""
from __future__ import annotations

import os
import sys
from datetime import datetime

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
sys.stdout.reconfigure(encoding="utf-8")

from ledger import decide, model, rules as rules_mod  # noqa: E402

NEEDLES = ("教材", "书费", "CET", "考试", "保险", "军训", "押金", "打印", "体检",
           "拼多多", "京东", "淘宝", "天猫", "唯品会", "订单编号", "商户单号",
           "日用百货", "超市", "印象校联", "运动户外", "文化休闲",
           "食堂", "餐厅", "蜜雪", "luckin", "咖啡", "水果", "洗衣", "清衣舍",
           "饮水", "电费", "一卡通", "单车", "滴滴", "停车", "餐饮美食",
           "交通出行", "医疗健康", "生活服务", "充值缴费", "教育培训",
           "美团", "深度求索", "DeepSeek", "阿里云", "腾讯云", "投资理财")


def main() -> int:
    rule_list = rules_mod.default_rules()
    kw_text = " ".join(k for r in rule_list for k in r.keywords).lower()
    type_text = " ".join(t for r in rule_list for t in getattr(r, "types", ()) or ()).lower()
    missing_kw = [n for n in NEEDLES if n.lower() not in kw_text]
    only_in_types = [n for n in NEEDLES if n.lower() not in kw_text and n.lower() in type_text]
    print(f"规则条数: {len(rule_list)}")
    print(f"缺失关键词({len(missing_kw)}): {missing_kw}")
    print(f"  其中已存在于 types、只差关键词的({len(only_in_types)}): {only_in_types}")

    txn = model.Txn(
        txn_id="diag", source=model.SOURCE_WECHAT,
        time=datetime(2025, 9, 14, 12, 37, 54), direction=model.DIR_EXPENSE,
        amount=30.0, trade_type="商户消费",
        counterparty="教育部教育考试院", product="第252次CET考试费")
    print("\n" + "=" * 76)
    print("CET 交易：命中规则明细")
    print("=" * 76)
    agent = decide.DecisionAgent(list(model.DEFAULT_TAXONOMY))
    cat_scores: dict[str, list[tuple[float, int, int, int, str]]] = {}
    for rule in agent.rules:
        score, matched = decide._rule_score(txn, rule)
        if score <= 0:
            continue
        fired, kw_hits, kw_total, _m = decide.rule_evidence(txn, rule)
        cat = rules_mod.category_of(rule, agent.taxonomy, fallback=rule.category)
        cat_scores.setdefault(cat, []).append((score, kw_hits, kw_total, fired, rule.reason[:38]))
    for cat, rows in cat_scores.items():
        for score, kw_hits, kw_total, fired, why in rows:
            print(f"  {cat:<6} score={score:.4f} kw_hits={kw_hits} kw_total={kw_total} "
                  f"fired={fired}  {why}")
    decision = agent.decide_one(txn)
    print(f"\n  最终: {decision.category} conf={decision.confidence}  (需 >= 0.8)")
    print(f"  candidates={decision.candidates}")
    top = decision.candidates[0][1]
    runner = decision.candidates[1][1] if len(decision.candidates) > 1 else 0.0
    print(f"  top={top} runner={runner}")
    print(f"  当前公式项: BASE={rules_mod.BASE_CONFIDENCE} "
          f"saturation={min(1.0, top / 1.6):.4f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
