# -*- coding: utf-8 -*-
"""Lead 自查：分类结果的分布与「学杂费为 0」是否合理。"""
from __future__ import annotations

import collections
import glob
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
sys.stdout.reconfigure(encoding="utf-8")

from ledger import model, pipeline  # noqa: E402


def main() -> int:
    paths = sorted(p for p in glob.glob(os.path.join(BASE, "26.9", "*"))
                   if os.path.isfile(p) and p.lower().endswith((".xlsx", ".csv")))
    result = pipeline.run(paths, model.RunOptions(), store=None)
    expense = result.by_direction(model.DIR_EXPENSE)

    print("=" * 78)
    print("1) 支出按「分类」分布")
    print("=" * 78)
    for cat, amount in result.category_totals().items():
        rows = [t for t in expense if (t.category or model.FALLBACK_CATEGORY) == cat]
        print(f"  {cat:<30} {amount:>9.2f} 元  {len(rows):>4} 笔")

    print()
    print("=" * 78)
    print("2) 置信度分布（低置信度 = 需要人工复核）")
    print("=" * 78)
    low = [t for t in expense if t.confidence < 0.55]
    print(f"  支出 {len(expense)} 笔；置信度 >= 0.8 的 {sum(1 for t in expense if t.confidence >= 0.8)} 笔；"
          f"< 0.55 的 {len(low)} 笔")
    buckets = collections.Counter()
    for t in expense:
        buckets[round(t.confidence, 1)] += 1
    for key in sorted(buckets, reverse=True):
        print(f"    conf≈{key:<5} {buckets[key]:>4} 笔")

    print()
    print("=" * 78)
    print("3) 支付宝「教育培训」35 笔的去向（分类质量的关键风险点）")
    print("=" * 78)
    alipay = [s for s in result.sources if s.name.startswith("支付宝")][0]
    edu = [t for t in alipay.rows if t.trade_type == "教育培训"]
    print(f"  共 {len(edu)} 笔，合计 {sum(t.amount for t in edu):.2f} 元")
    print(f"  归属分类分布：{dict(collections.Counter(t.category for t in edu))}")
    for txn in edu[:12]:
        print(f"    {txn.time.strftime('%m-%d %H:%M')}  {txn.amount:>8.2f}  "
              f"{txn.counterparty[:26]:<26} -> {txn.category}  conf={txn.confidence}")

    print()
    print("=" * 78)
    print("4) 为什么「学杂费」是 0：搜索所有可能属于学杂费的证据")
    print("=" * 78)
    needles = ("教材", "书费", "cet", "考试", "报名", "学籍", "学费", "住宿费", "保险",
               "军训", "押金", "体检", "证书", "打印", "复印")
    hits: list[tuple[str, str, float, str]] = []
    for txn in result.txns:
        blob = " ".join((txn.counterparty or "", txn.product or "",
                         txn.trade_type or "", txn.note or "")).lower()
        for needle in needles:
            if needle in blob:
                hits.append((needle, txn.product or txn.counterparty,
                             txn.amount, txn.category))
                break
    if hits:
        for needle, what, amount, cat in hits[:15]:
            print(f"    命中「{needle}」 {what[:40]:<40} {amount:>8.2f} -> {cat}")
    else:
        print("    26.9 两个源文件里**没有任何**一条交易命中教材/考试/报名/学费/保险等关键词。")
        print("    -> 2026-09 这一个月确实没有学杂费类支出，分类结果为 0.00 是正确结论，")
        print("       而不是分类器失灵（成品里的学杂费全部来自 2025-09 的教材与 CET 报名费）。")

    print()
    print("=" * 78)
    print("5) 抽样核对 20 条：源分类 -> 决策分类 -> 理由")
    print("=" * 78)
    for txn in expense[:20]:
        print(f"  {txn.source} {txn.trade_type[:6]:<6} {(txn.counterparty or '-')[:18]:<18} "
              f"{(txn.product or '-')[:22]:<22} {txn.amount:>8.2f} -> {txn.category[:6]:<6} "
              f"conf={txn.confidence:<6} {txn.reason[:40]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
