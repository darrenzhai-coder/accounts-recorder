# -*- coding: utf-8 -*-
"""data-plane 验收测试（A1 / A2 / A3）。

覆盖：真实源文件统计锚点、GBK 解码、表头特征定位（**不依赖固定行号**）、
时间/方向归一、脱敏值原样保留、解析失败容错。

运行：cd D:\\Desktop\\AIWorkArea\\jizhang && python -m pytest tests/test_loaders.py -q
"""
from __future__ import annotations

import csv
import glob
import io
import os
import sys
from datetime import datetime

import openpyxl
import pytest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from ledger import loaders, model, normalize  # noqa: E402

SOURCE_DIR = os.path.join(BASE, "26.9")


def _sources() -> dict[str, str]:
    found: dict[str, str] = {}
    for path in glob.glob(os.path.join(SOURCE_DIR, "*")):
        if not os.path.isfile(path):
            continue
        if path.lower().endswith(".xlsx"):
            found["微信"] = path
        elif path.lower().endswith(".csv"):
            found["支付宝"] = path
    if len(found) < 2:
        pytest.skip(f"未找到两个源文件：{SOURCE_DIR}")
    return found


@pytest.fixture(scope="module")
def wechat():
    return loaders.load(_sources()["微信"])


@pytest.fixture(scope="module")
def alipay():
    return loaders.load(_sources()["支付宝"])


# --------------------------------------------------------------------------
# A1 / A2：真实源文件的统计锚点
# --------------------------------------------------------------------------
def test_a1_wechat_counts_and_sums(wechat):
    assert wechat.source == model.SOURCE_WECHAT
    assert len(wechat.rows) == 59

    by_dir: dict[str, list[model.Txn]] = {}
    for txn in wechat.rows:
        by_dir.setdefault(txn.direction, []).append(txn)

    assert len(by_dir[model.DIR_EXPENSE]) == 42
    assert sum(t.amount for t in by_dir[model.DIR_EXPENSE]) == pytest.approx(506.55, abs=0.01)
    assert len(by_dir[model.DIR_INCOME]) == 14
    assert sum(t.amount for t in by_dir[model.DIR_INCOME]) == pytest.approx(150.35, abs=0.01)
    assert len(by_dir[model.DIR_NEUTRAL]) == 3
    assert sum(t.amount for t in by_dir[model.DIR_NEUTRAL]) == pytest.approx(10.16, abs=0.01)


def test_a1_wechat_declared_stats_are_parsed(wechat):
    declared = wechat.declared
    assert declared.total_count == 59
    assert declared.by_direction[model.DIR_EXPENSE] == (42, 506.55)
    assert declared.by_direction[model.DIR_INCOME] == (14, 150.35)
    assert declared.by_direction[model.DIR_NEUTRAL] == (3, 10.16)
    assert declared.period_start.startswith("2026-09-01")
    assert declared.period_end.startswith("2026-09-30")
    # 说明行 + 表头 + 59 行数据 = 77 行，表头必须在第 18 行
    assert wechat.header_row_index == 18


def test_a2_alipay_counts_and_gross_sums(alipay):
    """逐行毛额：支出 6859.02（自述 6720.66 是扣退款后的净额，见契约 §0.1）。"""
    assert alipay.source == model.SOURCE_ALIPAY
    assert alipay.encoding.startswith("gb")
    assert len(alipay.rows) == 189

    by_dir: dict[str, list[model.Txn]] = {}
    for txn in alipay.rows:
        by_dir.setdefault(txn.direction, []).append(txn)

    assert len(by_dir[model.DIR_EXPENSE]) == 123
    assert sum(t.amount for t in by_dir[model.DIR_EXPENSE]) == pytest.approx(6859.02, abs=0.01)
    assert len(by_dir[model.DIR_INCOME]) == 17
    assert sum(t.amount for t in by_dir[model.DIR_INCOME]) == pytest.approx(2456.62, abs=0.01)
    assert len(by_dir[model.DIR_NEUTRAL]) == 49
    assert sum(t.amount for t in by_dir[model.DIR_NEUTRAL]) == pytest.approx(16372.66, abs=0.01)


def test_a2_alipay_declared_is_net_and_differs_by_refunds(alipay):
    declared = alipay.declared
    assert declared.total_count == 189
    assert declared.by_direction[model.DIR_EXPENSE] == (123, 6720.66)
    assert declared.by_direction[model.DIR_INCOME] == (17, 2456.62)
    assert declared.by_direction[model.DIR_NEUTRAL] == (49, 16372.66)
    assert alipay.header_row_index == 24

    parsed_expense = sum(t.amount for t in alipay.rows
                         if t.direction == model.DIR_EXPENSE)
    refunds = [t for t in alipay.rows if "退款" in (t.status or "")]
    assert len(refunds) == 5
    assert sum(t.amount for t in refunds) == pytest.approx(138.36, abs=0.01)
    assert all(t.direction == model.DIR_NEUTRAL for t in refunds), \
        "退款行方向是不计收支，不在支出里"
    assert parsed_expense - declared.by_direction[model.DIR_EXPENSE][1] == pytest.approx(138.36,
                                                                                        abs=0.01)


def test_alipay_empty_columns_stay_empty(alipay):
    """支付宝的交易订单号/商家订单号/备注三列全为空，不得被填成 '/' 或 '-'. """
    assert all(t.order_no == "" for t in alipay.rows)
    assert all(t.merchant_no == "" for t in alipay.rows)
    assert all(t.note == "" for t in alipay.rows)


# --------------------------------------------------------------------------
# A3：脱敏值原样保留
# --------------------------------------------------------------------------
def test_a3_masked_values_survive_round_trip(wechat, alipay):
    """脱敏串必须逐字保留（不还原、不清理、不替换）。"""
    wechat_products = {t.product for t in wechat.rows}
    masked_product = [p for p in wechat_products if "139******46" in p]
    assert masked_product, f"微信源应含 139******46 脱敏串，实际样本：{list(wechat_products)[:5]}"

    masked_accounts = [t.counterparty for t in alipay.rows if t.counterparty.startswith("5")]
    assert any(model.masked_value(a) for a in masked_accounts)
    for txn in alipay.rows:
        if "*" in txn.counterparty:
            assert txn.counterparty.count("*") >= 3
            # 「不得被还原」必须真的可判定：脱敏值要与原始行里的值逐字一致。
            # （原先这里是 `assert ... or True`，恒真，等于没验。）
            assert txn.counterparty in {str(v) for v in txn.raw.values()}, \
                f"脱敏值被改写或还原：{txn.counterparty!r}"
    # 至少有一条完整保留的脱敏账号
    assert any("***" in t.counterparty for t in alipay.rows)


def test_a3_masked_value_on_a_synthetic_file(tmp_path):
    """行级往返：写一个含 **寒 / 183******27 的 csv，读回来必须一字不差。"""
    path = tmp_path / "masked.csv"
    rows = [
        ["交易时间", "交易分类", "对方账号", "收/支", "金额", "收/付款方式", "交易状态",
         "交易订单号", "商家订单号", "备注"],
        ["2026/9/30 16:14", "医疗健康", "183******27", "支出", "12.5", "余额", "交易成功", "", "", ""],
        ["2026/9/30 17:14", "转账红包", "**寒", "支出", "8", "余额", "交易成功", "", "", ""],
    ]
    _write_csv(path, rows)
    parsed = loaders.load(str(path))
    assert parsed.source == model.SOURCE_ALIPAY
    found = {t.counterparty for t in parsed.rows}
    assert found == {"183******27", "**寒"}


# --------------------------------------------------------------------------
# 表头定位必须靠特征，不靠固定行号
# --------------------------------------------------------------------------
def test_wechat_header_found_with_different_preamble_length(tmp_path):
    """把说明行砍到 3 行（原为 17 行），表头仍必须被正确定位。"""
    src = _sources()["微信"]
    wb = openpyxl.load_workbook(src, data_only=True)
    ws = wb.active
    rows = [list(r) for r in ws.iter_rows(values_only=True)]
    header_idx = next(i for i, r in enumerate(rows) if r and r[0] == "交易时间")
    new_rows = rows[header_idx - 3: header_idx] + rows[header_idx: header_idx + 6]

    out = tmp_path / "short_preamble.xlsx"
    new_wb = openpyxl.Workbook()
    new_ws = new_wb.active
    for row in new_rows:
        new_ws.append(row)
    new_wb.save(str(out))

    parsed = loaders.load(str(out))
    assert parsed.source == model.SOURCE_WECHAT
    assert parsed.header_row_index == 4          # 3 行说明 + 表头在第 4 行
    assert len(parsed.rows) == 5
    assert parsed.rows[0].direction == model.DIR_EXPENSE


def test_alipay_header_found_with_different_preamble_length(tmp_path):
    rows = [
        ["导出信息：", "", "", "", "", "", "", "", "", ""],
        ["", "", "", "", "", "", "", "", "", ""],
        ["共2笔记录", "", "", "", "", "", "", "", "", ""],
        ["交易时间", "交易分类", "对方账号", "收/支", "金额", "收/付款方式", "交易状态",
         "交易订单号", "商家订单号", "备注"],
        ["2026/9/30 21:47", "日用百货", "583***@qq.com", "支出", "6", "余额", "交易成功", "", "", ""],
        ["2026/9/30 20:47", "收入", "132******26", "收入", "2200", "", "交易成功", "", "", ""],
    ]
    path = tmp_path / "short.csv"
    _write_csv(path, rows, encoding="gbk")
    parsed = loaders.load(str(path))
    assert parsed.source == model.SOURCE_ALIPAY
    assert parsed.header_row_index == 4
    assert len(parsed.rows) == 2
    assert parsed.declared.total_count == 2


def test_detect_source_uses_content_not_only_filename(tmp_path):
    """文件名毫无线索时，仍要靠表头内容判断来源。"""
    rows = [
        ["交易时间", "交易分类", "对方账号", "收/支", "金额", "收/付款方式", "交易状态",
         "交易订单号", "商家订单号", "备注"],
        ["2026/9/30 21:47", "日用百货", "583***@qq.com", "支出", "6", "余额", "交易成功", "", "", ""],
    ]
    path = tmp_path / "unknown_export.csv"
    _write_csv(path, rows, encoding="gbk")
    assert loaders.detect_source(str(path)) == model.SOURCE_ALIPAY

    wb_rows = [
        ["交易时间", "交易类型", "交易对方", "商品", "收/支", "金额(元)", "支付方式",
         "当前状态", "交易单号", "商户单号", "备注"],
        ["2026-09-30 16:28:57", "商户消费", "吾悦广场", "停车", "支出", "5", "零钱",
         "支付成功", "", "", "/"],
    ]
    out = tmp_path / "unknown_export.xlsx"
    new_wb = openpyxl.Workbook()
    new_ws = new_wb.active
    for row in wb_rows:
        new_ws.append(row)
    new_wb.save(str(out))
    assert loaders.detect_source(str(out)) == model.SOURCE_WECHAT


# --------------------------------------------------------------------------
# 归一化
# --------------------------------------------------------------------------
def test_normalize_time_accepts_both_formats():
    assert normalize.normalize_time("2026/9/30 21:47", model.SOURCE_ALIPAY) == \
        datetime(2026, 9, 30, 21, 47)
    assert normalize.normalize_time("2026-09-30 16:28:57", model.SOURCE_WECHAT) == \
        datetime(2026, 9, 30, 16, 28, 57)
    assert normalize.normalize_time(datetime(2026, 9, 30, 1, 2, 3),
                                    model.SOURCE_ALIPAY) == datetime(2026, 9, 30, 1, 2, 3)


def test_normalize_amount_strips_currency_and_separators():
    assert normalize.normalize_amount("¥1,234.56") == pytest.approx(1234.56)
    assert normalize.normalize_amount(" 12.5 元 ") == pytest.approx(12.5)
    assert normalize.normalize_amount("-30") == pytest.approx(30.0)     # 取绝对值
    assert normalize.normalize_amount("") == pytest.approx(0.0)
    assert normalize.normalize_amount("abc") == pytest.approx(0.0)      # 不抛异常


def test_normalize_direction_maps_slash_to_neutral():
    assert normalize.normalize_direction("/", model.SOURCE_WECHAT) == model.DIR_NEUTRAL
    assert normalize.normalize_direction("", model.SOURCE_WECHAT) == model.DIR_NEUTRAL
    assert normalize.normalize_direction("支出", model.SOURCE_WECHAT) == model.DIR_EXPENSE
    assert normalize.normalize_direction("收入", model.SOURCE_ALIPAY) == model.DIR_INCOME
    assert normalize.normalize_direction("不计收支", model.SOURCE_ALIPAY) == model.DIR_NEUTRAL
    assert normalize.normalize_direction("莫名其妙的取值",
                                         model.SOURCE_ALIPAY) == model.DIR_NEUTRAL


def test_wechat_slash_direction_rows_become_neutral(wechat):
    neutral = [t for t in wechat.rows if t.direction == model.DIR_NEUTRAL]
    assert len(neutral) == 3
    assert all(t.amount > 0 for t in neutral)


def test_row_to_txn_maps_alipay_columns_to_unified_schema(tmp_path):
    rows = [
        ["交易时间", "交易分类", "对方账号", "收/支", "金额", "收/付款方式", "交易状态",
         "交易订单号", "商家订单号", "备注"],
        ["2026/9/30 16:14", "医疗健康", "183******27", "支出", "3750", "工商银行储蓄卡(2259)",
         "交易成功", "2026093016100001", "M20260930001", "某备注"],
    ]
    path = tmp_path / "ali.csv"
    _write_csv(path, rows, encoding="gbk")
    parsed = loaders.load(str(path))
    txn = parsed.rows[0]
    # 10 列 → 统一 11 列：支付宝无「商品」列，必须留空而不是移位
    assert txn.trade_type == "医疗健康"        # 交易分类 → 交易类型
    assert txn.counterparty == "183******27"   # 对方账号 → 交易对方
    assert txn.product == ""                   # 无对应列
    assert txn.pay_method == "工商银行储蓄卡(2259)"
    assert txn.status == "交易成功"
    assert txn.order_no == "2026093016100001"
    assert txn.merchant_no == "M20260930001"
    assert txn.note == "某备注"
    assert txn.amount == pytest.approx(3750.0)
    assert len(txn.to_row()) == len(model.UNIFIED_COLUMNS)


# --------------------------------------------------------------------------
# 容错：任何解析问题都不得抛出未捕获异常
# --------------------------------------------------------------------------
def test_garbage_csv_yields_warnings_not_exception(tmp_path):
    path = tmp_path / "garbage.csv"
    _write_csv(path, [["这是一份完全不像账单的文件"], ["随便写点什么", "第二列"]],
               encoding="utf-8")
    parsed = loaders.load(str(path))            # 不得抛异常
    assert isinstance(parsed, model.SourceFile)
    assert parsed.rows == []
    assert parsed.warnings, "无法解析时必须留下可读告警"


def test_corrupt_amount_row_is_kept_with_warning(tmp_path):
    """坏金额行不得静默变成 0.00：行要保留（保真），但必须有可读告警。

    静默记 0.00 会让账目「少了钱」而不自知；保留 + 告警 + 对账报差异才是安全的设计。
    """
    rows = [
        ["交易时间", "交易分类", "对方账号", "收/支", "金额", "收/付款方式", "交易状态",
         "交易订单号", "商家订单号", "备注"],
        ["2026/9/30 16:14", "医疗健康", "183******27", "支出", "12.5", "余额", "交易成功", "", "", ""],
        ["2026/9/30 17:14", "医疗健康", "183******27", "支出", "不是数字", "余额", "交易成功", "", "", ""],
    ]
    path = tmp_path / "bad_amount.csv"
    _write_csv(path, rows, encoding="gbk")
    parsed = loaders.load(str(path))

    assert len(parsed.rows) == 2, "坏金额行不应把整份文件带崩，也不该被悄悄丢弃"
    bad = [t for t in parsed.rows if t.amount == 0.0]
    assert len(bad) == 1
    assert any("金额" in w and "不是数字" in w for w in parsed.warnings), parsed.warnings
    # 原始值仍可在 txn.raw 里追溯
    assert any("不是数字" in str(v) for v in bad[0].raw.values())


def test_nonexistent_file_does_not_raise():
    parsed = loaders.load(os.path.join(SOURCE_DIR, "不存在.xlsx"))
    assert parsed.rows == []
    assert parsed.warnings


def test_load_many_returns_entry_per_path_and_never_raises(tmp_path):
    """契约：load_many 对每个输入都返回一个 SourceFile（解析失败的带 warnings、0 行），
    而不是静默丢弃——调用方需要知道「这个文件存在但读不了」。"""
    paths = list(_sources().values())
    bad = tmp_path / "garbage.csv"
    _write_csv(bad, [["没有表头"]], encoding="utf-8")
    parsed = loaders.load_many(paths + [str(bad)])

    assert len(parsed) == 3
    good = [p for p in parsed if p.rows]
    assert len(good) == 2
    assert sum(len(p.rows) for p in good) == 248
    broken = [p for p in parsed if not p.rows]
    assert len(broken) == 1
    assert broken[0].warnings, "读不了的文件必须留下可读告警"


def test_parse_declared_handles_both_text_layouts():
    wechat_lines = [
        "共59笔记录",
        "收入：14笔 150.35元",
        "支出：42笔 506.55元",
        "中性交易：3笔 10.16元",
        "起始时间：[2026-09-01 00:00:00] 终止时间：[2026-09-30 23:59:59]",
    ]
    declared = loaders.parse_declared(wechat_lines, model.SOURCE_WECHAT)
    assert declared.total_count == 59
    assert declared.by_direction[model.DIR_EXPENSE] == (42, 506.55)
    assert declared.by_direction[model.DIR_NEUTRAL] == (3, 10.16)

    alipay_lines = [
        "共189笔记录",
        "收入：17笔 2456.62元",
        "支出：123笔 6720.66元",
        "不计收支：49笔 16372.66元",
    ]
    declared = loaders.parse_declared(alipay_lines, model.SOURCE_ALIPAY)
    assert declared.total_count == 189
    assert declared.by_direction[model.DIR_NEUTRAL] == (49, 16372.66)


def test_import_has_no_side_effects_and_respects_import_policy():
    """loaders/normalize 只允许依赖标准库 + openpyxl + ledger.model。"""
    for name in ("loaders.py", "normalize.py"):
        source = open(os.path.join(BASE, "ledger", name), encoding="utf-8").read()
        for banned in ("import requests", "import urllib.request", "import socket",
                       "http.client", "import ledger.decide", "import ledger.audit",
                       "from .decide", "from .audit", "from .report"):
            assert banned not in source, f"{name} 不应出现 {banned}"


# --------------------------------------------------------------------------
def _write_csv(path, rows, encoding: str = "utf-8") -> None:
    with open(path, "w", encoding=encoding, newline="") as handle:
        csv.writer(handle).writerows(rows)
