# -*- coding: utf-8 -*-
"""命令行入口：与 Web 端共享同一条 ledger.pipeline 数据通路。

用法：
    python -m ledger.cli scan  [--dir 26.9]
    python -m ledger.cli build [--src a.xlsx --src b.csv | --dir 26.9]
                               [--start 2026-09-15] [--end 2026-09-30]
                               [--freq day|month|year] [--fmt xlsx|csv]
                               [--layout workbook|long|zip] [--out out/reports]
                               [--db out/app.db] [--no-store] [--json] [--quiet]
    python -m ledger.cli runs  [--db out/app.db] [--limit 20]
    python -m ledger.cli correct --txn-id ID --category 购物 [--db out/app.db]
    python -m ledger.cli settings [--db out/app.db]
    python -m ledger.cli export --run-id ID [--freq ...] [--fmt ...]
"""
from __future__ import annotations

import argparse
import json
import os
import sys

from . import model, pipeline

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _base_dir() -> str:
    """项目根目录：优先用当前工作目录（若里面有 ledger/），否则用包所在目录。"""
    cwd = os.getcwd()
    if os.path.isdir(os.path.join(cwd, "ledger")):
        return cwd
    return BASE_DIR


def _store(args, base: str):
    if getattr(args, "no_store", False):
        return None
    from .store import Store
    db_path = args.db or os.path.join(base, "out", "app.db")
    return Store(db_path)


def _print_progress(stage: str, pct: int, message: str) -> None:
    sys.stderr.write(f"[{pct:3d}%] {stage:<9} {message}\n")
    sys.stderr.flush()


# --------------------------------------------------------------------------
def cmd_scan(args) -> int:
    base = _base_dir()
    source_dir = args.dir or os.path.join(base, "26.9")
    result = pipeline.scan_sources(source_dir)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    print(f"扫描目录：{result['dir']}")
    if not result["items"]:
        print("  未发现可解析的账单源文件（.xlsx / .csv）")
    for item in result["items"]:
        print(f"  · {item['name']}")
        print(f"      类型：{item['source']}    交易：{item['count']} 条    "
              f"大小：{item['size'] / 1024:.1f} KB")
        declared = item["declared"] or {}
        if declared.get("period_start"):
            print(f"      期间：{declared['period_start']} ~ {declared['period_end']}")
        for direction, (count, amount) in (declared.get("by_direction") or {}).items():
            print(f"      自述：{direction} {count} 笔 / {amount:.2f} 元")
        for warning in item["warnings"]:
            print(f"      ⚠ {warning}")
    return 0


def cmd_build(args) -> int:
    base = _base_dir()
    store = _store(args, base)
    settings = store.get_settings() if store else None

    paths = list(args.src or [])
    if not paths:
        source_dir = args.dir or (settings.source_dir if settings else "26.9")
        if not os.path.isabs(source_dir):
            source_dir = os.path.join(base, source_dir)
        scan = pipeline.scan_sources(source_dir)
        paths = [i["path"] for i in scan["items"] if i["count"] > 0]
    if not paths:
        print("错误：没有可用的源文件（用 --src 指定，或把账单放入源目录）", file=sys.stderr)
        return 2

    payload = {"freq": args.freq, "fmt": args.fmt, "layout": args.layout,
               "start": args.start, "end": args.end}
    if settings is not None:
        payload.setdefault("taxonomy", list(settings.taxonomy))
    try:
        options = pipeline.options_from_dict(
            {k: v for k, v in payload.items() if v is not None},
            base=model.RunOptions(
                freq=(settings.freq if settings else model.FREQ_MONTH),
                fmt=(settings.fmt if settings else model.FMT_XLSX),
                layout=(settings.layout if settings else model.LAYOUT_WORKBOOK),
                taxonomy=(list(settings.taxonomy) if settings else list(model.DEFAULT_TAXONOMY)),
            ))
    except ValueError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2

    try:
        result = pipeline.run(paths, options, store=store,
                             on_progress=None if args.quiet else _print_progress)
    except ValueError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2

    out_dir = args.out or os.path.join(base, (settings.out_dir if settings else "out/reports"))
    if not os.path.isabs(out_dir):
        out_dir = os.path.join(base, out_dir)
    exported = pipeline.export(result, options, out_dir)

    if args.json:
        print(json.dumps({"run": result.to_dict(options.freq), "export": exported.to_dict()},
                         ensure_ascii=False, indent=2))
        return 0

    summary = result.to_dict(options.freq)["summary"]
    print("")
    print("—" * 62)
    print(f"运行编号：{result.run_id}    对账：{'通过' if result.audit.ok else '存在差异'}")
    print(f"交易合计：{summary['total']} 条")
    print(f"  支出：{summary['expense']['count']} 笔 / {summary['expense']['sum']:.2f} 元")
    print(f"  收入：{summary['income']['count']} 笔 / {summary['income']['sum']:.2f} 元")
    print(f"  不计收支：{summary['neutral']['count']} 笔 / {summary['neutral']['sum']:.2f} 元")
    print("分类（支出）：")
    for category, amount in summary["category_totals"].items():
        if amount:
            print(f"  {category}：{amount:.2f} 元")
    print(f"期间（{model.FREQ_LABELS[options.freq]}）：{len(summary['periods'])} 个")
    findings = result.audit.to_dict()["findings"]
    errors = [f for f in findings if f["level"] == model.LEVEL_ERROR]
    warns = [f for f in findings if f["level"] == model.LEVEL_WARN]
    print(f"审计：{len(errors)} 错误 / {len(warns)} 复核项")
    for finding in (errors + warns)[:8]:
        print(f"  · [{finding['level']}] {finding['code']} {finding['message']}")
    print(f"已输出：{exported.path}（{len(exported.sheets)} 个 sheet，{exported.size_bytes / 1024:.1f} KB）")
    print("—" * 62)
    return 0


def cmd_runs(args) -> int:
    base = _base_dir()
    store = _store(args, base)
    if store is None:
        print("错误：--no-store 模式下无运行记录", file=sys.stderr)
        return 2
    runs = store.list_runs(limit=args.limit)
    if not runs:
        print("暂无运行记录")
        return 0
    for row in runs:
        print(f"  {row.get('run_id')}  {row.get('created_at')}  "
              f"交易={row.get('txn_count')}  对账={'通过' if row.get('audit_ok') else '差异'}")
    return 0


def cmd_correct(args) -> int:
    base = _base_dir()
    store = _store(args, base)
    if store is None:
        print("错误：纠正需要持久化存储", file=sys.stderr)
        return 2
    run_result = store.get_run(args.run_id) if args.run_id else None
    if run_result is None:
        print("错误：未找到该运行记录（用 runs 查看可用 run_id）", file=sys.stderr)
        return 2
    ok = pipeline.apply_correction(run_result, args.txn_id, args.category, store=store)
    if not ok:
        print(f"错误：运行 {args.run_id} 中不存在交易 {args.txn_id}", file=sys.stderr)
        return 2
    store.save_run(run_result)
    print(f"已纠正 {args.txn_id} → {args.category}（已写入学习记录，下次自动命中）")
    return 0


def cmd_settings(args) -> int:
    base = _base_dir()
    store = _store(args, base)
    if store is None:
        print("错误：设置需要持久化存储", file=sys.stderr)
        return 2
    settings = store.get_settings()
    # 设置里已无凭据字段（在线能力已移除），直接输出即可
    print(json.dumps(settings.__dict__, ensure_ascii=False, indent=2))
    return 0


def cmd_export(args) -> int:
    base = _base_dir()
    store = _store(args, base)
    if store is None:
        print("错误：导出需要持久化存储", file=sys.stderr)
        return 2
    run_result = store.get_run(args.run_id)
    if run_result is None:
        print(f"错误：未找到运行记录 {args.run_id}", file=sys.stderr)
        return 2
    settings = store.get_settings()
    try:
        options = pipeline.options_from_dict(
            {"freq": args.freq, "fmt": args.fmt, "layout": args.layout,
             "start": args.start, "end": args.end},
            base=model.RunOptions(freq=settings.freq, fmt=settings.fmt,
                                  layout=settings.layout, taxonomy=list(settings.taxonomy)))
    except ValueError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    out_dir = args.out or os.path.join(base, settings.out_dir)
    if not os.path.isabs(out_dir):
        out_dir = os.path.join(base, out_dir)
    exported = pipeline.export(run_result, options, out_dir)
    print(json.dumps(exported.to_dict(), ensure_ascii=False, indent=2))
    return 0


# --------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ledger", description="记账账单自动生成 · 命令行")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("scan", help="扫描并识别本地账单源文件")
    p.add_argument("--dir", help="源目录（默认 <项目>/26.9）")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_scan)

    def add_build_args(sp):
        sp.add_argument("--src", action="append", help="源文件路径，可重复")
        sp.add_argument("--dir", help="源目录（未指定 --src 时扫描该目录）")
        sp.add_argument("--start", help="起始日期 YYYY-MM-DD")
        sp.add_argument("--end", help="截止日期 YYYY-MM-DD")
        sp.add_argument("--freq", choices=model.FREQS, help="聚合粒度")
        sp.add_argument("--fmt", choices=model.FORMATS, help="输出格式")
        sp.add_argument("--layout", choices=model.LAYOUTS, help="输出布局")
        sp.add_argument("--out", help="输出目录")
        sp.add_argument("--db", help="SQLite 路径")
        sp.add_argument("--no-store", action="store_true", help="不读写数据库")
        sp.add_argument("--json", action="store_true")
        sp.add_argument("--quiet", action="store_true")

    p = sub.add_parser("build", help="解析 → 决策 → 审计 → 输出")
    add_build_args(p)
    p.set_defaults(func=cmd_build)

    p = sub.add_parser("runs", help="列出运行记录")
    p.add_argument("--db")
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(func=cmd_runs)

    p = sub.add_parser("correct", help="人工纠正一条交易的分类（写入学习记录）")
    p.add_argument("--run-id", required=True)
    p.add_argument("--txn-id", required=True)
    p.add_argument("--category", required=True)
    p.add_argument("--db")
    p.set_defaults(func=cmd_correct)

    p = sub.add_parser("settings", help="查看当前设置")
    p.add_argument("--db")
    p.set_defaults(func=cmd_settings)

    p = sub.add_parser("export", help="按新参数重新导出某次运行")
    p.add_argument("--run-id", required=True)
    p.add_argument("--start")
    p.add_argument("--end")
    p.add_argument("--freq", choices=model.FREQS)
    p.add_argument("--fmt", choices=model.FORMATS)
    p.add_argument("--layout", choices=model.LAYOUTS)
    p.add_argument("--out")
    p.add_argument("--db")
    p.set_defaults(func=cmd_export)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        print("已中断", file=sys.stderr)
        return 130
    except Exception as exc:  # 兜底：给用户可读信息，堆栈只在 --debug 时打印
        if os.environ.get("LEDGER_DEBUG"):
            raise
        print(f"错误：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
