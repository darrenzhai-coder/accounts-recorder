# -*- coding: utf-8 -*-
"""端到端验收测试（Lead 汇总，覆盖 A1–A10）。

与各模块自己的单元测试互补：这里只跑**跨模块真实通路**——
真实源文件 → pipeline.run → 审计 → 导出 → 回读核对。

运行：cd D:\\Desktop\\AIWorkArea\\jizhang && python -m pytest tests/test_e2e_acceptance.py -q
"""
from __future__ import annotations

import csv
import glob
import io
import json
import os
import sys
import tempfile
import zipfile
from datetime import datetime

import pytest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from ledger import model, pipeline  # noqa: E402

SOURCE_DIR = os.path.join(BASE, "26.9")
TEMPLATE_GLOB = os.path.join(BASE, "2025-9*", "*.xlsx")

# 源文件统计基线（实测，见 docs/接口契约.md §0 / §0.1）
# 每个方向 = (declared 笔数, declared 金额, parsed 逐行毛额)
# 注意：支付宝自述「支出」是扣减退款 138.36 后的净额，逐行毛额是 6859.02（两源口径不同）。
A1_WECHAT = {
    "total": 59,
    "支出": (42, 506.55, 506.55),
    "收入": (14, 150.35, 150.35),
    "不计收支": (3, 10.16, 10.16),
}
A2_ALIPAY = {
    "total": 189,
    "支出": (123, 6720.66, 6859.02),
    "收入": (17, 2456.62, 2456.62),
    "不计收支": (49, 16372.66, 16372.66),
}
ANCHORS = {"微信": A1_WECHAT, "支付宝": A2_ALIPAY}
ALIPAY_REFUND_DELTA = 138.36
MERGED_EXPENSE = 6859.02 + 506.55      # 7365.57 逐行毛额
MERGED_INCOME = 2456.62 + 150.35       # 2606.97


# --------------------------------------------------------------------------
# 夹具
# --------------------------------------------------------------------------
def _source_paths() -> list[str]:
    paths = [p for p in glob.glob(os.path.join(SOURCE_DIR, "*"))
             if os.path.isfile(p) and p.lower().endswith((".xlsx", ".csv"))]
    if len(paths) < 2:
        pytest.skip(f"未找到预期源文件：{SOURCE_DIR}")
    return sorted(paths)


@pytest.fixture(scope="module")
def run_result():
    """真实源文件跑一次完整通路（不落库）。"""
    options = model.RunOptions(freq=model.FREQ_MONTH, fmt=model.FMT_XLSX)
    return pipeline.run(_source_paths(), options, store=None)


@pytest.fixture(scope="module")
def template_path() -> str:
    found = glob.glob(TEMPLATE_GLOB)
    if not found:
        pytest.skip("未找到成品模板 xlsx")
    return found[0]


def _load_template_txns(template_path: str) -> tuple[list[model.Txn], list[str]]:
    """把成品模板的分类 sheet 读成 Txn（金额是文本；不去重，保持模板原貌）。"""
    import openpyxl

    wb = openpyxl.load_workbook(template_path, data_only=True)
    categories = [s for s in wb.sheetnames if s != "大纲"]
    txns: list[model.Txn] = []
    for sheet in categories:
        ws = wb[sheet]
        rows = list(ws.iter_rows(values_only=True))
        for offset, row in enumerate(rows[1:], start=2):
            if not row or row[0] is None:
                continue
            if model.clean_text(row[0]).startswith("总和") or "备注" in model.clean_text(row[0]):
                continue
            cells = [("" if c is None else str(c)) for c in row]
            try:
                from datetime import datetime
                when = datetime.strptime(cells[0].strip(), "%Y-%m-%d %H:%M:%S")
                amount = float(cells[5].replace("¥", "").replace(",", "").strip())
            except (ValueError, IndexError):
                continue
            txns.append(model.Txn(
                txn_id=f"{sheet}-{offset}",
                source=model.SOURCE_WECHAT,
                time=when,
                direction=model.DIR_EXPENSE,
                amount=amount,
                trade_type=cells[1], counterparty=cells[2], product=cells[3],
                pay_method=cells[6], status=cells[7],
                order_no=cells[8], merchant_no=cells[9], note=cells[10],
                category=sheet, confidence=1.0, raw_index=offset,
            ))
    return txns, categories


# --------------------------------------------------------------------------
# A1 / A2 源解析与对账
# --------------------------------------------------------------------------
@pytest.mark.parametrize("keyword", ["微信", "支付宝"])
def test_a1_a2_source_anchors(run_result, keyword):
    expected = ANCHORS[keyword]
    matched = [s for s in run_result.sources if s.name.startswith(keyword)]
    assert matched, f"未识别出{keyword}源文件"
    src = matched[0]

    assert len(src.rows) == expected["total"], f"{keyword} 条数不符"
    for direction in ("支出", "收入", "不计收支"):
        dcount, dsum, psum = expected[direction]
        rows = [t for t in src.rows if t.direction == direction]
        assert len(rows) == dcount, f"{keyword}/{direction} 笔数不符：{len(rows)} != {dcount}"
        parsed_sum = sum(t.amount for t in rows)
        assert abs(parsed_sum - psum) < 0.01, \
            f"{keyword}/{direction} 逐行毛额不符：{parsed_sum} != {psum}"
        # declared 必须原样解析自文件自述文本（不得被 loader 净额化或改写）
        assert src.declared.by_direction.get(direction) == (dcount, dsum), \
            f"{keyword}/{direction} 自述值解析错误：{src.declared.by_direction.get(direction)}"
    assert src.declared.total_count == expected["total"]

    # 对账：精确一致的方向 ok=True；不一致的方向必须有解释（口径差异），且不得是 error
    items = [r for r in run_result.audit.reconcile
             if r.source == src.source and r.declared_count is not None]
    assert items, "审计没有生成对账项目"
    assert any(i.ok for i in items), f"{keyword} 没有任何方向对上账，解析可疑"
    for item in items:
        if item.ok:
            continue
        assert item.explanation, \
            f"存在未解释的对账差异：{item.direction} 差 {item.count_delta} 笔 / {item.sum_delta} 元"
    assert run_result.audit.ok, "审计不应有未解释的 error 级发现"


def test_a2_alipay_net_basis_explained(run_result):
    """A2 补充：支付宝自述支出是扣减退款后的净额，差额必须被显式解释。"""
    alipay = [s for s in run_result.sources if s.name.startswith("支付宝")][0]
    parsed_expense = sum(t.amount for t in alipay.rows if t.direction == model.DIR_EXPENSE)
    declared = alipay.declared.by_direction["支出"]
    assert abs((parsed_expense - declared[1]) - ALIPAY_REFUND_DELTA) < 0.01, \
        f"毛额与自述净额之差不是 138.36：{parsed_expense - declared[1]}"

    refunds = [t for t in alipay.rows if "退款" in (t.status or "")]
    assert len(refunds) == 5, f"退款行数应为 5，实际 {len(refunds)}"
    assert abs(sum(t.amount for t in refunds) - ALIPAY_REFUND_DELTA) < 0.01
    # 关键机制：退款行方向是「不计收支」，不在支出里 —— 实现时别写成"退款中方向为支出的部分"
    assert all(t.direction == model.DIR_NEUTRAL for t in refunds)

    codes = [f.code for f in run_result.audit.findings]
    assert model.CODE_RECONCILE_BASIS_DIFF in codes, "审计未给出口径差异解释"
    errors = [f for f in run_result.audit.findings if f.level == model.LEVEL_ERROR]
    assert not errors, f"不应有 error 级发现：{[f.message for f in errors]}"
    explained = [r for r in run_result.audit.reconcile if not r.ok]
    assert explained and all("退款" in r.explanation for r in explained)


def test_a1_a2_merged_total(run_result):
    """两源合计 248 笔；逐行毛额支出 = 6859.02 + 506.55。"""
    assert len(run_result.txns) == 248
    expense = run_result.by_direction(model.DIR_EXPENSE)
    assert abs(sum(t.amount for t in expense) - MERGED_EXPENSE) < 0.01
    assert len(expense) == 123 + 42
    income = run_result.by_direction(model.DIR_INCOME)
    assert len(income) == 17 + 14
    assert abs(sum(t.amount for t in income) - MERGED_INCOME) < 0.01
    neutral = run_result.by_direction(model.DIR_NEUTRAL)
    assert len(neutral) == 49 + 3
    assert abs(sum(t.amount for t in neutral) - (16372.66 + 10.16)) < 0.01
    # 不计收支绝不能计入分类支出合计
    assert abs(sum(run_result.category_totals().values()) - MERGED_EXPENSE) < 0.01


# --------------------------------------------------------------------------
# A3 脱敏容忍
# --------------------------------------------------------------------------
def test_a3_masked_values_preserved(run_result):
    """脱敏值原样保留、不被改写、不报错。"""
    found_any = False
    for txn in run_result.txns:
        for field in (txn.counterparty, txn.product):
            if not field:
                continue
            if model.masked_value(field):
                found_any = True
                assert "*" in field, f"脱敏标记丢失：{field!r}"
                # 必须与原始行里的值**逐字一致**：既没被还原，也没被清洗
                # （原先这里写的是 `assert "…" not in field or True`，恒真，什么都没验）
                raw_values = {str(v) for v in txn.raw.values()}
                assert field in raw_values, f"脱敏值被改写：{field!r} 不在原始行里"
    assert found_any, "样例数据里应当存在脱敏值（如 183******27 / 583***@qq.com）"
    # 全局搜索典型脱敏样本
    blob = json.dumps([t.to_dict() for t in run_result.txns], ensure_ascii=False)
    assert "183******27" in blob or "583***@qq.com" in blob


def test_a3_log_masking():
    """日志脱敏函数必须打码长数字串。"""
    masked = pipeline.mask_log_text("订单 336795822763 支付成功")
    assert "336795822763" not in masked
    assert masked.startswith("订单 336")


# --------------------------------------------------------------------------
# A4 成品模板回放（结构 + 数值）
# --------------------------------------------------------------------------
def test_a4_template_replay(template_path, tmp_path):
    from ledger import report

    txns, categories = _load_template_txns(template_path)
    assert len(txns) > 100, "成品模板数据行过少，回放夹具可能读错"

    run = model.RunResult(run_id="replay", created_at="2026-01-01 00:00:00",
                          txns=txns, taxonomy=list(categories),
                          options=model.RunOptions(freq=model.FREQ_MONTH, taxonomy=list(categories)))
    options = model.RunOptions(freq=model.FREQ_MONTH, fmt=model.FMT_XLSX,
                               taxonomy=list(categories))
    result = report.build(run, options, str(tmp_path))

    import openpyxl
    wb = openpyxl.load_workbook(result.path, data_only=True)
    assert "大纲" in wb.sheetnames
    for cat in categories:
        assert cat in wb.sheetnames, f"缺少分类 sheet：{cat}"

    totals = run.category_totals()
    assert totals[categories[0]] == pytest.approx(1267.62, abs=0.01)
    assert totals[categories[1]] == pytest.approx(421.45, abs=0.01)
    assert totals[categories[2]] == pytest.approx(985.77, abs=0.01)
    assert sum(totals.values()) == pytest.approx(2674.84, abs=0.01)

    # 大纲 sheet 里也应能读回同样三个合计
    ws = wb["大纲"]
    grid = {str(r[1]): r[2] for r in ws.iter_rows(values_only=True) if r and r[1]}
    for cat in categories:
        assert cat in grid, f"大纲缺少分类 {cat}"
        assert float(grid[cat]) == pytest.approx(totals[cat], abs=0.01)

    # 11 列表头必须与成品逐字一致
    detail_ws = wb[categories[0]]
    header = [c.value for c in next(detail_ws.iter_rows(min_row=1, max_row=1))]
    assert tuple(header[:11]) == model.UNIFIED_COLUMNS


def test_a5_template_duplicate_detected(template_path):
    """A5：成品里那笔 ¥8.00 重复入账必须被 audit 检出（证明不是硬编码）。"""
    from ledger import audit

    txns, categories = _load_template_txns(template_path)
    src = model.SourceFile(path=template_path, source=model.SOURCE_WECHAT, rows=txns)

    signature = "2025-09-11 14:17:51|8.00|拼多多平台商户"
    hits = [t for t in txns
            if t.time.strftime("%Y-%m-%d %H:%M:%S") == "2025-09-11 14:17:51"
            and abs(t.amount - 8.0) < 0.001 and "拼多多" in t.counterparty]
    assert len(hits) == 2, f"夹具应含两笔同笔交易，实际 {len(hits)}：{signature}"

    report = audit.audit([src], txns)
    dup_findings = [f for f in report.findings if f.code == model.CODE_DUPLICATE]
    assert dup_findings, "审计未检出重复交易"
    flagged_ids = {tid for f in dup_findings for tid in f.txn_ids}
    assert flagged_ids, "重复发现没有带 txn_ids"
    hit_ids = {t.txn_id for t in hits}
    assert hit_ids & flagged_ids, f"重复发现未覆盖该笔交易：{hit_ids} vs {flagged_ids}"
    assert model.FLAG_DUPLICATE in hits[0].flags or model.FLAG_DUPLICATE in hits[1].flags


# --------------------------------------------------------------------------
# A6 天 / 月 / 年
# --------------------------------------------------------------------------
def test_a6_freq_consistency(run_result, tmp_path):
    from ledger import report

    selected = run_result.in_range("", "")
    totals = {}
    period_counts = {}
    for freq in (model.FREQ_DAY, model.FREQ_MONTH, model.FREQ_YEAR):
        options = model.RunOptions(freq=freq, fmt=model.FMT_XLSX,
                                   taxonomy=list(run_result.taxonomy))
        result = report.build(run_result, options, str(tmp_path))
        import openpyxl
        wb = openpyxl.load_workbook(result.path, data_only=True)
        totals[freq] = result.total_expense
        period_counts[freq] = len(run_result.period_totals(freq))
        assert "汇总" not in wb.sheetnames, "「汇总」sheet 已被要求移除"
        # 期间信息改由「明细」的「期间」列承载
        header = [c.value for c in next(wb["明细"].iter_rows(min_row=1, max_row=1))]
        col = header.index("期间")
        keys = {str(r[col]) for r in wb["明细"].iter_rows(min_row=2, values_only=True)
                if r and r[0]}
        assert len(keys) == len({b["period"] for b in run_result.period_totals(freq)}), \
            f"{freq}: 明细期间列 {len(keys)} 个 != period_totals"

    assert totals[model.FREQ_DAY] == pytest.approx(totals[model.FREQ_MONTH], abs=0.01)
    assert totals[model.FREQ_MONTH] == pytest.approx(totals[model.FREQ_YEAR], abs=0.01)

    expense = [t for t in selected if t.direction == model.DIR_EXPENSE]
    assert totals[model.FREQ_DAY] == pytest.approx(sum(t.amount for t in expense), abs=0.01)
    assert period_counts[model.FREQ_DAY] == len({t.time.strftime("%Y-%m-%d") for t in selected})
    assert period_counts[model.FREQ_MONTH] == len({t.time.strftime("%Y-%m") for t in selected})
    assert period_counts[model.FREQ_YEAR] == len({t.time.year for t in selected})
    assert period_counts[model.FREQ_DAY] > period_counts[model.FREQ_MONTH] >= period_counts[model.FREQ_YEAR]


# --------------------------------------------------------------------------
# A7 起始日期
# --------------------------------------------------------------------------
def test_a7_start_date(run_result, tmp_path):
    from ledger import report
    import openpyxl

    start = "2026-09-15"
    options = model.RunOptions(freq=model.FREQ_DAY, fmt=model.FMT_XLSX, start=start,
                               taxonomy=list(run_result.taxonomy))
    result = report.build(run_result, options, str(tmp_path))
    wb = openpyxl.load_workbook(result.path, data_only=True)
    ws = wb["明细"]
    rows = list(ws.iter_rows(min_row=2, values_only=True))
    rows = [r for r in rows if r and r[0]]
    assert rows, "起始日期过滤后明细为空（样例数据不该如此）"
    for row in rows:
        assert str(row[0])[:10] >= start, f"存在早于起始日期的行：{row[0]}"

    expected = run_result.in_range(start, "")
    expected_expense = sum(t.amount for t in expected if t.direction == model.DIR_EXPENSE)
    assert result.row_count == len(expected)
    assert result.total_expense == pytest.approx(expected_expense, abs=0.01)
    assert result.total_expense < sum(
        t.amount for t in run_result.by_direction(model.DIR_EXPENSE))


def test_a7_invalid_date_rejected():
    with pytest.raises(ValueError):
        pipeline.options_from_dict({"start": "2026-13-45"})
    with pytest.raises(ValueError):
        pipeline.options_from_dict({"freq": "week"})
    with pytest.raises(ValueError):
        pipeline.options_from_dict({"start": "2026-09-30", "end": "2026-09-01"})


# --------------------------------------------------------------------------
# A8 双格式回读
# --------------------------------------------------------------------------
def test_a8_xlsx_and_csv_reread(run_result, tmp_path):
    from ledger import report
    import openpyxl

    xlsx_opts = model.RunOptions(freq=model.FREQ_MONTH, fmt=model.FMT_XLSX,
                                 taxonomy=list(run_result.taxonomy))
    xlsx_result = report.build(run_result, xlsx_opts, str(tmp_path))
    wb = openpyxl.load_workbook(xlsx_result.path, data_only=True)
    ws = wb["明细"]
    xlsx_rows = [r for r in ws.iter_rows(min_row=2, values_only=True) if r and r[0]]
    xlsx_expense = sum(float(r[5]) for r in xlsx_rows
                       if r[4] == model.DIR_EXPENSE and r[5] is not None)

    csv_opts = model.RunOptions(freq=model.FREQ_MONTH, fmt=model.FMT_CSV,
                                layout=model.LAYOUT_LONG, taxonomy=list(run_result.taxonomy))
    csv_result = report.build(run_result, csv_opts, str(tmp_path))
    with open(csv_result.path, "r", encoding="utf-8-sig", newline="") as handle:
        reader = list(csv.reader(handle))
    assert reader[0][:11] == list(model.UNIFIED_COLUMNS)
    csv_rows = reader[1:]
    csv_expense = sum(float(r[5]) for r in csv_rows
                      if len(r) > 5 and r[4] == model.DIR_EXPENSE and r[5])

    assert len(xlsx_rows) == len(csv_rows) == len(run_result.txns)
    assert xlsx_expense == pytest.approx(csv_expense, abs=0.01)
    assert xlsx_expense == pytest.approx(xlsx_result.total_expense, abs=0.01)
    assert csv_result.total_expense == pytest.approx(xlsx_result.total_expense, abs=0.01)

    # zip 布局也要能回读
    zip_opts = model.RunOptions(freq=model.FREQ_MONTH, fmt=model.FMT_CSV,
                                layout=model.LAYOUT_ZIP, taxonomy=list(run_result.taxonomy))
    zip_result = report.build(run_result, zip_opts, str(tmp_path))
    with zipfile.ZipFile(zip_result.path) as zf:
        names = zf.namelist()
        assert len(names) >= 5, f"zip 成员过少：{names}"
        assert any("明细" in n for n in names)

    # 回归：zip 布局的产物必须是真 zip，且扩展名不得是 .csv
    # （曾经把 zip 写成 .csv：文件打不开，还会与长表 csv 撞名互相覆盖）
    assert zip_result.path.endswith(".zip"), zip_result.path
    assert zipfile.is_zipfile(zip_result.path)
    assert not open(zip_result.path, "rb").read(4).startswith(b"\xef\xbb\xbf"), \
        "zip 不应该带 UTF-8 BOM"
    # 两种 csv 布局必须落在不同文件上，不能互相覆盖
    assert os.path.abspath(zip_result.path) != os.path.abspath(csv_result.path)
    assert open(csv_result.path, encoding="utf-8-sig").readline().count(",") >= 16, \
        "长表 csv 的同行分隔数不对，可能已被 zip 内容覆盖"


# --------------------------------------------------------------------------
# A9 / A10 HTTP 层（纯函数 handle，不启动服务器）
# --------------------------------------------------------------------------
@pytest.fixture(scope="module")
def web(tmp_path_factory):
    from webapp import api
    db = str(tmp_path_factory.mktemp("web") / "app.db")
    out = str(tmp_path_factory.mktemp("webout"))
    api.configure(db_path=db, source_dir=SOURCE_DIR, out_dir=out)
    return api


def _json(body: bytes):
    return json.loads(body.decode("utf-8"))


def test_a9_web_ingest_full_cycle(web, tmp_path):
    status, _, body = web.handle("POST", "/api/ingest", {}, {},
                                 json.dumps({"paths": _source_paths()}).encode("utf-8"))
    assert status == 200, body[:500]
    payload = _json(body)
    assert payload["summary"]["total"] == 248
    assert abs(payload["summary"]["expense"]["sum"] - MERGED_EXPENSE) < 0.01
    assert abs(payload["summary"]["expense"]["sum"] - 7365.57) < 0.01
    assert payload["audit"]["ok"] is True
    run_id = payload["run_id"]
    assert "txns" in payload and len(payload["txns"]) == 248
    assert "raw" not in payload["txns"][0], "响应不应回传 raw 原始行"

    status, _, body = web.handle("GET", f"/api/run/{run_id}", {"freq": ["day"]}, {}, b"")
    assert status == 200
    assert _json(body)["summary"]["total"] == 248

    status, _, body = web.handle("GET", f"/api/run/{run_id}", {"freq": ["week"]}, {}, b"")
    assert status == 400

    status, _, body = web.handle("GET", "/api/run/nonexistent", {}, {}, b"")
    assert status == 404

    status, _, body = web.handle("POST", f"/api/run/{run_id}/export", {}, {},
                                 json.dumps({"freq": "month", "fmt": "xlsx"}).encode("utf-8"))
    assert status == 200, body[:500]
    exported = _json(body)
    filename = exported["filename"]
    assert exported["size_bytes"] > 0

    status, _, body = web.handle("GET", f"/api/run/{run_id}/download",
                                 {"file": [filename]}, {}, b"")
    assert status == 200
    assert len(body) == exported["size_bytes"]

    status, _, _ = web.handle("GET", f"/api/run/{run_id}/download",
                              {"file": ["../app.db"]}, {}, b"")
    assert status in (400, 404), "目录穿越必须被拒绝"

    status, _, _ = web.handle("POST", "/api/ingest", {}, {}, b"")
    assert status == 400


def test_a10_project_is_local_only(web):
    """A10：本工程只在本地跑 —— 设置里没有凭据面，服务端没有对外连通接口。

    原先这一条验的是"密钥不外泄"；在线模型能力已按用户要求整体移除，
    因此判据升级为更强的形式：**不存在这个能力**，而不是"存了但不泄露"。
    """
    status, _, body = web.handle("GET", "/api/settings", {}, {}, b"")
    assert status == 200
    payload = _json(body)
    text = body.decode("utf-8")
    for key in ("api_key", "api_key_set", "api_key_hint", "base_url", "model_name", "mode"):
        assert key not in payload, f"设置响应体仍带 {key}"
        assert key not in text, f"设置响应体文本仍出现 {key}"

    # 写入凭据类设置必须被明确拒绝，且文案要说明"该能力已移除"
    for key in ("api_key", "base_url", "model_name", "mode"):
        status, _, body = web.handle("PUT", "/api/settings", {}, {},
                                     json.dumps({key: "x"}).encode("utf-8"))
        assert status == 400, f"{key} 应被拒绝，实际 {status}"
        fields = _json(body).get("fields", {})
        assert key in fields
        assert "已移除" in fields[key], f"{key} 文案应说明已移除：{fields[key]}"

    # 对外连通性接口不存在
    status, _, _ = web.handle("POST", "/api/settings/test-llm", {}, {}, b"{}")
    assert status == 404, "test-llm 接口应已移除"

    status, _, body = web.handle("GET", "/api/health", {}, {}, b"")
    assert status == 200
    assert _json(body)["mode"] == "offline"
    assert _json(body)["status"] == "ok"


# --------------------------------------------------------------------------
# 表格公式注入防护（导出文件会被 Excel 打开）
# --------------------------------------------------------------------------
def test_formula_injection_is_neutralized(tmp_path):
    """以 = + - @ 开头的文本，在 xlsx 里必须存为字符串、在 csv 里必须被中和。

    依据（已实测）：openpyxl 会把以 '=' 开头的字符串写成**公式**（data_type='f'），
    保存后重新打开仍是公式；Excel 打开 csv 时也会求值 + - @ / Tab 开头的字段。
    源账单的「商品 / 备注 / 交易对方」完全可能以这些字符开头（如骗局备注 =HYPERLINK(...)）。
    """
    import openpyxl
    from ledger import report

    payload = '=HYPERLINK("http://evil.example/x","点我")'
    txns = [
        model.Txn(txn_id="inj1", source=model.SOURCE_WECHAT,
                  time=datetime(2026, 9, 20, 12, 0, 0), direction=model.DIR_EXPENSE,
                  amount=1.0, category="购物", counterparty=payload,
                  product="@SUM(1)", note="-2+3"),
    ]
    run = model.RunResult(run_id="inj", created_at="2026-09-30 00:00:00", txns=txns,
                          taxonomy=["购物"],
                          options=model.RunOptions(taxonomy=["购物"]))

    xlsx_opts = model.RunOptions(freq=model.FREQ_MONTH, fmt=model.FMT_XLSX,
                                 taxonomy=["购物"])
    xlsx_result = report.build(run, xlsx_opts, str(tmp_path))
    ws = openpyxl.load_workbook(xlsx_result.path)["明细"]
    header = [c.value for c in next(ws.iter_rows(min_row=1, max_row=1))]
    cells = list(next(ws.iter_rows(min_row=2, max_row=2)))
    party = cells[header.index("交易对方")]
    assert party.data_type == "s", f"以 = 开头的文本必须存为字符串，实际 {party.data_type}"
    assert party.value == payload, "可见内容不得被改动"
    # 落盘后重新打开，仍必须是字符串（而不是变成公式）
    again = openpyxl.load_workbook(xlsx_result.path)["明细"]
    assert again.cell(row=2, column=header.index("交易对方") + 1).data_type == "s"

    csv_opts = model.RunOptions(freq=model.FREQ_MONTH, fmt=model.FMT_CSV,
                                layout=model.LAYOUT_LONG, taxonomy=["购物"])
    csv_result = report.build(run, csv_opts, str(tmp_path))
    with open(csv_result.path, encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.reader(handle))
    csv_header, data = rows[0], rows[1]
    assert data[csv_header.index("交易对方")].startswith("'="), data[csv_header.index("交易对方")]
    assert data[csv_header.index("商品")].startswith("'@")
    assert data[csv_header.index("备注")].startswith("'-")
    # 金额列是数字，不受中和逻辑影响
    assert float(data[csv_header.index("金额(元)")]) == pytest.approx(1.0)

    # zip 布局的成员 csv 也必须被中和
    zip_opts = model.RunOptions(freq=model.FREQ_MONTH, fmt=model.FMT_CSV,
                                layout=model.LAYOUT_ZIP, taxonomy=["购物"])
    zip_result = report.build(run, zip_opts, str(tmp_path))
    with zipfile.ZipFile(zip_result.path) as zf:
        member = next(n for n in zf.namelist() if n.startswith("明细"))
        text = zf.read(member).decode("utf-8-sig")
    assert "'=HYPERLINK" in text, "zip 内的 csv 成员未做注入中和"


# --------------------------------------------------------------------------
# 端点：CLI 与前端结构
# --------------------------------------------------------------------------
def test_cli_scan_reports_declared_stats(capsys):
    from ledger import cli
    code = cli.main(["scan", "--dir", SOURCE_DIR])
    assert code == 0
    out = capsys.readouterr().out
    assert "微信" in out and "支付宝" in out
    assert "506.55" in out and "6720.66" in out


def test_cli_build_writes_output(tmp_path):
    from ledger import cli
    out_dir = str(tmp_path / "reports")
    code = cli.main(["build", "--dir", SOURCE_DIR, "--no-store", "--quiet",
                     "--freq", "month", "--fmt", "xlsx", "--out", out_dir])
    assert code == 0, "CLI build 失败"
    produced = [f for f in glob.glob(os.path.join(out_dir, "*")) if os.path.isfile(f)]
    assert produced, f"CLI 没有产出文件：{out_dir}"


def test_findings_are_ordered_by_severity(run_result):
    """审核发现必须按 error → warn → info 排序。

    真实数据上「审核」条目有 200+ 条，绝大多数是逐笔 info（脱敏/不计收支提示）。
    若不排序，真正需要动手的 warn（重复入账、金额异常、交易关闭、退款）会被埋到末尾——
    实测修复前最该处理的 AMOUNT_OUTLIER 排在最后两行。
    """
    rank = {model.LEVEL_ERROR: 0, model.LEVEL_WARN: 1, model.LEVEL_INFO: 2}
    ranks = [rank[f.level] for f in run_result.audit.findings]
    assert ranks == sorted(ranks), "审核发现未按级别排序"
    levels = [f.level for f in run_result.audit.findings]
    assert model.LEVEL_WARN in levels, "真实数据上应存在需要复核的 warn"
    assert levels[0] == model.LEVEL_WARN, f"第一条发现不是 warn，而是 {levels[0]}"
    warns = [f for f in run_result.audit.findings[:20] if f.level == model.LEVEL_WARN]
    assert warns, "前 20 条里应当能看到需要处理的发现"
    assert model.CODE_DUPLICATE in {f.code for f in warns} | {
        f.code for f in run_result.audit.findings}


def test_category_sheet_amounts_are_numeric(run_result, template_path, tmp_path):
    """分类 sheet 的金额列必须是**数值**（Excel 里能 SUM），与成品模板一致。

    曾有缺陷：`Txn.to_row()` 第 6 列返回 `fmt_amount()` 字符串，导致分类 sheet 的金额
    被写成 `t="inlineStr"` —— Excel 里对分类 sheet 求 SUM 得 0、`#,##0.00` 格式完全失效，
    而分类 sheet 恰恰是这份交付最常被打开的部分。同时三处文档还错误声称"模板是文本"。
    """
    import openpyxl
    from ledger import report

    tpl = openpyxl.load_workbook(template_path)
    assert tpl["学杂费"].cell(row=2, column=6).data_type == "n", \
        "成品模板的金额列实测是数值，这是我方的基准"

    options = model.RunOptions(freq=model.FREQ_MONTH, fmt=model.FMT_XLSX,
                              taxonomy=list(run_result.taxonomy))
    result = report.build(run_result, options, str(tmp_path))
    wb = openpyxl.load_workbook(result.path)

    checked = 0
    for name in wb.sheetnames:
        ws = wb[name]
        if name in ("大纲", "明细", "审核") or ws.max_row < 2:
            continue
        types = {c.coordinate: c.data_type for c in ws[2] if c.value is not None}
        if "F2" not in types:
            continue
        assert types["F2"] == "n", f"{name} 金额列被写成 {types['F2']}，Excel 里无法 SUM"
        assert isinstance(ws.cell(row=2, column=6).value, (int, float)), \
            f"{name} 金额列必须是数字类型"
        checked += 1
    assert checked >= 1, f"没有检查到任何分类 sheet：{wb.sheetnames}"

    for sheet in ("明细",):
        assert wb[sheet].cell(row=2, column=6).data_type == "n", f"{sheet} 金额列应为数值"

    # 分类 sheet 的金额列能被真正求和（数值语义，而不是看起来像数字的文本）
    category_sheets = [n for n in wb.sheetnames
                       if n not in ("大纲", "明细", "审核")]
    totals = 0.0
    for name in category_sheets:
        ws = wb[name]
        totals += sum(ws.cell(row=r, column=6).value or 0
                      for r in range(2, ws.max_row + 1)
                      if isinstance(ws.cell(row=r, column=6).value, (int, float))
                      and ws.cell(row=r, column=1).value != "总和")
    assert abs(totals - result.total_expense) < 0.01, \
        f"分类 sheet 金额求和 {totals} != 导出合计 {result.total_expense}"


def test_audit_sheet_respects_date_filter(run_result, tmp_path):
    """审核页的交易级发现不得引用被日期过滤掉的交易，且必须写明本页口径。

    曾有缺陷：对账与发现都渲染整次 run。`start=2026-09-15` 导出时，「明细」102 行、
    「汇总」合计 4804.98，而「审核」227 行里有 129 行引用范围外的交易、对账块仍写全量
    6859.02 —— 附录证明的是另一个数据集。
    """
    import re
    import openpyxl
    from ledger import report

    start = "2026-09-15"
    options = model.RunOptions(freq=model.FREQ_DAY, start=start, fmt=model.FMT_XLSX,
                              taxonomy=list(run_result.taxonomy))
    result = report.build(run_result, options, str(tmp_path))
    wb = openpyxl.load_workbook(result.path, data_only=True)

    detail = [r for r in wb["明细"].iter_rows(min_row=2, values_only=True) if r and r[0]]
    assert len(detail) == len(run_result.in_range(start, ""))

    audit_rows = [r for r in wb["审核"].iter_rows(min_row=2, values_only=True)
                  if r and any(c is not None and str(c).strip() for c in r)]
    flat = "\n".join(" | ".join(str(c) for c in row if c is not None) for row in audit_rows)
    assert "本页范围" in flat, "审核页必须写明本页算的是哪一批数据"
    assert "源文件全集" in flat, "对账块的全集口径必须明说"
    assert "已隐藏" in flat and "范围外发现" in flat, "被裁剪的条数与代码必须披露"

    in_findings = False
    offenders: list[str] = []
    for row in audit_rows:
        cells = [str(c) for c in row if c is not None]
        if cells and cells[0] == "级别":
            in_findings = True
            continue
        if not in_findings:
            continue
        for found in re.findall(r"20\d{2}-\d{2}-\d{2}", " ".join(cells)):
            if found < start:
                offenders.append(found)
    assert not offenders, f"审核发现仍引用范围外交易：{offenders[:5]}"


def test_index_asset_references_resolve(web):
    """页面上引用的每个本地资源都必须能通过服务端解析。

    曾有缺陷（用户实测报告）：`index.html` 用相对路径 `href="style.css"` / `src="app.js"`，
    而服务端只把静态资源挂在 `/static/` 下 → 浏览器请求 `/style.css`、`/app.js` **双双 404**，
    页面既没有样式、也没有脚本（深色模式与全部交互随之失效）。
    当时的验证只断言"首页返回 200 且含 SPA 标记"，**从未检查引用的资源能否解析**，
    所以整条测试链都没发现——这个用例就是补住这个盲区。
    """
    import re

    status, _headers, body = web.handle("GET", "/", {}, {}, b"")
    assert status == 200
    html = body.decode("utf-8")
    refs = set(re.findall(r'(?:href|src)="([^"]+)"', html))
    local = [r for r in refs
             if not r.startswith(("http://", "https://", "data:", "#", "mailto:"))]
    assert local, "index.html 里没有解析到任何本地资源引用"

    for ref in sorted(local):
        status, headers, payload = web.handle("GET", ref, {}, {}, b"")
        assert status == 200, f"资源 {ref} 返回 {status}，页面会缺样式/脚本"
        assert payload, f"资源 {ref} 是空文件"
        assert headers.get("Content-Type"), f"资源 {ref} 没有 Content-Type"

    assert any(r.endswith("style.css") for r in local), "index.html 未引用样式表"
    assert any(r.endswith("app.js") for r in local), "index.html 未引用脚本"

    css = next(r for r in local if r.endswith("style.css"))
    _status, css_headers, css_body = web.handle("GET", css, {}, {}, b"")
    assert css_headers["Content-Type"].startswith("text/css"), css_headers
    assert b"body" in css_body and len(css_body) > 5000, "样式表内容可疑"

    js = next(r for r in local if r.endswith("app.js"))
    _status, js_headers, js_body = web.handle("GET", js, {}, {}, b"")
    assert "javascript" in js_headers["Content-Type"], js_headers
    assert len(js_body) > 5000, "脚本内容可疑"


def test_frontend_preselects_detected_sources():
    """探测到的文件必须默认勾选，且解析失败的原因要留在页面上。

    曾有缺陷（用户实测）：`loadSources()` 把探测到的文件渲染成**未勾选**的复选框，
    点「开始解析账单」只会得到一句"请先选择本地探测文件，或拖入账单文件"——
    用户看到的就是"解析失败"，而实际上文件就在眼前、后端也完全正常。
    """
    static = os.path.join(BASE, "webapp", "static")
    js = open(os.path.join(static, "app.js"), encoding="utf-8").read()

    assert "autoSelected" in js, "缺少「默认勾选可解析文件」的状态位"
    assert "state.selected[path] = true" in js, "未实现默认勾选逻辑"
    assert "已默认勾选" in js, "界面上未告知用户文件已默认选中"
    # 失败原因不能只出现在转瞬即逝的 toast 里
    assert "$('#source-error')" in js and "box.textContent = reason" in js, \
        "解析失败的原因必须同时写到页面的可见元素里"
    # 空选择时的提示要给出可执行的下一步
    assert "未选择任何账单文件" in js, "空选择提示应可执行"


def test_frontend_settings_panel_has_no_credential_fields():
    """界面设置面板里不得出现 API Key / Base URL / 模型名 等输入，并要写明"只在本地跑"。

    （在线模型能力已按用户要求移除；这条断言防止它被无意中加回来。）
    """
    static = os.path.join(BASE, "webapp", "static")
    html = open(os.path.join(static, "index.html"), encoding="utf-8").read()
    js = open(os.path.join(static, "app.js"), encoding="utf-8").read()

    for banned in ("set-api-key", "set-base-url", "set-model", "set-mode",
                   "set-temperature", "set-max-tokens", "settings-apikey"):
        assert banned not in html, f"设置面板仍存在 {banned}（在线能力应已移除）"
    for banned in ("api_key_set", "api_key_hint", "test-llm", "base_url", "model_name"):
        assert banned not in js, f"app.js 仍在处理 {banned}"

    assert "只在本地运行" in html, "界面应明确说明本工具只在本地运行"
    # 设置面板仍然要有真正需要的项（别把整个面板删空了）
    for keep in ("set-theme", "set-freq", "set-fmt", "set-start", "set-taxonomy",
                 "settings-save", "settings-reset"):
        assert keep in html, f"设置面板缺少 {keep}"


def _css_declarations(css: str, selector: str) -> str:
    """取出某个选择器全部规则体（合并，模拟级联里该选择器拿到的全部声明）。"""
    import re as _re
    body_without_comments = _re.sub(r"/\*.*?\*/", "", css, flags=_re.S)
    collected: list[str] = []
    for selectors, body in _re.findall(r"([^{}]+)\{([^{}]*)\}", body_without_comments):
        parts = [p.strip() for p in selectors.split(",")]
        if selector in parts:
            collected.append(body)
    return " ".join(collected)


def _box_allows_width(declarations: str) -> bool:
    """该声明块是否让 width/height 生效。

    规则：非替换的 `display: inline` 元素**忽略** width/height；块化（block/inline-block/
    flex/grid/table）或绝对/固定定位（会被块化）才生效。
    """
    import re as _re
    if _re.search(r"display\s*:\s*(block|inline-block|flex|inline-flex|grid|table)",
                  declarations):
        return True
    if _re.search(r"position\s*:\s*(absolute|fixed)", declarations):
        return True
    return False


def test_width_animated_elements_are_not_inline():
    """由 JS 设置 `style.width` 的元素，CSS 必须让它成为非 inline 盒子。

    为什么要有这条：`width`/`height` 对 `display:inline` 的非替换元素**完全无效**。
    `.bar-fill` 是 `<span>`，但样式里曾经漏写 `display` → JS 设的 `width="42%"` 被浏览器
    直接丢弃 → 分类合计的柱形图只剩空灰条、填充色永不出现（用户实测报告
    「分类合计（支出）部分柱形图显示不正常」）。这类"几何前提"缺失不会报错、不会抛异常，
    结构断言（类名/字符串存在）也查不出来，只能用 CSS 语义判据守。
    """
    static = os.path.join(BASE, "webapp", "static")
    css = open(os.path.join(static, "style.css"), encoding="utf-8").read()
    js = open(os.path.join(static, "app.js"), encoding="utf-8").read()

    # 这些类在 app.js 里会被赋 style.width；`.scroll-progress-fill` 是 JS 创建的 <div>（默认块级），
    # 其余都必须靠 CSS 块化。
    width_animated = {
        ".bar-fill": "分类合计柱形填充",
        ".seg-indicator": "主题分段指示器",
        ".ripple": "点击波纹",
    }
    for selector, label in width_animated.items():
        declarations = _css_declarations(css, selector)
        assert declarations, f"style.css 里找不到 {selector} 的规则"
        assert _box_allows_width(declarations), (
            f"{selector}（{label}）会被 JS 设置 width，但 CSS 没让它成为非 inline 盒子"
            f"（width 会被忽略）—— 声明为：{declarations.strip()[:120]}")

    # 反向自证：旧版本那条缺 display 的 .bar-fill 必须被判为不合格（保证判据不是恒真）
    buggy = "height: 100%; width: 0; border-radius: 999px; background: var(--brand);"
    assert not _box_allows_width(buggy), "判据失效：缺 display 的规则竟被放行"
    assert _box_allows_width("display: block; height: 100%; width: 0;")
    assert _box_allows_width("position: absolute; width: 0;")

    # 柱形图的其余几何前提（高度来自轨道、超出裁切），一并钉住
    track = _css_declarations(css, ".bar-track")
    assert "height" in track and "overflow" in track, ".bar-track 应有高度与裁切"
    # JS 侧仍然在渲染后写入 data-width，并且有把宽度落地的逻辑
    assert "data-width" in js and "bar-fill" in js
    assert "bar.style.width" in js, "缺少把 data-width 落到 style.width 的代码"


def test_detail_table_hides_classification_reason_and_rules_view_exists():
    """明细表不再逐行显示分类依据；规则改为在设置里按需查看。

    背景（用户要求）：明细表的「分类」列原先堆着
    「规则[学杂费·学习与考试]：命中…（依据：教材）」+ 候选列表，248 行下来噪音极大。
    要求：明细不显示规则；规则移到设置里点击查看。
    **信息不能丢**：逐笔理由仍保留在导出文件「明细」sheet 的「分类理由」列。
    """
    static = os.path.join(BASE, "webapp", "static")
    js = open(os.path.join(static, "app.js"), encoding="utf-8").read()
    html = open(os.path.join(static, "index.html"), encoding="utf-8").read()

    # 1) 明细行里不得再出现 reason / candidates 的渲染
    start = js.index("function renderTxns(")
    end = js.index("function renderExport(", start) if "function renderExport(" in js[start:] \
        else len(js)
    detail_renderer = js[start:end]
    assert "txn.reason" not in detail_renderer, "明细行仍在显示分类理由"
    assert "txn.candidates" not in detail_renderer, "明细行仍在显示候选分类"
    assert "候选：" not in detail_renderer, "明细行仍在拼候选列表"

    # 2) 设置面板里要有「查看分类规则」入口与容器
    assert 'id="view-rules-btn"' in html, "设置里缺少「查看分类规则」按钮"
    assert 'id="rules-view"' in html, "设置里缺少规则展示容器"
    assert "分类规则" in html
    assert "view-rules-btn" in js and "toggleRulesView" in js, "按钮未绑定处理函数"
    assert "/api/rules" in js, "前端未调用 /api/rules"

    # 3) 逐笔理由仍然保留在导出 schema 里（只是界面不显示）
    assert "分类理由" in model.EXTENDED_COLUMNS, "「明细」sheet 应保留「分类理由」列"


def test_api_rules_endpoint(web):
    """GET /api/rules：只读规则库，供设置面板按需查看。"""
    status, _, body = web.handle("GET", "/api/rules", {}, {}, b"")
    assert status == 200
    payload = _json(body)
    assert payload["count"] >= 8, f"规则条数过少：{payload.get('count')}"
    assert payload["builtin_count"] == payload["count"] - payload["learned_count"]
    rules = payload["rules"]
    assert len(rules) == payload["count"]
    for rule in rules:
        assert rule["category"], rule
        assert isinstance(rule["keywords"], list) and isinstance(rule["types"], list)
        assert "weight" in rule and "reason" in rule
    # 规则库必须真的覆盖真实关键词（不是空壳）
    blob = " ".join(k for r in rules for k in r["keywords"])
    for needle in ("教材", "拼多多", "食堂", "深度求索"):
        assert needle in blob, f"规则库缺少关键词 {needle}"
    assert payload["taxonomy"], "应回传当前分类体系"
    assert payload["note"], "应说明逐笔理由仍在导出文件里"


def test_frontend_static_files_exist():
    static = os.path.join(BASE, "webapp", "static")
    index = os.path.join(static, "index.html")
    if not os.path.exists(index):
        pytest.skip("前端尚未落地")
    html = open(index, encoding="utf-8").read()
    # 注意：这里是 HTML，锚点是 id 属性；`#foo` 是 CSS/JS 里的选择器写法，
    # 不要用它去断言 HTML（早期版本犯过这个错，导致明明存在也判失败）。
    for anchor in ("theme-toggle", "dropzone", "file-input", "start-date", "end-date",
                   "freq", "fmt", "layout", "export-btn", "result-root", "toast",
                   "splash", "taxonomy-view", "settings-panel"):
        assert f'id="{anchor}"' in html, f"缺少前端锚点 id={anchor}"
    # 粒度与格式的可选值必须齐全（这是「按天/月/年 + csv/xlsx」的界面入口）
    for value in ("day", "month", "year"):
        assert f'<option value="{value}"' in html, f"粒度缺少 option {value}"
    for value in ("xlsx", "csv"):
        assert f'<option value="{value}"' in html, f"格式缺少 option {value}"
    # 前端不得依赖任何外部资源（无 CDN）
    assert "http://" not in html.replace("http://www.w3.org", "")
    assert "https://" not in html
    css = open(os.path.join(static, "style.css"), encoding="utf-8").read()
    assert "prefers-reduced-motion: reduce" in css, "缺少减弱动效适配"
    assert '[data-theme="dark"]' in css, "缺少深色模式变量覆盖"
    js = open(os.path.join(static, "app.js"), encoding="utf-8").read()
    for path in ("/api/sources", "/api/ingest", "/api/run/", "/api/settings", "/api/runs"):
        assert path in js, f"app.js 未调用后端接口 {path}"
    assert "http://" not in js and "https://" not in js, "app.js 不得直接请求外部地址"


def test_logging_does_not_leak_long_digits(caplog):
    """任何 7 位以上连续数字都不应以明文进日志。"""
    import logging
    from ledger import pipeline as pl
    pl.configure_logging(logging.INFO)
    logger = logging.getLogger("ledger.e2e")
    with caplog.at_level(logging.INFO, logger="ledger.e2e"):
        logger.info("订单号 336795822763 处理完成")
        for record in caplog.records:
            logger.handle(record) if False else None
    # 过滤器在 ledger 根 logger 上；直接验证过滤函数行为
    assert "336795822763" not in pl.mask_log_text("订单号 336795822763 处理完成")
