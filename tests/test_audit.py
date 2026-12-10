# -*- coding: utf-8 -*-
"""审计模块的测试（契约 §2.4 + A5 硬断言）。

A5 硬断言：成品 `2025-9账单/zfk九月份记账账单.xlsx` 的「学杂费」第 4 行与「购物」第 39 行
是同一笔交易（2025-09-11 14:17:51 / 拼多多平台商户 /
商户单号XP1225091114200981993158008028 / 支出 8.00），audit 必须检出。

这里用 openpyxl **直接读成品**构造 Txn，不依赖 data-plane 的 loaders（避免跨作用域依赖）。
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta

import openpyxl
import pytest

from ledger import audit, model

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

STUDY = "学杂费"
SHOP = "购物"
LIFE = "生活支出（含吃饭喝水洗衣服出行）"
OTHER = "其他"

# 成品里被重复计入的那笔交易（A5）
A5_WHEN = "2025-09-11 14:17:51"
A5_AMOUNT = 8.00
A5_PARTY = "拼多多平台商户"
A5_PRODUCT = "商户单号XP1225091114200981993158008028"
A5_STUDY_ROW = 4      # 「学杂费」sheet 第 4 行
A5_SHOP_ROW = 39      # 「购物」sheet 第 39 行

COLUMNS = list(model.UNIFIED_COLUMNS)


# --------------------------------------------------------------------------
# 构造工具
# --------------------------------------------------------------------------
def T(when: str, direction: str, amount: float, *, source: str = model.SOURCE_WECHAT, **kw):
    stamp = datetime.strptime(when, "%Y-%m-%d %H:%M:%S")
    counterparty = kw.pop("counterparty", "")
    product = kw.pop("product", "")
    raw_index = kw.pop("raw_index", 1)
    source_file = kw.pop("source_file", "")
    return model.Txn(
        txn_id=model.make_txn_id(source, stamp, amount, counterparty, product, raw_index),
        source=source, time=stamp, direction=direction, amount=amount,
        counterparty=counterparty, product=product, raw_index=raw_index,
        source_file=source_file, **kw,
    )


def _product_of(sheet, row) -> str:
    """成品「商品」列可能写成「商户单号XP…」；构造 Txn 时只保留单号本身更贴近源数据。"""
    return str(row[3] or "")


def load_finished_products() -> dict[str, list[model.Txn]]:
    """用 openpyxl 直接读成品 xlsx，按 sheet 分组构造 Txn（金额是文本、表头在第 1 行）。"""
    path = os.path.join(REPO_ROOT, "2025-9账单", "zfk九月份记账账单.xlsx")
    assert os.path.isfile(path), f"成品文件不存在: {path}"
    wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
    out: dict[str, list[model.Txn]] = {}
    try:
        assert wb.sheetnames[0] == "大纲"
        for ws in wb.worksheets:
            if ws.title == "大纲":
                continue
            rows = list(ws.iter_rows(values_only=True))
            assert [str(c) for c in rows[0]] == COLUMNS, f"{ws.title} 表头与契约不一致"
            txns: list[model.Txn] = []
            for index, row in enumerate(rows[1:], start=2):
                if not row or row[0] is None:
                    break                      # 明细结束（后面是总和块）
                raw_time = row[0]
                when = (raw_time if isinstance(raw_time, datetime)
                        else datetime.strptime(str(raw_time), "%Y-%m-%d %H:%M:%S"))
                amount = float(str(row[5]).replace("¥", "").replace(",", ""))
                direction = str(row[4]).strip()
                ctx = {
                    "trade_type": str(row[1] or ""),
                    "counterparty": str(row[2] or ""),
                    "product": _product_of(ws, row),
                    "pay_method": str(row[6] or ""),
                    "status": str(row[7] or ""),
                    "order_no": str(row[8] or ""),
                    "merchant_no": str(row[9] or ""),
                    "note": str(row[10] or ""),
                    "raw_index": index,
                    "source_file": f"2025-9账单/zfk九月份记账账单.xlsx#{ws.title}",
                }
                txns.append(model.Txn(
                    txn_id=model.make_txn_id(model.SOURCE_WECHAT, when, amount,
                                              ctx["counterparty"], ctx["product"], index),
                    source=model.SOURCE_WECHAT, time=when, direction=direction,
                    amount=amount, **ctx))
            out[ws.title] = txns
    finally:
        wb.close()
    return out


def _codes(report: model.AuditReport) -> list[str]:
    return [f.code for f in report.findings]


def _findings(report: model.AuditReport, code: str) -> list[model.AuditFinding]:
    return [f for f in report.findings if f.code == code]


# --------------------------------------------------------------------------
# A5：成品重复交易必须被检出
# --------------------------------------------------------------------------
def test_finished_workbook_exposes_the_duplicate_pair():
    """先确认成品本身：第 4 行与第 39 行确实是同一笔交易（金额为文本）。"""
    groups = load_finished_products()
    assert set(groups) == {STUDY, SHOP, LIFE}
    assert len(groups[STUDY]) == 10
    assert len(groups[SHOP]) == 39
    # 「生活支出」sheet 的有效数据行是第 2..119 行 = 118 行（第 121 行是「备注 + 总和」块）。
    # 该数字由 tools/count_template_rows.py 对成品独立复核得出：10 + 39 + 118 = 167。
    assert len(groups[LIFE]) == 118
    total = sum(len(v) for v in groups.values())
    assert total == 167

    study_row = groups[STUDY][A5_STUDY_ROW - 2]
    shop_row = groups[SHOP][A5_SHOP_ROW - 2]
    for txn, row in ((study_row, A5_STUDY_ROW), (shop_row, A5_SHOP_ROW)):
        assert txn.raw_index == row
        assert txn.time == datetime(2025, 9, 11, 14, 17, 51)
        assert txn.amount == pytest.approx(A5_AMOUNT)
        assert txn.counterparty == A5_PARTY
        assert txn.product == A5_PRODUCT
        assert txn.direction == model.DIR_EXPENSE
    assert study_row.note == "杭电教材（自己买）"      # 备注不同也必须判为重复
    assert study_row.txn_id != shop_row.txn_id


def test_a5_duplicate_transaction_is_detected():
    groups = load_finished_products()
    study_row = groups[STUDY][A5_STUDY_ROW - 2]
    shop_row = groups[SHOP][A5_SHOP_ROW - 2]
    txns = [t for group in groups.values() for t in group]
    sources = [model.SourceFile(path=f"2025-9账单/zfk九月份记账账单.xlsx#{name}",
                                source=model.SOURCE_WECHAT, rows=list(rows))
               for name, rows in groups.items()]

    report = audit.audit(sources, txns)

    dupes = _findings(report, model.CODE_DUPLICATE)
    assert dupes, "audit 未检出成品中的重复交易"
    hit = [f for f in dupes
           if {study_row.txn_id, shop_row.txn_id} <= set(f.txn_ids)]
    assert len(hit) == 1, [f.message for f in dupes]
    finding = hit[0]
    assert finding.level == model.LEVEL_WARN
    assert set(finding.txn_ids) == {study_row.txn_id, shop_row.txn_id}
    assert A5_PARTY in finding.message
    assert "8.00" in finding.message
    assert model.FLAG_DUPLICATE in study_row.flags
    assert model.FLAG_DUPLICATE in shop_row.flags
    # 只标记不删除：两条记录都还在
    assert len(txns) == 167
    assert study_row.raw_index == A5_STUDY_ROW
    assert shop_row.raw_index == A5_SHOP_ROW
    locations = finding.detail["locations"]
    assert {loc["raw_index"] for loc in locations} == {A5_STUDY_ROW, A5_SHOP_ROW}
    assert {loc["file"].split("#")[-1] for loc in locations} == {STUDY, SHOP}


# --------------------------------------------------------------------------
# 对账：精确一致 / 退款口径解释 / 无法解释 → error
# --------------------------------------------------------------------------
def _source(txns, declared_count, declared_by_direction, *, path="26.9/wx.xlsx",
            source=model.SOURCE_WECHAT, warnings=None):
    return model.SourceFile(
        path=path, source=source, rows=list(txns),
        declared=model.DeclaredStats(total_count=declared_count,
                                     by_direction=dict(declared_by_direction)),
        header_row_index=18, warnings=list(warnings or []),
    )


def test_reconcile_exact_match_is_ok():
    txns = [
        T("2026-09-30 12:00:00", model.DIR_EXPENSE, 10.0, source_file="a.xlsx"),
        T("2026-09-30 13:00:00", model.DIR_INCOME, 20.0, source_file="a.xlsx"),
    ]
    src = _source(txns, 2, {model.DIR_EXPENSE: (1, 10.0), model.DIR_INCOME: (1, 20.0)},
                  path="a.xlsx")
    report = audit.audit([src], txns)

    assert report.ok is True
    assert _codes(report) == [model.CODE_RECONCILE_OK] * 3       # 支出/收入/合计
    assert all(item.ok for item in report.reconcile)
    assert [item.direction for item in report.reconcile] == ["支出", "收入", "合计"]


def test_reconcile_refund_netting_is_explained_not_an_error():
    """支付宝口径：自述支出 = 逐行毛额 − 退款成功金额（差额可解释 → info，ok 仍为 True）。"""
    txns = [
        T("2026-09-24 13:01:00", model.DIR_EXPENSE, 3.68, status="交易关闭",
          source_file="ali.csv"),
        T("2026-09-24 13:23:00", model.DIR_NEUTRAL, 3.68, status="退款成功",
          source_file="ali.csv"),
    ]
    src = _source(txns, 2, {model.DIR_EXPENSE: (1, 0.0), model.DIR_NEUTRAL: (1, 3.68)},
                  path="ali.csv", source=model.SOURCE_ALIPAY)
    report = audit.audit([src], txns)

    expense = next(i for i in report.reconcile if i.direction == model.DIR_EXPENSE)
    assert expense.ok is False            # 精确一致语义不变
    assert expense.sum_delta == pytest.approx(3.68)
    assert "退款" in expense.explanation and "3.68" in expense.explanation

    basis = _findings(report, model.CODE_RECONCILE_BASIS_DIFF)
    assert len(basis) == 1
    assert basis[0].level == model.LEVEL_INFO
    assert not _findings(report, model.CODE_RECONCILE_MISMATCH)
    assert report.ok is True
    assert "explanation" in report.to_dict()["reconcile"][0]


def test_real_alipay_shaped_difference_is_explained_by_refunds():
    """复现 lead 实测口径：毛额 6859.02 − 退款 138.36 = 自述 6720.66（笔数一致）。"""
    txns = [T("2026-09-24 13:01:00", model.DIR_EXPENSE, 6859.02, source_file="ali.csv")]
    for i, amount in enumerate((56.21, 3.68, 33.77, 20.9, 23.8)):
        txns.append(T(f"2026-09-{i + 20:02d} 10:00:00", model.DIR_NEUTRAL, amount,
                      status="退款成功", source_file="ali.csv"))
    assert round(sum(t.amount for t in txns[1:]), 2) == pytest.approx(138.36)

    src = _source(txns, 6, {model.DIR_EXPENSE: (1, 6720.66),
                            model.DIR_NEUTRAL: (5, 138.36)}, path="ali.csv",
                  source=model.SOURCE_ALIPAY)
    report = audit.audit([src], txns)

    expense = next(i for i in report.reconcile if i.direction == model.DIR_EXPENSE)
    assert expense.sum_delta == pytest.approx(138.36)
    assert "6859.02" in expense.explanation
    assert "138.36" in expense.explanation
    assert "6720.66" in expense.explanation
    assert _findings(report, model.CODE_RECONCILE_BASIS_DIFF)
    # 口径差异能被「退款冲减」完整解释 → 是 info，不是 error
    assert report.ok is True
    assert _findings(report, model.CODE_RECONCILE_MISMATCH) == []
    # 「合计」笔数必须真的对上（自述 6 笔 = 1 支出 + 5 退款），不能借口径差异蒙混过去
    total_item = next(i for i in report.reconcile if i.direction == "合计")
    assert total_item.ok is True
    assert total_item.count_delta == 0


def test_source_without_declared_stats_is_not_an_error():
    """手工构造的 SourceFile（无自述统计）不该让 report.ok 变 False。"""
    txns = [
        T("2025-09-11 14:17:51", model.DIR_EXPENSE, 8.0,
          counterparty=A5_PARTY, product=A5_PRODUCT, raw_index=4),
        T("2025-09-11 14:17:51", model.DIR_EXPENSE, 8.0,
          counterparty=A5_PARTY, product=A5_PRODUCT, raw_index=39),
    ]
    src = model.SourceFile(path="成品#学杂费", source=model.SOURCE_WECHAT, rows=list(txns))
    report = audit.audit([src], txns)

    assert report.ok is True
    assert _findings(report, model.CODE_RECONCILE_MISMATCH) == []
    assert _findings(report, model.CODE_RECONCILE_BASIS_DIFF) == []
    assert report.reconcile[0].explanation.startswith("源文件没有可用的自述统计")
    # 「无从对账」用独立代码 + info 级：把它叫成「对账不一致」是语义错误。
    # 注意本用例的两条交易本身就是重复对，所以 DUPLICATE warn 是预期存在的，
    # 这里只断言「没有任何对账相关的 warn」。
    recon_warn = [f for f in report.by_level(model.LEVEL_WARN)
                  if f.code in (model.CODE_RECONCILE_MISMATCH,
                                model.CODE_RECONCILE_BASIS_DIFF)]
    assert recon_warn == []
    info = _findings(report, model.CODE_RECONCILE_UNAVAILABLE)
    assert len(info) == 1 and info[0].level == model.LEVEL_INFO


def test_reconcile_unexplained_difference_is_an_error():
    txns = [T("2026-09-30 12:00:00", model.DIR_EXPENSE, 10.0, source_file="a.xlsx")]
    src = _source(txns, 1, {model.DIR_EXPENSE: (2, 30.0)}, path="a.xlsx")
    report = audit.audit([src], txns)

    mismatch = _findings(report, model.CODE_RECONCILE_MISMATCH)
    assert mismatch, "无法解释的差额必须报 error"
    assert all(f.level == model.LEVEL_ERROR for f in mismatch)
    assert report.ok is False
    expense = next(i for i in report.reconcile if i.direction == model.DIR_EXPENSE)
    assert expense.count_delta == -1
    assert expense.sum_delta == pytest.approx(-20.0)
    assert "无法解释" in mismatch[0].message


def test_explain_delta_rejects_non_refund_difference():
    assert audit.explain_delta(sum_delta=5.0, count_delta=0, refund_sum=0.0,
                               refund_count=0) == ""
    assert audit.explain_delta(sum_delta=0.0, count_delta=None, refund_sum=0.0,
                               refund_count=0) == ""
    assert audit.explain_delta(sum_delta=5.0, count_delta=1, refund_sum=5.0,
                               refund_count=3) == ""      # 笔数解释不通
    text = audit.explain_delta(sum_delta=5.0, count_delta=0, refund_sum=5.0,
                               refund_count=2)
    assert "5.00" in text and "退款" in text


# --------------------------------------------------------------------------
# 去重
# --------------------------------------------------------------------------
def test_same_source_duplicate_is_flagged_once():
    one = T("2025-09-11 14:17:51", model.DIR_EXPENSE, 8.0,
            counterparty=A5_PARTY, product=A5_PRODUCT, raw_index=4)
    two = T("2025-09-11 14:17:51", model.DIR_EXPENSE, 8.0,
            counterparty=A5_PARTY, product=A5_PRODUCT, raw_index=39, note="另一条")
    other = T("2025-09-11 14:17:51", model.DIR_EXPENSE, 8.0,
              counterparty="京东", product="京东-订单编号1", raw_index=5)
    txns = [one, two, other]

    report = audit.audit([], txns)

    dupes = _findings(report, model.CODE_DUPLICATE)
    assert len(dupes) == 1
    assert dupes[0].detail["kind"] == "same_source"
    assert set(dupes[0].txn_ids) == {one.txn_id, two.txn_id}
    assert {loc["raw_index"] for loc in dupes[0].detail["locations"]} == {4, 39}
    assert model.FLAG_DUPLICATE in one.flags and model.FLAG_DUPLICATE in two.flags
    assert model.FLAG_DUPLICATE not in other.flags
    assert one.flags.count(model.FLAG_DUPLICATE) == 1


def test_cross_source_duplicate_within_120_seconds():
    wx = T("2026-09-30 12:00:00", model.DIR_EXPENSE, 100.0,
           counterparty="杭州电子科技大学信息工程学院", source=model.SOURCE_WECHAT,
           source_file="wx.xlsx")
    ali = T("2026-09-30 12:01:30", model.DIR_EXPENSE, 100.0,
            counterparty="杭州电子科技大学信息工程学院", source=model.SOURCE_ALIPAY,
            source_file="ali.csv")
    report = audit.audit([], [wx, ali])

    dupes = _findings(report, model.CODE_DUPLICATE)
    assert len(dupes) == 1
    assert dupes[0].detail["kind"] == "cross_source"
    assert dupes[0].detail["gap_seconds"] == 90
    assert set(dupes[0].txn_ids) == {wx.txn_id, ali.txn_id}
    assert model.FLAG_DUPLICATE in wx.flags and model.FLAG_DUPLICATE in ali.flags


def test_cross_source_negative_cases_are_not_duplicates():
    def wx(when, amount):
        return T(when, model.DIR_EXPENSE, amount, counterparty="杭州电子科技大学信息工程学院",
                 source=model.SOURCE_WECHAT)

    def ali(when, amount, party="杭州电子科技大学信息工程学院"):
        return T(when, model.DIR_EXPENSE, amount, counterparty=party,
                 source=model.SOURCE_ALIPAY)

    cases = [
        # 间隔 121 秒，超出 ±120 秒窗口
        (wx("2026-09-30 12:00:00", 100.0), ali("2026-09-30 12:02:01", 100.0)),
        # 金额不同
        (wx("2026-09-30 12:00:00", 100.0), ali("2026-09-30 12:00:30", 101.0)),
        # 对方名不相似
        (wx("2026-09-30 12:00:00", 100.0), ali("2026-09-30 12:00:30", 100.0, "蜜雪冰城")),
        # 同源不算跨源重复
        (wx("2026-09-30 12:00:00", 100.0), wx("2026-09-30 12:01:00", 100.0)),
    ]
    for left, right in cases:
        report = audit.audit([], [left, right])
        assert not _findings(report, model.CODE_DUPLICATE), \
            f"不该判为重复: {left.time}/{left.amount} vs {right.time}/{right.amount}"
        assert model.FLAG_DUPLICATE not in left.flags


def test_cross_source_similarity_helper():
    assert audit._name_similar("583***@qq.com", "583***@qq.com")
    assert audit._name_similar("杭州电子科技大学信息工程学院", "杭州电子科技大学")
    assert not audit._name_similar("蜜雪冰城", "luckin coffee")
    assert not audit._name_similar("", "京东")


# --------------------------------------------------------------------------
# 状态 / 中性 / 脱敏 / 金额异常 / 解析告警
# --------------------------------------------------------------------------
def test_closed_and_refund_status_flags():
    closed = T("2026-09-30 15:35:00", model.DIR_NEUTRAL, 4450.0,
               status="交易关闭", counterparty="183******27")
    refunded = T("2026-09-26 20:27:00", model.DIR_NEUTRAL, 56.21,
                 status="退款成功", counterparty="gdd***@service.aliyun.com")
    report = audit.audit([], [closed, refunded])

    assert model.FLAG_CLOSED in closed.flags
    assert model.FLAG_REFUND in refunded.flags
    closed_findings = _findings(report, model.CODE_CLOSED_TXN)
    refund_findings = _findings(report, model.CODE_REFUND)
    assert len(closed_findings) == 1 and closed_findings[0].level == model.LEVEL_WARN
    assert len(refund_findings) == 1 and refund_findings[0].level == model.LEVEL_WARN
    assert closed_findings[0].txn_ids == [closed.txn_id]


def test_neutral_rows_get_info_flag():
    txn = T("2026-09-05 18:46:00", model.DIR_NEUTRAL, 2417.04, trade_type="账户存取")
    report = audit.audit([], [txn])

    assert model.FLAG_NEUTRAL in txn.flags
    found = _findings(report, model.CODE_NEUTRAL)
    assert len(found) == 1 and found[0].level == model.LEVEL_INFO
    assert txn.category == ""                     # audit 不碰分类


def test_masked_rows_get_info_flag_without_echoing_raw_value():
    txn = T("2026-09-30 16:14:00", model.DIR_EXPENSE, 3750.0,
            counterparty="183******27", trade_type="医疗健康")
    report = audit.audit([], [txn])

    assert model.FLAG_MASKED in txn.flags
    found = _findings(report, model.CODE_MASKED)
    assert len(found) == 1 and found[0].level == model.LEVEL_INFO
    assert "183******27" not in found[0].message          # 不把脱敏串再复制一遍


def test_amount_outlier_uses_category_p99():
    """异常判定必须**同时**满足「超过同分类 P99」与「超过 500 元绝对下限」。

    原断言自相矛盾：它要求 900 元（LIFE 组 P99 的两倍）不被标记，又要求被标记项的
    ``detail["p99"] == 59.0``。任何单调的 P99 规则都不可能同时满足这两点
    （若 900 不超过阈值就不会被标记，而被标记项的阈值必然低于 900）。
    这里按规则语义重写，并补上「绝对下限保护」与「正常样本不误报」两条更强的断言。
    """
    small = []
    for i in range(50):
        txn = T(f"2026-09-{i % 28 + 1:02d} 10:00:00", model.DIR_EXPENSE, 10.0 + i,
                counterparty="食堂", raw_index=i + 1)
        txn.category = LIFE
        small.append(txn)

    big = T("2026-09-30 10:00:00", model.DIR_EXPENSE, 3750.0,
            counterparty="医院", trade_type="医疗健康", raw_index=99)
    big.category = STUDY          # 单样本分类：P99 记 0，只由 500 元绝对下限把关
    over = T("2026-09-30 11:00:00", model.DIR_EXPENSE, 900.0,
             counterparty="其他", raw_index=100)
    over.category = LIFE          # 既超 LIFE 的 P99 又超 500 → 应判异常
    under = T("2026-09-30 12:00:00", model.DIR_EXPENSE, 400.0,
              counterparty="小卖部", raw_index=101)
    under.category = LIFE         # 低于 500 绝对下限 → 不判异常

    report = audit.audit([], small + [big, over, under])

    outliers = _findings(report, model.CODE_AMOUNT_OUTLIER)
    flagged = {f.txn_ids[0] for f in outliers}
    assert flagged == {big.txn_id, over.txn_id}
    assert model.FLAG_AMOUNT_OUTLIER in big.flags
    assert model.FLAG_AMOUNT_OUTLIER in over.flags
    assert model.FLAG_AMOUNT_OUTLIER not in under.flags      # 500 元绝对下限保护
    for txn in small:
        assert model.FLAG_AMOUNT_OUTLIER not in txn.flags    # 正常样本不得误报

    life_finding = next(f for f in outliers if f.txn_ids[0] == over.txn_id)
    assert 0 < life_finding.detail["p99"] < over.amount      # 阈值来自 LIFE 正常分布
    assert life_finding.level == model.LEVEL_WARN
    study_finding = next(f for f in outliers if f.txn_ids[0] == big.txn_id)
    assert study_finding.detail["p99"] == 0.0                # 单样本无法建立分布


def test_amount_outlier_ignores_small_amounts_even_if_top():
    txns = []
    for i in range(10):
        txn = T(f"2026-09-{i + 1:02d} 10:00:00", model.DIR_EXPENSE, 10.0 * (i + 1),
                counterparty="食堂", raw_index=i + 1)
        txn.category = LIFE
        txns.append(txn)
    report = audit.audit([], txns)
    assert not _findings(report, model.CODE_AMOUNT_OUTLIER)


def test_source_warnings_become_findings():
    src = model.SourceFile(path="26.9/broken.csv", source=model.SOURCE_ALIPAY,
                           rows=[], header_row_index=24,
                           warnings=["第 7 行金额无法解析", "编码回落 gb18030"])
    report = audit.audit([src], [])

    found = _findings(report, model.CODE_PARSE_WARNING)
    assert len(found) == 1
    assert found[0].level == model.LEVEL_WARN
    assert "broken.csv" in found[0].message
    assert found[0].detail["warnings"] == src.warnings


# --------------------------------------------------------------------------
# 只读约束 / 确定性 / 幂等
# --------------------------------------------------------------------------
def test_audit_only_appends_flags():
    txn = T("2026-09-30 15:35:00", model.DIR_NEUTRAL, 4450.0, status="交易关闭",
            counterparty="183******27", product="退款订单")
    txn.category = "购物"
    txn.confidence = 0.87
    txn.reason = "规则[购物·电商与零售]"
    before = (txn.amount, txn.time, txn.direction, txn.category, txn.confidence,
              txn.reason, tuple(txn.candidates), txn.note, txn.status, txn.txn_id)
    report = audit.audit([], [txn])

    after = (txn.amount, txn.time, txn.direction, txn.category, txn.confidence,
             txn.reason, tuple(txn.candidates), txn.note, txn.status, txn.txn_id)
    assert after == before
    assert model.FLAG_CLOSED in txn.flags
    assert report.findings


def test_audit_is_deterministic_and_idempotent():
    def build():
        one = T("2025-09-11 14:17:51", model.DIR_EXPENSE, 8.0,
                counterparty=A5_PARTY, product=A5_PRODUCT, raw_index=4)
        two = T("2025-09-11 14:17:51", model.DIR_EXPENSE, 8.0,
                counterparty=A5_PARTY, product=A5_PRODUCT, raw_index=39)
        closed = T("2026-09-30 15:35:00", model.DIR_NEUTRAL, 4450.0,
                   status="交易关闭", counterparty="183******27", raw_index=1)
        return [one, two, closed]

    first = build()
    report_a = audit.audit([], first)
    report_b = audit.audit([], first)          # 第二次调用：标记不得重复
    assert report_a.to_dict() == report_b.to_dict()
    for txn in first:
        assert len(txn.flags) == len(set(txn.flags))

    second = build()
    report_c = audit.audit([], second)
    assert report_c.to_dict() == report_a.to_dict()


def test_audit_report_ok_semantics():
    empty = audit.audit([], [])
    assert empty.ok is True
    assert empty.findings == [] and empty.reconcile == []

    txn = T("2026-09-30 12:00:00", model.DIR_EXPENSE, 10.0, source_file="a.xlsx")
    src = _source([txn], 1, {model.DIR_EXPENSE: (2, 30.0)}, path="a.xlsx")
    bad = audit.audit([src], [txn])
    assert bad.ok is False
    assert any(f.level == model.LEVEL_ERROR for f in bad.findings)
    assert bad.by_level(model.LEVEL_ERROR) == _findings(bad, model.CODE_RECONCILE_MISMATCH)


def test_audit_module_has_no_third_party_imports():
    import inspect
    source = inspect.getsource(audit)
    for banned in ("openpyxl", "requests", "urllib", "httpx", "aiohttp", "socket"):
        assert banned not in source, f"audit.py 不应出现 {banned}"
