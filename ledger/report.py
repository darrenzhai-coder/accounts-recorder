# -*- coding: utf-8 -*-
"""报表输出：xlsx 工作簿 / csv 长表 / csv zip 打包。

契约：docs/接口契约.md §2.5。只允许 import 标准库 + openpyxl + ledger.model。

复刻成品 `2025-9账单/zfk九月份记账账单.xlsx` 的结构：
    `大纲`(B1=项目类型/C1=金额 + 总和块 + 注) + 每个分类一个 sheet(11 列 + 总和块)
    + `明细`(17 列扩展表，含「期间」列) + `审核`(对账 + 发现)。

**不输出「汇总」sheet**（按用户要求移除）：按天/月/年的期间信息保留在
「明细」的「期间」列，以及 HTTP 接口 `summary.periods` 与界面「期间汇总」区。

对模板的两处有意规范化（契约 §0 已声明）：
  1. 金额一律写**数值**并套 `#,##0.00`；成品模板的金额列实测也是数值
     （`<c r="F2"><v>435.16</v></c>`），因此这不是"规范化"，而是与模板保持一致。
     分类 sheet 与明细 sheet 都必须写数值，否则 Excel 里 SUM 得 0。
  2. 输出走 model.sort_txns（时间倒序），模板的分类 sheet 内部顺序并不严格倒序。
模板自身的重复计数缺陷**不复刻**，也不在此处去重——去重是 audit 的职责。
"""
from __future__ import annotations

import csv
import io
import os
import re
import zipfile
from typing import Any, Iterable, Sequence

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from . import model

# --------------------------------------------------------------------------
# 常量
# --------------------------------------------------------------------------
SHEET_OUTLINE = "大纲"
SHEET_SUMMARY = "汇总"
SHEET_DETAIL = "明细"
SHEET_AUDIT = "审核"
#: 除分类 sheet 外的固定 sheet；分类 sheet 数 = len(taxonomy)
FIXED_SHEET_COUNT = 4

OUTLINE_NOTE = "注：详细流水在左下方其它sheet栏"
OUTLINE_TOTAL_LABEL = "总和："
SHEET_TOTAL_LABEL = "总和"

MONEY_FORMAT = "#,##0.00"
HEADER_FILL = PatternFill("solid", fgColor="D9D9D9")
HEADER_FONT = Font(bold=True)
TOTAL_FONT = Font(bold=True)

# 表格注入防护：以这些字符开头的文本在 Excel/表格软件里可能被当作公式求值
_FORMULA_TRIGGERS = ("=", "+", "-", "@", "\t", "\r")

MAX_SHEET_NAME = 31
MAX_COL_WIDTH = 60.0
MIN_COL_WIDTH = 8.0
ANNOTATION_COL_WIDTH = 64.0
# Excel / openpyxl 的单格文本上限。超过它 openpyxl 会**静默**截断，
# 因此我们必须自己显式截断 + 留可见标记 + 记入 ExportResult.warnings。
CELL_TEXT_LIMIT = 32767
TRUNCATION_MARK = "…[已截断]"

ILLEGAL_SHEET_CHARS = re.compile(r"[\[\]:*?/\\]")
_ORDER_NO_RE = re.compile(r"(?:订单编号|商户单号)\s*([0-9A-Za-z]+)")

CSV_ENCODING = "utf-8-sig"
CSV_NEWLINE = "\r\n"

AUDIT_RECONCILE_HEADERS = (
    "源", "方向", "自述笔数", "实解析笔数", "差额",
    "自述金额", "实解析金额", "差额", "是否一致",
)
AUDIT_FINDING_HEADERS = ("级别", "代码", "说明")


# --------------------------------------------------------------------------
# 基础工具
# --------------------------------------------------------------------------
def display_width(text: Any) -> int:
    """显示宽度：东亚全角字符按 2 个字符宽估算（契约 §2.5）。"""
    if text is None:
        return 0
    width = 0
    for ch in str(text):
        width += 2 if _is_wide(ch) else 1
    return width


def _is_wide(ch: str) -> bool:
    code = ord(ch)
    return (
        0x1100 <= code <= 0x115F
        or 0x2E80 <= code <= 0xA4CF
        or 0xAC00 <= code <= 0xD7A3
        or 0xF900 <= code <= 0xFAFF
        or 0xFE30 <= code <= 0xFE6F
        or 0xFF00 <= code <= 0xFF60
        or 0xFFE0 <= code <= 0xFFE6
        or 0x20000 <= code <= 0x3FFFD
    )


def sheet_title(name: str) -> str:
    """把分类名变成合法 sheet 名：非法字符 -> `_`，超 31 字符截断。"""
    safe = ILLEGAL_SHEET_CHARS.sub("_", str(name or "").strip())
    safe = safe or "未命名"
    return safe[:MAX_SHEET_NAME]


def unique_sheet_title(base: str, taken: Sequence[str]) -> str:
    """截断后重名时加后缀，**绝不整类丢弃**。

    两个长分类名截断到 31 字符后可能相同。早期实现在重名时直接 `continue`，
    结果是第二个分类在分类 sheet / zip 分类 csv 里**整类消失**，而「大纲」与「汇总」
    仍在统计它——用户看到的金额与明细对不上，且没有任何提示。
    """
    sheet = base[:MAX_SHEET_NAME]
    if sheet not in taken:
        return sheet
    suffix = 2
    while True:
        tail = f"_{suffix}"
        candidate = sheet[:MAX_SHEET_NAME - len(tail)] + tail
        if candidate not in taken:
            return candidate
        suffix += 1


def sheet_name_collisions(names: Sequence[str]) -> list[str]:
    """预判哪些分类名会在截断后发生冲突（供 build() 写入 warnings）。"""
    taken: list[str] = []
    collisions: list[str] = []
    for name in names:
        base = sheet_title(name)
        if base in taken:
            collisions.append(str(name))
        taken.append(unique_sheet_title(base, taken))
    return collisions


def safe_filename_part(name: str) -> str:
    """文件名安全化：只替换文件系统禁用字符，尽量保留中文原名。"""
    safe = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(name or ""))
    return safe.strip() or "未命名"


def filename_for(run: model.RunResult, options: model.RunOptions) -> str:
    """`zfk_记账账单_{start or 全部}_{end or 全部}_{freq}.{ext}`。

    ``ext`` 仅在「csv + zip 布局」时取 ``zip``：zip 布局产出的是压缩包，
    若沿用 ``.csv`` 扩展名会造成两个真实问题——文件双击打不开（内容与扩展名不符），
    且与「单文件长表」撞名互相覆盖（后跑的会静默替换前一个）。
    """
    start = options.start or "全部"
    end = options.end or "全部"
    is_zip = (options.fmt == model.FMT_CSV and options.layout == model.LAYOUT_ZIP)
    ext = "zip" if is_zip else options.fmt
    return (f"zfk_记账账单_{safe_filename_part(start)}_{safe_filename_part(end)}"
            f"_{options.freq}.{ext}")


def filter_txns(run: model.RunResult, options: model.RunOptions) -> list[model.Txn]:
    """按 options.start/end 过滤（闭区间），再做时间倒序排序。"""
    picked = run.in_range(options.start, options.end)
    return model.sort_txns(picked)


def totals_by_direction(txns: Iterable[model.Txn]) -> tuple[float, float]:
    """(支出合计, 收入合计)，两位小数。"""
    expense = 0.0
    income = 0.0
    for t in txns:
        if t.direction == model.DIR_EXPENSE:
            expense += t.amount
        elif t.direction == model.DIR_INCOME:
            income += t.amount
    return round(expense, 2), round(income, 2)


def _category_of(txn: model.Txn) -> str:
    return txn.category or model.FALLBACK_CATEGORY


def category_amounts(run: model.RunResult, txns: Sequence[model.Txn]) -> list[tuple[str, float]]:
    """taxonomy 顺序的 (分类, 支出合计)；taxonomy 外出现的分类追加在后面，不丢数据。"""
    totals = run.category_totals(txns)
    labels = list(run.taxonomy) + [c for c in totals if c not in run.taxonomy]
    return [(c, round(float(totals.get(c, 0.0)), 2)) for c in labels]


def expense_by_category(txns: Iterable[model.Txn]) -> dict[str, float]:
    """支出明细的分类分桶（不含收入与不计收支）。"""
    buckets: dict[str, list[model.Txn]] = {}
    for t in txns:
        if t.direction != model.DIR_EXPENSE:
            continue
        buckets.setdefault(_category_of(t), []).append(t)
    return {k: model.sort_txns(v) for k, v in buckets.items()}


def _order_no(txn: model.Txn) -> str:
    """交易单号：Txn 有则用；成品模板该列为空，退而从商品串里抠单号。"""
    if txn.order_no:
        return txn.order_no
    match = _ORDER_NO_RE.search(txn.product or "")
    return match.group(1) if match else ""


def _dispatch_rows(txns: Iterable[model.Txn], freq: str = model.FREQ_MONTH
                   ) -> list[list[Any]]:
    """明细/长表 CSV 的行（EXTENDED_COLUMNS 同序，金额为 float，「期间」列按 freq 计算）。"""
    return [list(t.to_extended_row(freq)) for t in model.sort_txns(txns)]


# --------------------------------------------------------------------------
# xlsx 样式与写入辅助
# --------------------------------------------------------------------------
def _style_header(ws, row: int, ncols: int) -> None:
    for col in range(1, ncols + 1):
        cell = ws.cell(row=row, column=col)
        cell.font = HEADER_FONT
        cell.fill = HEADER_FILL


def _money_columns(ws, header: Sequence[str], first_row: int, last_row: int) -> None:
    """按表头名给金额列套两位小数格式（百分比/笔数列不动）。"""
    for idx, name in enumerate(header, start=1):
        if "金额" not in name:
            continue
        for r in range(first_row, last_row + 1):
            ws.cell(row=r, column=idx).number_format = MONEY_FORMAT


def _autofit(ws, min_width: float = MIN_COL_WIDTH, max_width: float = MAX_COL_WIDTH) -> None:
    """列宽自适应：按显示宽度取最大值（中文 2 字符宽），上下限裁剪。"""
    widths: dict[int, int] = {}
    for row in ws.iter_rows():
        for cell in row:
            if cell.value is None:
                continue
            if getattr(cell, "column", None) is None:
                continue
            widths[cell.column] = max(widths.get(cell.column, 0), display_width(cell.value))
    for col, width in widths.items():
        ws.column_dimensions[get_column_letter(col)].width = float(
            min(max(width + 2, min_width), max_width))


def _freeze(ws) -> None:
    try:
        ws.freeze_panes = "A2"
    except Exception:  # 冻结窗格失败不该让导出失败
        pass


def _clip_cell(value: Any) -> Any:
    """超长文本显式截断并留标记（Excel 单格上限 32767，openpyxl 会静默截断）。"""
    if isinstance(value, str) and len(value) > CELL_TEXT_LIMIT:
        return value[:CELL_TEXT_LIMIT - len(TRUNCATION_MARK)] + TRUNCATION_MARK
    return value


def _overlong_cells(txns: Iterable[model.Txn], freq: str) -> int:
    """统计会被 xlsx 截断的文本单元格数量，供 build() 写入 warnings。"""
    count = 0
    for txn in txns:
        for value in list(txn.to_row()) + list(txn.to_extended_row(freq)):
            if isinstance(value, str) and len(value) > CELL_TEXT_LIMIT:
                count += 1
    return count


def _write_row(ws, row: int, values: Sequence[Any]) -> None:
    for idx, value in enumerate(values, start=1):
        value = _clip_cell(value)
        cell = ws.cell(row=row, column=idx, value=value)
        if isinstance(value, str) and value[:1] in _FORMULA_TRIGGERS:
            # 强制字符串：openpyxl 会把以 '=' 开头的字符串写成**公式**（data_type='f'，
            # 已实测），源账单的「商品 / 备注 / 交易对方」完全可能以 = 开头。不改动可见内容。
            cell.data_type = "s"


def _csv_cell(value: Any) -> Any:
    """CSV 单元格防公式注入：Excel 打开 csv 时会把 ``= + - @``、Tab、CR 开头的字段当公式求值。

    中和方式是在字段前加一个单引号（OWASP 推荐做法）。纯数字（如 ``-30.5``）不受影响，
    因此不影响金额列。这是**有意**的内容改动，已在 docs/验证报告.md 中披露。
    """
    if isinstance(value, str) and value[:1] in _FORMULA_TRIGGERS:
        try:
            float(value)
        except ValueError:
            return "'" + value
    return value


def _csv_rows(rows: Iterable[Sequence[Any]]) -> list[list[Any]]:
    return [[_csv_cell(cell) for cell in row] for row in rows]


# --------------------------------------------------------------------------
# 各 sheet
# --------------------------------------------------------------------------
def _write_outline(ws, run: model.RunResult, txns: Sequence[model.Txn]) -> None:
    """`大纲`：B1/C1 表头，B2..Bn 分类，C 列合计，随后总和块与附注。"""
    ws.cell(row=1, column=2, value="项目类型")
    ws.cell(row=1, column=3, value="金额")
    _style_header(ws, 1, 3)

    amounts = category_amounts(run, txns)
    row = 2
    for category, amount in amounts:
        ws.cell(row=row, column=2, value=category)
        ws.cell(row=row, column=3, value=amount).number_format = MONEY_FORMAT
        row += 1

    ws.cell(row=row, column=1, value=OUTLINE_TOTAL_LABEL).font = TOTAL_FONT
    total_cell = ws.cell(row=row, column=3, value=round(sum(a for _, a in amounts), 2))
    total_cell.number_format = MONEY_FORMAT
    total_cell.font = TOTAL_FONT
    row += 1

    note = ws.cell(row=row, column=2, value=OUTLINE_NOTE)
    note.alignment = Alignment(vertical="top")
    ws.column_dimensions["B"].width = max(ANNOTATION_COL_WIDTH,
                                          ws.column_dimensions["B"].width or 0)
    _freeze(ws)


def _write_category_sheet(ws, rows: Sequence[model.Txn]) -> None:
    """分类 sheet：11 列统一表头 + 支出明细（时间倒序）+ 空一行 + `总和`。"""
    _write_row(ws, 1, list(model.UNIFIED_COLUMNS))
    _style_header(ws, 1, len(model.UNIFIED_COLUMNS))

    row = 2
    for txn in rows:
        _write_row(ws, row, txn.to_row())
        ws.cell(row=row, column=6).number_format = MONEY_FORMAT
        row += 1

    total = round(sum(t.amount for t in rows), 2)
    total_row = row + 1  # 末尾空一行
    ws.cell(row=total_row, column=1, value=SHEET_TOTAL_LABEL).font = TOTAL_FONT
    cell = ws.cell(row=total_row, column=6, value=total)
    cell.number_format = MONEY_FORMAT
    cell.font = TOTAL_FONT

    _autofit(ws)
    _freeze(ws)


def _write_detail(ws, txns: Sequence[model.Txn], freq: str) -> None:
    """`明细`：17 列扩展表头 + 全量过滤后明细（时间倒序）。"""
    _write_row(ws, 1, list(model.EXTENDED_COLUMNS))
    _style_header(ws, 1, len(model.EXTENDED_COLUMNS))

    row = 2
    for txn in model.sort_txns(txns):
        _write_row(ws, row, txn.to_extended_row(freq))
        ws.cell(row=row, column=6).number_format = MONEY_FORMAT
        row += 1

    _autofit(ws)
    _freeze(ws)


def _scoped_findings(findings: Sequence[model.AuditFinding],
                     scoped_ids: set[str] | None
                     ) -> tuple[list[model.AuditFinding], dict[str, int]]:
    """把「交易级发现」限制在导出范围内；源级与按源汇总的发现永远保留。

    为什么这样切：对账块必须锚定**源文件全集**——拿一个日期子集去和源文件自述的
    总笔数/总金额对账在数学上就不成立。但交易级发现（重复、关闭、退款、金额异常）
    如果引用被日期过滤掉的交易，就会让「审核」页证明另一个数据集。

    **按源汇总的条目（`detail['kind'] == 'by_source'`）必须与源级发现同等对待**：
    它们带着全集的 `txn_ids`，若按交易级裁剪，就会出现"某些日期切片里微信的复核提示
    整条消失、只剩支付宝"的自相矛盾结果（第二轮盲审实测）。
    返回 `(保留的发现, 被隐藏条数按代码计数)`。
    """
    if scoped_ids is None:
        return list(findings), {}
    kept: list[model.AuditFinding] = []
    hidden: dict[str, int] = {}
    for finding in findings:
        if not finding.txn_ids or finding.detail.get("kind") == "by_source":
            kept.append(finding)              # 源级 / 按源汇总：与日期过滤无关
        elif any(tid in scoped_ids for tid in finding.txn_ids):
            kept.append(finding)
        else:
            hidden[finding.code] = hidden.get(finding.code, 0) + 1
    return kept, hidden


def _scope_note(run: model.RunResult, txns: Sequence[model.Txn] | None,
                hidden: dict[str, int], has_by_source: bool) -> str:
    """审核页首行必须写清「本页算的是哪一批数据」，否则读者会拿它去对未过滤的合计。"""
    total = len(run.txns)
    if txns is None:
        return f"本页范围：源文件全集（{total} 笔）；对账块与交易级发现均为全集口径。"
    parts = [f"本页范围：对账块锚定源文件全集（{total} 笔，用于证明解析与源文件自述统计一致，"
             f"不随日期过滤变化）；交易级发现仅列出导出范围内的 {len(txns)} 笔，且不引用范围外交易"]
    if hidden:
        detail = "、".join(f"{code} {n}" for code, n in sorted(hidden.items()))
        parts.append(f"，已隐藏 {sum(hidden.values())} 条范围外发现（{detail}）")
    if has_by_source:
        parts.append("；逐笔脱敏/不计收支已按源汇总（全集口径，逐笔见「明细」）")
    parts.append("；解析告警中的「第N行」指源文件行号（全集口径）")
    return "".join(parts) + "。"


def _write_audit(ws, run: model.RunResult,
                 txns: Sequence[model.Txn] | None = None) -> None:
    """`审核`：范围说明 + 对账表 + 发现列表（两段表，各带表头样式）。"""
    audit_report = run.audit or model.AuditReport()
    _write_row(ws, 1, list(AUDIT_RECONCILE_HEADERS))
    _style_header(ws, 1, len(AUDIT_RECONCILE_HEADERS))

    row = 2
    for item in audit_report.reconcile:
        _write_row(ws, row, [
            item.source,
            item.direction,
            "" if item.declared_count is None else int(item.declared_count),
            int(item.parsed_count),
            "" if item.count_delta is None else int(item.count_delta),
            "" if item.declared_sum is None else round(float(item.declared_sum), 2),
            round(float(item.parsed_sum), 2),
            "" if item.sum_delta is None else round(float(item.sum_delta), 2),
            "是" if item.ok else "否",
        ])
        row += 1

    scoped_ids = None if txns is None else {t.txn_id for t in txns}
    findings, hidden = _scoped_findings(audit_report.findings, scoped_ids)
    has_by_source = any(f.detail.get("kind") == "by_source" for f in findings)

    row += 1
    _write_row(ws, row, [_scope_note(run, txns, hidden, has_by_source)])
    row += 1
    _write_row(ws, row, list(AUDIT_FINDING_HEADERS))
    _style_header(ws, row, len(AUDIT_FINDING_HEADERS))
    row += 1
    for finding in findings:
        _write_row(ws, row, [finding.level, finding.code, finding.message])
        row += 1
    if not findings:
        _write_row(ws, row, [model.LEVEL_INFO, "NO_FINDING", "未发现异常"])
        row += 1

    _money_columns(ws, AUDIT_RECONCILE_HEADERS, 2, max(2, row - 1))
    _autofit(ws)
    _freeze(ws)


# --------------------------------------------------------------------------
# 落盘
# --------------------------------------------------------------------------
def _ensure_parent(path: str) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)


def write_xlsx(run: model.RunResult, options: model.RunOptions, path: str) -> list[str]:
    """写 xlsx 工作簿，返回 sheet 名列表。"""
    _ensure_parent(path)
    txns = filter_txns(run, options)
    wb = openpyxl.Workbook()
    wb.remove(wb.active)

    _write_outline(wb.create_sheet(SHEET_OUTLINE), run, txns)

    # 按用户要求：**不再输出「汇总」sheet**。按天/月/年的期间信息仍然保留在两处：
    #   1. 「明细」sheet 的「期间」列（period_key 逐行写出）；
    #   2. HTTP 接口 summary.periods 与界面「期间汇总」区。
    # 原 _write_summary() 已随之移除；SHEET_SUMMARY 常量保留，供测试断言它确实不存在。
    buckets = expense_by_category(txns)
    for category in category_amounts(run, txns):
        # 重名时加后缀，而不是整类丢弃（见 unique_sheet_title 的说明）
        sheet = unique_sheet_title(sheet_title(category[0]), wb.sheetnames)
        _write_category_sheet(wb.create_sheet(sheet), buckets.get(category[0], []))

    _write_detail(wb.create_sheet(SHEET_DETAIL), txns, options.freq)
    _write_audit(wb.create_sheet(SHEET_AUDIT), run, txns)

    wb.save(path)
    return list(wb.sheetnames)


def write_csv_long(run: model.RunResult, options: model.RunOptions, path: str) -> int:
    """单文件长表 csv（列 = EXTENDED_COLUMNS），返回数据行数。"""
    _ensure_parent(path)
    rows = _dispatch_rows(filter_txns(run, options), options.freq)
    with open(path, "w", encoding=CSV_ENCODING, newline="") as handle:
        writer = csv.writer(handle, lineterminator=CSV_NEWLINE)
        writer.writerow(list(model.EXTENDED_COLUMNS))
        writer.writerows(_csv_rows(rows))
    return len(rows)


def write_csv_zip(run: model.RunResult, options: model.RunOptions, path: str) -> list[str]:
    """把上述 5 类 sheet 各写一个 csv 打包成 zip，返回内部成员名列表。

    成员名 = `{分类}.csv`（截断后的 sheet 名）、`大纲.csv`、`明细.csv`、`审核.csv`。
    """
    _ensure_parent(path)
    txns = filter_txns(run, options)
    buckets = expense_by_category(txns)
    members: list[str] = []

    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        # 大纲
        amounts = category_amounts(run, txns)
        outline_rows = [["项目类型", "金额"]]
        outline_rows += [[c, a] for c, a in amounts]
        outline_rows.append([OUTLINE_TOTAL_LABEL, round(sum(a for _, a in amounts), 2)])
        outline_rows.append(["", ""])
        outline_rows.append([OUTLINE_NOTE, ""])
        members.append("大纲.csv")
        archive.writestr("大纲.csv", _csv_text(outline_rows))

        # 按用户要求：zip 内同样不再包含「汇总.csv」（成员数与 xlsx 的 sheet 保持一致）
        # 每个分类
        for category, _amount in amounts:
            name = sheet_title(category)
            filename = f"{name}.csv"
            suffix = 2
            while filename in members:      # 重名加后缀，不整类丢弃
                tail = f"_{suffix}"
                filename = f"{name[:MAX_SHEET_NAME - len(tail)]}{tail}.csv"
                suffix += 1
            rows = [list(model.UNIFIED_COLUMNS)]
            rows += [t.to_row() for t in buckets.get(category, [])]
            rows.append([])
            rows.append([SHEET_TOTAL_LABEL]
                        + [""] * 4
                        + [round(sum(t.amount for t in buckets.get(category, [])), 2)]
                        + [""] * 5)
            members.append(filename)
            archive.writestr(filename, _csv_text(rows))

        # 明细
        detail_rows = [list(model.EXTENDED_COLUMNS)] + _dispatch_rows(txns, options.freq)
        members.append("明细.csv")
        archive.writestr("明细.csv", _csv_text(detail_rows))

        # 审核（与 xlsx 的「审核」sheet 同一口径：对账全集、交易级发现按导出范围裁剪）
        report = run.audit or model.AuditReport()
        scoped_findings, hidden = _scoped_findings(
            report.findings, {t.txn_id for t in txns})
        has_by_source = any(f.detail.get("kind") == "by_source" for f in scoped_findings)
        audit_rows = [list(AUDIT_RECONCILE_HEADERS)]
        for item in report.reconcile:
            audit_rows.append([
                item.source, item.direction,
                "" if item.declared_count is None else int(item.declared_count),
                int(item.parsed_count),
                "" if item.count_delta is None else int(item.count_delta),
                "" if item.declared_sum is None else round(float(item.declared_sum), 2),
                round(float(item.parsed_sum), 2),
                "" if item.sum_delta is None else round(float(item.sum_delta), 2),
                "是" if item.ok else "否",
            ])
        audit_rows.append([_scope_note(run, txns, hidden, has_by_source)])
        audit_rows.append(list(AUDIT_FINDING_HEADERS))
        for finding in scoped_findings:
            audit_rows.append([finding.level, finding.code, finding.message])
        members.append("审核.csv")
        archive.writestr("审核.csv", _csv_text(audit_rows))

    return members


def _csv_text(rows: Iterable[Sequence[Any]]) -> str:
    """把二维表渲染成 utf-8-sig + CRLF 的 csv 文本（供 zip 成员复用）。"""
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator=CSV_NEWLINE)
    for row in rows:
        writer.writerow([_csv_cell(cell) for cell in row])
    return "\ufeff" + buffer.getvalue()


# --------------------------------------------------------------------------
# 对外主入口
# --------------------------------------------------------------------------
def build(run: model.RunResult, options: model.RunOptions, out_dir: str) -> model.ExportResult:
    """按 options 过滤 + 聚合 + 落盘，返回 ExportResult（契约 §2.5）。

    先过滤（run.in_range）后聚合与落盘；fmt=csv 时按 layout 走长表或 zip。
    """
    out_dir = out_dir or "."
    os.makedirs(out_dir, exist_ok=True)
    txns = filter_txns(run, options)
    total_expense, total_income = totals_by_direction(txns)

    name = filename_for(run, options)
    path = os.path.join(out_dir, name)
    sheets: list[str] = []
    warnings: list[str] = []

    if options.fmt == model.FMT_CSV:
        if options.layout == model.LAYOUT_ZIP:
            sheets = write_csv_zip(run, options, path)
            row_count = len(txns)
        else:
            row_count = write_csv_long(run, options, path)
    else:
        sheets = write_xlsx(run, options, path)
        row_count = len(txns)
        if options.layout != model.LAYOUT_WORKBOOK:
            warnings.append(
                f"xlsx 固定走 workbook 布局，已忽略 layout={options.layout!r}（RunOptions 已归一）")
        overlong = _overlong_cells(txns, options.freq)
        if overlong:
            # 不静默：Excel 单格上限 32767，超长会被 openpyxl 悄悄砍掉
            warnings.append(
                f"{overlong} 个文本单元格超过 Excel 单格上限 {CELL_TEXT_LIMIT} 字符，"
                f"已在 xlsx 中显式截断并标记「{TRUNCATION_MARK.strip('…')}」")
        collisions = sheet_name_collisions([c[0] for c in category_amounts(run, txns)])
        if collisions:
            warnings.append(
                "分类名截断到 31 字符后冲突，已自动加 _2 后缀区分（未丢弃任何分类）："
                + "、".join(collisions))

    size = os.path.getsize(path) if os.path.isfile(path) else 0
    return model.ExportResult(
        path=path,
        filename=name,
        fmt=options.fmt,
        layout=options.layout,
        sheets=sheets,
        row_count=row_count,
        total_expense=total_expense,
        total_income=total_income,
        size_bytes=size,
        warnings=warnings,
    )
