# -*- coding: utf-8 -*-
"""记账账单系统 · 冻结数据契约 (FROZEN CONTRACT v1.0)

本模块是全部模块共享的唯一跨模块数据结构定义。
任何模块都不得私自定义跨模块数据结构；修改本文件必须同步更新
docs/接口契约.md 并在提交说明中标注契约版本。

依赖：仅 Python 标准库。不得 import openpyxl / 任何第三方包。
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable, Sequence

CONTRACT_VERSION = "1.0"

# --------------------------------------------------------------------------
# 统一 11 列：与成品 xlsx「学杂费 / 购物 / 生活支出」sheet 的表头逐字一致
# --------------------------------------------------------------------------
UNIFIED_COLUMNS: tuple[str, ...] = (
    "交易时间", "交易类型", "交易对方", "商品", "收/支", "金额(元)",
    "支付方式", "当前状态", "交易单号", "商户单号", "备注",
)

# 「明细」sheet 与长表 csv 的扩展列（分类 sheet 不使用扩展列，以复刻成品）
EXTENDED_COLUMNS: tuple[str, ...] = UNIFIED_COLUMNS + (
    "来源", "分类", "置信度", "期间", "分类理由", "复核标记",
)

# --------------------------------------------------------------------------
# 枚举常量
# --------------------------------------------------------------------------
SOURCE_WECHAT = "微信"
SOURCE_ALIPAY = "支付宝"
SOURCE_UNKNOWN = "未知"
SOURCES: tuple[str, ...] = (SOURCE_WECHAT, SOURCE_ALIPAY, SOURCE_UNKNOWN)

DIR_EXPENSE = "支出"
DIR_INCOME = "收入"
DIR_NEUTRAL = "不计收支"
DIRECTIONS: tuple[str, ...] = (DIR_EXPENSE, DIR_INCOME, DIR_NEUTRAL)

FREQ_DAY = "day"
FREQ_MONTH = "month"
FREQ_YEAR = "year"
FREQS: tuple[str, ...] = (FREQ_DAY, FREQ_MONTH, FREQ_YEAR)
FREQ_LABELS: dict[str, str] = {FREQ_DAY: "按天", FREQ_MONTH: "按月", FREQ_YEAR: "按年"}

FMT_XLSX = "xlsx"
FMT_CSV = "csv"
FORMATS: tuple[str, ...] = (FMT_XLSX, FMT_CSV)

# csv 布局：long = 单文件长表；zip = 多文件（与 xlsx sheet 同构）；xlsx 固定 workbook
LAYOUT_LONG = "long"
LAYOUT_ZIP = "zip"
LAYOUT_WORKBOOK = "workbook"
LAYOUTS: tuple[str, ...] = (LAYOUT_LONG, LAYOUT_ZIP, LAYOUT_WORKBOOK)

# 复核标记（Txn.flags）——固定词表，前端据此上色
FLAG_DUPLICATE = "疑似重复"
FLAG_CLOSED = "交易关闭"
FLAG_REFUND = "已退款"
FLAG_NEUTRAL = "不计收支"
FLAG_LOW_CONFIDENCE = "低置信度"
FLAG_MASKED = "含脱敏信息"
FLAG_AMOUNT_OUTLIER = "金额异常"
FLAGS: tuple[str, ...] = (
    FLAG_DUPLICATE, FLAG_CLOSED, FLAG_REFUND, FLAG_NEUTRAL,
    FLAG_LOW_CONFIDENCE, FLAG_MASKED, FLAG_AMOUNT_OUTLIER,
)

# 审计发现级别
LEVEL_ERROR = "error"
LEVEL_WARN = "warn"
LEVEL_INFO = "info"

# 审计发现代码
CODE_RECONCILE_MISMATCH = "RECONCILE_MISMATCH"   # 与源文件自述统计不一致，且无法解释 → error
CODE_RECONCILE_BASIS_DIFF = "RECONCILE_BASIS_DIFF"  # 差异已被完整解释（如退款冲减口径）→ info，不算错误
CODE_RECONCILE_OK = "RECONCILE_OK"
CODE_RECONCILE_UNAVAILABLE = "RECONCILE_UNAVAILABLE"  # 源文件没有自述统计，无从对账（info，不是错误）
CODE_DUPLICATE = "DUPLICATE"
CODE_CLOSED_TXN = "CLOSED_TXN"
CODE_REFUND = "REFUND"
CODE_NEUTRAL = "NEUTRAL"
CODE_LOW_CONFIDENCE = "LOW_CONFIDENCE"
CODE_MASKED = "MASKED"
CODE_AMOUNT_OUTLIER = "AMOUNT_OUTLIER"
CODE_PARSE_WARNING = "PARSE_WARNING"

DEFAULT_TAXONOMY: tuple[str, ...] = (
    "学杂费", "购物", "生活支出（含吃饭喝水洗衣服出行）", "其他",
)
FALLBACK_CATEGORY = "其他"

MASK_CHAR = "*"
# 脱敏占位符：源数据中被隐去的字符，"不还原、不报错、不外泄"
PLACEHOLDERS: tuple[str, ...] = ("/", "-", "", "无", "None")


# --------------------------------------------------------------------------
# 工具
# --------------------------------------------------------------------------
def period_key(when: datetime, freq: str) -> str:
    """把时间映射为期间键：day -> 2026-09-15；month -> 2026-09；year -> 2026。"""
    if freq == FREQ_YEAR:
        return f"{when.year:04d}"
    if freq == FREQ_MONTH:
        return f"{when.year:04d}-{when.month:02d}"
    if freq == FREQ_DAY:
        return f"{when.year:04d}-{when.month:02d}-{when.day:02d}"
    raise ValueError(f"未知粒度: {freq!r}，应为 {FREQS} 之一")


def masked_value(text: str) -> bool:
    """判断字符串是否含被隐去的敏感信息（如 183******27 / **寒 / 583***@qq.com）。"""
    if not text:
        return False
    if MASK_CHAR * 2 in text:
        return True
    return text.startswith(MASK_CHAR) or text.endswith(MASK_CHAR)


def clean_text(value: Any) -> str:
    """统一文本归一：None/空/占位符 -> ''；去首尾空白；数值转字符串。"""
    if value is None:
        return ""
    text = str(value).replace("\u3000", " ").strip()
    return "" if text in PLACEHOLDERS else text


def fmt_amount(amount: float) -> str:
    """金额显示：两位小数。"""
    return f"{amount:.2f}"


def make_txn_id(source: str, when: datetime, amount: float, counterparty: str,
                product: str, ordinal: int = 0) -> str:
    """确定性交易指纹（幂等：同样输入永远得到同样 id，便于测试与去重复现）。"""
    payload = "|".join((
        source, when.strftime("%Y-%m-%d %H:%M:%S"), f"{amount:.2f}",
        counterparty or "", product or "", str(ordinal),
    ))
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]


# --------------------------------------------------------------------------
# 交易记录
# --------------------------------------------------------------------------
@dataclass
class Txn:
    """一条归一化后的交易。金额恒为绝对值，方向放在 direction。"""

    txn_id: str
    source: str
    time: datetime
    direction: str                 # DIRECTIONS
    amount: float                  # 绝对值，>= 0
    trade_type: str = ""
    counterparty: str = ""
    product: str = ""
    pay_method: str = ""
    status: str = ""
    order_no: str = ""
    merchant_no: str = ""
    note: str = ""                 # 源文件备注（原样，不含 Agent 生成的说明）
    raw: dict[str, Any] = field(default_factory=dict)
    raw_index: int = 0             # 在源文件中的行序（1 起）

    # ---- Agent 决策字段 ----
    category: str = ""
    confidence: float = 0.0        # 0.0 ~ 1.0
    reason: str = ""
    candidates: list[tuple[str, float]] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)

    # ---- 派生字段 ----
    source_file: str = ""

    def __post_init__(self) -> None:
        self.amount = abs(float(self.amount))
        if self.direction not in DIRECTIONS:
            raise ValueError(f"未知收/支: {self.direction!r}")

    # -- 输出 ---------------------------------------------------------------
    def remark(self) -> str:
        """备注列内容：源备注优先；Agent 理由在两者都存在时以「；」拼接。

        成品模板把人工分类理由写在备注列，这里保持同样的语义，
        但绝不覆盖源文件已有的备注（如「室友帮带水果」）。
        """
        src = clean_text(self.note)
        why = clean_text(self.reason)
        if src and why and src != why:
            return f"{src}；{why}"
        return src or why

    def to_row(self) -> list[Any]:
        """统一 11 列（复刻成品的分类 sheet）。

        ``金额(元)`` 返回 **float**，不是字符串：成品模板该列实测是数值
        （原始 XML `<c r="F2"><v>435.16</v></c>`，openpyxl 读到 ``data_type='n'``）。
        我方必须同样是数值，否则 Excel 里对该列 `SUM` 会得 0、`#,##0.00` 数字格式
        完全失效——而分类 sheet 恰恰是这份交付最常被打开的部分。
        （曾有缺陷：这里返回 ``fmt_amount`` 字符串，使分类 sheet 金额被写成 inlineStr，
        且三处文档都错误地声称"模板里是文本"。）
        """
        return [
            self.time.strftime("%Y-%m-%d %H:%M:%S"),
            self.trade_type,
            self.counterparty,
            self.product,
            self.direction,
            round(self.amount, 2),
            self.pay_method,
            self.status,
            self.order_no,
            self.merchant_no,
            self.remark(),
        ]

    def to_extended_row(self, freq: str = FREQ_MONTH) -> list[Any]:
        """扩展列（明细 sheet / 长表 csv）。金额为 float，便于 Excel 参与计算。"""
        return [
            self.time.strftime("%Y-%m-%d %H:%M:%S"),
            self.trade_type,
            self.counterparty,
            self.product,
            self.direction,
            round(self.amount, 2),
            self.pay_method,
            self.status,
            self.order_no,
            self.merchant_no,
            self.remark(),
            self.source,
            self.category,
            round(self.confidence, 2),
            period_key(self.time, freq),
            self.reason,
            "、".join(self.flags),
        ]

    def to_dict(self) -> dict[str, Any]:
        data = self.__dict__.copy()
        data["time"] = self.time.strftime("%Y-%m-%d %H:%M:%S")
        data["candidates"] = [[c, round(s, 3)] for c, s in self.candidates]
        return data


# --------------------------------------------------------------------------
# 源文件与自述统计
# --------------------------------------------------------------------------
@dataclass
class DeclaredStats:
    """源文件头部自述的统计（微信/支付宝导出文件都自带），用于对账。"""

    total_count: int | None = None
    by_direction: dict[str, tuple[int, float]] = field(default_factory=dict)
    raw_lines: list[str] = field(default_factory=list)
    period_start: str = ""
    period_end: str = ""

    def is_empty(self) -> bool:
        return self.total_count is None and not self.by_direction


@dataclass
class SourceFile:
    """一个已解析的源文件。"""

    path: str
    source: str                     # SOURCES
    declared: DeclaredStats = field(default_factory=DeclaredStats)
    rows: list[Txn] = field(default_factory=list)
    header_row_index: int = 0       # 真实表头在原始文件中的行号（1 起，供审计说明）
    encoding: str = ""
    warnings: list[str] = field(default_factory=list)

    @property
    def name(self) -> str:
        import os
        return os.path.basename(self.path)


# --------------------------------------------------------------------------
# 审计
# --------------------------------------------------------------------------
@dataclass
class AuditFinding:
    level: str                      # LEVEL_*
    code: str                       # CODE_*
    message: str
    txn_ids: list[str] = field(default_factory=list)
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass
class ReconcileItem:
    """单个源文件的「自述 vs 实解析」对账结果。"""

    source: str
    path: str
    direction: str
    declared_count: int | None = None
    parsed_count: int = 0
    declared_sum: float | None = None
    parsed_sum: float = 0.0
    ok: bool = False
    # 差异解释（如「支付宝自述支出为退款后净额」）。仅作说明，不改变 ok 的精确一致语义。
    explanation: str = ""

    @property
    def count_delta(self) -> int | None:
        return None if self.declared_count is None else self.parsed_count - self.declared_count

    @property
    def sum_delta(self) -> float | None:
        return None if self.declared_sum is None else round(self.parsed_sum - self.declared_sum, 2)


@dataclass
class AuditReport:
    findings: list[AuditFinding] = field(default_factory=list)
    reconcile: list[ReconcileItem] = field(default_factory=list)
    ok: bool = True

    def by_level(self, level: str) -> list[AuditFinding]:
        return [f for f in self.findings if f.level == level]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "reconcile": [
                {
                    "source": r.source, "path": r.path, "direction": r.direction,
                    "declared_count": r.declared_count, "parsed_count": r.parsed_count,
                    "count_delta": r.count_delta,
                    "declared_sum": r.declared_sum, "parsed_sum": round(r.parsed_sum, 2),
                    "sum_delta": r.sum_delta, "ok": r.ok,
                    "explanation": r.explanation,
                }
                for r in self.reconcile
            ],
            "findings": [
                {"level": f.level, "code": f.code, "message": f.message,
                 "txn_ids": f.txn_ids, "detail": f.detail}
                for f in self.findings
            ],
        }


# --------------------------------------------------------------------------
# 一次运行的完整结果
# --------------------------------------------------------------------------
@dataclass
class RunOptions:
    """导出/聚合参数。start/end 为 'YYYY-MM-DD' 或 ''。"""

    freq: str = FREQ_MONTH
    start: str = ""
    end: str = ""
    fmt: str = FMT_XLSX
    layout: str = LAYOUT_WORKBOOK
    taxonomy: list[str] = field(default_factory=lambda: list(DEFAULT_TAXONOMY))
    title: str = "记账账单"

    def __post_init__(self) -> None:
        if self.freq not in FREQS:
            raise ValueError(f"未知粒度: {self.freq!r}")
        if self.fmt not in FORMATS:
            raise ValueError(f"未知格式: {self.fmt!r}")
        if self.fmt == FMT_XLSX:
            self.layout = LAYOUT_WORKBOOK
        elif self.layout == LAYOUT_WORKBOOK:
            self.layout = LAYOUT_LONG


@dataclass
class RunResult:
    run_id: str
    created_at: str
    sources: list[SourceFile] = field(default_factory=list)
    txns: list[Txn] = field(default_factory=list)
    audit: AuditReport = field(default_factory=AuditReport)
    taxonomy: list[str] = field(default_factory=lambda: list(DEFAULT_TAXONOMY))
    options: RunOptions = field(default_factory=RunOptions)

    # ---- 便捷查询 ---------------------------------------------------------
    def by_source(self, source: str) -> list[Txn]:
        return [t for t in self.txns if t.source == source]

    def by_direction(self, direction: str) -> list[Txn]:
        return [t for t in self.txns if t.direction == direction]

    def in_range(self, start: str = "", end: str = "") -> list[Txn]:
        """按 'YYYY-MM-DD' 闭区间过滤（start/end 为空表示不限）。"""
        lo = datetime.strptime(start, "%Y-%m-%d") if start else None
        hi = datetime.strptime(end, "%Y-%m-%d") if end else None
        out = []
        for t in self.txns:
            day = t.time.replace(hour=0, minute=0, second=0, microsecond=0)
            if lo and day < lo:
                continue
            if hi and day > hi:
                continue
            out.append(t)
        return out

    def category_totals(self, txns: Sequence[Txn] | None = None) -> dict[str, float]:
        """分类 -> 支出合计（只统计 支出，与成品「大纲」语义一致）。"""
        rows = self.txns if txns is None else txns
        totals: dict[str, float] = {c: 0.0 for c in self.taxonomy}
        for t in rows:
            if t.direction != DIR_EXPENSE:
                continue
            totals[t.category or FALLBACK_CATEGORY] = round(
                totals.get(t.category or FALLBACK_CATEGORY, 0.0) + t.amount, 2)
        return totals

    def period_totals(self, freq: str, txns: Sequence[Txn] | None = None
                      ) -> list[dict[str, Any]]:
        """按期间聚合，期间升序。每项：period / expense / income / count / by_category。"""
        rows = self.txns if txns is None else txns
        buckets: dict[str, dict[str, Any]] = {}
        for t in rows:
            key = period_key(t.time, freq)
            b = buckets.setdefault(key, {
                "period": key, "expense": 0.0, "income": 0.0, "count": 0,
                "by_category": {},
            })
            b["count"] += 1
            if t.direction == DIR_EXPENSE:
                b["expense"] = round(b["expense"] + t.amount, 2)
                cat = t.category or FALLBACK_CATEGORY
                b["by_category"][cat] = round(b["by_category"].get(cat, 0.0) + t.amount, 2)
            elif t.direction == DIR_INCOME:
                b["income"] = round(b["income"] + t.amount, 2)
        return [buckets[k] for k in sorted(buckets)]

    def to_dict(self, freq: str = FREQ_MONTH) -> dict[str, Any]:
        return {
            "contract_version": CONTRACT_VERSION,
            "run_id": self.run_id,
            "created_at": self.created_at,
            "taxonomy": list(self.taxonomy),
            "options": self.options.__dict__.copy(),
            "sources": [
                {
                    "path": s.path, "name": s.name, "source": s.source,
                    "encoding": s.encoding, "header_row_index": s.header_row_index,
                    "count": len(s.rows), "warnings": list(s.warnings),
                    "declared": {
                        "total_count": s.declared.total_count,
                        "by_direction": {k: [v[0], round(v[1], 2)]
                                         for k, v in s.declared.by_direction.items()},
                        "period_start": s.declared.period_start,
                        "period_end": s.declared.period_end,
                    },
                }
                for s in self.sources
            ],
            "summary": {
                "total": len(self.txns),
                "expense": {"count": len(self.by_direction(DIR_EXPENSE)),
                            "sum": round(sum(t.amount for t in self.by_direction(DIR_EXPENSE)), 2)},
                "income": {"count": len(self.by_direction(DIR_INCOME)),
                           "sum": round(sum(t.amount for t in self.by_direction(DIR_INCOME)), 2)},
                "neutral": {"count": len(self.by_direction(DIR_NEUTRAL)),
                            "sum": round(sum(t.amount for t in self.by_direction(DIR_NEUTRAL)), 2)},
                "category_totals": self.category_totals(),
                "periods": self.period_totals(freq),
            },
            "audit": self.audit.to_dict(),
        }


# --------------------------------------------------------------------------
# 导出请求/结果
# --------------------------------------------------------------------------
@dataclass
class ExportResult:
    path: str
    filename: str
    fmt: str
    layout: str
    sheets: list[str] = field(default_factory=list)
    row_count: int = 0
    total_expense: float = 0.0
    total_income: float = 0.0
    size_bytes: int = 0
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()


def sort_txns(txns: Iterable[Txn]) -> list[Txn]:
    """统一排序：时间倒序（与源文件导出一致），同时间按 txn_id 稳定排序。"""
    return sorted(txns, key=lambda t: (t.time, t.txn_id), reverse=True)
