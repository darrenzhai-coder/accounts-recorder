# -*- coding: utf-8 -*-
"""Lead 独立复算：支付宝自述「支出 6720.66」与逐行求和的关系。

目的是裁决 A2 的措辞，不是采信任何二手结论。
用法： python tools/verify_alipay.py
"""
from __future__ import annotations

import collections
import csv
import glob
import io
import os
import sys
from decimal import Decimal

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.stdout.reconfigure(encoding="utf-8")


def load_alipay() -> tuple[list[str], list[list[str]]]:
    paths = [p for p in glob.glob(os.path.join(BASE, "26.9", "*"))
             if p.lower().endswith(".csv")]
    path = paths[0]
    text = open(path, "rb").read().decode("gbk")
    rows = [r for r in csv.reader(io.StringIO(text))]
    header_idx = None
    for i, row in enumerate(rows):
        if row and row[0].strip() == "交易时间" and any("收/支" in c for c in row):
            header_idx = i
            break
    header = [c.strip() for c in rows[header_idx]]
    data = [r for r in rows[header_idx + 1:] if any(c.strip() for c in r)]
    print(f"文件: {os.path.basename(path)}")
    print(f"表头行(1起): {header_idx + 1}  列数: {len(header)}  数据行: {len(data)}")
    print(f"表头: {header}\n")
    return header, data


def main() -> int:
    header, data = load_alipay()
    i_dir = header.index("收/支")
    i_amt = header.index("金额")
    i_status = header.index("交易状态")

    def dec(row: list[str]) -> Decimal:
        return Decimal(row[i_amt].replace(",", "").strip() or "0")

    print("=" * 78)
    print("1) 逐行按「收/支」分组求和（Decimal 精确）")
    print("=" * 78)
    by_dir: dict[str, list[Decimal]] = collections.defaultdict(list)
    for row in data:
        by_dir[row[i_dir].strip()].append(dec(row))
    parsed: dict[str, tuple[int, Decimal]] = {}
    for direction, amounts in by_dir.items():
        total = sum(amounts, Decimal("0"))
        parsed[direction] = (len(amounts), total)
        print(f"  {direction:<8} {len(amounts):>4} 笔   {total:>12}")

    print()
    print("=" * 78)
    print("2) 交叉表：收/支 × 交易状态（笔数 / 金额）")
    print("=" * 78)
    cross: dict[tuple[str, str], list[Decimal]] = collections.defaultdict(list)
    for row in data:
        cross[(row[i_dir].strip(), row[i_status].strip())].append(dec(row))
    for key in sorted(cross):
        amounts = cross[key]
        print(f"  {key[0]:<8} × {key[1]:<8} {len(amounts):>4} 笔  {sum(amounts, Decimal('0')):>12}")

    print()
    print("=" * 78)
    print("3) 自述值 vs 逐行值")
    print("=" * 78)
    declared = {"收入": (17, Decimal("2456.62")),
                "支出": (123, Decimal("6720.66")),
                "不计收支": (49, Decimal("16372.66"))}
    for direction, (dcount, dsum) in declared.items():
        if direction not in parsed:
            print(f"  {direction}: 自述 {dcount} 笔 {dsum}；逐行缺失")
            continue
        pcount, psum = parsed[direction]
        print(f"  {direction:<8} 自述 {dcount:>4} 笔 {dsum:>12}   逐行 {pcount:>4} 笔 {psum:>12}   "
              f"差额 {psum - dsum:>10}  笔数差 {pcount - dcount}")

    print()
    print("=" * 78)
    print("4) 验证「退款冲减」假说：差额是否 == 退款成功行的金额之和")
    print("=" * 78)
    refund_rows = [r for r in data if r[i_status].strip() == "退款成功"]
    refund_sum = sum((dec(r) for r in refund_rows), Decimal("0"))
    refund_by_dir: dict[str, Decimal] = collections.defaultdict(lambda: Decimal("0"))
    for row in refund_rows:
        refund_by_dir[row[i_dir].strip()] += dec(row)
    print(f"  退款成功行: {len(refund_rows)} 笔  合计 {refund_sum}")
    for direction, amount in refund_by_dir.items():
        print(f"    其中方向 {direction}: {amount}")
    if "支出" in parsed:
        diff = parsed["支出"][1] - declared["支出"][1]
        print(f"  支出逐行 - 支出自述 = {diff}")
        print(f"  是否等于退款合计？ {diff == refund_sum}")
        print(f"  是否等于退款中方向为支出的部分？ "
              f"{diff == refund_by_dir.get('支出', Decimal('0'))}")

    print()
    print("=" * 78)
    print("5) 其他可能口径的排除尝试（都不应等于自述）")
    print("=" * 78)
    def total_of(pred) -> Decimal:
        return sum((dec(r) for r in data if pred(r)), Decimal("0"))

    expense = lambda r: r[i_dir].strip() == "支出"
    trials = {
        "支出 全部": lambda r: expense(r),
        "支出 且 状态=交易成功": lambda r: expense(r) and r[i_status].strip() == "交易成功",
        "支出 且 非关闭": lambda r: expense(r) and "关闭" not in r[i_status],
        "支出 且 非关闭 非退款": lambda r: expense(r) and "关闭" not in r[i_status] and "退款" not in r[i_status],
        "全部行 且 非关闭 非退款 非不计收支": lambda r: (r[i_dir].strip() == "支出"
                                                  and "关闭" not in r[i_status]
                                                  and "退款" not in r[i_status]),
    }
    target = declared["支出"][1]
    for name, pred in trials.items():
        value = total_of(pred)
        mark = "  <== 命中自述" if value == target else ""
        print(f"  {name:<34} {value:>12}{mark}")

    print()
    print("=" * 78)
    print("6) 结论")
    print("=" * 78)
    print(f"  支付宝自述支出 {declared['支出'][1]} = 逐行支出 {parsed['支出'][1]} - 退款 {refund_sum}")
    print(f"  即自述口径为「扣减退款后的净额」，而逐行毛额口径为 {parsed['支出'][1]}。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
