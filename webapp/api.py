# -*- coding: utf-8 -*-
"""框架无关的 Web 请求处理器（契约 §3）。

设计要点
--------
1. **纯函数入口**：``handle(method, path, query, headers, body_bytes)`` 返回
   ``(status:int, headers:dict[str,str], body:bytes)``。不依赖任何 Web 框架、不启动
   服务器、不占端口，因此 pytest/unittest 可以直接构造请求字节流并断言响应。
2. **零第三方依赖**：multipart 用标准库 ``email`` 解析，静态资源直接读文件，
   持久化交给 ``ledger.store``（契约 §2.6）。
3. **不猜测式调用**：跨模块只使用契约 §2.5/§2.6/§2.7 冻结的签名
   （``pipeline.run/scan_sources/options_from_dict/apply_correction/export/export_path``、
   ``Store.get_settings/save_settings/reset_settings/list_runs/get_run/save_run``）。
   这些模块由其他同事并行开发，因此全部**延迟导入**：任一依赖缺失时相关接口返回
   503 + 可读原因，绝不静默降级、绝不伪造数据。
4. **只在本地跑**：设置里没有 API Key / Base URL / 模型名等任何凭据字段，
   也**没有** `/api/settings/test-llm` 之类的连通性接口——工程不提供联网能力，
   因此不存在"密钥泄露"或"被误配置成联网"的风险面。上传的源文件只落在
   ``out/_uploads/`` 并在解析后立即删除；500 响应体只给可读信息，不回传堆栈。

契约补充（Lead 裁决，见 task-4）
- ``GET /api/run/{id}`` = ``run.to_dict(freq)`` + ``"txns"``（每条 ``t.to_dict()`` 删掉
  ``raw``），支持可选 ``?limit=N``（只截断 txns，不影响 summary）。
- ``POST /api/ingest`` 与 ``GET /api/run/{id}`` 返回同一形状（前端明细表依赖 txns）。
- ``POST /api/run/{id}/correct`` → ``{"ok", "txn", "audit"}``；txn_id 不存在 → 404。
- ``POST /api/run/{id}/export`` → ``ExportResult.to_dict()`` + ``download_url``。
- ``GET /api/taxonomy`` → ``{"taxonomy", "low_confidence", "taxonomy_source"}``。
"""
from __future__ import annotations

import json
import logging
import mimetypes
import os
import re
import threading
import uuid
from collections import OrderedDict
from typing import Any
from urllib.parse import parse_qs, quote, unquote

from ledger import model

VERSION = "1.0"

log = logging.getLogger("webapp.api")

WEBAPP_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(WEBAPP_DIR)

DEFAULT_DB_PATH = os.path.join(PROJECT_ROOT, "out", "app.db")
DEFAULT_SOURCE_DIR = os.path.join(PROJECT_ROOT, "26.9")
DEFAULT_OUT_DIR = os.path.join(PROJECT_ROOT, "out", "reports")
DEFAULT_STATIC_DIR = os.path.join(WEBAPP_DIR, "static")

#: 运行结果内存缓存容量（契约 task-4：超出按插入顺序淘汰最旧）
RUN_CACHE_SIZE = 20
#: 请求体上限（防止 Content-Length 巨大的上传把进程打爆）
MAX_BODY_BYTES = 256 * 1024 * 1024

#: PUT /api/settings 允许修改的字段（其余 → 400 + fields）
#: 注意：工程只在本地跑，**没有** mode / base_url / model_name / api_key
#: （在线模型能力已按用户要求整体移除，见 ledger/decide.py 末尾说明）。
EDITABLE_SETTINGS: tuple[str, ...] = (
    "theme", "freq", "start", "end", "fmt", "layout", "taxonomy", "low_confidence",
    "source_dir", "out_dir",
)

THEMES: tuple[str, ...] = ("auto", "light", "dark")

#: 本工程只在本地跑：不存在在线模式，这个值恒为 "offline"（仅供前端徽标与契约字段使用）
OFFLINE_MODE = "offline"

#: 已按用户要求**整体移除**的设置项（在线模型能力）。写入它们必须给专用错误文案，
#: 而不是落入"未知设置项"——否则用户不知道是"不存在"还是"被删了"。
REMOVED_SETTINGS: tuple[str, ...] = ("mode", "base_url", "model_name", "api_key")

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_RUN_RE = re.compile(r"^/api/run/([^/]+)$")
_CORRECT_RE = re.compile(r"^/api/run/([^/]+)/correct$")
_EXPORT_RE = re.compile(r"^/api/run/([^/]+)/export$")
_DOWNLOAD_RE = re.compile(r"^/api/run/([^/]+)/download$")

_STATIC_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".txt": "text/plain; charset=utf-8",
    ".map": "application/json; charset=utf-8",
}

_DOWNLOAD_TYPES = {
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".csv": "text/csv; charset=utf-8",
    ".zip": "application/zip",
    ".json": "application/json; charset=utf-8",
}

#: 路径 → (允许的方法, 处理函数名)。处理函数在 _ROUTES 之后定义。
_ROUTE_TABLE = (
    ("/api/health", ("GET", "HEAD"), "_handle_health"),
    ("/api/sources", ("GET", "HEAD"), "_handle_sources"),
    ("/api/taxonomy", ("GET", "HEAD"), "_handle_taxonomy"),
    ("/api/rules", ("GET", "HEAD"), "_handle_rules"),
    ("/api/settings", ("GET", "HEAD", "PUT"), "_handle_settings"),
    ("/api/settings/reset", ("POST",), "_handle_settings_reset"),
    ("/api/runs", ("GET", "HEAD"), "_handle_runs"),
    ("/api/ingest", ("POST",), "_handle_ingest"),
)


# ---------------------------------------------------------------------------
# 内部异常
# ---------------------------------------------------------------------------
class HTTPError(Exception):
    """带状态码与可读上下文的请求错误（由 handle 统一转成 JSON 响应）。"""

    def __init__(self, status: int, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.status = int(status)
        self.message = str(message)
        self.extra: dict[str, Any] = {k: v for k, v in extra.items() if v is not None}


def _as_db_path(db_path: str) -> str:
    """``:memory:`` 必须原样保留（不能 abspath 成磁盘路径）。"""
    text = str(db_path or DEFAULT_DB_PATH)
    if text == ":memory:":
        return text
    return os.path.abspath(text)


# ---------------------------------------------------------------------------
# 运行上下文
# ---------------------------------------------------------------------------
class WebContext:
    """进程级上下文：配置路径 + Store 句柄 + 运行结果缓存。

    Store 采用惰性打开：import 期不碰数据库（契约 §5 硬规则 3）。
    """

    def __init__(self, db_path: str = "", source_dir: str = "", out_dir: str = "",
                 static_dir: str = "", uploads_dir: str = "", store: Any = None) -> None:
        self.db_path = _as_db_path(db_path)
        self.source_dir = os.path.abspath(source_dir or DEFAULT_SOURCE_DIR)
        self.out_dir = os.path.abspath(out_dir or DEFAULT_OUT_DIR)
        self.static_dir = os.path.abspath(static_dir or DEFAULT_STATIC_DIR)
        self.uploads_dir = os.path.abspath(uploads_dir or os.path.join(
            os.path.dirname(self.out_dir), "_uploads"))
        self.notes: list[str] = []

        self._lock = threading.RLock()
        self._store = store
        self._store_checked = store is not None
        self._runs: "OrderedDict[str, model.RunResult]" = OrderedDict()

    # --- 记录降级原因（去重，供 /api/health 之外的人工排查） ------------------
    def note(self, message: str) -> None:
        if message not in self.notes:
            self.notes.append(message)

    # --- Store（惰性） -----------------------------------------------------
    @property
    def store(self) -> Any:
        with self._lock:
            if not self._store_checked:
                self._store_checked = True
                self._store = _open_store(self)
            return self._store

    # --- 运行结果缓存（FIFO，与「按插入顺序淘汰最旧」一致） -------------------
    def remember(self, run: model.RunResult) -> None:
        with self._lock:
            self._runs.pop(run.run_id, None)
            self._runs[run.run_id] = run
            while len(self._runs) > RUN_CACHE_SIZE:
                self._runs.popitem(last=False)

    def lookup(self, run_id: str) -> "model.RunResult | None":
        with self._lock:
            return self._runs.get(run_id)

    def cache_keys(self) -> list[str]:
        with self._lock:
            return list(self._runs)


_CONTEXT = WebContext()
_CONTEXT_LOCK = threading.RLock()

_KNOWN_CONFIGURE_KEYS = frozenset(
    ("db_path", "source_dir", "out_dir", "static_dir", "uploads_dir", "store"))


def _open_store(ctx: WebContext) -> Any:
    try:
        from ledger.store import Store  # 延迟导入：该模块由 report-io 并行交付
    except Exception as exc:  # noqa: BLE001 - 依赖未就绪时返回可读原因
        ctx.note(f"ledger.store 不可用（{type(exc).__name__}: {exc}）："
                 "设置 / 运行记录接口暂不可用")
        return None
    try:
        return Store(ctx.db_path)
    except Exception as exc:  # noqa: BLE001 - 建库失败不阻断整个服务
        ctx.note(f"Store 初始化失败（{type(exc).__name__}: {exc}）："
                 "设置 / 运行记录接口暂不可用")
        return None


def configure(**kwargs: Any) -> WebContext:
    """注入配置（server.py 与 unittest 共用）。

    接受 db_path / source_dir / out_dir / static_dir（契约 §3），以及 uploads_dir / store。
    未知关键字直接报错——写错参数名不应该被静默忽略。
    """
    unknown = set(kwargs) - _KNOWN_CONFIGURE_KEYS
    if unknown:
        raise TypeError(f"configure() 不认识的参数：{sorted(unknown)}；"
                        f"可用参数：{sorted(_KNOWN_CONFIGURE_KEYS)}")
    global _CONTEXT
    with _CONTEXT_LOCK:
        _CONTEXT = WebContext(
            db_path=kwargs.get("db_path") or "",
            source_dir=kwargs.get("source_dir") or "",
            out_dir=kwargs.get("out_dir") or "",
            static_dir=kwargs.get("static_dir") or "",
            uploads_dir=kwargs.get("uploads_dir") or "",
            store=kwargs.get("store"),
        )
        return _CONTEXT


def get_context() -> WebContext:
    return _CONTEXT


def reset() -> WebContext:
    """恢复默认上下文（测试用）。"""
    return configure()


# ---------------------------------------------------------------------------
# HTTP 工具
# ---------------------------------------------------------------------------
def _json_bytes(payload: Any) -> bytes:
    return json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")


def _json_response(status: int, payload: Any, extra: "dict[str, str] | None" = None
                   ) -> tuple[int, dict[str, str], bytes]:
    headers: dict[str, str] = {
        "Content-Type": "application/json; charset=utf-8",
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    }
    if extra:
        headers.update(extra)
    return status, headers, _json_bytes(payload)


def _error(status: int, message: str, **extra: Any) -> tuple[int, dict[str, str], bytes]:
    payload: dict[str, Any] = {"error": message, "status": int(status)}
    allow = extra.pop("allow", None)
    payload.update(extra)
    headers = {"Allow": allow} if allow else None
    return _json_response(int(status), payload, headers)


def _header(headers: Any, name: str) -> str:
    """大小写不敏感取请求头（headers 可为 dict、Message 或 [(k, v)]）。"""
    if not headers:
        return ""
    if isinstance(headers, dict):
        for key, value in headers.items():
            if str(key).lower() == name.lower():
                return "" if value is None else str(value)
        return ""
    getter = getattr(headers, "get", None)
    if callable(getter):
        try:
            value = getter(name)
        except Exception:  # noqa: BLE001
            value = None
        if value is not None:
            return str(value)
    try:
        for key, value in headers:
            if str(key).lower() == name.lower():
                return str(value)
    except Exception:  # noqa: BLE001
        return ""
    return ""


def _normalize_query(query: Any) -> dict[str, str]:
    """query 可为 None / dict[str,str] / dict[str,list] / 'a=1&b=2'。"""
    if not query:
        return {}
    if isinstance(query, str):
        return {k: (v[0] if v else "") for k, v in parse_qs(
            query.lstrip("?"), keep_blank_values=True).items()}
    if isinstance(query, dict):
        out: dict[str, str] = {}
        for key, value in query.items():
            if isinstance(value, (list, tuple)):
                out[str(key)] = str(value[0]) if value else ""
            else:
                out[str(key)] = "" if value is None else str(value)
        return out
    return {}


def _body_bytes(body: Any) -> bytes:
    if body is None:
        return b""
    if isinstance(body, bytes):
        return body
    if isinstance(body, bytearray):
        return bytes(body)
    if isinstance(body, str):
        return body.encode("utf-8")
    try:
        return bytes(body)
    except Exception:  # noqa: BLE001
        raise HTTPError(400, "请求体类型不受支持，请发送 bytes/str")


def _json_body(body: Any, *, required: bool = False) -> dict[str, Any]:
    raw = _body_bytes(body)
    if not raw.strip():
        if required:
            raise HTTPError(400, "请求体为空：需要 UTF-8 编码的 JSON 对象",
                            fields={"body": "不能为空"})
        return {}
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except UnicodeDecodeError:
        raise HTTPError(400, "请求体不是 UTF-8 文本",
                        fields={"body": "必须是 UTF-8 编码"})
    except Exception:  # noqa: BLE001 - json.JSONDecodeError 等
        raise HTTPError(400, "请求体不是合法 JSON",
                        fields={"body": "JSON 解析失败"})
    if not isinstance(data, dict):
        raise HTTPError(400, "请求体必须是 JSON 对象",
                        fields={"body": f"收到 {type(data).__name__}，应为 object"})
    return data


# ---------------------------------------------------------------------------
# multipart（标准库 email）
# ---------------------------------------------------------------------------
def _fix_filename(name: str) -> str:
    """浏览器常把 UTF-8 文件名当 latin-1 发出来，尽力还原中文名。"""
    if not name:
        return name
    try:
        return name.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError, AttributeError):
        return name


def parse_multipart(content_type: str, body: bytes) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """返回 (普通字段, 文件列表)。文件项：{"field", "filename", "content"}。"""
    from email import policy
    from email.parser import BytesParser

    fields: dict[str, str] = {}
    files: list[dict[str, Any]] = []
    if "multipart/form-data" not in (content_type or "").lower():
        return fields, files
    raw = (b"Content-Type: " + content_type.encode("latin-1", "replace")
           + b"\r\nMIME-Version: 1.0\r\n\r\n" + _body_bytes(body))
    try:
        message = BytesParser(policy=policy.default).parsebytes(raw)
    except Exception:  # noqa: BLE001 - 畸形 multipart 交给上层报 400
        return fields, files
    try:
        parts = list(message.iter_parts())
    except Exception:  # noqa: BLE001
        return fields, files
    for part in parts:
        try:
            name = part.get_param("name", header="content-disposition") or ""
            filename = part.get_filename()
            payload = part.get_payload(decode=True) or b""
        except Exception:  # noqa: BLE001 - 单个 part 畸形不拖垮整个请求
            continue
        if filename:
            files.append({"field": str(name), "filename": _fix_filename(str(filename)),
                          "content": payload})
        elif name:
            charset = part.get_content_charset() or "utf-8"
            try:
                fields[str(name)] = payload.decode(charset, "replace")
            except LookupError:
                fields[str(name)] = payload.decode("utf-8", "replace")
    return fields, files


_SAFE_NAME_RE = re.compile(r"[^\w\u4e00-\u9fff.\-]+")


def _safe_upload_name(filename: str) -> str:
    """只保留安全字符，强制保留扩展名（pipeline 依赖 .xlsx/.csv 判断源文件）。"""
    base = os.path.basename(str(filename or "").replace("\\", "/")).strip()
    base = _SAFE_NAME_RE.sub("_", base) or "upload.xlsx"
    stem, ext = os.path.splitext(base)
    ext = ext.lower()
    if ext not in (".xlsx", ".xlsm", ".csv"):
        ext = ".xlsx"
    return (stem[:80] or "upload") + ext


# ---------------------------------------------------------------------------
# 输出整形
# ---------------------------------------------------------------------------
def _public_txn(txn: model.Txn) -> dict[str, Any]:
    """txn.to_dict() 去掉 ``raw``（原始行又大又不必外传，契约补充）。"""
    data = txn.to_dict()
    data.pop("raw", None)
    return data


def _run_payload(run: model.RunResult, freq: str, limit: "int | None" = None) -> dict[str, Any]:
    """``run.to_dict(freq)`` 再追加 ``txns``（不含 raw，可用 limit 截断）。"""
    data = run.to_dict(freq)
    txns = [_public_txn(t) for t in run.txns]
    if limit is not None and limit >= 0:
        txns = txns[:limit]
    data["txns"] = txns
    return data


# ---------------------------------------------------------------------------
# 设置（契约 §2.6 / task-4）
# ---------------------------------------------------------------------------
def _settings_dict(store: Any) -> dict[str, Any]:
    """把 Store.get_settings() 的返回值统一成 dict（dataclass 或 dict 均可）。"""
    settings = store.get_settings()
    if isinstance(settings, dict):
        return dict(settings)
    data = getattr(settings, "__dict__", None)
    if isinstance(data, dict):
        return dict(data)
    raise HTTPError(500, "Store.get_settings() 返回值不可识别（既不是 dict 也不是 dataclass）")


def _need_store(ctx: WebContext) -> Any:
    store = ctx.store
    if store is None:
        reason = ctx.notes[0] if ctx.notes else "ledger.store 尚未就绪"
        raise HTTPError(503, f"持久化存储不可用：{reason}", hint="请稍后重试或检查 out/app.db")
    return store


def _settings_public(ctx: WebContext) -> dict[str, Any]:
    """GET/PUT /api/settings 的响应体。

    设置里已经没有任何凭据字段（在线模型能力已移除），因此不存在需要遮蔽的密钥；
    仍然提供 ``settings`` 别名，避免前端在两种常见形状之间猜。
    """
    store = _need_store(ctx)
    raw = _settings_dict(store)
    public = {k: v for k, v in raw.items() if k in EDITABLE_SETTINGS}
    payload: dict[str, Any] = dict(public)
    payload.update({
        "settings": dict(public),
        "editable": list(EDITABLE_SETTINGS),
    })
    return payload


def _validate_setting(key: str, value: Any) -> tuple[bool, Any, str]:
    """逐项校验（契约 §2.6）。返回 (是否合法, 归一化值, 字段级错误)。"""
    if key == "theme":
        if value not in THEMES:
            return False, None, "必须是 auto / light / dark 之一"
        return True, str(value), ""
    if key == "freq":
        if value not in model.FREQS:
            return False, None, "必须是 day / month / year 之一"
        return True, str(value), ""
    if key == "fmt":
        if value not in model.FORMATS:
            return False, None, "必须是 xlsx / csv 之一"
        return True, str(value), ""
    if key == "layout":
        if value not in model.LAYOUTS:
            return False, None, "必须是 workbook / long / zip 之一"
        return True, str(value), ""
    if key in ("start", "end"):
        text = "" if value is None else str(value).strip().replace("/", "-")
        if not text:
            return True, "", ""
        if not _DATE_RE.fullmatch(text):
            return False, None, "需为 YYYY-MM-DD 格式（留空表示不限）"
        return True, text, ""
    if key == "taxonomy":
        if not isinstance(value, (list, tuple)):
            return False, None, "必须是分类名数组"
        cleaned = [str(item).strip() for item in value if str(item).strip()]
        if not cleaned:
            return False, None, "至少需要一个分类"
        return True, cleaned, ""
    if key == "low_confidence":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False, None, "必须是 0~1 之间的数值"
        number = float(value)
        if not (0.0 <= number <= 1.0):
            return False, None, "必须在 0~1 之间"
        return True, number, ""
    if key in REMOVED_SETTINGS:
        # 防御性保留：正常路径由 _handle_settings 提前拦截并给专用文案（见该处说明）。
        # 这里保证即使有人直接调用 _validate_setting，也不会把已移除的键当成合法设置。
        return False, None, "该设置项已移除（本工程只在本地跑，不提供在线模型能力）"
    if key in ("source_dir", "out_dir"):
        text = "" if value is None else str(value).strip()
        if not text:
            return False, None, "不能为空"
        return True, text, ""
    return False, None, f"未知设置项 {key!r}"


def _base_options(store: Any | None) -> model.RunOptions:
    """以持久化设置为基线构造 RunOptions（不可用时回落契约默认值）。"""
    if store is None:
        return model.RunOptions()
    try:
        raw = _settings_dict(store)
        return model.RunOptions(
            freq=str(raw.get("freq") or model.FREQ_MONTH),
            start=str(raw.get("start") or ""),
            end=str(raw.get("end") or ""),
            fmt=str(raw.get("fmt") or model.FMT_XLSX),
            layout=str(raw.get("layout") or model.LAYOUT_WORKBOOK),
            taxonomy=[str(c) for c in (raw.get("taxonomy") or model.DEFAULT_TAXONOMY)],
        )
    except Exception as exc:  # noqa: BLE001 - 设置损坏不应让接口 500
        log.warning("读取设置作为导出基线失败，回落默认值：%s", type(exc).__name__)
        return model.RunOptions()


# ---------------------------------------------------------------------------
# 路由处理函数
# ---------------------------------------------------------------------------
def _handle_health(ctx: WebContext, method: str, query: dict[str, str],
                   headers: Any, body: bytes) -> tuple[int, dict[str, str], bytes]:
    payload = {
        "status": "ok",
        "version": VERSION,
        # 恒为 offline：本工程只在本地跑，不提供在线模型能力（key 保留以兼容前端徽标）
        "mode": OFFLINE_MODE,
        "contract": model.CONTRACT_VERSION,
    }
    return _json_response(200, payload)


def _handle_sources(ctx: WebContext, method: str, query: dict[str, str],
                    headers: Any, body: bytes) -> tuple[int, dict[str, str], bytes]:
    pipeline = _pipeline()
    try:
        scan = pipeline.scan_sources(ctx.source_dir)
    except HTTPError:
        raise
    except Exception as exc:  # noqa: BLE001 - 依赖未就绪 → 503，其余 → 500
        _reraise_dependency_error(exc)
        raise
    return _json_response(200, scan)


def _handle_taxonomy(ctx: WebContext, method: str, query: dict[str, str],
                     headers: Any, body: bytes) -> tuple[int, dict[str, str], bytes]:
    store = ctx.store
    taxonomy: list[str] = list(model.DEFAULT_TAXONOMY)
    low = 0.55
    source = "default"
    if store is not None:
        try:
            raw = _settings_dict(store)
            taxonomy = [str(c) for c in (raw.get("taxonomy") or model.DEFAULT_TAXONOMY)]
            low = float(raw.get("low_confidence", 0.55))
            source = "settings"
        except Exception as exc:  # noqa: BLE001 - 设置不可读时用契约默认值
            log.warning("读取 taxonomy 设置失败，回落默认分类：%s", type(exc).__name__)
    return _json_response(200, {"taxonomy": taxonomy, "low_confidence": low,
                                "taxonomy_source": source})


def _handle_rules(ctx: WebContext, method: str, query: dict[str, str],
                  headers: Any, body: bytes) -> tuple[int, dict[str, str], bytes]:
    """分类规则只读视图（设置面板「查看分类规则」按需调用）。

    背景：明细表原先在「分类」列里逐行堆「规则[学杂费·学习与考试]：命中…（依据：教材）」，
    248 行下来噪音很大。改为不在明细里显示，需要时在设置里点开看规则库。
    **逐笔的分类理由没有丢失**：导出的「明细」sheet 仍有「分类理由」列（17 列扩展 schema）。
    """
    try:
        from ledger import rules as rules_mod  # 延迟导入，与其他跨模块调用一致
    except Exception as exc:  # noqa: BLE001
        raise HTTPError(503, f"ledger.rules 不可用：{type(exc).__name__}",
                        hint="分类规则库尚未就绪")

    def _one(rule: Any) -> dict[str, Any]:
        return {
            "category": getattr(rule, "category", ""),
            "source": getattr(rule, "source", "builtin"),
            "weight": float(getattr(rule, "weight", 0.0) or 0.0),
            "keywords": list(getattr(rule, "keywords", ()) or ()),
            "types": list(getattr(rule, "types", ()) or ()),
            "reason": getattr(rule, "reason", "") or "",
            "direction": getattr(rule, "direction", None),
            "amount_min": getattr(rule, "amount_min", None),
            "amount_max": getattr(rule, "amount_max", None),
        }

    try:
        builtin = list(rules_mod.default_rules())
    except Exception as exc:  # noqa: BLE001
        raise HTTPError(503, f"读取规则库失败：{type(exc).__name__}")

    learned: list[Any] = []
    if ctx.store is not None:
        try:
            corrections = ctx.store.list_corrections()
        except Exception:  # noqa: BLE001 - 规则视图不该因为纠正表读不出而失败
            corrections = []
        if corrections:
            try:
                learned = list(rules_mod.load_learned(corrections))
            except Exception as exc:  # noqa: BLE001
                log.warning("读取已学习规则失败：%s", type(exc).__name__)

    taxonomy = list(model.DEFAULT_TAXONOMY)
    if ctx.store is not None:
        try:
            taxonomy = [str(c) for c in (_settings_dict(ctx.store).get("taxonomy")
                                         or model.DEFAULT_TAXONOMY)]
        except Exception:  # noqa: BLE001
            pass

    return _json_response(200, {
        "taxonomy": taxonomy,
        "count": len(builtin) + len(learned),
        "builtin_count": len(builtin),
        "learned_count": len(learned),
        "rules": [_one(r) for r in builtin] + [_one(r) for r in learned],
        "note": ("逐笔的分类理由保留在导出文件的「明细」sheet「分类理由」列；"
                 "界面不再在明细表里逐行显示，需要时在此查看规则库。"),
    })


def _handle_settings(ctx: WebContext, method: str, query: dict[str, str],
                     headers: Any, body: bytes) -> tuple[int, dict[str, str], bytes]:
    if method in ("GET", "HEAD"):
        return _json_response(200, _settings_public(ctx))

    store = _need_store(ctx)
    data = _json_body(body, required=True)
    fields: dict[str, str] = {}
    normalized: dict[str, Any] = {}
    for key, value in data.items():
        if key in REMOVED_SETTINGS:
            # 先于"未知键"判断：这 4 个键是被**有意删除**的能力，
            # 要给用户一条能看懂的原因，而不是笼统的"未知设置项"。
            # （上一版把这段放在 _validate_setting 里，但调用方先按未知键拦掉了，
            #   于是那段分支永远不执行、文案从未生效——已修正为在此处判断。）
            fields[str(key)] = "该设置项已移除（本工程只在本地跑，不提供在线模型能力）"
            continue
        if key not in EDITABLE_SETTINGS:
            fields[str(key)] = "未知设置项（不是可修改的设置字段）"
            continue
        ok, clean, error = _validate_setting(str(key), value)
        if not ok:
            fields[str(key)] = error
            continue
        normalized[str(key)] = clean
    if not normalized and not fields:
        raise HTTPError(400, "请求体没有任何可修改的设置字段",
                        fields={"body": "至少提供一个设置字段"})
    if fields:
        raise HTTPError(400, "设置校验失败", fields=fields)
    try:
        store.save_settings(patch=normalized)
    except TypeError:  # 兼容 save_settings(patch) 的位置参数写法
        store.save_settings(normalized)
    payload = _settings_public(ctx)
    payload.update({"ok": True, "applied": sorted(normalized)})
    return _json_response(200, payload)


def _handle_settings_reset(ctx: WebContext, method: str, query: dict[str, str],
                           headers: Any, body: bytes) -> tuple[int, dict[str, str], bytes]:
    store = _need_store(ctx)
    store.reset_settings()
    payload = _settings_public(ctx)
    payload.update({"ok": True, "reset": True})
    return _json_response(200, payload)


def _handle_runs(ctx: WebContext, method: str, query: dict[str, str],
                 headers: Any, body: bytes) -> tuple[int, dict[str, str], bytes]:
    store = _need_store(ctx)
    limit = 20
    raw_limit = query.get("limit")
    if raw_limit not in (None, ""):
        try:
            limit = int(raw_limit)
        except (TypeError, ValueError):
            raise HTTPError(400, "limit 必须是整数", fields={"limit": "必须是整数"})
        if limit <= 0:
            raise HTTPError(400, "limit 必须是正整数", fields={"limit": "必须 > 0"})
    try:
        rows = store.list_runs(limit=limit)
    except TypeError:  # 兼容 list_runs() 的无参实现
        rows = store.list_runs()
    rows = list(rows or [])
    # ``runs`` 与 ``items`` 指向同一份数据：items 与 /api/sources 同形，便于前端复用渲染
    return _json_response(200, {"runs": rows, "items": rows, "count": len(rows)})


def _handle_ingest(ctx: WebContext, method: str, query: dict[str, str],
                   headers: Any, body: bytes) -> tuple[int, dict[str, str], bytes]:
    """multipart（字段 files / file）或 JSON {"paths": [...]} → 解析→决策→审计。"""
    pipeline = _pipeline()
    stores = ctx.store
    content_type = _header(headers, "content-type")
    uploads: list[str] = []
    try:
        if "multipart/form-data" in content_type.lower():
            _fields, files = parse_multipart(content_type, body)
            if not files:
                raise HTTPError(
                    400, "没有收到上传文件：请在 multipart 表单里用 files（可多个）或 file 字段提交",
                    fields={"files": "未提供文件"})
            os.makedirs(ctx.uploads_dir, exist_ok=True)
            for item in files:
                name = f"{uuid.uuid4().hex[:8]}_{_safe_upload_name(item['filename'])}"
                target = os.path.join(ctx.uploads_dir, name)
                with open(target, "wb") as handle:
                    handle.write(item["content"])
                uploads.append(target)
            payload: dict[str, Any] = {"paths": list(uploads)}
            requested = list(uploads)
        else:
            payload = _json_body(body, required=True)
            paths = payload.get("paths")
            if paths is None:
                raise HTTPError(400, "缺少 paths 字段：需要 JSON {\"paths\": [...]}",
                                fields={"paths": "必填"})
            if isinstance(paths, str):
                paths = [paths]
            if not isinstance(paths, (list, tuple)) or not paths:
                raise HTTPError(400, "paths 必须是非空数组",
                                fields={"paths": "必须是非空数组"})
            requested = [str(p).strip() for p in paths if str(p).strip()]
            if not requested:
                raise HTTPError(400, "paths 里没有有效路径",
                                fields={"paths": "必须是非空字符串"})
            resolved = [p if os.path.isabs(p) else os.path.join(ctx.source_dir, p)
                        for p in requested]
            existing = [p for p in resolved if os.path.isfile(p)]
            if not existing:
                raise HTTPError(400, "paths 里没有找到任何存在的文件",
                                fields={"paths": "文件不存在"},
                                details={"given": requested[:20]})
            payload = dict(payload)
            payload["paths"] = existing

        try:
            options = pipeline.options_from_dict(payload, base=_base_options(stores))
        except ValueError as exc:
            raise HTTPError(400, f"运行参数非法：{exc}", fields={"options": str(exc)})

        # 纯离线：分类由 ledger.decide 的规则库完成，本工程不存在在线模型路径
        try:
            run = pipeline.run(payload["paths"], options, store=stores)
        except HTTPError:
            raise
        except ValueError as exc:
            # 契约 §3：文件无法解析 → 422 + details + hint
            raise HTTPError(422, str(exc),
                            details={"paths": payload["paths"][:20]},
                            hint="请确认是微信账单 xlsx 或支付宝交易明细 csv，且文件未被加密")
        except Exception as exc:  # noqa: BLE001
            _reraise_dependency_error(exc)
            raise
    finally:
        # 上传的源文件只在本次解析期间存在，解析完立即删除（隐私 + 不长期留存）
        for path in uploads:
            try:
                os.unlink(path)
            except OSError:
                pass

    ctx.remember(run)
    return _json_response(200, _run_payload(run, options.freq))


def _handle_get_run(ctx: WebContext, run_id: str, query: dict[str, str]) -> tuple[int, dict[str, str], bytes]:
    freq = query.get("freq") or model.FREQ_MONTH
    if freq not in model.FREQS:
        raise HTTPError(400, f"freq 非法：{freq!r}，应为 day / month / year 之一",
                        fields={"freq": "必须是 day / month / year 之一"})
    limit: "int | None" = None
    raw_limit = query.get("limit")
    if raw_limit not in (None, ""):
        try:
            limit = int(raw_limit)
        except (TypeError, ValueError):
            raise HTTPError(400, "limit 必须是正整数", fields={"limit": "必须是正整数"})
        if limit <= 0:
            raise HTTPError(400, "limit 必须是正整数", fields={"limit": "必须 > 0"})

    run = ctx.lookup(run_id)
    origin = "cache"
    if run is None:
        store = ctx.store
        if store is not None:
            try:
                run = store.get_run(run_id)
            except Exception as exc:  # noqa: BLE001 - 读库失败按未找到处理并记日志
                log.warning("store.get_run(%s) 失败：%s", run_id, type(exc).__name__)
                run = None
            origin = "store"
    if run is None:
        raise HTTPError(404, f"未找到运行记录 {run_id}",
                        hint="请先 POST /api/ingest，或用 GET /api/runs 查看可用 run_id")
    ctx.remember(run)
    return _json_response(200, _run_payload(run, freq, limit), {"X-Run-Source": origin})


def _handle_correct(ctx: WebContext, run_id: str, headers: Any, body: bytes
                    ) -> tuple[int, dict[str, str], bytes]:
    pipeline = _pipeline()
    store = ctx.store
    data = _json_body(body, required=True)
    txn_id = str(data.get("txn_id") or "").strip()
    category = str(data.get("category") or "").strip()
    fields: dict[str, str] = {}
    if not txn_id:
        fields["txn_id"] = "必填"
    if not category:
        fields["category"] = "必填"
    if fields:
        raise HTTPError(400, "纠正参数非法", fields=fields)

    run = _load_run(ctx, run_id)
    warning = ""
    if run.taxonomy and category not in run.taxonomy:
        warning = f"分类 {category!r} 不在当前分类体系中，已按原样写入（可能产生额外分类列）"
    try:
        ok = pipeline.apply_correction(run, txn_id, category, store=store, note="web 界面纠正")
    except Exception as exc:  # noqa: BLE001
        _reraise_dependency_error(exc)
        raise
    if not ok:
        raise HTTPError(404, f"运行 {run_id} 中不存在交易 {txn_id}")

    if store is not None:
        try:
            store.save_run(run)
        except Exception as exc:  # noqa: BLE001 - 持久化失败不改变本次响应
            log.warning("保存纠正后的运行记录失败：%s", type(exc).__name__)

    updated = next((t for t in run.txns if t.txn_id == txn_id), None)
    payload: dict[str, Any] = {
        "ok": True,
        "txn": _public_txn(updated) if updated is not None else None,
        "audit": run.audit.to_dict(),
    }
    if warning:
        payload["warning"] = warning
    return _json_response(200, payload)


def _handle_export(ctx: WebContext, run_id: str, headers: Any, body: bytes
                   ) -> tuple[int, dict[str, str], bytes]:
    pipeline = _pipeline()
    store = ctx.store
    data = _json_body(body, required=False)
    run = _load_run(ctx, run_id)
    try:
        options = pipeline.options_from_dict(data, base=_base_options(store))
    except ValueError as exc:
        raise HTTPError(400, f"导出参数非法：{exc}", fields={"options": str(exc)})
    try:
        exported = pipeline.export(run, options, ctx.out_dir)
    except Exception as exc:  # noqa: BLE001
        _reraise_dependency_error(exc)
        raise
    payload = exported.to_dict()
    payload["download_url"] = (f"/api/run/{quote(str(run_id), safe='')}/download"
                               f"?file={quote(str(payload.get('filename') or ''))}")
    payload["freq"] = options.freq
    return _json_response(200, payload)


def _handle_download(ctx: WebContext, run_id: str, query: dict[str, str]
                     ) -> tuple[int, dict[str, str], bytes]:
    pipeline = _pipeline()
    filename = query.get("file") or ""
    if not filename.strip():
        raise HTTPError(400, "缺少 file 查询参数", fields={"file": "必填"})
    # export_path 已做目录穿越防护（只允许 out_dir 内的普通文件）
    path = pipeline.export_path(ctx.out_dir, filename)
    if not path:
        raise HTTPError(404, f"产物文件不存在或不在输出目录内：{filename}",
                        hint="只允许下载 out_dir 内由 export 生成的文件")
    try:
        with open(path, "rb") as handle:
            blob = handle.read()
    except OSError as exc:
        raise HTTPError(404, f"产物文件不可读：{type(exc).__name__}")
    name = os.path.basename(path)
    ext = os.path.splitext(name)[1].lower()
    content_type = _DOWNLOAD_TYPES.get(ext) or mimetypes.guess_type(name)[0] or "application/octet-stream"
    ascii_name = name.encode("ascii", "ignore").decode("ascii").replace('"', "_") or "download"
    headers = {
        "Content-Type": content_type,
        "Content-Disposition": (f'attachment; filename="{ascii_name}"; '
                                f"filename*=UTF-8''{quote(name)}"),
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    }
    return 200, headers, blob


# ---------------------------------------------------------------------------
# 静态资源
# ---------------------------------------------------------------------------
def _static_response(ctx: WebContext, rel: str) -> tuple[int, dict[str, str], bytes]:
    rel = unquote(rel or "").replace("\\", "/").lstrip("/")
    if not rel or "\x00" in rel:
        raise HTTPError(400, "静态资源路径非法")
    base = os.path.abspath(ctx.static_dir)
    target = os.path.abspath(os.path.join(base, rel))
    if target != base and not target.startswith(base + os.sep):
        raise HTTPError(404, "静态资源路径越界")
    if not os.path.isfile(target):
        raise HTTPError(404, f"静态资源不存在：{rel}",
                        hint=f"前端资源目录：{ctx.static_dir}")
    ext = os.path.splitext(target)[1].lower()
    content_type = _STATIC_TYPES.get(ext) or mimetypes.guess_type(target)[0] or "application/octet-stream"
    try:
        with open(target, "rb") as handle:
            blob = handle.read()
    except OSError as exc:
        raise HTTPError(404, f"静态资源不可读：{type(exc).__name__}")
    headers = {
        "Content-Type": content_type,
        "Cache-Control": "no-cache",
        "X-Content-Type-Options": "nosniff",
    }
    return 200, headers, blob


# ---------------------------------------------------------------------------
# 依赖与错误
# ---------------------------------------------------------------------------
def _pipeline():
    """延迟导入 ledger.pipeline（模块本身已就绪，但其依赖可能仍在并行开发中）。"""
    try:
        from ledger import pipeline
    except Exception as exc:  # noqa: BLE001
        raise HTTPError(503, f"ledger.pipeline 不可用：{type(exc).__name__}: {exc}")
    return pipeline


def _reraise_dependency_error(exc: Exception) -> None:
    """把「同事模块尚未落地」翻译成 503，而不是笼统的 500。"""
    if isinstance(exc, ImportError):
        raise HTTPError(503, f"依赖模块尚未就绪：{exc}")
    if isinstance(exc, FileNotFoundError):
        raise HTTPError(503, f"运行环境缺少文件：{exc}")


def _load_run(ctx: WebContext, run_id: str) -> model.RunResult:
    run = ctx.lookup(run_id)
    if run is None and ctx.store is not None:
        try:
            run = ctx.store.get_run(run_id)
        except Exception as exc:  # noqa: BLE001
            log.warning("store.get_run(%s) 失败：%s", run_id, type(exc).__name__)
            run = None
    if run is None:
        raise HTTPError(404, f"未找到运行记录 {run_id}",
                        hint="请先 POST /api/ingest，或用 GET /api/runs 查看可用 run_id")
    ctx.remember(run)
    return run


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------
def handle(method: str, path: str, query: Any, headers: Any, body: Any
           ) -> tuple[int, dict[str, str], bytes]:
    """契约 §3 的纯函数入口。任何未捕获异常都转成 500，且响应体不含堆栈。"""
    method = str(method or "GET").upper()
    raw_path = unquote(str(path or "/").split("?", 1)[0].split("#", 1)[0]) or "/"
    params = _normalize_query(query)
    ctx = get_context()
    try:
        status, resp_headers, payload = _dispatch(ctx, method, raw_path, params, headers, body)
    except HTTPError as exc:
        status, resp_headers, payload = _error(exc.status, exc.message, **exc.extra)
    except Exception as exc:  # noqa: BLE001 - 兜底：绝不把堆栈交给前端
        log.exception("未捕获异常 %s %s", method, raw_path)
        extra: dict[str, Any] = {"hint": "服务端日志有详细信息"}
        if os.environ.get("JIZHANG_DEBUG"):
            extra["debug"] = f"{type(exc).__name__}: {exc}"
        status, resp_headers, payload = _error(500, f"内部错误：{type(exc).__name__}", **extra)
    return _finalize(method, status, resp_headers, payload)


def _dispatch(ctx: WebContext, method: str, path: str, params: dict[str, str],
              headers: Any, body: bytes) -> tuple[int, dict[str, str], bytes]:
    # --- CORS 预检：前端 fetch 需要正确处理 OPTIONS ---
    if method == "OPTIONS":
        return 204, {
            "Allow": "GET, HEAD, POST, PUT, OPTIONS",
            "Access-Control-Allow-Methods": "GET, HEAD, POST, PUT, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type",
            "Access-Control-Max-Age": "600",
            "Content-Length": "0",
        }, b""

    # --- SPA 与静态资源 ---
    if method in ("GET", "HEAD"):
        if path in ("/", "/index.html"):
            return _static_response(ctx, "index.html")
        if path == "/favicon.ico":
            return _favicon(ctx)
        if path.startswith("/static/"):
            return _static_response(ctx, path[len("/static/"):])

    # --- 固定路径路由 ---
    for route, allowed, handler_name in _ROUTE_TABLE:
        if path == route:
            if method not in allowed:
                raise HTTPError(405, f"该接口不支持 {method} 方法",
                                allow=", ".join(allowed) + ", OPTIONS")
            handler = globals()[handler_name]
            return handler(ctx, method, params, headers, body)

    # --- 带 run_id 的路由 ---
    match = _RUN_RE.match(path)
    if match:
        if method not in ("GET", "HEAD"):
            raise HTTPError(405, "该接口不支持此方法", allow="GET, HEAD, OPTIONS")
        return _handle_get_run(ctx, match.group(1), params)

    match = _CORRECT_RE.match(path)
    if match:
        if method != "POST":
            raise HTTPError(405, "该接口不支持此方法", allow="POST, OPTIONS")
        return _handle_correct(ctx, match.group(1), headers, body)

    match = _EXPORT_RE.match(path)
    if match:
        if method != "POST":
            raise HTTPError(405, "该接口不支持此方法", allow="POST, OPTIONS")
        return _handle_export(ctx, match.group(1), headers, body)

    match = _DOWNLOAD_RE.match(path)
    if match:
        if method not in ("GET", "HEAD"):
            raise HTTPError(405, "该接口不支持此方法", allow="GET, HEAD, OPTIONS")
        return _handle_download(ctx, match.group(1), params)

    raise HTTPError(404, f"没有这个接口：{method} {path}")


def _favicon(ctx: WebContext) -> tuple[int, dict[str, str], bytes]:
    for candidate in ("favicon.ico", "favicon.svg", "favicon.png"):
        path = os.path.join(ctx.static_dir, candidate)
        if os.path.isfile(path):
            return _static_response(ctx, candidate)
    raise HTTPError(404, "缺少站点图标 favicon（webapp/static/favicon.svg）")


def _finalize(method: str, status: int, headers: dict[str, str], payload: bytes
              ) -> tuple[int, dict[str, str], bytes]:
    headers = dict(headers or {})
    headers.setdefault("Content-Type", "application/octet-stream")
    headers["Content-Length"] = str(len(payload))
    if method == "HEAD":
        return status, headers, b""
    if status == 204:
        return status, headers, b""
    return status, headers, payload
