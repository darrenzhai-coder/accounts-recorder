# -*- coding: utf-8 -*-
"""源文件识别与解析：微信支付账单 xlsx / 支付宝交易明细 csv -> :class:`model.SourceFile`。

契约：``docs/接口契约.md`` §0（事实基线）、§1（列映射）、§2.1（精确签名）。

硬约束（逐条落实）：
 - 表头位置**靠特征匹配**，不硬编码第 18 / 24 行；容忍前导说明行数量变化。
 - 列位置**按表头名解析**，不写死下标。
 - 金额一律为源数据**毛额**（``Txn.amount`` 取绝对值，但绝不做净额化 / 冲减 / 删除）。
 - 解析失败**不抛未捕获异常**：写进 ``SourceFile.warnings`` 并返回已解析部分。
 - 依赖：仅 stdlib + ``openpyxl`` + ``ledger.model``；
   ``ledger.normalize`` 只在**函数内部**延迟导入（与 ``ledger/pipeline.py`` 同一写法），
   因此 import 本模块时不会引入任何其它 ledger 子模块，也绝不会产生循环依赖。
 - import 期不读盘、不建目录、不写盘、不发网络请求。
"""
from __future__ import annotations

import csv
import io
import os
import re
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable, Sequence

import openpyxl

from . import model

__all__ = ("detect_source", "load", "load_many", "parse_declared")


# --------------------------------------------------------------------------
# 常量
# --------------------------------------------------------------------------
#: 编码探测顺序（契约 §2.1）
CSV_ENCODINGS: tuple[str, ...] = ("utf-8-sig", "gbk", "gb18030", "utf-8")

#: 表头只可能出现在前 N 行（实测微信 18 / 支付宝 24；留足余量）
HEADER_LOOKBACK = 80

#: 安全阀：单个 sheet / 单个文件最多读入的原始行数（超出即截断并告警）
MAX_SCAN_ROWS = 200_000

#: 写进 DeclaredStats.raw_lines 的说明行数上限
MAX_DECLARED_LINES = 200

_XLSX_EXTS = (".xlsx", ".xlsm")

#: 文件名关键词（只是提示，内容特征优先级更高）
_NAME_HINTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (model.SOURCE_WECHAT, ("微信", "wechat", "weixin", "wxpay", "wechatpay")),
    (model.SOURCE_ALIPAY, ("支付宝", "alipay", "zhifubao", "ali-pay")),
)

# 表头签名 -> 源类型
_KIND_TO_SOURCE: dict[str, str] = {
    "wechat": model.SOURCE_WECHAT,
    "alipay": model.SOURCE_ALIPAY,
}


# --------------------------------------------------------------------------
# 自述统计：正则（两源措辞不同，统一映射到 model.DIRECTIONS）
# --------------------------------------------------------------------------
_RE_TOTAL = re.compile(r"共\s*([0-9][0-9,]*)\s*笔")
_AMOUNT_GROUP = r"([0-9][0-9,]*(?:\.[0-9]+)?)"
_RE_DIRECTION = re.compile(
    r"(不计入收支|不计收支|中性交易|中性|收入|支出)\s*[:：]\s*"
    r"([0-9][0-9,]*)\s*笔\s*" + _AMOUNT_GROUP + r"\s*元?"
)
_LABEL_TO_DIRECTION: dict[str, str] = {
    model.DIR_INCOME: model.DIR_INCOME,
    model.DIR_EXPENSE: model.DIR_EXPENSE,
    model.DIR_NEUTRAL: model.DIR_NEUTRAL,
    "不计入收支": model.DIR_NEUTRAL,
    "中性交易": model.DIR_NEUTRAL,
    "中性": model.DIR_NEUTRAL,
}
_TIME_BODY = r"([0-9]{4}[-/][0-9]{1,2}[-/][0-9]{1,2}(?:[ T][0-9]{1,2}:[0-9]{2}(?::[0-9]{2})?)?)"
_RE_PERIOD_START = re.compile(r"起始时间\s*[:：]\s*[\[【]?\s*" + _TIME_BODY)
_RE_PERIOD_END = re.compile(r"终止时间\s*[:：]\s*[\[【]?\s*" + _TIME_BODY)


def _to_int(text: str) -> int | None:
    try:
        return int(text.replace(",", "").strip())
    except (AttributeError, ValueError):
        return None


def _to_amount(text: str) -> float | None:
    try:
        return round(float(Decimal(text.replace(",", "").strip())), 2)
    except (AttributeError, InvalidOperation, ValueError):
        return None


def _normalize_period(raw: str) -> str:
    """说明行里的时间 -> 'YYYY-MM-DD HH:MM:SS'；解析不了就原样返回。"""
    from . import normalize  # 延迟导入：import 期不引入其它 ledger 子模块

    try:
        return normalize.normalize_time(raw).strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        return raw


def parse_declared(lines: Iterable[Any], source: str = model.SOURCE_UNKNOWN
                   ) -> model.DeclaredStats:
    """从说明行里抠出源文件的自述统计（契约 §2.1）。

    覆盖两源实测措辞：
      * 微信：``共59笔记录`` / ``收入：14笔 150.35元`` / ``支出：42笔 506.55元``
        / ``中性交易：3笔 10.16元`` / ``起始时间：[...] 终止时间：[...]``
      * 支付宝：``共189笔记录`` / ``收入：17笔 2456.62元`` / ``支出：123笔 6720.66元``
        / ``不计收支：49笔 16372.66元`` / 同上起始终止时间

    ``中性交易`` 与 ``不计收支`` 统一落到 ``model.DIR_NEUTRAL``。
    数值**原样**取出，不做任何净额化：自述与逐行的差异属于对账问题，由 audit 负责解释。
    """
    texts: list[str] = []
    for item in (lines or ()):
        text = model.clean_text(item)
        if text:
            texts.append(text)

    declared = model.DeclaredStats(raw_lines=texts[:MAX_DECLARED_LINES])
    for text in texts:
        if declared.total_count is None:
            match = _RE_TOTAL.search(text)
            if match:
                declared.total_count = _to_int(match.group(1))
        for match in _RE_DIRECTION.finditer(text):
            direction = _LABEL_TO_DIRECTION.get(match.group(1))
            if direction is None:
                continue
            count = _to_int(match.group(2))
            amount = _to_amount(match.group(3))
            if count is None or amount is None:
                continue
            previous = declared.by_direction.get(direction)
            if previous is None:
                declared.by_direction[direction] = (count, amount)
            else:  # 同一方向多行声明 -> 合并（保守，不丢信息）
                declared.by_direction[direction] = (previous[0] + count,
                                                    round(previous[1] + amount, 2))
        if not declared.period_start:
            match = _RE_PERIOD_START.search(text)
            if match:
                declared.period_start = _normalize_period(match.group(1))
        if not declared.period_end:
            match = _RE_PERIOD_END.search(text)
            if match:
                declared.period_end = _normalize_period(match.group(1))
    return declared


# --------------------------------------------------------------------------
# 表头特征匹配
# --------------------------------------------------------------------------
def _header_names(cells: Sequence[Any]) -> list[str]:
    return [model.clean_text(cell) for cell in (cells or ())]


def _looks_like_wechat_header(cells: Sequence[Any]) -> bool:
    """微信表头：第 1 列 == '交易时间' 且含 '金额(元)'（实测在第 6 列）。

    同时接受 '金额(元)' 出现在别的列，以便源文件列序变动时不失效；
    仍严格要求第 1 列是 '交易时间'，不会误命中支付宝表头（后者只有 '金额'）。
    """
    names = _header_names(cells)
    if not names or names[0] != "交易时间":
        return False
    if "金额(元)" not in names:
        return False
    return ("交易对方" in names) or ("交易类型" in names) or ("当前状态" in names)


def _looks_like_alipay_header(cells: Sequence[Any]) -> bool:
    """支付宝表头：第 1 列 == '交易时间' 且含 '收/支'（并含支付宝特有列名）。"""
    names = _header_names(cells)
    if not names or names[0] != "交易时间":
        return False
    if "收/支" not in names:
        return False
    return any(key in names for key in ("对方账号", "收/付款方式", "交易订单号", "商家订单号"))


def _looks_like_generic_header(cells: Sequence[Any]) -> bool:
    names = _header_names(cells)
    return bool(names) and names[0] == "交易时间"


def _find_header(rows: Sequence[Sequence[Any]]) -> tuple[int, str]:
    """在前 ``HEADER_LOOKBACK`` 行里找真实表头。

    返回 ``(0 起行下标, 签名)``，签名 ∈ ``{'wechat', 'alipay', 'generic', ''}``；
    找不到返回 ``(-1, '')``。绝不硬编码行号。
    """
    limit = min(len(rows), HEADER_LOOKBACK)
    for index in range(limit):
        row = rows[index]
        if _looks_like_wechat_header(row):
            return index, "wechat"
        if _looks_like_alipay_header(row):
            return index, "alipay"
    for index in range(limit):
        if _looks_like_generic_header(rows[index]):
            return index, "generic"
    return -1, ""


# --------------------------------------------------------------------------
# 读文件
# --------------------------------------------------------------------------
def _extension(path: str) -> str:
    return os.path.splitext(str(path))[1].lower()


def _is_zip_like(path: str) -> bool:
    try:
        with open(path, "rb") as handle:
            return handle.read(2) == b"PK"
    except OSError:
        return False


def _read_workbook_sheets(path: str) -> list[tuple[str, list[tuple[Any, ...]]]]:
    """读 xlsx 的全部 sheet（read_only，逐 sheet 物化）。"""
    workbook = openpyxl.load_workbook(path, data_only=True, read_only=True)
    try:
        sheets: list[tuple[str, list[tuple[Any, ...]]]] = []
        for name in workbook.sheetnames:
            worksheet = workbook[name]
            rows: list[tuple[Any, ...]] = []
            for index, row in enumerate(worksheet.iter_rows(values_only=True)):
                if index >= MAX_SCAN_ROWS:
                    break
                rows.append(row)
            sheets.append((name, rows))
        return sheets
    finally:
        workbook.close()


def _read_text(path: str) -> tuple[str, str, bool]:
    """按契约顺序探测编码，返回 ``(文本, 命中编码, 是否降级容错)``。"""
    with open(path, "rb") as handle:
        raw = handle.read()
    for encoding in CSV_ENCODINGS:
        try:
            return raw.decode(encoding), encoding, False
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace"), "utf-8", True


def _csv_records(text: str) -> list[list[str]]:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    return [row for row in csv.reader(io.StringIO(normalized))]


def _is_blank_row(row: Sequence[Any]) -> bool:
    if not row:
        return True
    return all(model.clean_text(cell) == "" for cell in row)


def _looks_non_numeric_amount(value: Any) -> bool:
    """金额单元格「有内容但一个数字都没有」→ 归一化会回落 0.00，需要告警。"""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return False
    text = model.clean_text(value)
    if not text:
        return False
    return not any(ch.isdigit() for ch in text)


def _declaration_lines(rows: Sequence[Sequence[Any]]) -> list[str]:
    """说明行 -> 文本列表（取每行第一个非空单元格）。"""
    lines: list[str] = []
    for row in rows:
        text = ""
        for cell in row or ():
            candidate = model.clean_text(cell)
            if candidate:
                text = candidate
                break
        if text:
            lines.append(text)
    return lines


# --------------------------------------------------------------------------
# 内容探测
# --------------------------------------------------------------------------
def _source_from_name(path: str) -> str:
    lowered = os.path.basename(str(path)).lower()
    for source, keywords in _NAME_HINTS:
        for keyword in keywords:
            if keyword in lowered:
                return source
    return model.SOURCE_UNKNOWN


def _source_from_workbook(path: str) -> str:
    try:
        for _name, rows in _read_workbook_sheets(path):
            index, kind = _find_header(rows)
            if index >= 0:
                return _KIND_TO_SOURCE.get(kind, model.SOURCE_UNKNOWN)
    except Exception:  # 探测失败不是错误，交给 load() 记录 warnings
        return model.SOURCE_UNKNOWN
    return model.SOURCE_UNKNOWN


def _source_from_records(path: str) -> str:
    try:
        text, _encoding, _degraded = _read_text(path)
        index, kind = _find_header(_csv_records(text))
        if index >= 0:
            return _KIND_TO_SOURCE.get(kind, model.SOURCE_UNKNOWN)
    except Exception:
        return model.SOURCE_UNKNOWN
    return model.SOURCE_UNKNOWN


def detect_source(path: str) -> str:
    """返回 ``model.SOURCES`` 之一：依据**文件名关键词 + 内容特征（表头列名）**。

    规则：内容（真实表头签名）优先，文件名只作为兜底提示——
    因此改名的源文件仍能正确识别，文件名与内容不符时以内容为准。
    任何读取/解析异常都不抛出，一律返回 ``model.SOURCE_UNKNOWN``。
    """
    target = str(path)
    hint = _source_from_name(target)
    if not os.path.isfile(target):
        return hint

    zip_like = _is_zip_like(target)
    if zip_like or _extension(target) in _XLSX_EXTS:
        found = _source_from_workbook(target)
        if found != model.SOURCE_UNKNOWN:
            return found
        found = _source_from_records(target)
        return found if found != model.SOURCE_UNKNOWN else hint

    found = _source_from_records(target)
    if found != model.SOURCE_UNKNOWN:
        return found
    found = _source_from_workbook(target)
    return found if found != model.SOURCE_UNKNOWN else hint


# --------------------------------------------------------------------------
# 组装 SourceFile
# --------------------------------------------------------------------------
def _build_rows(header: Sequence[Any], data_rows: Sequence[Sequence[Any]],
                first_line_number: int, source_file: model.SourceFile) -> None:
    """把数据行逐条归一进 ``source_file.rows``；单行失败只记 warning 并跳过。"""
    from . import normalize  # 延迟导入：保证 import 期只依赖 stdlib/openpyxl/model

    columns = normalize.resolve_columns(header)
    direction_index = columns.get("收/支", -1)

    for offset, row in enumerate(data_rows):
        line_number = first_line_number + offset
        if _is_blank_row(row):
            continue
        try:
            txn = normalize.row_to_txn(source_file.source, row, line_number, header,
                                       source_file=source_file.path)
        except ValueError as exc:
            # 时间无法解析等 -> 该行不可用，记告警后跳过（不编造数据）
            source_file.warnings.append(f"第{line_number}行 跳过：{exc}")
            continue
        except Exception as exc:  # 单行异常不得中断整个文件
            source_file.warnings.append(
                f"第{line_number}行 解析失败，已跳过：{type(exc).__name__}")
            continue

        raw_direction = (row[direction_index]
                         if 0 <= direction_index < len(row) else None)
        if not normalize.direction_is_known(raw_direction):
            # 告警刻意不回写原始取值：源内容不进日志，原始值已保存在 txn.raw
            source_file.warnings.append(
                f"第{line_number}行 未知收/支，已按 {model.DIR_NEUTRAL} 处理")

        # 金额列写成非数字（如「不是数字」「--」）时，normalize 按契约回落 0.00。
        # 但静默记成 0.00 会让账目看起来「少了钱」而不自知，必须留下可读告警：
        # 该行的原始值仍保存在 txn.raw 里，且对账会因金额差而报错，形成双重保险。
        amount_index = columns.get("金额(元)", columns.get("金额", -1))
        raw_amount = row[amount_index] if 0 <= amount_index < len(row) else None
        if _looks_non_numeric_amount(raw_amount):
            source_file.warnings.append(
                f"第{line_number}行 金额列不是数字，已按 0.00 记录（对账会因此报差异，"
                f"请人工确认）")
        source_file.rows.append(txn)


def _apply_header(rows: Sequence[Sequence[Any]], source_file: model.SourceFile,
                  index: int, kind: str) -> bool:
    """按已定位的表头（``index`` 为 0 起下标，``kind`` 为表头签名）组装 declared + rows。"""
    derived = _KIND_TO_SOURCE.get(kind)
    if derived and derived != source_file.source:
        if source_file.source != model.SOURCE_UNKNOWN:
            source_file.warnings.append(
                f"文件名/内容不一致：表头特征判定为 {derived}，已按内容解析")
        source_file.source = derived

    header = list(rows[index])
    source_file.header_row_index = index + 1
    source_file.declared = parse_declared(_declaration_lines(rows[:index]), source_file.source)
    if source_file.declared.is_empty():
        source_file.warnings.append("未解析到源文件自述统计（declared 为空）")

    data_rows = rows[index + 1:]
    if len(rows) >= MAX_SCAN_ROWS:
        source_file.warnings.append(
            f"行数达到上限 {MAX_SCAN_ROWS}，超出部分未解析")
    _build_rows(header, data_rows, index + 2, source_file)
    return True


def _load_workbook(path: str, source_file: model.SourceFile) -> None:
    sheets = _read_workbook_sheets(path)
    if not sheets:
        source_file.warnings.append("工作簿里没有任何 sheet")
        return
    fallback: tuple[str, list[tuple[Any, ...]]] | None = None
    for name, rows in sheets:
        index, kind = _find_header(rows)
        if index >= 0:
            _apply_header(rows, source_file, index, kind)
            return
        if fallback is None:
            fallback = (name, rows)
    assert fallback is not None  # sheets 非空
    name, rows = fallback
    source_file.warnings.append(
        f"未在 sheet {name!r} 的前 {HEADER_LOOKBACK} 行找到表头（首列应为 '交易时间'）")


def _load_text(path: str, source_file: model.SourceFile) -> None:
    text, encoding, degraded = _read_text(path)
    source_file.encoding = encoding
    if degraded:
        source_file.warnings.append("编码探测失败，已按 utf-8 容错解码（可能有乱码）")
    records = _csv_records(text)
    if not records:
        source_file.warnings.append("文件为空，没有可解析的内容")
        return
    index, kind = _find_header(records)
    if index < 0:
        source_file.warnings.append(
            f"未找到表头行（前 {HEADER_LOOKBACK} 行内首列应为 '交易时间'）")
        return
    _apply_header(records, source_file, index, kind)


def load(path: str) -> model.SourceFile:
    """解析单个源文件，返回 :class:`model.SourceFile`。

    * 自己定位真实表头（微信实测第 18 行 / 支付宝第 24 行），但**靠特征匹配**，
      前导说明行数量变化不影响结果。
    * ``declared`` 从文件自述文本解析出 ``total_count`` / ``by_direction``
      / ``period_start`` / ``period_end``。
    * 任何失败都只写进 ``warnings``，返回已解析部分，**绝不抛未捕获异常**。
    """
    target = str(path)
    source_file = model.SourceFile(path=target, source=detect_source(target))
    try:
        if _is_zip_like(target) or _extension(target) in _XLSX_EXTS:
            _load_workbook(target, source_file)
        else:
            _load_text(target, source_file)
    except Exception as exc:
        source_file.warnings.append(f"解析失败：{type(exc).__name__}: {exc}")
    return source_file


def load_many(paths: Iterable[str]) -> list[model.SourceFile]:
    """逐个解析；单个文件失败不影响其它文件（每个都返回带 warnings 的 SourceFile）。"""
    return [load(path) for path in (paths or ())]
