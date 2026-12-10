# -*- coding: utf-8 -*-
"""SQLite 持久化：设置 / 纠正记录 / 运行结果（契约 §2.6）。

设计要点：
  * `db_path=":memory:"` 可用；`:memory:` 以及任何连接失败都回落到进程内 dict，
    绝不因为缺表/并发抛未捕获异常。
  * 每条写入失败都记入 `self.notes`（`Store` 任何方法都不抛）。
  * `RunResult` 往返序列化用本模块私有 schema（不是 `to_dict()`，那个是给
    HTTP 前端用的视图），保证 `get_run` 能完整还原 txns 的 datetime 与
    category/confidence/reason/flags。
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime
from typing import Any, Sequence

from . import model
from .settings import Settings, default_settings

SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS settings (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        data TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS corrections (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        txn_id TEXT NOT NULL DEFAULT '',
        pattern TEXT NOT NULL DEFAULT '',
        category TEXT NOT NULL DEFAULT '',
        source TEXT NOT NULL DEFAULT '',
        note TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS runs (
        run_id TEXT PRIMARY KEY,
        created_at TEXT NOT NULL,
        txn_count INTEGER NOT NULL DEFAULT 0,
        audit_ok INTEGER NOT NULL DEFAULT 1,
        data TEXT NOT NULL
    )
    """,
)

_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"


# --------------------------------------------------------------------------
# RunResult <-> dict（私有往返 schema）
# --------------------------------------------------------------------------
def txn_to_dict(txn: model.Txn) -> dict[str, Any]:
    return {
        "txn_id": txn.txn_id,
        "source": txn.source,
        "time": txn.time.strftime(_TIME_FORMAT),
        "direction": txn.direction,
        "amount": float(txn.amount),
        "trade_type": txn.trade_type,
        "counterparty": txn.counterparty,
        "product": txn.product,
        "pay_method": txn.pay_method,
        "status": txn.status,
        "order_no": txn.order_no,
        "merchant_no": txn.merchant_no,
        "note": txn.note,
        "raw": dict(txn.raw or {}),
        "raw_index": int(txn.raw_index),
        "category": txn.category,
        "confidence": float(txn.confidence),
        "reason": txn.reason,
        "candidates": [[str(c), float(s)] for c, s in (txn.candidates or [])],
        "flags": list(txn.flags or []),
        "source_file": txn.source_file,
    }


def txn_from_dict(data: dict[str, Any]) -> model.Txn:
    when = data.get("time")
    when_dt = (
        when if isinstance(when, datetime)
        else datetime.strptime(str(when), _TIME_FORMAT)
    )
    return model.Txn(
        txn_id=str(data.get("txn_id", "")),
        source=str(data.get("source", model.SOURCE_UNKNOWN)),
        time=when_dt,
        direction=str(data.get("direction", model.DIR_NEUTRAL)),
        amount=float(data.get("amount", 0.0)),
        trade_type=str(data.get("trade_type", "") or ""),
        counterparty=str(data.get("counterparty", "") or ""),
        product=str(data.get("product", "") or ""),
        pay_method=str(data.get("pay_method", "") or ""),
        status=str(data.get("status", "") or ""),
        order_no=str(data.get("order_no", "") or ""),
        merchant_no=str(data.get("merchant_no", "") or ""),
        note=str(data.get("note", "") or ""),
        raw=dict(data.get("raw") or {}),
        raw_index=int(data.get("raw_index") or 0),
        category=str(data.get("category", "") or ""),
        confidence=float(data.get("confidence", 0.0) or 0.0),
        reason=str(data.get("reason", "") or ""),
        candidates=[(str(c), float(s)) for c, s in (data.get("candidates") or [])],
        flags=[str(f) for f in (data.get("flags") or [])],
        source_file=str(data.get("source_file", "") or ""),
    )


def declared_to_dict(declared: model.DeclaredStats) -> dict[str, Any]:
    return {
        "total_count": declared.total_count,
        "by_direction": {k: [int(v[0]), float(v[1])]
                         for k, v in (declared.by_direction or {}).items()},
        "raw_lines": list(declared.raw_lines or []),
        "period_start": declared.period_start,
        "period_end": declared.period_end,
    }


def declared_from_dict(data: dict[str, Any] | None) -> model.DeclaredStats:
    data = data or {}
    by_direction: dict[str, tuple[int, float]] = {}
    for key, value in (data.get("by_direction") or {}).items():
        if isinstance(value, (list, tuple)) and len(value) >= 2:
            by_direction[str(key)] = (int(value[0]), float(value[1]))
    total = data.get("total_count")
    return model.DeclaredStats(
        total_count=None if total is None else int(total),
        by_direction=by_direction,
        raw_lines=[str(x) for x in (data.get("raw_lines") or [])],
        period_start=str(data.get("period_start", "") or ""),
        period_end=str(data.get("period_end", "") or ""),
    )


def source_to_dict(src: model.SourceFile) -> dict[str, Any]:
    return {
        "path": src.path,
        "source": src.source,
        "declared": declared_to_dict(src.declared),
        "rows": [txn_to_dict(t) for t in src.rows],
        "header_row_index": int(src.header_row_index),
        "encoding": src.encoding,
        "warnings": list(src.warnings or []),
    }


def source_from_dict(data: dict[str, Any]) -> model.SourceFile:
    return model.SourceFile(
        path=str(data.get("path", "")),
        source=str(data.get("source", model.SOURCE_UNKNOWN)),
        declared=declared_from_dict(data.get("declared")),
        rows=[txn_from_dict(r) for r in (data.get("rows") or [])],
        header_row_index=int(data.get("header_row_index") or 0),
        encoding=str(data.get("encoding", "") or ""),
        warnings=[str(w) for w in (data.get("warnings") or [])],
    )


def audit_to_dict(report: model.AuditReport) -> dict[str, Any]:
    return {
        "ok": bool(report.ok),
        "findings": [
            {"level": f.level, "code": f.code, "message": f.message,
             "txn_ids": list(f.txn_ids or []), "detail": dict(f.detail or {})}
            for f in report.findings
        ],
        "reconcile": [
            {"source": r.source, "path": r.path, "direction": r.direction,
             "declared_count": r.declared_count, "parsed_count": int(r.parsed_count),
             "declared_sum": r.declared_sum, "parsed_sum": float(r.parsed_sum),
             "ok": bool(r.ok)}
            for r in report.reconcile
        ],
    }


def audit_from_dict(data: dict[str, Any] | None) -> model.AuditReport:
    data = data or {}
    return model.AuditReport(
        findings=[
            model.AuditFinding(
                level=str(f.get("level", model.LEVEL_INFO)),
                code=str(f.get("code", "")),
                message=str(f.get("message", "")),
                txn_ids=[str(x) for x in (f.get("txn_ids") or [])],
                detail=dict(f.get("detail") or {}),
            )
            for f in (data.get("findings") or [])
        ],
        reconcile=[
            model.ReconcileItem(
                source=str(r.get("source", "")),
                path=str(r.get("path", "")),
                direction=str(r.get("direction", "")),
                declared_count=(None if r.get("declared_count") is None
                                else int(r["declared_count"])),
                parsed_count=int(r.get("parsed_count") or 0),
                declared_sum=(None if r.get("declared_sum") is None
                              else float(r["declared_sum"])),
                parsed_sum=float(r.get("parsed_sum") or 0.0),
                ok=bool(r.get("ok")),
            )
            for r in (data.get("reconcile") or [])
        ],
        ok=bool(data.get("ok", True)),
    )


def run_to_payload(run: model.RunResult) -> dict[str, Any]:
    return {
        "run_id": run.run_id,
        "created_at": run.created_at,
        "sources": [source_to_dict(s) for s in (run.sources or [])],
        "txns": [txn_to_dict(t) for t in (run.txns or [])],
        "audit": audit_to_dict(run.audit or model.AuditReport()),
        "taxonomy": list(run.taxonomy or model.DEFAULT_TAXONOMY),
        "options": {
            "freq": run.options.freq,
            "start": run.options.start,
            "end": run.options.end,
            "fmt": run.options.fmt,
            "layout": run.options.layout,
            "taxonomy": list(run.options.taxonomy or model.DEFAULT_TAXONOMY),
            "title": run.options.title,
        },
    }


def run_from_payload(data: dict[str, Any]) -> model.RunResult:
    options_data = dict(data.get("options") or {})
    options = model.RunOptions(
        freq=str(options_data.get("freq", model.FREQ_MONTH)),
        start=str(options_data.get("start", "") or ""),
        end=str(options_data.get("end", "") or ""),
        fmt=str(options_data.get("fmt", model.FMT_XLSX)),
        layout=str(options_data.get("layout", model.LAYOUT_WORKBOOK)),
        taxonomy=[str(x) for x in (options_data.get("taxonomy")
                                   or model.DEFAULT_TAXONOMY)],
        title=str(options_data.get("title", "记账账单") or "记账账单"),
    )
    return model.RunResult(
        run_id=str(data.get("run_id", "")),
        created_at=str(data.get("created_at", "") or ""),
        sources=[source_from_dict(s) for s in (data.get("sources") or [])],
        txns=[txn_from_dict(t) for t in (data.get("txns") or [])],
        audit=audit_from_dict(data.get("audit")),
        taxonomy=[str(x) for x in (data.get("taxonomy") or model.DEFAULT_TAXONOMY)],
        options=options,
    )


# --------------------------------------------------------------------------
# Store
# --------------------------------------------------------------------------
class Store:
    """SQLite 持久化。任何方法都不因缺表/数据库异常而抛未捕获异常。"""

    def __init__(self, db_path: str = "out/app.db") -> None:
        self.db_path = db_path or ":memory:"
        self.notes: list[str] = []
        self.using_memory = False
        self._conn: sqlite3.Connection | None = None
        # 内存回落容器
        self._mem_settings: dict[str, Any] = default_settings().to_dict()
        self._mem_corrections: list[dict[str, Any]] = []
        self._mem_runs: dict[str, dict[str, Any]] = {}

        if self.db_path != ":memory:":
            try:
                os.makedirs(os.path.dirname(os.path.abspath(self.db_path)), exist_ok=True)
            except OSError as exc:
                self._fallback(f"无法创建数据库目录: {type(exc).__name__}")
                return
        self._conn = self._connect()
        if self._conn is None and self.db_path != ":memory:":
            self._fallback("数据库不可用，已回落到进程内存储")
        # 初始化表结构；失败则整体回落
        try:
            self.init_schema()
        except sqlite3.Error as exc:
            self._fallback(f"建表失败: {type(exc).__name__}: {exc}")

    # ---- 基础设施 ---------------------------------------------------------
    def _connect(self) -> sqlite3.Connection | None:
        try:
            conn = sqlite3.connect(self.db_path, timeout=5.0,
                                   check_same_thread=False)
            conn.row_factory = sqlite3.Row
            return conn
        except sqlite3.Error as exc:
            self._fallback(f"连接数据库失败: {type(exc).__name__}: {exc}")
            return None
        except Exception as exc:  # 路径异常等
            self._fallback(f"连接数据库失败: {type(exc).__name__}")
            return None

    def _fallback(self, note: str) -> None:
        self.using_memory = True
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
        self._conn = None
        if note not in self.notes:
            self.notes.append(note)

    def init_schema(self) -> None:
        if self._conn is None:
            return
        with self._conn:
            for statement in SCHEMA:
                self._conn.execute(statement)

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass

    def _table_exists(self, table: str) -> bool:
        if self._conn is None:
            return False
        try:
            row = self._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                (table,),
            ).fetchone()
            return row is not None
        except sqlite3.Error:
            return False

    def _write(self, sql: str, params: Sequence[Any] = ()) -> bool:
        """执行一条写语句；失败回落内存并返回 False。"""
        if self._conn is None:
            return False
        try:
            with self._conn:
                self._conn.execute(sql, tuple(params))
            return True
        except sqlite3.Error as exc:
            self._fallback(f"写入失败（已回落内存）: {type(exc).__name__}: {exc}")
            return False

    # ---- 设置 -------------------------------------------------------------
    def get_settings(self) -> Settings:
        """读设置；缺表/无行/数据损坏一律回落默认值。"""
        if self._conn is not None and self._table_exists("settings"):
            try:
                row = self._conn.execute(
                    "SELECT data FROM settings WHERE id = 1").fetchone()
            except sqlite3.Error as exc:
                self._fallback(f"读取设置失败: {type(exc).__name__}")
                row = None
            if row is not None:
                raw = row["data"] if isinstance(row, sqlite3.Row) else row[0]
                try:
                    parsed = json.loads(raw) if isinstance(raw, str) else raw
                except (TypeError, ValueError) as exc:
                    self.notes.append(f"设置数据损坏，已回落默认值: {type(exc).__name__}")
                    return default_settings()
                if not isinstance(parsed, dict):
                    self.notes.append("设置数据损坏（非对象），已回落默认值")
                    return default_settings()
                return Settings.from_dict(parsed)
        return Settings.from_dict(dict(self._mem_settings))

    def save_settings(self, patch: dict[str, Any]) -> Settings:
        """部分更新：未传的键保持不变（未知键丢弃，例如旧库里遗留的凭据字段）。"""
        current = self.get_settings()
        clean = {k: v for k, v in (patch or {}).items() if k in current.to_dict()}
        updated = current.merged(clean)
        payload = json.dumps(updated.to_dict(), ensure_ascii=False)
        now = datetime.now().strftime(_TIME_FORMAT)
        written = self._write(
            "INSERT INTO settings (id, data, updated_at) VALUES (1, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET data=excluded.data, updated_at=excluded.updated_at",
            (payload, now),
        )
        if not written:
            self._mem_settings = updated.to_dict()
        return updated

    def reset_settings(self) -> Settings:
        """恢复默认值。设置里已无凭据字段（在线能力已移除），因此是纯重置。"""
        fresh = default_settings()
        payload = json.dumps(fresh.to_dict(), ensure_ascii=False)
        now = datetime.now().strftime(_TIME_FORMAT)
        if not self._write(
            "INSERT INTO settings (id, data, updated_at) VALUES (1, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET data=excluded.data, updated_at=excluded.updated_at",
            (payload, now),
        ):
            self._mem_settings = fresh.to_dict()
        return fresh

    # ---- 纠正记录 ---------------------------------------------------------
    def add_correction(self, txn_id: str, pattern: str, category: str,
                       source: str, note: str = "") -> None:
        record = {
            "txn_id": str(txn_id or ""),
            "pattern": str(pattern or ""),
            "category": str(category or ""),
            "source": str(source or ""),
            "note": str(note or ""),
            "created_at": datetime.now().strftime(_TIME_FORMAT),
        }
        written = self._write(
            "INSERT INTO corrections (txn_id, pattern, category, source, note, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (record["txn_id"], record["pattern"], record["category"],
             record["source"], record["note"], record["created_at"]),
        )
        if not written:
            self._mem_corrections.append(record)

    def list_corrections(self) -> list[dict[str, Any]]:
        """按写入顺序返回纠正记录（供 rules.load_learned 使用）。"""
        if self._conn is not None and self._table_exists("corrections"):
            try:
                rows = self._conn.execute(
                    "SELECT txn_id, pattern, category, source, note, created_at "
                    "FROM corrections ORDER BY id").fetchall()
                return [dict(r) for r in rows]
            except sqlite3.Error as exc:
                self._fallback(f"读取纠正记录失败: {type(exc).__name__}")
        return [dict(r) for r in self._mem_corrections]

    # ---- 运行记录 ---------------------------------------------------------
    def save_run(self, run: model.RunResult) -> None:
        payload = json.dumps(run_to_payload(run), ensure_ascii=False, default=str)
        now = datetime.now().strftime(_TIME_FORMAT)
        written = self._write(
            "INSERT INTO runs (run_id, created_at, txn_count, audit_ok, data) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(run_id) DO UPDATE SET created_at=excluded.created_at, "
            "txn_count=excluded.txn_count, audit_ok=excluded.audit_ok, data=excluded.data",
            (run.run_id, run.created_at or now, len(run.txns or []),
             1 if (run.audit is None or run.audit.ok) else 0, payload),
        )
        if not written:
            self._mem_runs[run.run_id] = run_to_payload(run)

    def list_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        """运行记录摘要，最新在前。"""
        try:
            limit = max(0, int(limit))
        except (TypeError, ValueError):
            limit = 20
        if self._conn is not None and self._table_exists("runs"):
            try:
                rows = self._conn.execute(
                    "SELECT run_id, created_at, txn_count, audit_ok FROM runs "
                    "ORDER BY created_at DESC, run_id DESC LIMIT ?", (limit,)).fetchall()
                return [{
                    "run_id": r["run_id"],
                    "created_at": r["created_at"],
                    "txn_count": int(r["txn_count"]),
                    "audit_ok": bool(r["audit_ok"]),
                } for r in rows]
            except sqlite3.Error as exc:
                self._fallback(f"读取运行记录失败: {type(exc).__name__}")
        items = sorted(self._mem_runs.keys(), reverse=True)
        return [{
            "run_id": rid,
            "created_at": self._mem_runs[rid].get("created_at", ""),
            "txn_count": len(self._mem_runs[rid].get("txns", [])),
            "audit_ok": bool((self._mem_runs[rid].get("audit") or {}).get("ok", True)),
        } for rid in items][:limit]

    def get_run(self, run_id: str) -> model.RunResult | None:
        """完整还原 RunResult（txns.time 还原为 datetime，决策字段齐全）。"""
        raw: Any = None
        if self._conn is not None and self._table_exists("runs"):
            try:
                row = self._conn.execute(
                    "SELECT data FROM runs WHERE run_id = ?", (run_id,)).fetchone()
                if row is not None:
                    raw = row["data"]
            except sqlite3.Error as exc:
                self._fallback(f"读取运行记录失败: {type(exc).__name__}")
        if raw is None:
            payload = self._mem_runs.get(run_id)
            return run_from_payload(payload) if payload else None
        try:
            parsed = json.loads(raw) if isinstance(raw, str) else raw
        except (TypeError, ValueError) as exc:
            self.notes.append(f"运行记录损坏: {type(exc).__name__}")
            return None
        if not isinstance(parsed, dict):
            self.notes.append("运行记录损坏（非对象）")
            return None
        try:
            return run_from_payload(parsed)
        except (KeyError, TypeError, ValueError) as exc:
            self.notes.append(f"运行记录还原失败: {type(exc).__name__}: {exc}")
            return None
