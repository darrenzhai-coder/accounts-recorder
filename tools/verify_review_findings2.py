# -*- coding: utf-8 -*-
"""精确复核评审的 F2（审核范围）与 F8（超长截断），用对的探针。"""
from __future__ import annotations

import glob
import os
import re
import sys
import tempfile
from datetime import datetime

import openpyxl

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
sys.stdout.reconfigure(encoding="utf-8")

from ledger import loaders, model, pipeline, report  # noqa: E402

DATE_RE = re.compile(r"(20\d{2}-\d{2}-\d{2})")


def main() -> int:
    paths = sorted(p for p in glob.glob(os.path.join(BASE, "26.9", "*"))
                   if p.lower().endswith((".xlsx", ".csv")))
    run = pipeline.run(paths, model.RunOptions(), store=None)
    tmp = tempfile.mkdtemp(prefix="jizhang_f2_")

    print("=" * 78)
    print("F2 复核：审核 sheet 的发现是否引用了被起始日期过滤掉的交易")
    print("=" * 78)
    start = "2026-09-15"
    opts = model.RunOptions(freq=model.FREQ_DAY, start=start, fmt=model.FMT_XLSX)
    result = report.build(run, opts, tmp)
    wb = openpyxl.load_workbook(result.path, data_only=True)
    detail = [r for r in wb["明细"].iter_rows(min_row=2, values_only=True) if r and r[0]]
    audit_rows = [r for r in wb["审核"].iter_rows(min_row=2, values_only=True)
                  if r and any(x is not None and str(x).strip() for x in r)]
    before = []
    for row in audit_rows:
        for cell in row:
            if cell is None:
                continue
            for m in DATE_RE.findall(str(cell)):
                if m < start:
                    before.append((m, str(cell)[:78]))
                    break
            else:
                continue
            break
    print(f"  明细 {len(detail)} 行（起始日期过滤后）")
    print(f"  审核 {len(audit_rows)} 行，其中 {len(before)} 行的文本里含早于 {start} 的日期")
    for d, text in before[:4]:
        print(f"    [{d}] {text}")
    print(f"  → 结论：审核 sheet {'确实' if before else '并未'}引用被过滤掉的交易")

    print()
    print("=" * 78)
    print("F8 复核：超长文本走 **xlsx** 源路径时会不会静默截断")
    print("=" * 78)
    long_text = "长" * 40000
    xlsx_path = os.path.join(tmp, "long.xlsx")
    rows = [
        ["交易时间", "交易对方", "商品", "收/支", "金额(元)", "支付方式", "当前状态",
         "交易单号", "商户单号", "备注"],
        ["2026-09-30 16:28:57", "吾悦广场", long_text, "支出", "5", "零钱",
         "支付成功", "", "", "/"],
    ]
    wb2 = openpyxl.Workbook()
    ws2 = wb2.active
    for row in rows:
        ws2.append(row)
    wb2.save(xlsx_path)
    wb3 = openpyxl.load_workbook(xlsx_path, data_only=True)
    in_file = len(str(wb3.active.cell(row=2, column=3).value or ""))
    print(f"  用 openpyxl 写入 40000 字符 → 落盘后文件里实际是 {in_file} 字符")
    if in_file < len(long_text):
        print("  → 截断发生在 **openpyxl 写盘**（Excel 单元格上限），不是我们的读取路径；")
        print("     真实 Excel 导出文件同样不可能超过该上限，因此我方读取不会丢数据。")
    loaded = loaders.load(xlsx_path)
    got = len(loaded.rows[0].product) if loaded.rows else -1
    print(f"  我方读取该 xlsx → 商品长度 {got}；warnings={loaded.warnings}")
    print(f"  → 我方读取路径截断？{'是' if 0 <= got != in_file else '否'}")

    # 另外确认我方 **写出** 时是否会截断（这才是我们自己的责任边界）
    long_txn = model.Txn(txn_id="t", source=model.SOURCE_WECHAT,
                         time=datetime(2026, 9, 30, 12, 0, 0),
                         direction=model.DIR_EXPENSE, amount=1.0,
                         category="购物", product=long_text)
    write_run = model.RunResult(run_id="w", created_at="x", txns=[long_txn],
                                taxonomy=["购物"],
                                options=model.RunOptions(taxonomy=["购物"]))
    out = report.build(write_run, model.RunOptions(fmt=model.FMT_XLSX, taxonomy=["购物"]), tmp)
    wb4 = openpyxl.load_workbook(out.path, data_only=True)
    written = len(str(wb4["明细"].cell(row=2, column=4).value or ""))
    print(f"  我方写出含 40000 字符商品的 xlsx → 单元格里 {written} 字符"
          f"（{'截断' if written < len(long_text) else '未截断'}）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
