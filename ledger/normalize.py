# -*- coding: utf-8 -*-
"""字段归一化：把微信 / 支付宝两种源的原始单元格统一成 :class:`model.Txn`。

契约：``docs/接口契约.md`` §1（列映射与归一规则）+ §2.2（精确签名）。

依赖：**仅** Python 标准库 + ``ledger.model``。
（本模块刻意不 import 任何其它 ledger 子模块：``loaders`` 依赖它，反向依赖会成环。）

本模块纯函数、无 I/O、无全局可变状态：
 - import 期不读盘、不建目录、不写盘、不发网络请求；
 - 同样的输入永远得到同样的输出（``build_txn_id`` 亦然）。
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from typing import Any, Sequence

from . import model

__all__ = (
    "normalize_time",
    "normalize_amount",
    "normalize_direction",
    "normalize_pay_method",
    "normalize_status",
    "row_to_txn",
    "build_txn_id",
    "resolve_columns",
    "direction_is_known",
    "KNOWN_DIRECTION_INPUTS",
    "COLUMN_ALIASES",
)


# --------------------------------------------------------------------------
# 列映射：统一 11 列 -> 该列在各源表头里可能出现的名字（按优先级排列）
# 契约 §1。row_to_txn 一律按表头名解析，绝不写死下标。
# --------------------------------------------------------------------------
COLUMN_ALIASES: dict[str, tuple[str, ...]] = {
    "交易时间": ("交易时间", "交易日期", "时间"),
    "交易类型": ("交易类型", "交易分类", "类型", "分类"),
    "交易对方": ("交易对方", "对方账号", "对方", "交易对方名称"),
    "商品": ("商品", "商品说明", "商品名称", "交易内容"),
    "收/支": ("收/支", "收支", "收付方向"),
    "金额(元)": ("金额(元)", "金额", "交易金额"),
    "支付方式": ("支付方式", "收/付款方式", "付款方式", "支付渠道"),
    "当前状态": ("当前状态", "交易状态", "状态"),
    "交易单号": ("交易单号", "交易订单号", "订单号", "交易号"),
    "商户单号": ("商户单号", "商家订单号", "商户订单号"),
    "备注": ("备注", "说明"),
}

# 源文件里出现过的「收/支」取值（用于判断是否为未知值 -> 解析告警）
KNOWN_DIRECTION_INPUTS: frozenset[str] = frozenset({
    model.DIR_EXPENSE,      # 支出
    model.DIR_INCOME,       # 收入
    model.DIR_NEUTRAL,      # 不计收支
    "中性交易",              # 微信自述统计里的措辞
    "中性",
    "不计入收支",
})

# 「收/支」归一：微信对中性交易写 '/'，支付宝写 '不计收支'，含义一致。
_NEUTRAL_INPUTS: frozenset[str] = frozenset({
    model.DIR_NEUTRAL, "中性交易", "中性", "不计入收支", "不计", "其他",
})


# --------------------------------------------------------------------------
# 时间
# --------------------------------------------------------------------------
_WS_RE = re.compile(r"\s+")

# 覆盖：微信 '2026-09-30 16:28:57' / 支付宝 '2026/9/30 21:47' / 纯日期 / 紧凑 14 位
_TIME_FORMATS: tuple[str, ...] = (
    "%Y-%m-%d %H:%M:%S",
    "%Y/%m/%d %H:%M:%S",
    "%Y-%m-%d %H:%M:%S.%f",
    "%Y/%m/%d %H:%M:%S.%f",
    "%Y-%m-%d %H:%M",
    "%Y/%m/%d %H:%M",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%dT%H:%M",
    "%Y-%m-%d",
    "%Y/%m/%d",
    "%Y.%m.%d",
    "%Y%m%d%H%M%S",
    "%Y%m%d",
)

# Excel 序列号纪元（openpyxl 把日期单元格还原成 datetime，但数值格式的单元格会是 float）
_EXCEL_EPOCH = datetime(1899, 12, 30)


def normalize_time(raw: Any, source: str = model.SOURCE_UNKNOWN) -> datetime:
    """把原始时间单元格归一为 :class:`datetime.datetime`（秒精度，微秒清零）。

    支持：
      * ``datetime`` 原样（微秒清零）；``date`` -> 当日 00:00:00
      * ``'2026-09-30 16:28:57'``（微信）、``'2026/9/30 21:47'``（支付宝）
      * ``'2026/9/30'``、``'20260930'``、``'2026-09-30T16:28:57'``
      * Excel 序列号 ``float``（如 ``45565.8958``）

    无法解析时抛 ``ValueError``（由 ``load`` 捕获并记入 ``SourceFile.warnings``，
    绝不静默编造时间）。
    """
    if isinstance(raw, datetime):
        return raw.replace(microsecond=0)
    if isinstance(raw, date):  # datetime 是 date 的子类，已在上分支处理
        return datetime(raw.year, raw.month, raw.day)

    # Excel 序列号：只在数值确实落在合理日期区间时才当日期用
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        try:
            serial = float(raw)
        except (TypeError, ValueError):
            serial = -1.0
        if 1.0 <= serial <= 2958465.0:  # 1900-01-01 ~ 9999-12-31
            return (_EXCEL_EPOCH + timedelta(days=serial)).replace(microsecond=0)

    text = model.clean_text(raw)
    if not text:
        raise ValueError("交易时间为空，无法归一")
    text = _WS_RE.sub(" ", text).strip()
    # 去掉 HTML 空白、可能的时区后缀与首尾标点
    text = text.strip("\"'[]【】")
    for suffix in (" UTC+08:00", " UTC+8", "+08:00"):
        if text.endswith(suffix):
            text = text[: -len(suffix)].strip()

    for fmt in _TIME_FORMATS:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue

    # '2026/9/30 21:47' 这类非零填充的写法：Python 的 %m/%d 已能容忍，
    # 但混用分隔符（2026-9/30）或多余空格需要再试一次。
    compact = re.sub(r"[年月]", "-", text).replace("日", " ").strip()
    compact = _WS_RE.sub(" ", compact)
    if compact != text:
        for fmt in _TIME_FORMATS:
            try:
                return datetime.strptime(compact, fmt)
            except ValueError:
                continue

    raise ValueError(f"无法解析交易时间: {text[:64]!r}")


# --------------------------------------------------------------------------
# 金额
# --------------------------------------------------------------------------
_CURRENCY_CHARS = ("¥", "￥", "$", "元", "人民币")
_THOUSAND_SEPS = (",", "，", " ", "\u00a0", "\u3000")


def normalize_amount(raw: Any) -> float:
    """金额归一：去 ``¥`` / ``,`` / 空格 / ``元``，转 ``float`` 后取绝对值。

    非法值（``None`` / ``''`` / ``'--'`` / ``'abc'``）一律返回 ``0.0``（不抛异常）。
    取绝对值是契约 §1 的规定：方向由 ``Txn.direction`` 承载，金额恒为非负。
    """
    if raw is None or isinstance(raw, bool):
        return 0.0
    if isinstance(raw, Decimal):
        try:
            return abs(float(raw))
        except (InvalidOperation, ValueError):
            return 0.0
    if isinstance(raw, (int, float)):
        try:
            return abs(float(raw))
        except (TypeError, ValueError, OverflowError):
            return 0.0

    text = str(raw).strip()
    if not text:
        return 0.0
    for ch in _CURRENCY_CHARS:
        text = text.replace(ch, "")
    for ch in _THOUSAND_SEPS:
        text = text.replace(ch, "")
    # 会计写法 (123.45) 表示负数
    if text.startswith("(") and text.endswith(")"):
        text = text[1:-1]
    if not text:
        return 0.0
    try:
        return abs(float(text))
    except (TypeError, ValueError, OverflowError):
        return 0.0


# --------------------------------------------------------------------------
# 收/支、支付方式、状态
# --------------------------------------------------------------------------
def direction_is_known(raw: Any) -> bool:
    """判断「收/支」原始值是否属于已知取值（空 / ``/`` 视为已知的中性）。

    ``normalize_direction`` 是纯函数、不接受告警通道，调用方（``loaders.load``）
    用它决定是否往 ``SourceFile.warnings`` 追加解析告警。
    """
    text = model.clean_text(raw)
    return (not text) or text in KNOWN_DIRECTION_INPUTS


def normalize_direction(raw: Any, source: str = model.SOURCE_UNKNOWN) -> str:
    """「收/支」归一（契约 §1）。

    ``支出`` / ``收入`` 原样；微信的 ``/``、空值、支付宝的 ``不计收支`` 与
    ``中性交易`` 一律归一为 ``不计收支``；**未知值也归一为 ``不计收支``**，
    由调用方记解析告警（本函数保持纯函数，不打日志、不写盘）。
    """
    text = model.clean_text(raw)
    if text == model.DIR_EXPENSE:
        return model.DIR_EXPENSE
    if text == model.DIR_INCOME:
        return model.DIR_INCOME
    return model.DIR_NEUTRAL


def normalize_pay_method(raw: Any, source: str = model.SOURCE_UNKNOWN) -> str:
    """支付方式归一：去掉占位符与多余空白，其余**原样保留**。

    契约 §1 明确要求 ``零钱`` / ``零钱通`` 不得改写成 ``微信零钱``：源数据的
    可追溯性优先于美观。
    """
    text = model.clean_text(raw)
    if not text:
        return ""
    return _WS_RE.sub(" ", text).strip()


def normalize_status(raw: Any, source: str = model.SOURCE_UNKNOWN) -> str:
    """交易状态归一：去占位符、压空白，其余原样（``支付成功`` / ``交易关闭`` …）。"""
    text = model.clean_text(raw)
    if not text:
        return ""
    return _WS_RE.sub(" ", text).strip()


# --------------------------------------------------------------------------
# 行 -> Txn
# --------------------------------------------------------------------------
def resolve_columns(header: Sequence[Any]) -> dict[str, int]:
    """把统一 11 列解析成其在表头中的下标；找不到的列为 ``-1``。

    先做名字精确匹配，再按 ``COLUMN_ALIASES`` 的优先级找别名；同名重复时取最靠前的一列。
    """
    names: dict[str, int] = {}
    for i, cell in enumerate(header or ()):
        name = model.clean_text(cell)
        if name and name not in names:
            names[name] = i
    resolved: dict[str, int] = {}
    for unified in model.UNIFIED_COLUMNS:
        index = -1
        for alias in COLUMN_ALIASES.get(unified, (unified,)):
            if alias in names:
                index = names[alias]
                break
        resolved[unified] = index
    return resolved


def _header_key(header: Sequence[Any]) -> tuple[Any, ...] | None:
    """把表头转成可哈希快照；含不可哈希单元格时返回 ``None``（回退逐行解析）。"""
    try:
        return tuple(header or ())
    except TypeError:
        return None


@lru_cache(maxsize=128)
def _cached_columns(header_key: tuple[Any, ...]) -> dict[str, int]:
    """按表头内容缓存列映射：同一文件的上万行共用同一表头，不必逐行重算。"""
    return resolve_columns(header_key)


@lru_cache(maxsize=128)
def _cached_raw_keys(header_key: tuple[Any, ...]) -> tuple[str, ...]:
    """按表头内容缓存原始行快照的键（含重复列名的 ``#序号`` 改名规则）。"""
    keys: list[str] = []
    seen: set[str] = set()
    for i, cell in enumerate(header_key):
        name = model.clean_text(cell)
        key = name or f"列{i + 1}"
        if key in seen:
            key = f"{key}#{i + 1}"
        keys.append(key)
        seen.add(key)
    return tuple(keys)


def _json_safe(value: Any) -> Any:
    """把单元格值变成 JSON 安全值（datetime -> 'YYYY-MM-DD HH:MM:SS'）。"""
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, date):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, (bool, int, float, str)):
        return value
    return str(value)


def _raw_row(row: Sequence[Any], header: Sequence[Any],
             keys: tuple[str, ...] | None = None) -> dict[str, Any]:
    """原始行快照：原始表头名 -> JSON 安全值（保留源文件可追溯性，不改写）。

    ``keys`` 为按表头预计算的快照键（见 ``_cached_raw_keys``）；缺省时逐行计算，
    与旧行为完全一致。
    """
    snapshot: dict[str, Any] = {}
    header_len = len(header or ())
    for i, cell in enumerate(row):
        if keys is not None and i < len(keys):
            key = keys[i]
        else:
            name = model.clean_text(header[i]) if i < header_len else ""
            key = name or f"列{i + 1}"
            if key in snapshot:
                key = f"{key}#{i + 1}"
        snapshot[key] = _json_safe(cell)
    return snapshot


def row_to_txn(source: str, row: Sequence[Any], index: int, header: Sequence[Any],
               source_file: str = "") -> model.Txn:
    """按统一 11 列契约把一行原始数据变成 :class:`model.Txn`。

    :param row:    原始行（list/tuple，长度可短于表头，缺失列按空处理）
    :param index:  该行在**源文件中的行序**（1 起，含说明行；写进 ``Txn.raw_index``，
                   同时作为 ``make_txn_id`` 的 ordinal，保证同文件内 id 唯一且稳定）
    :param header: 该源的真实表头行；列位置一律按表头名解析，不写死下标
    :raises ValueError: 交易时间无法解析（调用方负责记 warnings 并跳过该行）
    """
    header_key = _header_key(header)
    if header_key is None:
        columns = resolve_columns(header)
        raw_keys: tuple[str, ...] | None = None
    else:
        columns = _cached_columns(header_key)
        raw_keys = _cached_raw_keys(header_key)

    def cell(unified: str) -> Any:
        position = columns.get(unified, -1)
        if position < 0 or position >= len(row):
            return None
        return row[position]

    txn = model.Txn(
        txn_id="",
        source=source,
        time=normalize_time(cell("交易时间"), source),
        direction=normalize_direction(cell("收/支"), source),
        amount=normalize_amount(cell("金额(元)")),
        trade_type=normalize_status(cell("交易类型"), source),
        counterparty=normalize_status(cell("交易对方"), source),
        product=normalize_status(cell("商品"), source),
        pay_method=normalize_pay_method(cell("支付方式"), source),
        status=normalize_status(cell("当前状态"), source),
        order_no=normalize_status(cell("交易单号"), source),
        merchant_no=normalize_status(cell("商户单号"), source),
        note=normalize_status(cell("备注"), source),
        raw=_raw_row(row, header, raw_keys),
        raw_index=int(index),
        source_file=str(source_file or ""),
    )
    txn.txn_id = build_txn_id(txn)
    return txn


def build_txn_id(txn: model.Txn) -> str:
    """确定性交易指纹：直接用 ``model.make_txn_id``（同输入同 id，幂等可复现）。"""
    return model.make_txn_id(
        txn.source, txn.time, txn.amount, txn.counterparty, txn.product,
        txn.raw_index,
    )
