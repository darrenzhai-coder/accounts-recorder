# -*- coding: utf-8 -*-
"""Lead 复现评审发现：单元格类型 / 审核范围 / 超长文本截断。

评审声称三件事，我要自己验，不采信二手结论：
  1. 分类 sheet 的「金额(元)」被写成文本（inlineStr），而明细 sheet 是数值 → Excel 里 SUM 得 0
  2. 审核 sheet 不随起始日期过滤，与明细/汇总自相矛盾
  3. 超长单元格文本在**读取**时就被静默截断到 32767，无告警
"""
from __future__ import annotations

import glob
import os
import sys
import tempfile
import zipfile
from datetime import datetime

import openpyxl

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
sys.stdout.reconfigure(encoding="utf-8")

from ledger import model, pipeline  # noqa: E402


def cell_types(path: str, sheet: str, row: int = 2) -> dict[str, str]:
    ws = openpyxl.load_workbook(path).  __getattribute__("__getitem__")(sheet)
    out = {}
    for cell in ws[row]:
        if cell.value is not None:
            out[cell.coordinate] = cell.data_type
    return out


def raw_cell_xml(path: str, sheet_index: int, coordinate: str) -> str:
    """直接从 xlsx 内部 XML 看 F2 的原始标签（openpyxl 的类型可能被规范化）。"""
    with zipfile.ZipFile(path) as zf:
        name = f"xl/worksheets/sheet{sheet_index}.xml"
        if name not in zf.namelist():
            return "（找不到 sheet xml）"
        text = zf.read(name).decode("utf-8", "replace")
    start = text.find(f'r="{coordinate}"')
    return text[max(0, start - 20):start + 60] if start >= 0 else "未找到该单元格"


def main() -> int:
    print("=" * 78)
    print("1) 成品模板的金额单元格类型（基准）")
    print("=" * 78)
    template = glob.glob(os.path.join(BASE, "2025-9*", "*.xlsx"))[0]
    wb = openpyxl.load_workbook(template)
    print("  sheet 顺序:", wb.sheetnames)
    for idx, name in enumerate(wb.sheetnames[:3], start=1):
        ws = wb[name]
        c = ws.cell(row=2, column=6)
        print(f"  {name:<12} F2 value={c.value!r} data_type={c.data_type!r}")
    print("  原始 XML:", raw_cell_xml(template, 2, "F2").replace("\n", " "))

    print()
    print("=" * 78)
    print("2) 我方产物的金额单元格类型")
    print("=" * 78)
    produced = sorted(glob.glob(os.path.join(BASE, "out", "reports", "*.xlsx")))
    if not produced:
        print("  out/reports 下没有 xlsx，先生成一个")
        pipeline.export(pipeline.run(
            sorted(p for p in glob.glob(os.path.join(BASE, "26.9", "*"))
                   if p.lower().endswith((".xlsx", ".csv"))),
            model.RunOptions(), os.path.join(BASE, "out", "reports")),
            model.RunOptions(), os.path.join(BASE, "out", "reports"))
        produced = sorted(glob.glob(os.path.join(BASE, "out", "reports", "*.xlsx")))
    path = produced[0]
    print("  文件:", os.path.basename(path))
    wb = openpyxl.load_workbook(path)
    for name in wb.sheetnames:
        ws = wb[name]
        if ws.max_row < 2:
            continue
        types = {}
        for cell in ws[2]:
            if cell.value is not None:
                types[cell.coordinate] = cell.data_type
        money = {k: v for k, v in types.items() if k.startswith("F")}
        print(f"  {name:<30} max_row={ws.max_row:<4} 第2行类型={types}  金额列F={money}")
    print("  原始 XML 对照:", raw_cell_xml(path, 3, "F2").replace("\n", " "))

    print()
    print("=" * 78)
    print("3) 审核 sheet 是否随起始日期过滤")
    print("=" * 78)
    from ledger import report
    paths = sorted(p for p in glob.glob(os.path.join(BASE, "26.9", "*"))
                   if p.lower().endswith((".xlsx", ".csv")))
    run = pipeline.run(paths, model.RunOptions(), store=None)
    tmp = tempfile.mkdtemp(prefix="jizhang_scope_")
    opts = model.RunOptions(freq=model.FREQ_DAY, start="2026-09-15", fmt=model.FMT_XLSX)
    result = report.build(run, opts, tmp)
    wb = openpyxl.load_workbook(result.path, data_only=True)
    detail = [r for r in wb["明细"].iter_rows(min_row=2, values_only=True) if r and r[0]]
    audit = [r for r in wb["审核"].iter_rows(min_row=2, values_only=True) if r and r[0]]
    scoped = run.in_range("2026-09-15", "")
    print(f"  起始日期=2026-09-15：明细 {len(detail)} 行（应为 {len(scoped)}），审核 {len(audit)} 行")
    early = [r for r in audit if str(r[0]).startswith(("2026-09-0", "2026-09-1"))]
    print(f"  审核里出现早于 09-15 的日期行数：{len(early)}")
    for r in early[:3]:
        print("    ", [str(x)[:60] for x in r if x][:3])
    print(f"  审核里引用了被过滤掉的交易？（文件名/消息含 09-10 之类）")

    print()
    print("=" * 78)
    print("4) 超长单元格文本是否在读取时被静默截断")
    print("=" * 78)
    long_text = "长" * 40000
    csv_path = os.path.join(tmp, "long.csv")
    with open(csv_path, "w", encoding="gbk", newline="") as fh:
        import csv as _csv
        _csv.writer(fh).writerows([
            ["交易时间", "交易分类", "对方账号", "收/支", "金额", "收/付款方式", "交易状态",
             "交易订单号", "商家订单号", "备注"],
            ["2026/9/30 16:14", "医疗健康", long_text, "支出", "12.5", "余额", "交易成功", "", "", ""],
        ])
    parsed = pipeline.scan_sources(tmp)
    print("  scan 结果:", [(i["name"], i["count"]) for i in parsed["items"]])
    from ledger import loaders
    loaded = loaders.load(csv_path)
    if loaded.rows:
        got = len(loaded.rows[0].counterparty)
        print(f"  写入 40000 字符 → 读回 {got} 字符；warnings={loaded.warnings}")
        print(f"  是否静默截断（读回长度 != 原长且无告警）："
              f"{got != len(long_text) and not any('截断' in w for w in loaded.warnings)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
