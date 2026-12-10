# -*- coding: utf-8 -*-
"""端到端编排：扫描 → 解析 → 归一 → Agent 决策 → 审计 → 落盘。

本模块只用 model.py 的冻结契约 + 各模块的契约签名；
所有跨模块 import 都放在函数内部（延迟导入），以便并行开发期
其他模块尚未落地时依然可以 import ledger.pipeline。
"""
from __future__ import annotations

import logging
import os
import re
import uuid
from datetime import datetime
from typing import Any, Callable, Iterable, Sequence

from . import model

log = logging.getLogger("ledger.pipeline")

# 源文件扩展名（只扫这些，避免把产物当源文件）
SOURCE_EXTS = (".xlsx", ".xlsm", ".csv")

ProgressFn = Callable[[str, int, str], None]


# --------------------------------------------------------------------------
# 日志脱敏：任何长数字串（卡号/手机号/订单号）都不落明文日志
# --------------------------------------------------------------------------
_LONG_DIGITS = re.compile(r"\d{7,}")


def mask_log_text(text: str) -> str:
    """把 7 位以上的连续数字打码，避免日志泄露订单号/卡号/手机号。"""
    def _sub(match: re.Match[str]) -> str:
        token = match.group(0)
        return token[:3] + "*" * (len(token) - 3)
    return _LONG_DIGITS.sub(_sub, text)


class _MaskFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:  # noqa: A003
        try:
            record.msg = mask_log_text(str(record.msg))
            if record.args:
                if isinstance(record.args, dict):
                    record.args = {k: mask_log_text(str(v)) for k, v in record.args.items()}
                else:
                    record.args = tuple(mask_log_text(str(a)) for a in record.args)
        except Exception:  # 日志永远不能让主流程失败
            pass
        return True


def configure_logging(level: int = logging.INFO) -> None:
    """给 ledger 日志树挂上脱敏过滤器（幂等）。"""
    root = logging.getLogger("ledger")
    if not any(isinstance(f, _MaskFilter) for f in root.filters):
        root.addFilter(_MaskFilter())
    if not root.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        root.addHandler(handler)
    root.setLevel(level)


# --------------------------------------------------------------------------
# 工具
# --------------------------------------------------------------------------
def _progress(on_progress: ProgressFn | None, stage: str, pct: int, message: str) -> None:
    if on_progress is None:
        return
    try:
        on_progress(stage, pct, message)
    except Exception:  # 回调失败不影响主流程
        log.debug("progress callback failed at %s", stage)


def looks_like_source(path: str) -> bool:
    return os.path.isfile(path) and path.lower().endswith(SOURCE_EXTS)


def default_source_dir(base_dir: str | None = None) -> str:
    return os.path.join(base_dir or os.getcwd(), "26.9")


def default_out_dir(base_dir: str | None = None) -> str:
    return os.path.join(base_dir or os.getcwd(), "out", "reports")


def options_from_dict(payload: dict[str, Any], base: model.RunOptions | None = None
                      ) -> model.RunOptions:
    """把前端/CLI 的字典转成 RunOptions，非法值抛 ValueError（由调用方转 400）。

    只接受契约里的键；空缺字段沿用 base（通常是当前设置）。
    """
    base = base or model.RunOptions()
    freq = str(payload.get("freq") or base.freq)
    fmt = str(payload.get("fmt") or base.fmt)
    layout = str(payload.get("layout") or base.layout)
    taxonomy = payload.get("taxonomy")
    if taxonomy is not None and not isinstance(taxonomy, (list, tuple)):
        raise ValueError("taxonomy 必须是数组")
    opts = model.RunOptions(
        freq=freq,
        start=_clean_date(payload.get("start"), field="start"),
        end=_clean_date(payload.get("end"), field="end"),
        fmt=fmt,
        layout=layout,
        taxonomy=[str(x).strip() for x in taxonomy if str(x).strip()] if taxonomy else list(base.taxonomy),
        title=str(payload.get("title") or base.title),
    )
    if opts.start and opts.end and opts.start > opts.end:
        raise ValueError("起始日期不能晚于截止日期")
    return opts


def _clean_date(value: Any, field: str) -> str:
    """接受 'YYYY-MM-DD' / '' / None；也接受 'YYYY/MM/DD' 与 datetime。"""
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d")
    text = str(value).strip().replace("/", "-")
    if not text:
        return ""
    if not re.fullmatch(r"\d{4}-\d{1,2}-\d{1,2}", text):
        raise ValueError(f"{field} 需为 YYYY-MM-DD 格式，收到 {value!r}")
    year, month, day = (int(x) for x in text.split("-"))
    return datetime(year, month, day).strftime("%Y-%m-%d")


# --------------------------------------------------------------------------
# 扫描本地源文件
# --------------------------------------------------------------------------
def scan_sources(source_dir: str) -> dict[str, Any]:
    """扫描目录，识别账单源文件并读出其自述统计（给前端「来源识别」卡片）。

    返回 {"dir":..., "items":[{path,name,source,size,mtime,count,declared,warnings}], "errors":[...]}
    单个文件读取失败不影响其他文件。
    """
    items: list[dict[str, Any]] = []
    errors: list[str] = []
    source_dir = source_dir or default_source_dir()
    if not os.path.isdir(source_dir):
        return {"dir": source_dir, "items": [], "errors": [f"目录不存在: {source_dir}"]}

    from . import loaders  # 延迟导入

    for name in sorted(os.listdir(source_dir)):
        path = os.path.join(source_dir, name)
        if not looks_like_source(path):
            continue
        stat = os.stat(path)
        entry: dict[str, Any] = {
            "path": path,
            "name": name,
            "source": model.SOURCE_UNKNOWN,
            "size": stat.st_size,
            "mtime": datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
            "count": 0,
            "declared": None,
            "warnings": [],
        }
        try:
            entry["source"] = loaders.detect_source(path)
        except Exception as exc:  # 探测失败标未知，不中断
            entry["warnings"].append(f"类型探测失败: {type(exc).__name__}")
        try:
            parsed = loaders.load(path)
            entry["source"] = parsed.source
            entry["count"] = len(parsed.rows)
            entry["warnings"].extend(parsed.warnings)
            entry["declared"] = {
                "total_count": parsed.declared.total_count,
                "by_direction": {k: [v[0], round(v[1], 2)]
                                 for k, v in parsed.declared.by_direction.items()},
                "period_start": parsed.declared.period_start,
                "period_end": parsed.declared.period_end,
            }
        except Exception as exc:
            entry["warnings"].append(f"解析失败: {type(exc).__name__}: {exc}")
            errors.append(f"{name}: {type(exc).__name__}")
        items.append(entry)
    return {"dir": source_dir, "items": items, "errors": errors}


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------
def _build_agent(taxonomy: Sequence[str], store: Any | None,
                 low_confidence: float = 0.55):
    """组装 DecisionAgent：内置规则 + 学习到的纠正规则。

    纯离线：本工程已移除在线模型 / API Key 能力（按用户要求），
    分类只由规则库决定，不存在任何出站网络调用。
    """
    from . import decide, rules as rules_mod

    rule_set = list(rules_mod.default_rules())
    if store is not None:
        try:
            corrections = store.list_corrections()
        except Exception:
            corrections = []
        if corrections:
            rule_set.extend(rules_mod.load_learned(corrections))
    return decide.DecisionAgent(list(taxonomy), rules=rule_set,
                                low_confidence=low_confidence)


def run(paths: Iterable[str], options: model.RunOptions | None = None,
        store: Any | None = None,
        on_progress: ProgressFn | None = None) -> model.RunResult:
    """执行一次完整运行。paths 不合法（空 / 全不存在）→ ValueError。"""
    from . import audit as audit_mod, loaders

    options = options or model.RunOptions()
    resolved: list[str] = []
    missing: list[str] = []
    for raw in paths:
        path = os.path.abspath(str(raw))
        if looks_like_source(path):
            resolved.append(path)
        else:
            missing.append(str(raw))
    if not resolved:
        raise ValueError(f"没有可解析的源文件（已忽略 {len(missing)} 项）")

    configure_logging()
    _progress(on_progress, "parse", 10, f"正在本地解析 {len(resolved)} 个源文件")
    sources = loaders.load_many(resolved)
    if not sources:
        raise ValueError("源文件均无法解析")

    all_txns: list[model.Txn] = []
    for src in sources:
        all_txns.extend(src.rows)
        if src.warnings:
            log.warning("源文件 %s 解析告警: %s", src.name, "; ".join(src.warnings))
    if not all_txns:
        raise ValueError("源文件中没有解析到任何交易记录")

    _progress(on_progress, "normalize", 30, f"已归一 {len(all_txns)} 条交易")

    low = 0.55
    if store is not None:
        try:
            low = float(store.get_settings().low_confidence)
        except Exception:
            low = 0.55
    agent = _build_agent(options.taxonomy, store, low_confidence=low)
    _progress(on_progress, "decide", 55, "Agent 正在决策分类")
    agent.decide(all_txns)

    _progress(on_progress, "audit", 80, "正在对账与去重")
    report = audit_mod.audit(sources, all_txns)

    result = model.RunResult(
        run_id=uuid.uuid4().hex[:12],
        created_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        sources=sources,
        txns=model.sort_txns(all_txns),
        audit=report,
        taxonomy=list(options.taxonomy),
        options=options,
    )
    if store is not None:
        try:
            store.save_run(result)
        except Exception as exc:
            log.warning("保存运行记录失败（不影响结果）: %s", type(exc).__name__)
    _progress(on_progress, "done", 100, "完成")
    log.info("运行完成 run_id=%s 交易=%d 对账=%s", result.run_id, len(all_txns),
             "通过" if report.ok else "存在差异")
    return result


# --------------------------------------------------------------------------
# 纠正（学习闭环）
# --------------------------------------------------------------------------
def correction_pattern(txn: model.Txn) -> str:
    """从一条交易提炼可复用的匹配模式：优先对方，其次商品里的中文商户词。"""
    if txn.counterparty and not model.masked_value(txn.counterparty):
        return txn.counterparty.strip()
    product = (txn.product or "").strip()
    if product and not model.masked_value(product):
        if len(product) <= 24:
            return product
        # 长商品串里的订单号没有复用价值，取中文片段
        chunks = re.findall(r"[\u4e00-\u9fff]{2,}", product)
        if chunks:
            return max(chunks, key=len)
    if txn.counterparty:
        return txn.counterparty.strip()
    return txn.trade_type.strip()


def apply_correction(run_result: model.RunResult, txn_id: str, category: str,
                     store: Any | None = None, note: str = "") -> bool:
    """用户纠正一条交易的分类 → 就地更新 + 写入学习记录（下次自动命中）。

    返回是否命中该 txn_id。
    """
    target = None
    for txn in run_result.txns:
        if txn.txn_id == txn_id:
            target = txn
            break
    if target is None:
        return False
    target.category = category
    target.confidence = 1.0
    target.reason = "人工纠正"
    if model.FLAG_LOW_CONFIDENCE in target.flags:
        target.flags.remove(model.FLAG_LOW_CONFIDENCE)
    if store is not None:
        try:
            store.add_correction(txn_id=target.txn_id,
                                 pattern=correction_pattern(target),
                                 category=category, source=target.source, note=note)
        except Exception as exc:
            log.warning("写入纠正记录失败: %s", type(exc).__name__)
    run_result.audit = _reaudit(run_result)
    return True


def _reaudit(run_result: model.RunResult) -> model.AuditReport:
    from . import audit as audit_mod
    return audit_mod.audit(run_result.sources, run_result.txns)


# --------------------------------------------------------------------------
# 导出
# --------------------------------------------------------------------------
def export(run_result: model.RunResult, options: model.RunOptions,
           out_dir: str) -> model.ExportResult:
    """按 options 生成产物文件，返回 ExportResult。"""
    from . import report as report_mod

    os.makedirs(out_dir, exist_ok=True)
    _progress(None, "export", 90, f"正在生成 {options.fmt}")
    return report_mod.build(run_result, options, out_dir)


def export_path(out_dir: str, filename: str) -> str | None:
    """安全解析下载路径：只允许 out_dir 内的普通文件（防目录穿越）。"""
    out_dir = os.path.abspath(out_dir)
    candidate = os.path.abspath(os.path.join(out_dir, os.path.basename(filename)))
    if not candidate.startswith(out_dir + os.sep):
        return None
    return candidate if os.path.isfile(candidate) else None
