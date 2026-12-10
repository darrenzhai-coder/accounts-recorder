# -*- coding: utf-8 -*-
"""web-backend 单元测试：纯函数 API（契约 §3 / 验收 A9·A10）。

**不启动服务器、不占端口**：直接调用 ``webapp.api.handle`` 构造请求字节流并断言响应。
只依赖标准库 + pytest + 真实源文件；后端依赖（loaders/normalize/rules/decide/audit/
report/settings/store）由其他同事并行交付，缺失时本文件会失败而不是跳过——
这样才能在并行开发期真实反映集成状态。

运行：cd D:\\Desktop\\AIWorkArea\\jizhang && python -m pytest tests/test_web_api.py -q
"""
from __future__ import annotations

import glob
import json
import os
import sys

import pytest
from urllib.parse import parse_qs, quote, urlsplit

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from ledger import model  # noqa: E402
from webapp import api  # noqa: E402

SOURCE_DIR = os.path.join(BASE, "26.9")

# 实测基线（docs/接口契约.md §0 + Lead 复核）：
#   支付宝「支出」自述 6720.66 是**扣减退款后的净额**，逐行毛额是 6859.02（差 138.36 = 5 笔退款）。
#   故两源合并逐行支出 = 6859.02 + 506.55 = 7365.57，不是 7227.21。
TOTAL_TXNS = 248
EXPECTED_EXPENSE = 7365.57
EXPECTED_INCOME = 2606.97          # 2456.62 + 150.35
EXPECTED_NEUTRAL = 16382.82        # 16372.66 + 10.16


# ---------------------------------------------------------------------------
# 夹具与工具
# ---------------------------------------------------------------------------
def _source_paths() -> list[str]:
    paths = [p for p in glob.glob(os.path.join(SOURCE_DIR, "*"))
             if os.path.isfile(p) and p.lower().endswith((".xlsx", ".csv"))]
    if len(paths) < 2:
        pytest.skip(f"未找到预期源文件：{SOURCE_DIR}")
    return sorted(paths)


def _json(body: bytes) -> dict:
    return json.loads(body.decode("utf-8"))


def _call(method: str, path: str, query=None, body: bytes = b"", headers=None):
    status, resp_headers, payload = api.handle(method, path, query or {}, headers or {}, body)
    assert isinstance(status, int) and 100 <= status <= 599
    assert isinstance(resp_headers, dict) and "Content-Length" in resp_headers
    assert isinstance(payload, bytes)
    return status, resp_headers, payload


@pytest.fixture(scope="module")
def web(tmp_path_factory):
    """独立临时库 + 临时输出目录的上下文（模块级，避免重复解析 248 条）。"""
    tmp = tmp_path_factory.mktemp("webapi")
    api.configure(db_path=str(tmp / "app.db"), source_dir=SOURCE_DIR,
                  out_dir=str(tmp / "reports"))
    return api


@pytest.fixture(scope="module")
def ingested(web):
    """真实源文件跑通 POST /api/ingest，返回 (run_id, payload)。"""
    status, _headers, body = _call(
        "POST", "/api/ingest", {},
        json.dumps({"paths": _source_paths()}).encode("utf-8"))
    assert status == 200, f"ingest 失败：{status} {body[:400]!r}"
    payload = _json(body)
    return payload["run_id"], payload


# ---------------------------------------------------------------------------
# 基础接口
# ---------------------------------------------------------------------------
def test_health_ok(web):
    status, headers, body = _call("GET", "/api/health")
    assert status == 200
    assert headers["Content-Type"] == "application/json; charset=utf-8"
    payload = _json(body)
    assert payload["status"] == "ok"
    assert payload["contract"] == model.CONTRACT_VERSION
    assert payload["mode"] == "offline", "本工程只在本地跑，mode 恒为 offline"


def test_sources_lists_real_files(web):
    status, _headers, body = _call("GET", "/api/sources")
    assert status == 200
    payload = _json(body)
    assert payload["dir"] == os.path.abspath(SOURCE_DIR)
    assert len(payload["items"]) >= 2
    for item in payload["items"]:
        for key in ("path", "name", "source", "size", "declared"):
            assert key in item, f"/api/sources 缺少字段 {key}"
        assert item["source"] in model.SOURCES
        assert item["size"] > 0


def test_taxonomy_shape(web):
    status, _headers, body = _call("GET", "/api/taxonomy")
    assert status == 200
    payload = _json(body)
    assert isinstance(payload["taxonomy"], list) and payload["taxonomy"]
    assert isinstance(payload["low_confidence"], float)
    assert payload["taxonomy_source"] in ("settings", "default")


def test_head_and_options(web):
    status, headers, body = _call("HEAD", "/api/health")
    assert status == 200
    assert body == b""
    assert int(headers["Content-Length"]) > 0

    status, headers, body = _call("OPTIONS", "/api/ingest")
    assert status == 204
    assert body == b""
    assert "POST" in headers["Allow"]


def test_unknown_route_and_method(web):
    status, _h, _b = _call("GET", "/api/nope")
    assert status == 404
    status, headers, _b = _call("DELETE", "/api/health")
    assert status == 405
    assert "GET" in headers["Allow"]


# ---------------------------------------------------------------------------
# A9：真实源文件 ingest → run
# ---------------------------------------------------------------------------
def test_ingest_real_sources(ingested):
    run_id, payload = ingested
    assert run_id
    assert payload["summary"]["total"] == TOTAL_TXNS
    assert abs(payload["summary"]["expense"]["sum"] - EXPECTED_EXPENSE) < 0.01, \
        f"支出合计应为 {EXPECTED_EXPENSE}，实际 {payload['summary']['expense']['sum']}"
    assert payload["summary"]["expense"]["count"] == 165          # 123 + 42
    assert abs(payload["summary"]["income"]["sum"] - EXPECTED_INCOME) < 0.01
    assert abs(payload["summary"]["neutral"]["sum"] - EXPECTED_NEUTRAL) < 0.01
    # 口径差异（支付宝退款净额 vs 逐行毛额）由 audit 以 INFO 解释，不算错误
    assert payload["audit"]["ok"] is True
    assert len(payload["sources"]) == 2

    # 前端明细表依赖 txns；raw 原始行不得外传
    assert isinstance(payload["txns"], list)
    assert len(payload["txns"]) == TOTAL_TXNS
    for txn in payload["txns"]:
        assert "raw" not in txn, "响应回传了 raw 原始行"
        assert "txn_id" in txn and "category" in txn and "time" in txn

    # 分类合计之和 == 支出合计（大纲 sheet 的语义）
    totals = payload["summary"]["category_totals"]
    assert abs(sum(totals.values()) - EXPECTED_EXPENSE) < 0.01


def test_get_run_from_cache(web, ingested):
    run_id, _payload = ingested
    status, _headers, body = _call("GET", f"/api/run/{run_id}", {"freq": ["month"]})
    assert status == 200
    payload = _json(body)
    assert payload["summary"]["total"] == TOTAL_TXNS
    assert len(payload["txns"]) == TOTAL_TXNS
    assert payload["run_id"] == run_id
    # 三种粒度都要能算，且支出合计一致
    sums = set()
    for freq in ("day", "month", "year"):
        status, _h, body = _call("GET", f"/api/run/{run_id}", {"freq": freq})
        assert status == 200
        sums.add(round(_json(body)["summary"]["expense"]["sum"], 2))
    assert sums == {round(EXPECTED_EXPENSE, 2)}


def test_get_run_limit_truncates_only_txns(web, ingested):
    run_id, _payload = ingested
    status, _h, body = _call("GET", f"/api/run/{run_id}", {"limit": ["10"]})
    assert status == 200
    payload = _json(body)
    assert len(payload["txns"]) == 10
    assert payload["summary"]["total"] == TOTAL_TXNS   # summary 不受 limit 影响

    status, _h, _b = _call("GET", f"/api/run/{run_id}", {"limit": ["0"]})
    assert status == 400
    status, _h, _b = _call("GET", f"/api/run/{run_id}", {"limit": ["abc"]})
    assert status == 400


def test_invalid_freq_is_400(web, ingested):
    run_id, _payload = ingested
    status, _h, body = _call("GET", f"/api/run/{run_id}", {"freq": ["week"]})
    assert status == 400
    assert "freq" in json.dumps(_json(body), ensure_ascii=False)


def test_unknown_run_is_404(web):
    status, _h, body = _call("GET", "/api/run/does-not-exist")
    assert status == 404
    assert _json(body)["error"]


def test_empty_ingest_body_is_400(web):
    status, _h, body = _call("POST", "/api/ingest")
    assert status == 400
    payload = _json(body)
    assert payload["error"], "400 必须带可读 message"
    assert payload["error"].strip()


def test_ingest_bad_json_is_400(web):
    status, _h, body = _call("POST", "/api/ingest", {}, b"{not json",
                             {"Content-Type": "application/json"})
    assert status == 400
    assert _json(body)["error"]


def test_ingest_nonexistent_paths_is_400(web):
    status, _h, body = _call("POST", "/api/ingest", {},
                             json.dumps({"paths": [os.path.join(SOURCE_DIR, "没有这个文件.xlsx")]}
                                        ).encode("utf-8"))
    assert status == 400, body[:300]
    assert _json(body)["error"]


def test_ingest_multipart_upload_and_temp_cleanup(web):
    """multipart 上传：字段 files（可多个）；解析后临时文件必须删除。"""
    paths = _source_paths()[:2]
    boundary = "----jizhangWebTest"
    chunks: list[bytes] = []
    for index, path in enumerate(paths):
        with open(path, "rb") as handle:
            content = handle.read()
        head = (f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="files"; '
                f'filename="source{index}{os.path.splitext(path)[1]}"\r\n'
                f"Content-Type: application/octet-stream\r\n\r\n")
        chunks.append(head.encode("utf-8") + content + b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(chunks)

    status, _h, resp = _call("POST", "/api/ingest", {}, body,
                             {"Content-Type": f"multipart/form-data; boundary={boundary}"})
    assert status == 200, f"multipart ingest 失败：{status} {resp[:400]!r}"
    payload = _json(resp)
    assert payload["summary"]["total"] == TOTAL_TXNS
    assert len(payload["txns"]) == TOTAL_TXNS

    leftovers = [f for f in glob.glob(os.path.join(api.get_context().uploads_dir, "*"))
                 if os.path.isfile(f)]
    assert leftovers == [], f"上传的临时文件未清理：{leftovers}"


def test_multipart_without_file_is_400(web):
    boundary = "----jizhangEmpty"
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"note\"\r\n\r\nhi\r\n"
            f"--{boundary}--\r\n").encode("utf-8")
    status, _h, resp = _call("POST", "/api/ingest", {}, body,
                             {"Content-Type": f"multipart/form-data; boundary={boundary}"})
    assert status == 400
    assert _json(resp)["error"]


# ---------------------------------------------------------------------------
# 导出 / 下载 / 纠正
# ---------------------------------------------------------------------------
def test_export_and_download_roundtrip(web, ingested):
    run_id, _payload = ingested
    status, _h, body = _call("POST", f"/api/run/{run_id}/export", {},
                             json.dumps({"freq": "month", "fmt": "xlsx"}).encode("utf-8"))
    assert status == 200, body[:400]
    exported = _json(body)
    assert exported["size_bytes"] > 0
    assert exported["filename"]
    assert exported["total_expense"] == pytest.approx(EXPECTED_EXPENSE, abs=0.01)
    assert exported["total_income"] == pytest.approx(EXPECTED_INCOME, abs=0.01)
    assert exported["row_count"] == TOTAL_TXNS
    # 契约补充：download_url = "/api/run/{id}/download?file=<quote(filename)>"
    assert exported["download_url"] == (
        f"/api/run/{run_id}/download?file={quote(exported['filename'])}")

    # 该 URL 必须真的能用：直接按它给出的 path + query 请求
    split = urlsplit(exported["download_url"])
    status, _h, body = _call("GET", split.path, parse_qs(split.query))
    assert status == 200, f"download_url 不可用：{status} {body[:200]!r}"
    assert len(body) == exported["size_bytes"]

    status, _h, body = _call("GET", f"/api/run/{run_id}/download",
                            {"file": [exported["filename"]]})
    assert status == 200
    assert len(body) == exported["size_bytes"]

    # csv 单文件长表 + 多文件 zip 也要能落盘并下载
    for fmt, layout in (("csv", "long"), ("csv", "zip")):
        status, _h, body = _call("POST", f"/api/run/{run_id}/export", {},
                                 json.dumps({"fmt": fmt, "layout": layout}).encode("utf-8"))
        assert status == 200, body[:400]
        info = _json(body)
        assert info["size_bytes"] > 0
        status, _h, blob = _call("GET", f"/api/run/{run_id}/download",
                                 {"file": [info["filename"]]})
        assert status == 200 and len(blob) == info["size_bytes"]


def test_export_invalid_options_is_400(web, ingested):
    run_id, _payload = ingested
    for bad in ({"freq": "week"}, {"start": "2026-13-45"}, {"fmt": "pdf"},
                {"start": "2026-09-30", "end": "2026-09-01"}):
        status, _h, body = _call("POST", f"/api/run/{run_id}/export", {},
                                 json.dumps(bad).encode("utf-8"))
        assert status == 400, f"{bad} 应被拒绝，实际 {status}"
        assert _json(body)["fields"]


def test_export_unknown_run_is_404(web):
    status, _h, _b = _call("POST", "/api/run/nope/export", {}, b"{}")
    assert status == 404


def test_download_rejects_traversal(web, ingested):
    run_id, _payload = ingested
    for evil in ("../app.db", "..%2Fapp.db", "..\\app.db", "/etc/passwd",
                 "....//app.db", ""):
        status, _h, body = _call("GET", f"/api/run/{run_id}/download", {"file": [evil]})
        assert status in (400, 404), f"{evil!r} 未被拒绝，status={status}"
        # 绝不能返回 out_dir 之外的文件内容
        assert b"SQLite format 3" not in body


def test_download_unknown_file_is_404(web, ingested):
    run_id, _payload = ingested
    status, _h, _b = _call("GET", f"/api/run/{run_id}/download",
                           {"file": ["不存在的产物.xlsx"]})
    assert status == 404


def test_correct_updates_txn_and_audit(web, ingested):
    run_id, payload = ingested
    txn = payload["txns"][0]
    target = "学杂费" if txn.get("category") != "学杂费" else "购物"

    status, _h, body = _call("POST", f"/api/run/{run_id}/correct", {},
                             json.dumps({"txn_id": txn["txn_id"], "category": target}
                                        ).encode("utf-8"))
    assert status == 200, body[:400]
    result = _json(body)
    assert result["ok"] is True
    assert result["txn"]["txn_id"] == txn["txn_id"]
    assert result["txn"]["category"] == target
    assert result["txn"]["confidence"] == pytest.approx(1.0)
    assert "raw" not in result["txn"]
    assert "ok" in result["audit"] and "reconcile" in result["audit"]

    # 纠正后的结果要能持久化到 store（GET 走缓存/数据库都一致）
    status, _h, body = _call("GET", f"/api/run/{run_id}")
    assert status == 200
    refreshed = {t["txn_id"]: t for t in _json(body)["txns"]}
    assert refreshed[txn["txn_id"]]["category"] == target


def test_correct_validation_and_404(web, ingested):
    run_id, _payload = ingested
    status, _h, body = _call("POST", f"/api/run/{run_id}/correct", {},
                             json.dumps({"txn_id": "", "category": ""}).encode("utf-8"))
    assert status == 400
    assert set(_json(body)["fields"]) == {"txn_id", "category"}

    status, _h, body = _call("POST", f"/api/run/{run_id}/correct", {},
                             json.dumps({"txn_id": "no-such-txn", "category": "购物"}
                                        ).encode("utf-8"))
    assert status == 404

    status, _h, _b = _call("POST", "/api/run/no-such-run/correct", {},
                           json.dumps({"txn_id": "x", "category": "购物"}).encode("utf-8"))
    assert status == 404


# ---------------------------------------------------------------------------
# A10：全离线保证（在线模型 / API Key 能力已按用户要求移除）
# ---------------------------------------------------------------------------
FORBIDDEN_SETTING_KEYS = ("api_key", "base_url", "model_name", "mode",
                          "api_key_set", "api_key_hint")


def test_a10_settings_expose_no_credential_surface(web):
    """设置接口里**不存在**任何凭据字段——不是"不泄露"，而是"没有这个面"。"""
    status, headers, body = _call("GET", "/api/settings")
    assert status == 200
    assert headers["Content-Type"] == "application/json; charset=utf-8"
    payload = _json(body)
    text = body.decode("utf-8")
    for key in FORBIDDEN_SETTING_KEYS:
        assert key not in payload, f"设置响应体仍带 {key}（在线能力应已移除）"
        assert key not in text, f"设置响应体文本里仍出现 {key}"
    assert FORBIDDEN_SETTING_KEYS[0] not in json.dumps(payload.get("settings", {}),
                                                       ensure_ascii=False)

    # 写入这些键必须被明确拒绝（400 + fields），且文案要说清"是被移除"而不是"未知"
    for key in ("api_key", "base_url", "model_name", "mode"):
        status, _h, body = _call("PUT", "/api/settings", {},
                                 json.dumps({key: "x"}).encode("utf-8"))
        assert status == 400, f"{key} 应被拒绝，实际 {status}"
        fields = _json(body).get("fields", {})
        assert key in fields, f"{key} 的 400 应带 fields"
        assert "已移除" in fields[key], \
            f"{key} 的文案应说明该能力已被移除，实际：{fields[key]}"
    # 对照：真正未知的键走通用文案
    status, _h, body = _call("PUT", "/api/settings", {},
                             json.dumps({"完全没有的键": "x"}).encode("utf-8"))
    assert status == 400
    assert "未知设置项" in _json(body)["fields"]["完全没有的键"]


def test_a10_no_online_endpoint_exists(web):
    """/api/settings/test-llm 之类的对外连通性接口必须**不存在**（404）。"""
    for path in ("/api/settings/test-llm", "/api/settings/test_llm"):
        status, _h, _b = _call("POST", path, {}, b"{}")
        assert status == 404, f"{path} 仍存在（应已移除），实际 {status}"


def test_a10_health_reports_offline_only(web):
    status, _h, body = _call("GET", "/api/health")
    assert status == 200
    payload = _json(body)
    assert payload["mode"] == "offline", "health 的 mode 只可能是 offline"
    assert payload["status"] == "ok"


def _outbound_imports(source: str) -> list[str]:
    """AST 扫描：返回源码里指向**出站网络**的导入/动态导入痕迹。

    为什么用 AST 而不是字符串黑名单：上一版只查 `import socket` / `import urllib.request`
    这类字面量，`from urllib import request`、`importlib.import_module('socket')`、
    `__import__('urllib.request')` 全都漏网——那样"无联网能力"这个最强命题就由最弱的一环守着。
    AST 看的是真实的导入结构，这些写法一个都躲不过。

    允许的（不算出站）：`http.server`（本机监听）、`urllib.parse`（纯字符串解析）、
    `email`/`json` 等纯标准库。
    """
    import ast

    banned_roots = {"socket", "requests", "httpx", "aiohttp", "ftplib", "smtplib",
                    "telnetlib", "pycurl", "websockets", "ssl"}
    banned_dotted = {"urllib.request", "http.client", "xmlrpc.client"}
    dynamic_calls = {"__import__", "import_module", "load_module", "exec_module"}

    found: list[str] = []
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:  # 语法坏掉的源码本身就该报出来
        return [f"<SyntaxError: {exc.msg}>"]

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                name = alias.name
                if name in banned_roots or name in banned_dotted:
                    found.append(name)
                elif name.startswith("urllib.") and not name.startswith("urllib.parse"):
                    found.append(name)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            names = {a.name for a in node.names}
            if module in banned_roots or module in banned_dotted:
                found.append(module)
            elif module == "http" and "client" in names:
                found.append("http.client")          # from http import client
            elif module == "urllib" and (names & {"request", "error"}):
                found.append("urllib." + sorted(names & {"request", "error"})[0])
            elif module.startswith("urllib.") and not module.startswith("urllib.parse"):
                found.append(module)
        elif isinstance(node, ast.Call):
            func = node.func
            name = getattr(func, "id", None) or getattr(func, "attr", None)
            if name in dynamic_calls:
                found.append(f"{name}()")
    return sorted(set(found))


def test_a10_outbound_scan_detector_is_not_fooled():
    """先证明扫描器**真的能发现问题**，再拿它去扫仓库。

    这是对上一版"字符串黑名单"缺陷的直接修补：一条永远返回空列表的检查，
    再多次通过也没有意义。这里用几种典型绕过写法反向验证扫描器。
    """
    must_flag = {
        "import socket": "socket",
        "import urllib.request": "urllib.request",
        "from urllib import request": "urllib.request",
        "from urllib import error": "urllib.error",
        "import http.client": "http.client",
        "from http import client": "http.client",
        "import requests": "requests",
        "import httpx": "httpx",
        "import importlib\nimportlib.import_module('socket')": "import_module()",
        "__import__('urllib.request')": "__import__()",
    }
    for source, expected in must_flag.items():
        got = _outbound_imports(source)
        assert expected in got, f"扫描器漏掉了 {source!r}（返回 {got}）"

    must_pass = {
        "import http.server": [],
        "import urllib.parse": [],
        "from urllib.parse import quote": [],
        "import json, os, mimetypes": [],
        "import email.parser": [],
    }
    for source, expected in must_pass.items():
        got = _outbound_imports(source)
        assert got == expected, f"{source!r} 被误判为出站调用：{got}"


def test_a10_ledger_and_webapp_have_no_outbound_network():
    """仓库核心代码不得出现任何**出站**网络调用（AST 级，不是字符串匹配）。

    `ledger/` 与 `webapp/`：一个都不允许。
    `tools/`：允许（验证脚本要发本机请求），但**同一文件里必须出现 127.0.0.1**，
    即只准打本机——防止有人把地址改成外部主机。
    """
    import glob as _glob
    import os as _os

    base = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))

    strict_files: list[str] = []
    for folder in ("ledger", "webapp"):
        strict_files += [p for p in _glob.glob(_os.path.join(base, folder, "**", "*.py"),
                                               recursive=True) if "__pycache__" not in p]
    assert len(strict_files) >= 10, f"扫描到的核心文件太少：{len(strict_files)}"
    offenders: dict[str, list[str]] = {}
    for path in strict_files:
        hits = _outbound_imports(open(path, encoding="utf-8").read())
        if hits:
            offenders[_os.path.relpath(path, base)] = hits
    assert not offenders, f"ledger/ 与 webapp/ 出现出站网络调用：{offenders}"

    tool_files = [p for p in _glob.glob(_os.path.join(base, "tools", "*.py"))
                  if "__pycache__" not in p]
    assert tool_files, "没有扫描到 tools/ 下的脚本"
    bad_tools: dict[str, str] = {}
    for path in tool_files:
        source = open(path, encoding="utf-8").read()
        if _outbound_imports(source) and "127.0.0.1" not in source:
            bad_tools[_os.path.relpath(path, base)] = "有出站导入但未限定 127.0.0.1"
    assert not bad_tools, f"tools/ 里的脚本可能指向外部主机：{bad_tools}"


def test_a10_frontend_has_no_external_host():
    """前端同样不得指向任何外部来源（与 A9 的资源解析检查互为补充）。"""
    import os as _os
    import re as _re

    static = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))),
                           "webapp", "static")
    for name in ("index.html", "app.js", "style.css"):
        text = open(_os.path.join(static, name), encoding="utf-8").read()
        stripped = text.replace("http://www.w3.org", "").replace("https://www.w3.org", "")
        assert "http://" not in stripped, f"{name} 出现 http:// 外部地址"
        assert "https://" not in stripped, f"{name} 出现 https:// 外部地址"


def test_settings_validation_400_with_fields(web):
    status, _h, body = _call("PUT", "/api/settings", {},
                             json.dumps({"freq": "week"}).encode("utf-8"))
    assert status == 400
    assert "freq" in _json(body)["fields"]

    status, _h, body = _call("PUT", "/api/settings", {},
                             json.dumps({"不存在的字段": 1, "fmt": "png"}).encode("utf-8"))
    assert status == 400
    fields = _json(body)["fields"]
    assert "不存在的字段" in fields and "fmt" in fields

    status, _h, _b = _call("PUT", "/api/settings", {}, b"{}")
    assert status == 400
    status, _h, _b = _call("PUT", "/api/settings", {}, b"not json")
    assert status == 400


def test_settings_put_get_roundtrip(web):
    status, _h, _b = _call("PUT", "/api/settings", {},
                           json.dumps({"freq": "day", "fmt": "csv", "layout": "long",
                                       "start": "2026-09-15", "end": "",
                                       "taxonomy": ["购物", "其他"],
                                       "low_confidence": 0.6}).encode("utf-8"))
    assert status == 200
    status, _h, body = _call("GET", "/api/settings")
    payload = _json(body)
    assert payload["freq"] == "day"
    assert payload["fmt"] == "csv"
    assert payload["start"] == "2026-09-15"
    assert payload["taxonomy"] == ["购物", "其他"]
    assert payload["low_confidence"] == pytest.approx(0.6)

    status, _h, body = _call("GET", "/api/taxonomy")
    assert _json(body)["taxonomy"] == ["购物", "其他"]
    assert _json(body)["taxonomy_source"] == "settings"

    status, _h, body = _call("POST", "/api/settings/reset", {}, b"{}")
    assert status == 200 and _json(body)["ok"] is True
    status, _h, body = _call("GET", "/api/settings")
    assert _json(body)["taxonomy"] == list(model.DEFAULT_TAXONOMY)


def test_settings_flow_makes_no_network_call(web, monkeypatch):
    """全离线：走一遍设置读写，**不得发起任何网络请求**。

    （原用例测的是已移除的 /api/settings/test-llm；现在改为对整条设置通路做同样的守门。）
    """
    import socket

    def _forbidden(*_args, **_kwargs):  # pragma: no cover - 只在违约时触发
        raise AssertionError("本工程只在本地跑，不允许发起网络请求")

    monkeypatch.setattr(socket, "create_connection", _forbidden)
    monkeypatch.setattr(socket.socket, "connect", _forbidden, raising=False)
    monkeypatch.setattr(socket, "getaddrinfo", _forbidden)

    status, _h, _b = _call("GET", "/api/settings")
    assert status == 200
    status, _h, body = _call("PUT", "/api/settings", {},
                             json.dumps({"theme": "dark"}).encode("utf-8"))
    assert status == 200
    assert _json(body)["theme"] == "dark"
    status, _h, _b = _call("POST", "/api/settings/reset", {}, b"{}")
    assert status == 200


def test_runs_list(web, ingested):
    status, _h, body = _call("GET", "/api/runs", {"limit": ["5"]})
    assert status == 200
    payload = _json(body)
    assert payload["count"] >= 1
    assert payload["runs"] == payload["items"]
    assert any(row.get("run_id") == ingested[0] for row in payload["runs"])


# ---------------------------------------------------------------------------
# 健壮性
# ---------------------------------------------------------------------------
def test_unexpected_exception_is_500_without_stack_or_leak(web, monkeypatch):
    from ledger import pipeline

    def boom(*_args, **_kwargs):
        raise RuntimeError("secret-token-xyz / C:\\private\\path")

    monkeypatch.setattr(pipeline, "scan_sources", boom)
    status, _h, body = _call("GET", "/api/sources")
    assert status == 500
    text = body.decode("utf-8")
    assert "Traceback" not in text
    assert "secret-token-xyz" not in text, "500 响应体泄露了内部细节"
    assert "C:\\private\\path" not in text
    assert _json(body)["error"]


def test_json_decode_error_is_400_not_500(web):
    status, _h, body = _call("PUT", "/api/settings", {}, b"\xff\xfe binary",
                             {"Content-Type": "application/json"})
    assert status == 400
    assert _json(body)["error"]


def test_static_missing_is_404_not_crash(web):
    status, _h, body = _call("GET", "/static/does-not-exist.js")
    assert status == 404
    assert _json(body)["error"]
    status, _h, _b = _call("GET", "/static/../../ledger/model.py")
    assert status == 404


def test_run_cache_capacity_is_20():
    """缓存上限 20，超出按插入顺序淘汰最旧（最后一个测试，独占新上下文）。"""
    api.configure(db_path=":memory:", source_dir=SOURCE_DIR,
                  out_dir=os.path.join(BASE, "out", "reports"))
    ctx = api.get_context()
    for index in range(25):
        ctx.remember(model.RunResult(run_id=f"r{index:02d}", created_at="2026-01-01 00:00:00"))
    keys = ctx.cache_keys()
    assert len(keys) == api.RUN_CACHE_SIZE == 20
    assert keys[0] == "r05" and keys[-1] == "r24", keys
    assert ctx.lookup("r04") is None
    assert ctx.lookup("r24") is not None


def test_configure_rejects_unknown_kwargs():
    with pytest.raises(TypeError):
        api.configure(dbpath="oops")
    api.configure(db_path=":memory:")


def test_db_path_memory_is_not_absolutised():
    ctx = api.configure(db_path=":memory:")
    assert ctx.db_path == ":memory:"
    api.configure(db_path=":memory:")
