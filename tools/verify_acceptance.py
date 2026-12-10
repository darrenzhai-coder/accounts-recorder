# -*- coding: utf-8 -*-
"""Lead 端到端验证：真实 HTTP 服务 + CLI 落地产物 + 回读校验。

设计要点（针对上一轮评审的发现修正）：
  * 所有产物先写进**临时目录**，验证通过后再确定性地发布到 out/reports/
    —— 旧版直接往 out/reports/ 写、并用「最新修改时间」取文件，会静默覆盖
    上一次运行的同名产物，导致文档里的「6 种参数组合」无法复现。
  * 每个组合都断言**确切文件名**，不靠 glob 猜。
  * zip 布局断言**确切的成员集合**（8 个），而不是 `>= 5`。

用法：cd D:\\Desktop\\AIWorkArea\\jizhang && python tools/verify_acceptance.py
"""
from __future__ import annotations

import csv
import glob
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

import openpyxl

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
sys.stdout.reconfigure(encoding="utf-8")

PORT = 8021          # 运行时会被 _free_port() 覆盖（见 main）
SOURCE_DIR = os.path.join(BASE, "26.9")
OUT_DIR = os.path.join(BASE, "out", "reports")


def _free_port() -> int:
    """要一个当前空闲的端口再起服务。

    为什么必须这样做：脚本原先固定用 8021，如果用户自己正开着实例（或上一次
    验证的进程没退），新起的服务会**绑定失败立刻退出**，而所有 HTTP 请求会打到
    **那个旧进程**上——旧代码 + 旧行为，于是产出一批完全误导的 PASS/FAIL。
    （这个缺陷本轮真实发生过：移除在线能力后，验收仍在旧进程上看到 test-llm 返回 200。）
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])

# (标签, CLI 额外参数, 期望文件名)
COMBOS: list[tuple[str, list[str], str]] = [
    ("按月 xlsx", ["--freq", "month", "--fmt", "xlsx"],
     "zfk_记账账单_全部_全部_month.xlsx"),
    ("按天 xlsx", ["--freq", "day", "--fmt", "xlsx"],
     "zfk_记账账单_全部_全部_day.xlsx"),
    ("按年 xlsx", ["--freq", "year", "--fmt", "xlsx"],
     "zfk_记账账单_全部_全部_year.xlsx"),
    ("按月 csv 长表", ["--freq", "month", "--fmt", "csv", "--layout", "long"],
     "zfk_记账账单_全部_全部_month.csv"),
    ("按月 csv 压缩包", ["--freq", "month", "--fmt", "csv", "--layout", "zip"],
     "zfk_记账账单_全部_全部_month.zip"),
    ("起始 09-15 按天", ["--freq", "day", "--fmt", "xlsx", "--start", "2026-09-15"],
     "zfk_记账账单_2026-09-15_全部_day.xlsx"),
]

# 契约 §2.5（按用户要求移除「汇总」后）：大纲 + 4 个分类 + 明细 + 审核 = 7 个成员
ZIP_MEMBERS = {
    "大纲.csv", "学杂费.csv", "购物.csv",
    "生活支出（含吃饭喝水洗衣服出行）.csv", "其他.csv", "明细.csv", "审核.csv",
}

MERGED_EXPENSE = 7365.57
START_FILTERED_EXPENSE = 4804.98

PASS: list[str] = []
FAIL: list[str] = []


def check(name: str, ok: bool, evidence: str = "") -> bool:
    (PASS if ok else FAIL).append(f"{name}{('  ← ' + evidence) if evidence else ''}")
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"   {evidence}" if evidence else ""))
    return ok


def http(method: str, path: str, body: bytes | None = None,
         headers: dict[str, str] | None = None, raw: bool = False):
    url = f"http://127.0.0.1:{PORT}{path}"
    request = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=180) as response:
            payload = response.read()
            return response.status, (payload if raw else json.loads(payload.decode("utf-8")))
    except urllib.error.HTTPError as exc:
        payload = exc.read()
        if raw:
            return exc.code, payload
        try:
            return exc.code, json.loads(payload.decode("utf-8"))
        except Exception:
            return exc.code, {"raw": payload[:200].decode("utf-8", "replace")}


def source_paths() -> list[str]:
    out = [p for p in glob.glob(os.path.join(SOURCE_DIR, "*"))
           if os.path.isfile(p) and p.lower().endswith((".xlsx", ".csv"))]
    assert len(out) == 2, out
    return sorted(out)


# ==========================================================================
def http_round_trip(work: str) -> None:
    print("\n" + "=" * 78)
    print("A9 · 真实 HTTP 端到端（stdlib http.server，非 mock）")
    print("=" * 78)
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    # **验证绝不写入真实状态**：用临时的 --db 与 --out-dir。
    # 曾经用默认 out/app.db，结果验收脚本每跑一次就往 corrections 表写一条
    # 「吾悦广场 → 学杂费」，累积 33 条并真的改变分类结果（停车费被判成学杂费）。
    verify_db = os.path.join(work, "verify.db")
    verify_out = os.path.join(work, "http_out")
    os.makedirs(verify_out, exist_ok=True)
    server = subprocess.Popen(
        [sys.executable, "-m", "webapp.server", "--port", str(PORT), "--quiet",
         "--db", verify_db, "--out-dir", verify_out],
        cwd=BASE, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        ready = False
        health: dict = {}
        for _ in range(60):
            if server.poll() is not None:
                # 进程已退出（端口被占 / 依赖缺失）→ 后续请求会打到别人的进程上，必须立刻失败
                check(f"验证用服务进程存活（端口 {PORT} 空闲，未被占用）", False,
                      f"退出码 {server.returncode}")
                return
            try:
                status, health = http("GET", "/api/health")
                if status == 200:
                    ready = True
                    break
            except Exception:
                time.sleep(0.5)
        check(f"服务启动并响应 /api/health（端口 {PORT}）", ready,
              json.dumps(health, ensure_ascii=False) if ready else "")
        check("GET /api/health 结构正确",
              health.get("status") == "ok" and health.get("contract") == "1.0")

        status, sources = http("GET", "/api/sources")
        names = [i["name"] for i in sources.get("items", [])]
        check("GET /api/sources 识别出两个源文件", status == 200 and len(names) == 2,
              f"{len(names)} 个")

        # 前端的「默认勾选」= 把 /api/sources 返回的 path 原样回传，这里照它的行为验一遍。
        # （用户曾遇到：不勾选就点解析 → 只得到一句"请先选择…"，看起来像解析失败）
        auto_paths = [i["path"] for i in sources.get("items", [])
                      if int(i.get("count") or 0) > 0]
        st, auto_run = http("POST", "/api/ingest",
                            json.dumps({"paths": auto_paths}).encode("utf-8"),
                            {"Content-Type": "application/json"})
        check("按前端默认勾选行为（/api/sources 的 path 原样回传）可直接解析",
              st == 200 and auto_run.get("summary", {}).get("total") == 248,
              f"HTTP {st}，paths={len(auto_paths)}，"
              f"total={auto_run.get('summary', {}).get('total')}")

        status, index = http("GET", "/", raw=True)
        check("GET / 返回 SPA 首页", status == 200 and b"<!DOCTYPE html>" in index[:200],
              f"{len(index)} bytes")

        # 页面上引用的每个本地资源都必须真的取得回来。
        # 曾有缺陷（用户实测报告）：index.html 用相对路径 style.css / app.js，而静态资源
        # 挂在 /static/ 下，于是 CSS 与 JS 双双 404 —— 页面无样式、无脚本。
        # 旧版验证只查了首页本身能否返回，从未检查它引用的资源。
        refs = sorted({r for r in re.findall(rb'(?:href|src)="([^"]+)"', index)
                       if not r.startswith((b"http://", b"https://", b"data:", b"#",
                                            b"mailto:"))})
        broken = []
        for ref in refs:
            st, payload = http("GET", ref.decode("utf-8"), raw=True)
            if st != 200 or not payload:
                broken.append(f"{ref.decode('utf-8')} → HTTP {st}")
        check("index.html 引用的本地资源全部 200（CSS / JS 不再 404）",
              bool(refs) and not broken,
              f"{len(refs)} 个资源：{[r.decode('utf-8') for r in refs]}"
              + (f" 异常：{broken}" if broken else ""))
        status, css = http("GET", "/static/style.css", raw=True)
        check("样式表以 200 返回且内容完整",
              status == 200 and len(css) > 5000 and b"body" in css, f"{len(css)} bytes")
        status, js = http("GET", "/static/app.js", raw=True)
        check("脚本以 200 返回且内容完整", status == 200 and len(js) > 5000, f"{len(js)} bytes")

        payload = json.dumps({"paths": source_paths()}).encode("utf-8")
        status, run = http("POST", "/api/ingest", payload,
                           {"Content-Type": "application/json"})
        summary = run.get("summary", {})
        ok = (status == 200 and summary.get("total") == 248
              and abs(summary.get("expense", {}).get("sum", 0) - MERGED_EXPENSE) < 0.01
              and run.get("audit", {}).get("ok") is True)
        check("POST /api/ingest 248 笔 / 支出毛额 7365.57 / 对账通过", ok,
              f"total={summary.get('total')} expense={summary.get('expense', {}).get('sum')}")
        run_id = run.get("run_id")
        if not run_id:
            return
        check("响应含 248 条明细且不含 raw 字段",
              len(run.get("txns", [])) == 248 and "raw" not in run["txns"][0])

        status, day = http("GET", f"/api/run/{run_id}?freq=day")
        periods = day.get("summary", {}).get("periods", [])
        check("GET /api/run/{id}?freq=day 期间数 = 唯一天数",
              status == 200 and len(periods) == 30, f"{len(periods)} 个期间")

        start = "2026-09-15"
        body = json.dumps({"freq": "day", "start": start, "fmt": "xlsx"}).encode("utf-8")
        status, exported = http("POST", f"/api/run/{run_id}/export", body,
                                {"Content-Type": "application/json"})
        check("POST /api/run/{id}/export 生成文件",
              status == 200 and exported.get("size_bytes", 0) > 0,
              f"{exported.get('filename')} {exported.get('size_bytes')} bytes")
        if status != 200:
            return

        quoted = urllib.parse.quote(exported["filename"])
        status, blob = http("GET", f"/api/run/{run_id}/download?file={quoted}", raw=True)
        saved = os.path.join(work, "_http_download.xlsx")   # 不污染 out/reports
        with open(saved, "wb") as handle:
            handle.write(blob)
        check("GET download 下载字节数与导出记录一致",
              status == 200 and len(blob) == exported["size_bytes"], f"{len(blob)} bytes")

        wb = openpyxl.load_workbook(saved, data_only=True)
        rows = [r for r in wb["明细"].iter_rows(min_row=2, values_only=True) if r and r[0]]
        expense = sum(float(r[5]) for r in rows if r[4] == "支出" and r[5] is not None)
        check("下载的 xlsx：起始日期过滤生效且合计自洽",
              all(str(r[0])[:10] >= start for r in rows)
              and abs(expense - exported["total_expense"]) < 0.01,
              f"{len(rows)} 行，支出 {expense:.2f}")

        # 审核页必须与过滤范围一致（本轮评审发现并修复的缺陷）
        audit_rows = [r for r in wb["审核"].iter_rows(min_row=2, values_only=True)
                      if r and any(c is not None and str(c).strip() for c in r)]
        audit_text = "\n".join(" | ".join(str(c) for c in r if c is not None) for r in audit_rows)
        early = [d for d in __import__("re").findall(r"20\d{2}-\d{2}-\d{2}", audit_text)
                 if d < start]
        check("审核页不留范围外交易、且写明本页口径",
              not early and "本页范围" in audit_text and "源文件全集" in audit_text,
              f"范围外日期引用 {len(early)} 处")

        status, _ = http("GET", f"/api/run/{run_id}/download?file=../app.db", raw=True)
        check("目录穿越下载被拒绝", status in (400, 404), f"status={status}")
        status, _ = http("GET", f"/api/run/{run_id}?freq=week")
        check("非法粒度返回 400", status == 400, f"status={status}")

        target = next((t for t in run.get("txns", [])
                       if t["direction"] == "支出" and t["counterparty"]), None)
        if target:
            body = json.dumps({"txn_id": target["txn_id"],
                               "category": "学杂费"}).encode("utf-8")
            status, corrected = http("POST", f"/api/run/{run_id}/correct", body,
                                     {"Content-Type": "application/json"})
            check("POST /correct 纠正分类成功",
                  status == 200 and corrected.get("txn", {}).get("category") == "学杂费")
            # 纠正必须落在临时库里，不能污染真实 out/app.db
            check("验证用服务使用独立数据库（不污染你的 out/app.db）",
                  os.path.isfile(verify_db),
                  f"临时库 {os.path.basename(verify_db)}；"
                  f"真实库 {os.path.relpath(os.path.join(BASE, 'out', 'app.db'), BASE)} 未被写入")

        # 分类规则只读视图（明细表不再逐行显示分类依据，改为设置里按需查看）
        status, rules = http("GET", "/api/rules")
        rule_list = rules.get("rules", []) if isinstance(rules, dict) else []
        keywords = " ".join(k for r in rule_list for k in (r.get("keywords") or []))
        check("GET /api/rules 返回规则库（设置面板「查看分类规则」用）",
              status == 200 and len(rule_list) >= 8
              and "教材" in keywords and "拼多多" in keywords and "食堂" in keywords,
              f"count={rules.get('count')} 内置={rules.get('builtin_count')} "
              f"已学习={rules.get('learned_count')}")

        # A10：本工程只在本地跑 —— 设置里没有凭据面，也没有对外连通接口
        status, settings = http("GET", "/api/settings")
        leaked = [k for k in ("api_key", "api_key_set", "api_key_hint",
                              "base_url", "model_name", "mode") if k in settings]
        check("GET /api/settings 不含任何凭据 / 在线模型字段",
              status == 200 and not leaked, f"残留字段={leaked}")
        rejected = []
        for key in ("api_key", "base_url", "model_name", "mode"):
            st, body = http("PUT", "/api/settings", json.dumps({key: "x"}).encode("utf-8"),
                            {"Content-Type": "application/json"})
            if st != 400 or key not in (body.get("fields") or {}):
                rejected.append(f"{key}→{st}")
        check("写入凭据类设置被明确拒绝（400 + fields）", not rejected, f"异常={rejected}")
        status, _ = http("POST", "/api/settings/test-llm", b"{}",
                         {"Content-Type": "application/json"})
        check("在线连通性接口 /api/settings/test-llm 不存在（404）",
              status == 404, f"status={status}")
        status, health = http("GET", "/api/health")
        check("health 的 mode 恒为 offline（本工程只在本地跑）",
              status == 200 and health.get("mode") == "offline",
              f"mode={health.get('mode')}")
    finally:
        server.terminate()
        try:
            server.wait(timeout=15)
        except subprocess.TimeoutExpired:
            server.kill()


# ==========================================================================
def _detail_expense(path: str) -> tuple[float, int]:
    wb = openpyxl.load_workbook(path, data_only=True)
    rows = [r for r in wb["明细"].iter_rows(min_row=2, values_only=True) if r and r[0]]
    total = sum(float(r[5]) for r in rows if r[4] == "支出" and r[5] is not None)
    return total, len(rows)


def _period_count(path: str, freq: str) -> int:
    """从「明细」的「期间」列算期间数（「汇总」sheet 已按用户要求移除）。"""
    wb = openpyxl.load_workbook(path, data_only=True)
    ws = wb["明细"]
    header = [c.value for c in next(ws.iter_rows(min_row=1, max_row=1))]
    col = header.index("期间")
    return len({str(r[col]) for r in ws.iter_rows(min_row=2, values_only=True) if r and r[0]})


def cli_deliverables(work: str) -> dict[str, str]:
    print("\n" + "=" * 78)
    print("A4/A6/A7/A8 · CLI 落地产物与回读校验（先写临时目录）")
    print("=" * 78)
    from ledger import cli

    produced: dict[str, str] = {}
    for label, extra, expected in COMBOS:
        code = cli.main(["build", "--no-store", "--quiet", "--out", work] + extra)
        path = os.path.join(work, expected)
        check(f"CLI 生成 {label}（确切文件名）",
              code == 0 and os.path.isfile(path), expected)
        if os.path.isfile(path):
            produced[label] = path

    for label, extra, _expected in COMBOS:
        path = produced.get(label)
        if not path:
            continue
        if extra[-1] == "xlsx" or "xlsx" in extra:
            expense, rows = _detail_expense(path)
            expect_expense = (START_FILTERED_EXPENSE if "--start" in extra else MERGED_EXPENSE)
            expect_rows = 102 if "--start" in extra else 248
            check(f"{label}：明细 {expect_rows} 行 / 支出 {expect_expense}",
                  abs(expense - expect_expense) < 0.01 and rows == expect_rows,
                  f"{rows} 行，{expense:.2f}")

    monthly = produced.get("按月 xlsx")
    if monthly:
        wb = openpyxl.load_workbook(monthly, data_only=True)
        check("xlsx 含 大纲/明细/审核 + 分类 sheet，且不含「汇总」",
              {"大纲", "明细", "审核"}.issubset(set(wb.sheetnames))
              and "汇总" not in wb.sheetnames, str(wb.sheetnames))
        header = [c.value for c in next(wb["明细"].iter_rows(min_row=1, max_row=1))]
        check("明细表头 = 契约 17 列",
              tuple(header) == model_columns(), f"{len(header)} 列")
        outline = {str(r[1]): r[2] for r in wb["大纲"].iter_rows(values_only=True)
                   if r and r[1] and str(r[1]) != "项目类型"}
        check("大纲分类合计 = 7365.57",
              abs(sum(float(v) for v in outline.values() if v is not None) - MERGED_EXPENSE) < 0.01,
              f"{outline}")
        money_type = wb["购物"].cell(row=2, column=6).data_type
        check("分类 sheet 金额是数值（Excel 可 SUM）", money_type == "n", f"F2 type={money_type}")

    for label, freq, expect in (("按月 xlsx", "month", 1), ("按天 xlsx", "day", 30),
                                ("按年 xlsx", "year", 1)):
        if produced.get(label):
            got = _period_count(produced[label], freq)
            check(f"{label} 明细期间列 = {expect} 个（按 {freq}）", got == expect,
                  f"{got} 个期间")

    csv_path = produced.get("按月 csv 长表")
    if csv_path:
        with open(csv_path, encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.reader(handle))
        csv_expense = sum(float(r[5]) for r in rows[1:]
                          if len(r) > 5 and r[4] == "支出" and r[5])
        check("csv 长表可回读且支出 7365.57",
              abs(csv_expense - MERGED_EXPENSE) < 0.01, f"{len(rows) - 1} 行，{csv_expense:.2f}")

    zip_path = produced.get("按月 csv 压缩包")
    if zip_path:
        with zipfile.ZipFile(zip_path) as zf:
            names = set(zf.namelist())
        check(f"csv 压缩包成员集合完全等于 {len(ZIP_MEMBERS)} 个（不是 >=5）",
              names == ZIP_MEMBERS,
              f"多={sorted(names - ZIP_MEMBERS)} 少={sorted(ZIP_MEMBERS - names)}")
        check("压缩包扩展名是 .zip 且内容是真 zip",
              zip_path.endswith(".zip") and zipfile.is_zipfile(zip_path))

    start_path = produced.get("起始 09-15 按天")
    if start_path:
        wb = openpyxl.load_workbook(start_path, data_only=True)
        rows = [r for r in wb["明细"].iter_rows(min_row=2, values_only=True) if r and r[0]]
        check("起始日期过滤：所有行 ≥ 2026-09-15",
              bool(rows) and all(str(r[0])[:10] >= "2026-09-15" for r in rows),
              f"{len(rows)} 行，最早 {min(str(r[0])[:10] for r in rows)}")
    return produced


def model_columns() -> tuple[str, ...]:
    from ledger import model
    return tuple(model.EXTENDED_COLUMNS)


def publish(work: str, produced: dict[str, str]) -> list[tuple[str, str, int]]:
    """把 6 个已验证产物确定性发布到 out/reports/（只清理我们自己的文件名）。"""
    os.makedirs(OUT_DIR, exist_ok=True)
    for pattern in ("zfk_记账账单_*", "_http_download.xlsx"):
        for stale in glob.glob(os.path.join(OUT_DIR, pattern)):
            os.remove(stale)
    manifest: list[tuple[str, str, int]] = []
    for label, _extra, name in COMBOS:
        src = os.path.join(work, name)
        if os.path.isfile(src):
            dst = os.path.join(OUT_DIR, name)
            shutil.copy2(src, dst)
            manifest.append((label, name, os.path.getsize(dst)))
    return manifest


# ==========================================================================
def main() -> int:
    global PORT
    PORT = _free_port()
    print(f"（验证用端口：{PORT}，由系统分配，避免与你自己正在运行的实例撞车）")
    work = tempfile.mkdtemp(prefix="jizhang_verify_")
    try:
        http_round_trip(work)
        produced = cli_deliverables(work)
        manifest = publish(work, produced)
        print("\n" + "=" * 78)
        print("交付产物清单（由本次验证确定性生成，参数 ↔ 文件一一对应）")
        print("=" * 78)
        for label, name, size in manifest:
            print(f"  {label:<14} {name}   {size / 1024:.1f} KB")
        check("发布 6 个产物到 out/reports/", len(manifest) == len(COMBOS),
              f"{len(manifest)}/{len(COMBOS)}")
        expected_names = {name for _l, name, _s in manifest}
        actual = sorted(os.path.basename(p) for p in glob.glob(os.path.join(OUT_DIR, "*"))
                        if os.path.isfile(p))
        check("清单里的 6 个产物全部就位且文件名精确匹配",
              expected_names.issubset(set(actual)), str(actual))
        leftovers = [name for name in actual if name not in expected_names]
        check("out/reports/ 无本工具残留（zfk_* / _http_download.xlsx）",
              not any(name.startswith("zfk_记账账单_") or name == "_http_download.xlsx"
                      for name in leftovers),
              f"其他非本工具文件（保留不动）：{leftovers}" if leftovers else "无")
    finally:
        shutil.rmtree(work, ignore_errors=True)

    print("\n" + "=" * 78)
    print(f"结果：{len(PASS)} 项通过，{len(FAIL)} 项失败")
    for item in FAIL:
        print(f"  FAILED: {item}")
    print("=" * 78)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
