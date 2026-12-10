# -*- coding: utf-8 -*-
"""report-io 模块验收测试：A4 成品回放 / A6 三粒度 / A7 起始日期 / A8 回读 + Store 往返。

跑法：cd D:\\Desktop\\AIWorkArea\\jizhang; python -m pytest tests/test_report.py -q

真实性说明：
  * A4 直接读成品 `2025-9账单/zfk九月份记账账单.xlsx`，107 行为一个 sheet 一个 sheet 抠出来的，
    并**刻意不去重**——成品的重复交易（2025-09-11 14:17:51 拼多多 ¥8.00）在 学杂费 与 购物
    各出现一次，总和 2674.84 正是含重复的复刻证据；去重由 audit 负责，不在输出层做。
  * 若成品文件缺失，A4 会 fail（不是 skip）：它是硬断言。
"""
from __future__ import annotations

import csv
import glob
import os
import zipfile
from datetime import datetime, timedelta

import openpyxl
import pytest

from ledger import model, report, settings as settings_mod, store as store_mod

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEMPLATE_DIR = os.path.join(ROOT, "2025-9账单")

CATEGORIES = (
    "学杂费",
    "购物",
    "生活支出（含吃饭喝水洗衣服出行）",
)
EXPECTED_CATEGORY_TOTALS = {
    "学杂费": 1267.62,
    "购物": 421.45,
    "生活支出（含吃饭喝水洗衣服出行）": 985.77,
}
EXPECTED_GRAND_TOTAL = 2674.84
EXPECTED_TXN_COUNT = 167
EXPECTED_DAYS = 19
DUPLICATE_TIME = datetime(2025, 9, 11, 14, 17, 51)
DUPLICATE_PRODUCT = "商户单号XP1225091114200981993158008028"


# --------------------------------------------------------------------------
# 成品回放：读模板 → model.Txn
# --------------------------------------------------------------------------
def find_template() -> str:
    matches = sorted(glob.glob(os.path.join(TEMPLATE_DIR, "*.xlsx")))
    assert matches, f"没找到成品模板：{TEMPLATE_DIR}\\*.xlsx"
    return matches[0]


def _parse_amount(value) -> float:
    """成品金额单元格是文本（契约 §0），需要转 float。"""
    if value is None:
        raise AssertionError("金额单元格为空")
    text = str(value).replace("¥", "").replace(",", "").strip()
    return abs(float(text))


def _parse_time(value) -> datetime:
    if isinstance(value, datetime):
        return value
    return datetime.strptime(str(value).strip(), "%Y-%m-%d %H:%M:%S")


def _clean(value) -> str:
    """成品里的 '/'、'None'、空 都按契约归一为空串。"""
    if value is None:
        return ""
    text = str(value).strip()
    return "" if text in ("/", "-", "无", "None") else text


def replay_template_data_rows(path: str):
    """把三个分类 sheet 的「第 2 行 到 总和 行之前」抽成 model.Txn 列表。"""
    wb = openpyxl.load_workbook(path, data_only=True)
    assert set(wb.sheetnames) == {"大纲", *CATEGORIES}, f"成品 sheet 变了: {wb.sheetnames}"

    txns: list[model.Txn] = []
    ordinal = 0
    for category in CATEGORIES:
        ws = wb[category]
        for row in range(2, ws.max_row + 1):
            values = [ws.cell(row=row, column=c).value for c in range(1, 12)]
            if values[0] is None:
                continue
            if any(str(v).strip().startswith("总和") for v in values if v is not None):
                break  # 进入总和块，数据行结束
            when = _parse_time(values[0])
            amount = _parse_amount(values[5])
            counterparty = _clean(values[2])
            product = _clean(values[3])
            ordinal += 1
            txns.append(model.Txn(
                txn_id=model.make_txn_id("微信", when, amount, counterparty, product, ordinal),
                source="微信",
                time=when,
                direction=model.DIR_EXPENSE,
                amount=amount,
                trade_type=_clean(values[1]),
                counterparty=counterparty,
                product=product,
                pay_method=_clean(values[6]),
                status=_clean(values[7]),
                order_no=_clean(values[8]),
                merchant_no=_clean(values[9]),
                note=_clean(values[10]),
                raw_index=ordinal,
                category=category,
                confidence=0.9,
                reason=f"成品回放·{category}",
                flags=[],
            ))
    return txns


def build_template_run(path: str) -> model.RunResult:
    txns = replay_template_data_rows(path)
    return model.RunResult(
        run_id="a4replay",
        created_at="2025-09-30 00:00:00",
        sources=[],
        txns=txns,
        audit=model.AuditReport(
            findings=[model.AuditFinding(
                level=model.LEVEL_WARN, code=model.CODE_DUPLICATE,
                message="成品模板存在重复交易（2025-09-11 14:17:51 拼多多 ¥8.00）",
                txn_ids=[], detail={"total": EXPECTED_GRAND_TOTAL})],
            reconcile=[model.ReconcileItem(
                source="微信", path=path, direction=model.DIR_EXPENSE,
                declared_count=EXPECTED_TXN_COUNT, parsed_count=EXPECTED_TXN_COUNT,
                declared_sum=EXPECTED_GRAND_TOTAL, parsed_sum=EXPECTED_GRAND_TOTAL,
                ok=True)],
            ok=True,
        ),
        taxonomy=list(model.DEFAULT_TAXONOMY),
        options=model.RunOptions(freq=model.FREQ_MONTH),
    )


@pytest.fixture()
def template_path() -> str:
    return find_template()


@pytest.fixture()
def a4_run(template_path: str) -> model.RunResult:
    return build_template_run(template_path)


def _read_xlsx_tables(path: str) -> dict[str, list[list]]:
    wb = openpyxl.load_workbook(path, data_only=True)
    return {
        name: [[c for c in row] for row in ws.iter_rows(values_only=True)]
        for name, ws in ((n, wb[n]) for n in wb.sheetnames)
    }


def _outline_amounts(rows: list[list]) -> dict[str, float]:
    out: dict[str, float] = {}
    for row in rows:
        if not row or len(row) < 3:
            continue
        label, amount = row[1], row[2]
        if label in (None, "", "项目类型", report.OUTLINE_TOTAL_LABEL):
            continue
        if amount is None:
            continue
        out[str(label)] = round(float(amount), 2)
    return out


def _outline_total(rows: list[list]) -> float:
    for row in rows:
        if row and row[0] == report.OUTLINE_TOTAL_LABEL:
            return round(float(row[2]), 2)
    raise AssertionError("大纲里没有找到总和行")


def _sheet_data_amounts(rows: list[list]) -> tuple[int, float]:
    """分类 sheet：11 列表头之后的数据行 → (笔数, 金额合计)。"""
    count = 0
    total = 0.0
    for row in rows[1:]:
        if row and row[0] not in (None, ""):
            if str(row[0]).strip() == report.SHEET_TOTAL_LABEL:
                break
            count += 1
            total += float(row[5])
    return count, round(total, 2)


def _sheet_total_value(rows: list[list]) -> float:
    for row in rows:
        if row and str(row[0]).strip() == report.SHEET_TOTAL_LABEL:
            return round(float(row[5]), 2)
    raise AssertionError("分类 sheet 里没有找到总和行")


# --------------------------------------------------------------------------
# A4 成品回放
# --------------------------------------------------------------------------
def test_a4_replay_totals_match_finished_workbook(a4_run, tmp_path):
    """A4：分类合计 1267.62 / 421.45 / 985.77，总和 2674.84（含成品自身重复，刻意不去重）。"""
    out = tmp_path / "a4.xlsx"
    sheets = report.write_xlsx(a4_run, a4_run.options, str(out))
    assert os.path.isfile(str(out)) and os.path.getsize(str(out)) > 0

    tables = _read_xlsx_tables(str(out))
    assert report.SHEET_OUTLINE in sheets
    amounts = _outline_amounts(tables[report.SHEET_OUTLINE])

    for category, expected in EXPECTED_CATEGORY_TOTALS.items():
        assert amounts[category] == pytest.approx(expected, abs=0.005), (
            f"{category} 合计应为 {expected}，实际 {amounts[category]}")

    grand = _outline_total(tables[report.SHEET_OUTLINE])
    assert grand == pytest.approx(EXPECTED_GRAND_TOTAL, abs=0.005), f"总和应为 {EXPECTED_GRAND_TOTAL}，实际 {grand}"
    # 总和 = 三个分类合计之和（含那一笔重复的 8.00）
    assert round(sum(amounts.values()), 2) == pytest.approx(EXPECTED_GRAND_TOTAL, abs=0.005)

    # 重复交易确实是重复的：成品的 8.00 被数了两次
    dup_rows = [t for t in a4_run.txns
                if t.time == DUPLICATE_TIME and t.product == DUPLICATE_PRODUCT]
    assert len(dup_rows) == 2, "成品重复交易应当被保留两条（不去重）"
    assert {t.category for t in dup_rows} == {"学杂费", "购物"}
    assert round(sum(t.amount for t in a4_run.txns), 2) == pytest.approx(
        EXPECTED_GRAND_TOTAL, abs=0.005)


def test_a4_sheet_names_and_headers_match_finished_workbook(a4_run, template_path, tmp_path):
    """A4：sheet 名集合与 11 列表头与成品一致。"""
    out = tmp_path / "a4_headers.xlsx"
    sheets = report.write_xlsx(a4_run, a4_run.options, str(out))

    expected_sheets = {report.SHEET_OUTLINE, *CATEGORIES, "其他",
                       report.SHEET_DETAIL, report.SHEET_AUDIT}
    assert set(sheets) == expected_sheets, f"sheet 集合不符：{sorted(sheets)}"
    # 按用户要求：不再输出「汇总」sheet
    assert report.SHEET_SUMMARY not in set(sheets), "「汇总」sheet 已被要求移除"
    assert set(sheets) - {report.SHEET_OUTLINE} >= set(CATEGORIES)

    src_wb = openpyxl.load_workbook(template_path, data_only=True)
    out_wb = openpyxl.load_workbook(str(out), data_only=True)
    assert set(src_wb.sheetnames) <= set(out_wb.sheetnames)

    for category in CATEGORIES:
        src_header = [src_wb[category].cell(row=1, column=c).value for c in range(1, 12)]
        out_header = [out_wb[category].cell(row=1, column=c).value for c in range(1, 12)]
        assert out_header == list(model.UNIFIED_COLUMNS), f"{category} 表头不是统一 11 列"
        assert out_header == src_header, f"{category} 表头与成品不一致"

    assert [out_wb["明细"].cell(row=1, column=c).value
            for c in range(1, len(model.EXTENDED_COLUMNS) + 1)] == list(model.EXTENDED_COLUMNS)


def test_a4_category_rows_and_detail_rows_are_complete_and_sorted(a4_run, tmp_path):
    """A4 附加：分类 sheet 行数/小计自洽，明细 167 行与总和一致，且都按时间倒序。"""
    out = tmp_path / "a4_rows.xlsx"
    report.write_xlsx(a4_run, a4_run.options, str(out))
    tables = _read_xlsx_tables(str(out))

    for category, expected in EXPECTED_CATEGORY_TOTALS.items():
        rows = tables[category]
        count, total = _sheet_data_amounts(rows)
        assert count > 0, f"{category} 没有数据行"
        assert _sheet_total_value(rows) == pytest.approx(expected, abs=0.005)
        assert _sheet_total_value(rows) == pytest.approx(total, abs=0.005)
        times = [str(r[0]) for r in rows[1:] if r and r[0] and str(r[0]).strip() != "总和"]
        assert times == sorted(times, reverse=True), f"{category} 未按时间倒序"

    detail = tables[report.SHEET_DETAIL]
    detail_rows = [r for r in detail[1:] if r and r[0] not in (None, "")]
    assert len(detail_rows) == EXPECTED_TXN_COUNT, f"明细应有 {EXPECTED_TXN_COUNT} 行"
    assert round(sum(float(r[5]) for r in detail_rows), 2) == pytest.approx(
        EXPECTED_GRAND_TOTAL, abs=0.005)
    detail_times = [str(r[0]) for r in detail_rows]
    assert detail_times == sorted(detail_times, reverse=True), "明细未按时间倒序"


def test_a4_no_summary_sheet_and_audit_is_populated(a4_run, tmp_path):
    """按用户要求「汇总」sheet 不再输出；期间信息改由「明细」的「期间」列承载。

    同时保留对审核 sheet 的原有断言（对账 + 发现）。
    """
    out = tmp_path / "a4_no_summary.xlsx"
    report.write_xlsx(a4_run, a4_run.options, str(out))
    tables = _read_xlsx_tables(str(out))

    assert report.SHEET_SUMMARY not in tables, "「汇总」sheet 已被要求移除，不应再出现"

    # 期间聚合能力仍在：明细的「期间」列必须给出正确的期间键（这是文件级的证据）
    detail = tables[report.SHEET_DETAIL]
    header = [str(c) for c in detail[0]]
    period_col = header.index("期间")
    keys = sorted({str(r[period_col]) for r in detail[1:] if r and r[0]})
    expected_keys = sorted({b["period"] for b in a4_run.period_totals(a4_run.options.freq)})
    assert keys == expected_keys, f"明细期间列 {keys} != period_totals {expected_keys}"
    assert keys == ["2025-09"], f"成品数据只跨 2025-09，实际 {keys}"

    audit = tables[report.SHEET_AUDIT]
    flat = [str(c) for row in audit for c in row if c not in (None, "")]
    assert model.CODE_DUPLICATE in flat, "审核 sheet 应列出重复交易发现"
    assert model.DIR_EXPENSE in flat, "审核 sheet 应含对账行"


# --------------------------------------------------------------------------
# 合成数据（A6 / A7 / A8 用）
# --------------------------------------------------------------------------
def synthetic_run() -> model.RunResult:
    """2026-09-10 ~ 2026-09-20，恰好 11 个不同日期 / 1 个月 / 1 年，含收入与不计收支。"""
    txns: list[model.Txn] = []
    plan = [
        ("2026-09-10 09:00:00", 10.00, "学杂费", model.DIR_EXPENSE),
        ("2026-09-10 12:30:00", 20.50, "生活支出（含吃饭喝水洗衣服出行）", model.DIR_EXPENSE),
        ("2026-09-11 10:00:00", 0.10, "学杂费", model.DIR_EXPENSE),
        ("2026-09-12 08:15:00", 30.25, "购物", model.DIR_EXPENSE),
        ("2026-09-13 16:00:00", 0.20, "购物", model.DIR_EXPENSE),
        ("2026-09-14 12:00:00", 0.30, "生活支出（含吃饭喝水洗衣服出行）", model.DIR_EXPENSE),
        ("2026-09-15 00:00:00", 40.00, "学杂费", model.DIR_EXPENSE),
        ("2026-09-15 23:59:59", 5.55, "生活支出（含吃饭喝水洗衣服出行）", model.DIR_EXPENSE),
        ("2026-09-16 19:30:00", 1.00, "购物", model.DIR_EXPENSE),
        ("2026-09-17 20:30:00", 2.00, "学杂费", model.DIR_EXPENSE),
        ("2026-09-18 19:00:00", 7.70, "购物", model.DIR_EXPENSE),
        ("2026-09-19 21:00:00", 3.00, "生活支出（含吃饭喝水洗衣服出行）", model.DIR_EXPENSE),
        ("2026-09-20 10:00:00", 100.00, "学杂费", model.DIR_INCOME),
        ("2026-09-20 11:00:00", 3.30, "购物", model.DIR_NEUTRAL),
    ]
    for idx, (when, amount, category, direction) in enumerate(plan, start=1):
        when_dt = datetime.strptime(when, "%Y-%m-%d %H:%M:%S")
        source = "微信" if idx % 2 else "支付宝"
        txns.append(model.Txn(
            txn_id=model.make_txn_id(source, when_dt, amount, f"对方{idx}", f"商品{idx}", idx),
            source=source,
            time=when_dt,
            direction=direction,
            amount=amount,
            trade_type="商户消费",
            counterparty=f"对方{idx}",
            product=f"商品{idx}",
            pay_method="微信零钱",
            status="支付成功",
            note="",
            raw_index=idx,
            category=category,
            confidence=0.8,
            reason="合成数据",
            flags=[model.FLAG_NEUTRAL] if direction == model.DIR_NEUTRAL else [],
        ))
    return model.RunResult(
        run_id="synth",
        created_at="2026-10-01 00:00:00",
        txns=txns,
        audit=model.AuditReport(ok=True),
        taxonomy=list(model.DEFAULT_TAXONOMY),
        options=model.RunOptions(freq=model.FREQ_MONTH),
    )


# 支出合计（不含收入/不计收支）：10.00+20.50+0.10+30.25+0.20+0.30+40.00+5.55+1.00+2.00+7.70+3.00
EXPENSE_2026 = 120.60
INCOME_2026 = 100.00
SYNTH_DAYS = 11
# start='2026-09-15' 之后：40.00 + 5.55 + 1.00 + 2.00 + 7.70 + 3.00
AFTER_0915_EXPENSE = 59.25


def _csv_rows(path: str) -> list[list[str]]:
    with open(path, "r", encoding="utf-8-sig", newline="") as handle:
        return [row for row in csv.reader(handle)]


# --------------------------------------------------------------------------
# A6 三粒度
# --------------------------------------------------------------------------
def test_a6_three_frequencies_have_equal_expense_and_expected_period_counts(tmp_path):
    run = synthetic_run()
    totals: dict[str, float] = {}
    periods: dict[str, int] = {}

    for freq in model.FREQS:
        options = model.RunOptions(freq=freq)
        options.fmt = model.FMT_CSV
        options.layout = model.LAYOUT_LONG
        result = report.build(run, options, str(tmp_path))
        assert result.fmt == model.FMT_CSV
        assert result.layout == model.LAYOUT_LONG
        assert result.row_count == len(run.txns)
        totals[freq] = result.total_expense
        assert result.total_expense == pytest.approx(EXPENSE_2026, abs=0.005)
        assert result.total_income == pytest.approx(INCOME_2026, abs=0.005)

        rows = _csv_rows(result.path)
        assert rows[0] == list(model.EXTENDED_COLUMNS)
        # 长表 csv 的「期间」列 = 第 15 列，按 freq 取唯一值个数
        seen = {r[14] for r in rows[1:] if r and r[0]}
        periods[freq] = len(seen)
        assert len(rows) - 1 == len(run.txns)

    assert totals["day"] == totals["month"] == totals["year"] == pytest.approx(
        EXPENSE_2026, abs=0.005)
    assert periods[model.FREQ_DAY] == SYNTH_DAYS, f"应有 {SYNTH_DAYS} 个不同日期，实际 {periods}"
    assert periods[model.FREQ_MONTH] == 1, f"应有 1 个月份，实际 {periods}"
    assert periods[model.FREQ_YEAR] == 1, f"应有 1 个年份，实际 {periods}"


def test_a6_detail_period_column_matches_frequency(tmp_path):
    """A6 在 xlsx 上的证据：明细「期间」列按所选粒度给出正确的期间键。

    「汇总」sheet 已按用户要求移除，因此期间数不再从 sheet 读，而是从
    「明细」的「期间」列（文件级证据）与 `RunResult.period_totals` 双向核对。
    """
    run = synthetic_run()
    expected = {model.FREQ_DAY: SYNTH_DAYS, model.FREQ_MONTH: 1, model.FREQ_YEAR: 1}
    for freq, count in expected.items():
        options = model.RunOptions(freq=freq)
        out = tmp_path / f"a6_{freq}.xlsx"
        report.write_xlsx(run, options, str(out))
        tables = _read_xlsx_tables(str(out))
        assert report.SHEET_SUMMARY not in tables, "「汇总」sheet 已被要求移除"

        detail = tables[report.SHEET_DETAIL]
        header = [str(c) for c in detail[0]]
        col = header.index("期间")
        keys = {str(r[col]) for r in detail[1:] if r and r[0]}
        assert len(keys) == count, f"{freq}: 期间数应为 {count}，实际 {sorted(keys)}"
        assert keys == {b["period"] for b in run.period_totals(freq)}


def test_a6_cross_month_and_year_bucketing_is_exact(tmp_path):
    """跨月/跨年分桶必须**逐期**正确。

    原有夹具（`synthetic_run`）的交易全在 2026-09-10~20，月桶与年桶恒为 1，
    因此「期间数 = 1」这类断言无论分桶是否真的按 YYYY-MM / YYYY 切分都会通过
    （分桶退化成只按天、或把月当成年，测试照样全绿）。这里补一组跨年数据，并把
    断言改成对期间键集合与逐期金额的精确比对。
    """
    plan = [
        ("2025-12-31 23:59:00", 10.0, model.DIR_EXPENSE),
        ("2026-01-01 00:00:01", 20.0, model.DIR_EXPENSE),
        ("2026-01-31 12:00:00", 30.0, model.DIR_EXPENSE),
        ("2026-02-01 09:00:00", 40.0, model.DIR_EXPENSE),
        ("2026-02-01 10:00:00", 50.0, model.DIR_INCOME),
    ]
    txns = []
    for idx, (when, amount, direction) in enumerate(plan, start=1):
        when_dt = datetime.strptime(when, "%Y-%m-%d %H:%M:%S")
        txns.append(model.Txn(
            txn_id=model.make_txn_id("微信", when_dt, amount, "对方", "商品", idx),
            source="微信", time=when_dt, direction=direction, amount=amount,
            category="购物", counterparty="对方", product="商品"))
    run = model.RunResult(run_id="cross", created_at="2026-03-01 00:00:00", txns=txns,
                          taxonomy=list(model.DEFAULT_TAXONOMY),
                          options=model.RunOptions())

    expected_keys = {
        model.FREQ_DAY: {"2025-12-31", "2026-01-01", "2026-01-31", "2026-02-01"},
        model.FREQ_MONTH: {"2025-12", "2026-01", "2026-02"},
        model.FREQ_YEAR: {"2025", "2026"},
    }
    expected_expense = {
        model.FREQ_DAY: {"2025-12-31": 10.0, "2026-01-01": 20.0,
                         "2026-01-31": 30.0, "2026-02-01": 40.0},
        model.FREQ_MONTH: {"2025-12": 10.0, "2026-01": 50.0, "2026-02": 40.0},
        model.FREQ_YEAR: {"2025": 10.0, "2026": 90.0},
    }
    for freq, keys in expected_keys.items():
        buckets = {b["period"]: b for b in run.period_totals(freq)}
        assert set(buckets) == keys, f"{freq} 期间键错误：{sorted(buckets)} != {sorted(keys)}"
        for period, amount in expected_expense[freq].items():
            assert buckets[period]["expense"] == pytest.approx(amount, abs=0.005), \
                f"{freq}/{period} 支出应为 {amount}，实际 {buckets[period]['expense']}"
        assert sum(b["expense"] for b in buckets.values()) == pytest.approx(100.0, abs=0.005)

        # 落到 xlsx 的「明细」期间列上也必须逐期一致（「汇总」sheet 已移除）
        out = tmp_path / f"cross_{freq}.xlsx"
        report.write_xlsx(run, model.RunOptions(freq=freq), str(out))
        tables = _read_xlsx_tables(str(out))
        assert report.SHEET_SUMMARY not in tables
        detail = tables[report.SHEET_DETAIL]
        header = [str(c) for c in detail[0]]
        col = header.index("期间")
        got_keys = {str(r[col]) for r in detail[1:] if r and r[0]}
        assert got_keys == keys, f"{freq} 明细期间列错误：{sorted(got_keys)}"
        assert len(got_keys) == len(keys), f"{freq} 期间数应为 {len(keys)}"


# --------------------------------------------------------------------------
# A7 起始日期
# --------------------------------------------------------------------------
def test_a7_start_date_filters_rows_and_totals(tmp_path):
    run = synthetic_run()
    options = model.RunOptions(freq=model.FREQ_MONTH, start="2026-09-15")
    assert options.start == "2026-09-15"

    expected_txns = [t for t in run.txns if t.time >= datetime(2026, 9, 15)]
    expected_expense = round(sum(t.amount for t in expected_txns
                                 if t.direction == model.DIR_EXPENSE), 2)

    result = report.build(run, options, str(tmp_path))
    assert result.total_expense == pytest.approx(expected_expense, abs=0.005)
    assert result.total_expense == pytest.approx(AFTER_0915_EXPENSE, abs=0.005)

    # xlsx：明细每一行时间 >= 2026-09-15
    tables = _read_xlsx_tables(result.path)
    detail_rows = [r for r in tables[report.SHEET_DETAIL][1:] if r and r[0] not in (None, "")]
    assert len(detail_rows) == len(expected_txns)
    for row in detail_rows:
        when = datetime.strptime(str(row[0]), "%Y-%m-%d %H:%M:%S")
        assert when >= datetime(2026, 9, 15), f"明细行越界: {row[0]}"
    assert round(sum(float(r[5]) for r in detail_rows
                     if str(r[4]).strip() == model.DIR_EXPENSE), 2) == pytest.approx(
        expected_expense, abs=0.005)

    # 大纲也按过滤后的数据重算（09-15 之前的那几笔不该出现）
    cutoff = datetime(2026, 9, 15)
    expected_by_category = {
        c: round(sum(t.amount for t in expected_txns
                     if t.direction == model.DIR_EXPENSE and t.category == c), 2)
        for c in run.taxonomy
    }
    amounts = _outline_amounts(tables[report.SHEET_OUTLINE])
    assert amounts["学杂费"] == pytest.approx(42.00, abs=0.005)
    assert amounts["购物"] == pytest.approx(8.70, abs=0.005)
    assert amounts["生活支出（含吃饭喝水洗衣服出行）"] == pytest.approx(8.55, abs=0.005)
    assert _outline_total(tables[report.SHEET_OUTLINE]) == pytest.approx(
        expected_expense, abs=0.005)
    for category, value in expected_by_category.items():
        assert amounts[category] == pytest.approx(value, abs=0.005), f"{category} 未按过滤后重算"
    assert round(sum(t.amount for t in run.txns if t.time < cutoff
                     and t.direction == model.DIR_EXPENSE), 2) == pytest.approx(
        EXPENSE_2026 - AFTER_0915_EXPENSE, abs=0.005)

    # csv 长表同样只含过滤后的行
    csv_options = model.RunOptions(freq=model.FREQ_MONTH, start="2026-09-15",
                                   fmt=model.FMT_CSV, layout=model.LAYOUT_LONG)
    csv_result = report.build(run, csv_options, str(tmp_path))
    rows = _csv_rows(csv_result.path)
    assert len(rows) - 1 == len(expected_txns)
    for row in rows[1:]:
        assert datetime.strptime(row[0], "%Y-%m-%d %H:%M:%S") >= datetime(2026, 9, 15)
    assert csv_result.total_expense == pytest.approx(expected_expense, abs=0.005)


def test_a7_filename_reflects_range_and_layout(tmp_path):
    run = synthetic_run()
    options = model.RunOptions(freq=model.FREQ_MONTH, start="2026-09-15")
    assert report.filename_for(run, options) == "zfk_记账账单_2026-09-15_全部_month.xlsx"
    result = report.build(run, options, str(tmp_path))
    assert result.filename == "zfk_记账账单_2026-09-15_全部_month.xlsx"
    assert os.path.basename(result.path) == result.filename
    assert result.size_bytes == os.path.getsize(result.path) > 0
    assert result.sheets[0] == report.SHEET_OUTLINE

    plain = model.RunOptions()
    assert report.filename_for(run, plain) == "zfk_记账账单_全部_全部_month.xlsx"
    zipped = model.RunOptions(fmt=model.FMT_CSV, layout=model.LAYOUT_ZIP)
    # zip 布局的产物是压缩包，扩展名必须是 .zip。
    # 早期版本写成 .csv：文件内容与扩展名不符（双击打不开），
    # 还会与「单文件长表」撞名、后跑的静默覆盖前一个。这里把修正钉住。
    assert report.filename_for(run, zipped) == "zfk_记账账单_全部_全部_month.zip"
    long_form = model.RunOptions(fmt=model.FMT_CSV, layout=model.LAYOUT_LONG)
    assert report.filename_for(run, long_form) == "zfk_记账账单_全部_全部_month.csv"
    assert report.filename_for(run, zipped) != report.filename_for(run, long_form)

    zip_result = report.build(run, zipped, str(tmp_path))
    assert zip_result.path.endswith(".zip")
    assert zipfile.is_zipfile(zip_result.path), "zip 布局必须产出真正的 zip"
    long_result = report.build(run, long_form, str(tmp_path))
    assert os.path.abspath(long_result.path) != os.path.abspath(zip_result.path)
    assert not zipfile.is_zipfile(long_result.path), "长表 csv 被 zip 覆盖了"


# --------------------------------------------------------------------------
# A8 回读
# --------------------------------------------------------------------------
def _xlsx_expense_total(path: str) -> tuple[float, int]:
    tables = _read_xlsx_tables(path)
    detail_rows = [r for r in tables[report.SHEET_DETAIL][1:] if r and r[0] not in (None, "")]
    total = round(sum(float(r[5]) for r in detail_rows
                      if str(r[4]).strip() == model.DIR_EXPENSE), 2)
    return total, len(detail_rows)


def _csv_expense_total(path: str) -> tuple[float, int]:
    rows = _csv_rows(path)
    assert rows[0] == list(model.EXTENDED_COLUMNS)
    body = [r for r in rows[1:] if r and r[0]]
    total = round(sum(float(r[5]) for r in body if str(r[4]).strip() == model.DIR_EXPENSE), 2)
    return total, len(body)


def test_a8_xlsx_and_csv_readback_totals_match(a4_run, tmp_path):
    """A8：xlsx 用 openpyxl 回读、csv 用 csv 模块回读，支出合计与源一致。"""
    xlsx_options = model.RunOptions(freq=model.FREQ_MONTH)
    xlsx_result = report.build(a4_run, xlsx_options, str(tmp_path))
    dict_result = xlsx_result.to_dict()
    for key in ("path", "filename", "fmt", "layout", "sheets", "row_count",
                "total_expense", "total_income", "size_bytes"):
        assert key in dict_result, f"ExportResult 缺少字段 {key}"

    csv_options = model.RunOptions(freq=model.FREQ_MONTH, fmt=model.FMT_CSV,
                                   layout=model.LAYOUT_LONG)
    csv_result = report.build(a4_run, csv_options, str(tmp_path))
    assert csv_result.fmt == model.FMT_CSV

    xlsx_total, xlsx_rows = _xlsx_expense_total(xlsx_result.path)
    csv_total, csv_rows = _csv_expense_total(csv_result.path)

    assert xlsx_total == pytest.approx(EXPECTED_GRAND_TOTAL, abs=0.005)
    assert csv_total == pytest.approx(EXPECTED_GRAND_TOTAL, abs=0.005)
    assert xlsx_total == pytest.approx(csv_total, abs=0.005)
    assert xlsx_rows == csv_rows == EXPECTED_TXN_COUNT
    assert xlsx_result.total_expense == pytest.approx(csv_result.total_expense, abs=0.005)
    assert xlsx_result.row_count == csv_result.row_count == EXPECTED_TXN_COUNT
    assert xlsx_result.size_bytes > 0 and csv_result.size_bytes > 0


def test_a8_csv_byte_format_is_excel_friendly(a4_run, tmp_path):
    """A8 附加：csv 是 utf-8-sig + CRLF，Excel 直接打开不乱码。"""
    options = model.RunOptions(freq=model.FREQ_MONTH, fmt=model.FMT_CSV,
                               layout=model.LAYOUT_LONG)
    result = report.build(a4_run, options, str(tmp_path))
    raw = open(result.path, "rb").read()
    assert raw.startswith(b"\xef\xbb\xbf"), "csv 必须带 UTF-8 BOM"
    assert b"\r\n" in raw, "csv 必须用 CRLF"
    assert raw.split(b"\r\n")[0][3:].decode("utf-8") == ",".join(model.EXTENDED_COLUMNS)


def test_a8_zip_layout_reimports_all_sheet_kinds(a4_run, tmp_path):
    """A8 附加：LAYOUT_ZIP 把 5 类 sheet 各写一个 csv，内容可回读且合计一致。"""
    import io
    import zipfile

    options = model.RunOptions(freq=model.FREQ_MONTH, fmt=model.FMT_CSV,
                               layout=model.LAYOUT_ZIP)
    result = report.build(a4_run, options, str(tmp_path))
    assert result.layout == model.LAYOUT_ZIP
    assert result.row_count == EXPECTED_TXN_COUNT

    with zipfile.ZipFile(result.path) as archive:
        names = archive.namelist()
        assert set(names) == set(result.sheets)
        for required in ("大纲.csv", "明细.csv", "审核.csv"):
            assert required in names, f"zip 缺少 {required}"
        # 按用户要求：zip 内也不再有 汇总.csv；成员数与 xlsx 的 sheet 保持一致
        assert "汇总.csv" not in names, "zip 内不应再有 汇总.csv"
        assert len(names) == 3 + len(CATEGORIES) + 1, f"成员数不符：{sorted(names)}"
        assert f"{CATEGORIES[2]}.csv" in names

        detail = list(csv.reader(io.StringIO(
            archive.read("明细.csv").decode("utf-8-sig"))))
        assert detail[0] == list(model.EXTENDED_COLUMNS)
        body = [r for r in detail[1:] if r and r[0]]
        assert len(body) == EXPECTED_TXN_COUNT
        assert round(sum(float(r[5]) for r in body
                         if str(r[4]).strip() == model.DIR_EXPENSE), 2) == pytest.approx(
            EXPECTED_GRAND_TOTAL, abs=0.005)

        outline = list(csv.reader(io.StringIO(
            archive.read("大纲.csv").decode("utf-8-sig"))))
        assert outline[0] == ["项目类型", "金额"]
        csv_amounts = {r[0]: round(float(r[1]), 2) for r in outline[1:]
                       if r and r[0] in EXPECTED_CATEGORY_TOTALS}
        assert csv_amounts == pytest.approx(EXPECTED_CATEGORY_TOTALS, abs=0.005)

        category_rows = list(csv.reader(io.StringIO(
            archive.read(f"{CATEGORIES[0]}.csv").decode("utf-8-sig"))))
        assert category_rows[0] == list(model.UNIFIED_COLUMNS)


# --------------------------------------------------------------------------
# 设置与持久化
# --------------------------------------------------------------------------
def test_store_memory_settings_roundtrip():
    store = store_mod.Store(db_path=":memory:")
    default = store.get_settings()
    assert default == settings_mod.Settings()
    assert default.taxonomy == list(model.DEFAULT_TAXONOMY)

    updated = store.save_settings({"theme": "dark", "freq": model.FREQ_DAY})
    assert updated.theme == "dark"
    assert updated.freq == model.FREQ_DAY

    # 未传的键保持不变
    again = store.save_settings({"start": "2026-09-01"})
    assert again.start == "2026-09-01"
    assert again.theme == "dark"

    # 已移除的凭据字段必须被安全忽略（不能让旧调用方把设置写坏）
    ignored = store.save_settings({"api_key": "sk-should-be-ignored",
                                   "base_url": "https://example.invalid/v1",
                                   "mode": "llm"})
    assert ignored.theme == "dark" and ignored.start == "2026-09-01"
    assert not hasattr(ignored, "api_key"), "设置里不应再存在 api_key 字段"

    # 重新读取仍然是最后一次的值
    reread = store.get_settings()
    assert reread.theme == "dark" and reread.start == "2026-09-01"
    assert reread.taxonomy == list(model.DEFAULT_TAXONOMY)
    assert not hasattr(reread, "api_key")


def test_store_reset_settings_restores_defaults():
    """设置里已无凭据字段（在线能力已移除），重置是纯重置。"""
    store = store_mod.Store(db_path=":memory:")
    store.save_settings({"theme": "light", "freq": model.FREQ_DAY})
    fresh = store.reset_settings()
    assert fresh.theme == "auto"
    assert fresh.freq == model.FREQ_MONTH
    assert not hasattr(fresh, "api_key"), "设置里不应再存在 api_key 字段"
    assert store.get_settings().theme == "auto"


def test_store_get_settings_falls_back_on_missing_table_and_corruption():
    store = store_mod.Store(db_path=":memory:")
    # 缺表
    store._conn.execute("DROP TABLE IF EXISTS settings")
    assert store.get_settings() == settings_mod.Settings()
    # 数据损坏
    store.init_schema()
    store._conn.execute("INSERT INTO settings (id, data, updated_at) VALUES (1, ?, ?)",
                        ("{不是合法JSON", "2026-01-01 00:00:00"))
    store._conn.commit()
    assert store.get_settings() == settings_mod.Settings()
    assert any("损坏" in note for note in store.notes), "损坏回落应留痕"
    # 非对象 JSON
    store._conn.execute("UPDATE settings SET data = ? WHERE id = 1", ("[1,2,3]",))
    store._conn.commit()
    assert store.get_settings() == settings_mod.Settings()


def test_store_corrections_roundtrip():
    store = store_mod.Store(db_path=":memory:")
    assert store.list_corrections() == []
    store.add_correction("abc123", "拼多多平台商户", "购物", "微信", note="人工纠正")
    store.add_correction("def456", "慧生活798", "生活支出（含吃饭喝水洗衣服出行）", "支付宝")

    records = store.list_corrections()
    assert len(records) == 2
    first = records[0]
    for key in ("txn_id", "pattern", "category", "source", "note"):
        assert key in first, f"纠正记录缺少 {key}（load_learned 依赖）"
    assert first["txn_id"] == "abc123"
    assert first["pattern"] == "拼多多平台商户"
    assert first["category"] == "购物"
    assert first["source"] == "微信"
    assert first["note"] == "人工纠正"
    assert records[1]["note"] == ""
    assert {r["category"] for r in records} == {
        "购物", "生活支出（含吃饭喝水洗衣服出行）"}


def test_store_run_roundtrip_preserves_datetime_and_decision_fields():
    run = synthetic_run()
    run.audit = model.AuditReport(
        findings=[model.AuditFinding(level=model.LEVEL_INFO, code=model.CODE_NEUTRAL,
                                     message="不计收支行不参与支出统计",
                                     txn_ids=["x"], detail={"n": 1})],
        reconcile=[model.ReconcileItem(source="微信", path="a.xlsx",
                                       direction=model.DIR_EXPENSE,
                                       declared_count=5, parsed_count=5,
                                       declared_sum=10.5, parsed_sum=10.5, ok=True)],
        ok=True,
    )
    store = store_mod.Store(db_path=":memory:")
    store.save_run(run)

    summaries = store.list_runs()
    assert len(summaries) == 1
    assert summaries[0]["run_id"] == run.run_id
    assert summaries[0]["txn_count"] == len(run.txns)
    assert summaries[0]["audit_ok"] is True

    loaded = store.get_run(run.run_id)
    assert loaded is not None
    assert loaded.run_id == run.run_id
    assert loaded.created_at == run.created_at
    assert loaded.taxonomy == run.taxonomy
    assert loaded.options.freq == run.options.freq
    assert len(loaded.txns) == len(run.txns)

    original = {t.txn_id: t for t in run.txns}
    for txn in loaded.txns:
        src = original[txn.txn_id]
        assert isinstance(txn.time, datetime), "time 必须还原成 datetime"
        assert txn.time == src.time
        assert txn.direction == src.direction
        assert txn.source == src.source
        assert txn.amount == pytest.approx(src.amount)
        assert txn.category == src.category
        assert txn.confidence == pytest.approx(src.confidence)
        assert txn.reason == src.reason
        assert txn.flags == src.flags
        assert txn.trade_type == src.trade_type
        assert txn.counterparty == src.counterparty
        assert txn.product == src.product
        assert txn.pay_method == src.pay_method
        assert txn.status == src.status
        assert txn.note == src.note
        assert txn.raw_index == src.raw_index

    assert loaded.audit.ok == run.audit.ok
    assert loaded.audit.findings[0].code == model.CODE_NEUTRAL
    assert loaded.audit.findings[0].txn_ids == ["x"]
    assert loaded.audit.reconcile[0].parsed_sum == pytest.approx(10.5)
    assert loaded.audit.reconcile[0].count_delta == 0
    assert store.get_run("no-such-run") is None


def test_store_run_roundtrip_feeds_export(tmp_path):
    """往返后的 RunResult 直接喂给 report 仍产出同样的 167 行/2674.84。"""
    template = find_template()
    run = build_template_run(template)
    store = store_mod.Store(db_path=":memory:")
    store.save_run(run)
    loaded = store.get_run(run.run_id)
    assert loaded is not None

    out = tmp_path / "roundtrip.xlsx"
    result = report.build(loaded, model.RunOptions(freq=model.FREQ_DAY), str(out))
    assert result.total_expense == pytest.approx(EXPECTED_GRAND_TOTAL, abs=0.005)
    tables = _read_xlsx_tables(result.path)
    assert _outline_total(tables[report.SHEET_OUTLINE]) == pytest.approx(
        EXPECTED_GRAND_TOTAL, abs=0.005)
    # 「汇总」sheet 已移除；按天粒度改为从「明细」的「期间」列核对期间数
    assert report.SHEET_SUMMARY not in tables
    detail = tables[report.SHEET_DETAIL]
    header = [str(c) for c in detail[0]]
    col = header.index("期间")
    periods = {str(r[col]) for r in detail[1:] if r and r[0]}
    assert len(periods) == EXPECTED_DAYS, f"按天应有 {EXPECTED_DAYS} 个期间"


def test_store_survives_unwritable_path_and_keeps_working(tmp_path):
    """数据库不可用时回落内存，设置/纠正/运行记录仍可用，且 notes 留痕。"""
    blocked = tmp_path / "as_dir"
    blocked.mkdir()
    store = store_mod.Store(db_path=str(blocked))  # 指向目录 → 连接必失败
    assert store.using_memory is True
    assert store.notes, "回落必须有说明"

    store.save_settings({"theme": "dark"})
    assert store.get_settings().theme == "dark"
    store.add_correction("t1", "p1", "购物", "微信")
    assert store.list_corrections()[0]["pattern"] == "p1"
    run = synthetic_run()
    store.save_run(run)
    assert store.list_runs()[0]["run_id"] == run.run_id
    loaded = store.get_run(run.run_id)
    assert loaded is not None and len(loaded.txns) == len(run.txns)


def test_store_file_db_persists_across_instances(tmp_path):
    db = tmp_path / "app.db"
    store = store_mod.Store(db_path=str(db))
    assert store.using_memory is False
    store.save_settings({"theme": "dark", "freq": model.FREQ_YEAR})
    store.add_correction("t9", "美团", "生活支出（含吃饭喝水洗衣服出行）", "微信")
    run = synthetic_run()
    store.save_run(run)
    store.close()

    reopened = store_mod.Store(db_path=str(db))
    assert reopened.get_settings().theme == "dark"
    assert reopened.get_settings().freq == model.FREQ_YEAR
    assert reopened.list_corrections()[0]["pattern"] == "美团"
    loaded = reopened.get_run(run.run_id)
    assert loaded is not None
    assert loaded.txns[0].time == run.txns[0].time
    reopened.close()


# --------------------------------------------------------------------------
# 输出层的结构边界
# --------------------------------------------------------------------------
def test_sheet_name_truncation_and_illegal_chars():
    long_name = "很长的分类名称" * 5 + "/非法[字符]:*?"
    title = report.sheet_title(long_name)
    assert len(title) <= 31
    assert not any(ch in title for ch in "[]:*?/\\")
    assert report.sheet_title("") == "未命名"
    assert report.sheet_title("生活支出（含吃饭喝水洗衣服出行）") == "生活支出（含吃饭喝水洗衣服出行）"


def test_category_sheet_name_collision_does_not_duplicate_sheet(tmp_path):
    run = synthetic_run()
    run.taxonomy = ["A" * 40, "A" * 45 + "B", "其他"]
    run.txns[0].category = run.taxonomy[1]
    run.txns[1].category = run.taxonomy[0]
    out = tmp_path / "collide.xlsx"
    sheets = report.write_xlsx(run, model.RunOptions(), str(out))
    assert len(sheets) == len(set(sheets)), f"sheet 名重复: {sheets}"
    wb = openpyxl.load_workbook(str(out), data_only=True)
    assert len(wb.sheetnames) == len(set(wb.sheetnames))


def test_out_of_taxonomy_category_is_still_reported(tmp_path):
    run = synthetic_run()
    run.txns[0].category = "未登记分类"
    out = tmp_path / "extra.xlsx"
    report.write_xlsx(run, model.RunOptions(), str(out))
    tables = _read_xlsx_tables(str(out))
    amounts = _outline_amounts(tables[report.SHEET_OUTLINE])
    assert amounts["未登记分类"] == pytest.approx(10.00, abs=0.005)
    assert report.SHEET_AUDIT in tables


def test_empty_result_still_produces_valid_workbook(tmp_path):
    run = synthetic_run()
    options = model.RunOptions(freq=model.FREQ_MONTH, start="2030-01-01")
    out = tmp_path / "empty.xlsx"
    result = report.build(run, options, str(out))
    assert result.total_expense == 0.0
    assert result.total_income == 0.0
    assert result.row_count == 0
    tables = _read_xlsx_tables(result.path)
    assert tables[report.SHEET_DETAIL][0][0] == model.EXTENDED_COLUMNS[0]
    assert _outline_total(tables[report.SHEET_OUTLINE]) == 0.0
