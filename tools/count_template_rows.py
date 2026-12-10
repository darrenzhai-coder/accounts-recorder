# -*- coding: utf-8 -*-
"""Lead 独立复算：成品模板每个 sheet 的**真实**数据行数。

用于裁决 test_audit.py 里 119/168 这两个硬编码期望是否写错。
"""
from __future__ import annotations

import glob
import os
import sys
from datetime import datetime

import openpyxl

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.stdout.reconfigure(encoding="utf-8")


def parse_time(value) -> datetime | None:
    text = "" if value is None else str(value).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def parse_amount(value) -> float | None:
    text = "" if value is None else str(value).replace("¥", "").replace(",", "").strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def main() -> int:
    path = glob.glob(os.path.join(BASE, "2025-9*", "*.xlsx"))[0]
    wb = openpyxl.load_workbook(path, data_only=True)
    print(f"文件: {os.path.basename(path)}")
    print(f"sheet: {wb.sheetnames}")
    total = 0
    for name in wb.sheetnames:
        if name == "大纲":
            continue
        ws = wb[name]
        rows = list(ws.iter_rows(values_only=True))
        # 表头第 1 行；数据行 = 从第 2 行起，col A 能解析为时间且 col F 能解析为金额
        data_rows = 0
        skipped: list[int] = []
        for idx, row in enumerate(rows[1:], start=2):
            if not row:
                continue
            when = parse_time(row[0]) if len(row) > 0 else None
            amount = parse_amount(row[5]) if len(row) > 5 else None
            if when is not None and amount is not None:
                data_rows += 1
            else:
                first = "" if not row or row[0] is None else str(row[0])[:24]
                if first and "总和" not in first and "备注" not in first:
                    skipped.append(idx)
        print(f"  {name:<28} 总行数={len(rows):>4}  有效数据行={data_rows:>4}  "
              f"非数据非空行={skipped}")
        total += data_rows
    print(f"三个分类 sheet 有效数据行合计 = {total}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
