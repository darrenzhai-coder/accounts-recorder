# -*- coding: utf-8 -*-
"""审计：对账 + 去重 + 状态/脱敏/金额异常复核（契约 §2.4）。

硬约束
------
- **只读**：只允许往 ``Txn.flags`` 追加标记，绝不修改金额、时间、方向、分类、备注。
- **只标记不删除**：重复交易保留原始记录，仅在 ``flags`` 里加
  ``model.FLAG_DUPLICATE`` 并在报告里给出 ``CODE_DUPLICATE`` 发现。
- **确定性**：发现顺序与内容只由输入决定（所有分组都排序后再输出）。
- 只 import 标准库 + ``ledger.model``。
"""
from __future__ import annotations

import os
import re
from bisect import bisect_right
from collections import Counter, defaultdict
from datetime import datetime
from typing import Any, Iterable, Sequence

from . import model

# 金额比较容差（分）
AMOUNT_TOLERANCE = 0.01
# 跨源重复的时间窗口：±120 秒（契约 §2.4）
CROSS_SOURCE_WINDOW_SECONDS = 120
# 金额异常下限：同分类 P99 之外还必须超过这个绝对金额
OUTLIER_MIN_AMOUNT = 500.0
# 对方名相似度阈值（字符重合率）
NAME_SIMILARITY = 0.6

# 审核发现的显示优先级（error 最需要处理，排最前）
_LEVEL_RANK = {model.LEVEL_ERROR: 0, model.LEVEL_WARN: 1, model.LEVEL_INFO: 2}
# 疑似订单号/长数字串（脱敏展示用，日志与报告里不回显原文）
_LONG_DIGITS = re.compile(r"\d{9,}")


# --------------------------------------------------------------------------
# 小工具
# --------------------------------------------------------------------------
def _ref(txn: model.Txn) -> str:
    """回显用短引用：不回显完整订单号/账号。"""
    return (txn.txn_id or "")[:8] or f"行{txn.raw_index}"


def _safe_ref(text: str, digits: int = 6) -> str:
    def _sub(m: re.Match[str]) -> str:
        token = m.group(0)
        return token[:3] + "*" * max(1, len(token) - 3)
    return _LONG_DIGITS.sub(_sub, text or "")


def _norm_key(text: str) -> str:
    return model.clean_text(text).lower().replace(" ", "")


def _name_similar(left: str, right: str) -> bool:
    """对方名相似：归一后互相包含，或字符重合率 ≥ NAME_SIMILARITY。

    对方账号常被脱敏（``583***@qq.com``），完全相同与包含关系都能命中。
    """
    a, b = _norm_key(left), _norm_key(right)
    if not a or not b:
        return False
    if a == b or a in b or b in a:
        return True
    if len(a) < 2 or len(b) < 2:
        return False
    common = sum((Counter(a) & Counter(b)).values())
    return common / max(len(a), len(b)) >= NAME_SIMILARITY


def _quantile(sorted_values: Sequence[float], q: float) -> float:
    """线性插值分位数（``q`` 取 0~1）。``sorted_values`` 必须已升序。"""
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    pos = q * (len(sorted_values) - 1)
    low = int(pos)
    high = min(low + 1, len(sorted_values) - 1)
    frac = pos - low
    return float(sorted_values[low]) * (1.0 - frac) + float(sorted_values[high]) * frac


def _append_flag(txn: model.Txn, flag: str) -> bool:
    """追加标记（幂等：已存在则不加）。返回是否新增。"""
    if flag in txn.flags:
        return False
    txn.flags.append(flag)
    return True


# --------------------------------------------------------------------------
# 1) 对账
#
# ``ReconcileItem.ok`` 保持「declared 与 parsed 精确一致」的语义：口径不同导致
# ok=False 也要如实呈现。但**只有无法解释的差额**才升级为 LEVEL_ERROR；
# 能被「退款冲减」完整解释的差额记 LEVEL_INFO + CODE_RECONCILE_BASIS_DIFF
# （支付宝自述支出是扣减退款后的净额，见其文件注 6），此时 AuditReport.ok 仍为 True。
# --------------------------------------------------------------------------
def _reconcile(sources: Sequence[model.SourceFile], txns: Sequence[model.Txn]
               ) -> tuple[list[model.ReconcileItem], list[model.AuditFinding]]:
    items: list[model.ReconcileItem] = []
    findings: list[model.AuditFinding] = []

    # 按源文件路径归组实解析结果（同一路径多次传入不会重复对账）
    parsed_count: dict[str, Counter[str]] = defaultdict(Counter)
    parsed_sum: dict[str, Counter[str]] = defaultdict(Counter)
    # 退款冲减口径：该源文件里所有「交易状态含退款」行的金额合计与笔数
    refund_sum: dict[str, float] = defaultdict(float)
    refund_count: dict[str, int] = defaultdict(int)
    seen_paths: set[str] = set()

    for txn in txns:
        path = txn.source_file or ""
        parsed_count[path][txn.direction] += 1
        parsed_sum[path][txn.direction] += txn.amount
        if "退款" in (txn.status or ""):
            refund_sum[path] = round(refund_sum[path] + txn.amount, 2)
            refund_count[path] += 1

    for src in sources:
        if src.path in seen_paths:
            continue
        seen_paths.add(src.path)
        declared_total = src.declared.total_count
        by_direction = dict(src.declared.by_direction or {})
        emitted = 0

        # 只对账「源文件自己声明过的方向」：没有自述值的方向无从对账，
        # 强行补一条 declared_count=None 的条目只会制造噪声，还会被误读成差异。
        for direction in model.DIRECTIONS:
            declared_pair = by_direction.get(direction)
            if declared_pair is None:
                continue
            declared_count = declared_pair[0] if declared_pair else None
            declared_sum = declared_pair[1] if declared_pair else None
            item = _build_item(src, direction, parsed_count, parsed_sum,
                               declared_count, declared_sum)
            item.explanation = explain_delta(
                parsed_sum=item.parsed_sum, declared_sum=item.declared_sum,
                count_delta=item.count_delta,
                refund_sum=refund_sum[src.path], refund_count=refund_count[src.path],
            )
            items.append(item)
            findings.append(_reconcile_finding(item, src))
            emitted += 1

        # 自述总数 vs 实解析总数（逐方向都一致时这里也会一致）
        if declared_total is not None:
            total_parsed = sum(parsed_count[src.path].values())
            total_sum = round(sum(parsed_sum[src.path].values()), 2)
            item = model.ReconcileItem(
                source=src.source, path=src.path, direction="合计",
                declared_count=declared_total, parsed_count=total_parsed,
                declared_sum=None, parsed_sum=total_sum,
                ok=(total_parsed == declared_total),
            )
            items.append(item)
            # 与逐方向对账保持对称：不论合计是否对上都要产出发现（对上=info，对不上=error）。
            # 早期实现只在失败时产出，导致「合计」这一条检查在通过时静默消失。
            findings.append(_reconcile_finding(item, src))

        if emitted == 0 and declared_total is None:
            # 源文件没有任何自述统计：显式记为「无法对账」，不假装通过
            item = model.ReconcileItem(
                source=src.source, path=src.path, direction="合计",
                declared_count=None,
                parsed_count=sum(parsed_count[src.path].values()),
                declared_sum=None,
                parsed_sum=round(sum(parsed_sum[src.path].values()), 2),
                ok=False,
                explanation="源文件没有可用的自述统计，无法对账（不计为错误）",
            )
            items.append(item)
            # 「没有自述统计」≠「对账不一致」：用独立代码，避免把无从对账说成差异
            findings.append(model.AuditFinding(
                level=model.LEVEL_INFO, code=model.CODE_RECONCILE_UNAVAILABLE,
                message=(f"{src.name} 没有可用的自述统计，无法对账"
                         f"（实解析 {item.parsed_count} 笔，不计为错误）"),
                detail={"path": src.path, "source": src.source,
                        "explanation": item.explanation},
            ))

    return items, findings


def explain_delta(*, count_delta: int | None, refund_sum: float, refund_count: int,
                  parsed_sum: float | None = None,
                  declared_sum: float | None = None,
                  sum_delta: float | None = None) -> str:
    """尝试解释「自述 vs 实解析」的金额差额；能完整解释就返回说明，否则返回 ''。

    已知口径差异：支付宝自述的支出是**扣减退款后的净额**，
    差额恰好等于该文件里「交易状态含退款」行的金额合计（这些行的方向是「不计收支」）。

    两种调用方式都支持（便于内部复用与单测直接驱动）：
    - 给 ``parsed_sum`` / ``declared_sum``：内部算差额，并能拼出「毛额 − 退款 = 净额」的完整说明；
    - 只给 ``sum_delta``：按已算好的差额判断，返回不含毛额/净额的简述。
    """
    if sum_delta is None:
        if parsed_sum is None or declared_sum is None:
            return ""
        delta = round(parsed_sum - declared_sum, 2)
    else:
        delta = round(sum_delta, 2)
    if abs(delta) <= AMOUNT_TOLERANCE:
        return ""
    if refund_sum <= 0 or abs(abs(delta) - refund_sum) > AMOUNT_TOLERANCE:
        return ""
    if count_delta:
        # 笔数也要能被退款行数解释，否则属于别的口径问题
        if abs(abs(count_delta) - refund_count) > 0:
            return ""
    if parsed_sum is not None and declared_sum is not None:
        sign = "−" if delta > 0 else "+"
        return (
            f"自述为扣减退款后的净额：逐行毛额 {model.fmt_amount(parsed_sum)} {sign} "
            f"退款 {model.fmt_amount(refund_sum)}（{refund_count} 笔「退款成功」）= "
            f"自述 {model.fmt_amount(declared_sum)}，口径差异已解释"
        )
    return (
        f"自述为扣减退款后的净额：差额 {model.fmt_amount(abs(delta))} 元恰好等于 "
        f"{refund_count} 笔「退款成功」的 {model.fmt_amount(refund_sum)} 元，口径差异已解释"
    )


def _build_item(src: model.SourceFile, direction: str,
                parsed_count: dict[str, Counter[str]],
                parsed_sum: dict[str, Counter[str]],
                declared_count: int | None, declared_sum: float | None
                ) -> model.ReconcileItem:
    count = parsed_count[src.path].get(direction, 0)
    total = round(parsed_sum[src.path].get(direction, 0.0), 2)
    ok = True
    if declared_count is not None and count != declared_count:
        ok = False
    if declared_sum is not None and abs(total - declared_sum) > AMOUNT_TOLERANCE:
        ok = False
    return model.ReconcileItem(
        source=src.source, path=src.path, direction=direction,
        declared_count=declared_count, parsed_count=count,
        declared_sum=declared_sum, parsed_sum=total, ok=ok,
    )


def _reconcile_finding(item: model.ReconcileItem,
                       src: model.SourceFile) -> model.AuditFinding:
    name = src.name
    if item.ok:
        return model.AuditFinding(
            level=model.LEVEL_INFO, code=model.CODE_RECONCILE_OK,
            message=(f"{name} [{item.direction}] 对账一致："
                     f"{item.parsed_count} 笔 / {model.fmt_amount(item.parsed_sum)} 元"),
            detail=_reconcile_detail(item),
        )
    if item.explanation:
        return model.AuditFinding(
            level=model.LEVEL_INFO, code=model.CODE_RECONCILE_BASIS_DIFF,
            message=f"{name} [{item.direction}] {item.explanation}",
            detail=_reconcile_detail(item),
        )
    if item.direction == "合计":
        detail_text = f"笔数 自述 {item.declared_count} / 实解析 {item.parsed_count}"
    else:
        detail_text = (
            f"笔数 自述 {item.declared_count} / 实解析 {item.parsed_count}"
            f"（差 {item.count_delta:+d}），金额 自述 "
            f"{_fmt_opt(item.declared_sum)} / 实解析 {model.fmt_amount(item.parsed_sum)}"
            f"（差 {_fmt_delta(item.sum_delta)}）"
        )
    return model.AuditFinding(
        level=model.LEVEL_ERROR, code=model.CODE_RECONCILE_MISMATCH,
        message=f"{name} [{item.direction}] 与源文件自述统计不一致且无法解释：{detail_text}",
        detail=_reconcile_detail(item),
    )


def _reconcile_detail(item: model.ReconcileItem) -> dict[str, Any]:
    return {
        "path": item.path, "source": item.source, "direction": item.direction,
        "declared_count": item.declared_count, "parsed_count": item.parsed_count,
        "count_delta": item.count_delta,
        "declared_sum": item.declared_sum, "parsed_sum": item.parsed_sum,
        "sum_delta": item.sum_delta, "explanation": item.explanation,
    }


def _fmt_opt(value: float | None) -> str:
    return "无" if value is None else model.fmt_amount(value)


def _fmt_delta(value: float | None) -> str:
    return "无" if value is None else f"{value:+.2f}"


# --------------------------------------------------------------------------
# 2) 去重（只标记，不删除）
# --------------------------------------------------------------------------
def _dedupe(txns: Sequence[model.Txn],
            ordered: Sequence[model.Txn] | None = None) -> list[model.AuditFinding]:
    findings: list[model.AuditFinding] = []
    findings.extend(_dupes_within_source(txns))
    findings.extend(_dupes_across_sources(txns, ordered))
    return findings


def _dupes_within_source(txns: Sequence[model.Txn]) -> list[model.AuditFinding]:
    """同源内 (time, amount, counterparty, product) 完全相同 → CODE_DUPLICATE。"""
    groups: dict[tuple, list[model.Txn]] = defaultdict(list)
    for txn in txns:
        key = (
            txn.source, txn.time,
            round(txn.amount, 2), _norm_key(txn.counterparty), _norm_key(txn.product),
        )
        groups[key].append(txn)

    out: list[model.AuditFinding] = []
    for key in sorted(groups, key=lambda k: (k[0], k[1], k[2], k[3], k[4])):
        members = sorted(groups[key], key=lambda t: (_ref(t), t.raw_index))
        if len(members) < 2:
            continue
        for txn in members:
            _append_flag(txn, model.FLAG_DUPLICATE)
        first, second = members[0], members[1]
        when = first.time.strftime("%Y-%m-%d %H:%M:%S")
        lines = "、".join(
            f"{t.source}:{os.path.basename(t.source_file) or '?'} 第{t.raw_index}行"
            for t in members
        )
        out.append(model.AuditFinding(
            level=model.LEVEL_WARN, code=model.CODE_DUPLICATE,
            message=(f"疑似重复交易（同源 {first.source}）：{when} "
                     f"{model.fmt_amount(first.amount)} 元 "
                     f"{first.counterparty or '-'} / {first.product or '-'}"
                     f" × {len(members)} 条 → {lines}"),
            txn_ids=[t.txn_id for t in members],
            detail={
                "kind": "same_source",
                "source": first.source,
                "time": when,
                "amount": round(first.amount, 2),
                "counterparty": first.counterparty,
                "product": first.product,
                "count": len(members),
                "locations": [
                    {"txn_id": t.txn_id, "source": t.source,
                     "file": t.source_file, "raw_index": t.raw_index}
                    for t in members
                ],
            },
        ))
    return out


def _dupes_across_sources(txns: Sequence[model.Txn],
                          ordered: Sequence[model.Txn] | None = None
                          ) -> list[model.AuditFinding]:
    """跨源同 (time±120s, amount 相同, 对方名相似) → CODE_DUPLICATE。

    先按金额分桶，再在桶内用二分定位时间窗口起点：金额不等必然不是重复，
    因此无需像旧实现那样对窗口内所有交易逐一比较。
    """
    if ordered is None:
        ordered = sorted(txns, key=lambda t: (t.time, t.txn_id))
    by_amount: dict[float, list[model.Txn]] = defaultdict(list)
    keys_by_amount: dict[float, list[tuple[datetime, str]]] = defaultdict(list)
    for txn in ordered:
        amount_key = round(txn.amount, 2)
        by_amount[amount_key].append(txn)
        keys_by_amount[amount_key].append((txn.time, txn.txn_id))

    used: set[tuple[str, str]] = set()
    out: list[model.AuditFinding] = []

    for left in ordered:
        amount_key = round(left.amount, 2)
        bucket = by_amount[amount_key]
        bucket_keys = keys_by_amount[amount_key]
        start = bisect_right(bucket_keys, (left.time, left.txn_id))
        for index in range(start, len(bucket)):
            right = bucket[index]
            gap = (right.time - left.time).total_seconds()
            if gap > CROSS_SOURCE_WINDOW_SECONDS:
                break
            if left.source == right.source:
                continue
            if not _name_similar(left.counterparty, right.counterparty):
                continue
            pair = tuple(sorted((left.txn_id, right.txn_id)))
            if pair in used:
                continue
            used.add(pair)
            for txn in (left, right):
                _append_flag(txn, model.FLAG_DUPLICATE)
            out.append(model.AuditFinding(
                level=model.LEVEL_WARN, code=model.CODE_DUPLICATE,
                message=(f"疑似跨源重复记账：{left.time.strftime('%Y-%m-%d %H:%M:%S')} "
                         f"{model.fmt_amount(left.amount)} 元 "
                         f"{left.source}({left.counterparty or '-'}) ↔ "
                         f"{right.source}({right.counterparty or '-'})，"
                         f"间隔 {int(gap)} 秒"),
                txn_ids=[left.txn_id, right.txn_id],
                detail={
                    "kind": "cross_source",
                    "amount": round(left.amount, 2),
                    "gap_seconds": int(gap),
                    "pairs": [
                        {"txn_id": left.txn_id, "source": left.source,
                         "counterparty": left.counterparty, "file": left.source_file,
                         "raw_index": left.raw_index},
                        {"txn_id": right.txn_id, "source": right.source,
                         "counterparty": right.counterparty, "file": right.source_file,
                         "raw_index": right.raw_index},
                    ],
                },
            ))
    return out


# --------------------------------------------------------------------------
# 3~6) 逐行复核
# --------------------------------------------------------------------------
def _row_checks(txns: Sequence[model.Txn],
                ordered: Sequence[model.Txn] | None = None
                ) -> list[model.AuditFinding]:
    if ordered is None:
        ordered = sorted(txns, key=lambda t: (t.time, t.txn_id))
    findings: list[model.AuditFinding] = []
    findings.extend(_status_checks(ordered))
    findings.extend(_neutral_checks(ordered))
    findings.extend(_masked_checks(ordered))
    findings.extend(_amount_outliers(txns, ordered))
    return findings


def _status_checks(ordered: Sequence[model.Txn]) -> list[model.AuditFinding]:
    out: list[model.AuditFinding] = []
    for txn in ordered:
        status = txn.status or ""
        if "关闭" in status:
            _append_flag(txn, model.FLAG_CLOSED)
            out.append(model.AuditFinding(
                level=model.LEVEL_WARN, code=model.CODE_CLOSED_TXN,
                message=(f"交易关闭：{txn.time.strftime('%Y-%m-%d %H:%M:%S')} "
                         f"{model.fmt_amount(txn.amount)} 元 "
                         f"{txn.counterparty or '-'}，状态「{status}」不计入收支统计"),
                txn_ids=[txn.txn_id],
                detail={"status": status, "file": txn.source_file,
                        "raw_index": txn.raw_index},
            ))
        if "退款" in status:
            _append_flag(txn, model.FLAG_REFUND)
            out.append(model.AuditFinding(
                level=model.LEVEL_WARN, code=model.CODE_REFUND,
                message=(f"退款交易：{txn.time.strftime('%Y-%m-%d %H:%M:%S')} "
                         f"{model.fmt_amount(txn.amount)} 元 "
                         f"{txn.counterparty or '-'}，状态「{status}」"),
                txn_ids=[txn.txn_id],
                detail={"status": status, "file": txn.source_file,
                        "raw_index": txn.raw_index},
            ))
    return out


def _aggregate_by_source(hits: Sequence[tuple[model.Txn, str]],
                         code: str, summary: str) -> list[model.AuditFinding]:
    """把逐笔 info 提示按源文件汇总成一条（保留逐笔 flag，只压缩发现条目）。

    原因：真实数据上逐笔的「不计收支」「含脱敏信息」提示会产生 170+ 条 info，
    把 17 条真正需要处理的 warn 淹没在「审核」sheet 里。逐笔信息本身仍然保留在
    `明细` 的「复核标记」列，以及每条 `Txn` 的 flags 上，因此没有丢失任何可追溯性。
    汇总消息刻意**不含任何日期、也不回显交易对方/商品**：
      · 不含日期 → 日期过滤导出时，审核页的发现永远不会"引用范围外的交易"
        （逐笔日期在 `明细` 里可查）；
      · 不回显脱敏串 → 原设计明确不复制 `183******27` 这类值。
    """
    grouped: dict[str, list[tuple[model.Txn, str]]] = {}
    for txn, note in hits:
        grouped.setdefault(txn.source_file or txn.source, []).append((txn, note))
    out: list[model.AuditFinding] = []
    for source_key in sorted(grouped):
        rows = grouped[source_key]
        names = sorted({name for _txn, name in rows})
        label = source_key.split("\\")[-1].split("/")[-1] or source_key
        out.append(model.AuditFinding(
            level=model.LEVEL_INFO, code=code,
            message=(f"{summary}：{len(rows)} 笔（全集口径，按源汇总，逐笔见「明细」）"
                     f"{('，涉及 ' + '、'.join(names)) if names else ''}"
                     f"；来源 {label}"),
            txn_ids=[txn.txn_id for txn, _name in rows],
            detail={"kind": "by_source", "source_file": source_key, "count": len(rows),
                    "fields": names,
                    "raw_indexes": [txn.raw_index for txn, _n in rows]},
        ))
    return out


def _neutral_checks(ordered: Sequence[model.Txn]) -> list[model.AuditFinding]:
    hits: list[tuple[model.Txn, str]] = []
    for txn in ordered:
        if txn.direction != model.DIR_NEUTRAL:
            continue
        _append_flag(txn, model.FLAG_NEUTRAL)
        hits.append((txn, model.DIR_NEUTRAL))
    return _aggregate_by_source(
        hits, model.CODE_NEUTRAL,
        "不计收支（聚合时已排除，不计入支出统计）")


def _masked_checks(ordered: Sequence[model.Txn]) -> list[model.AuditFinding]:
    hits: list[tuple[model.Txn, str]] = []
    for txn in ordered:
        fields = [name for name, value in
                  (("交易对方", txn.counterparty), ("商品", txn.product))
                  if model.masked_value(value)]
        if not fields:
            continue
        _append_flag(txn, model.FLAG_MASKED)
        hits.append((txn, "、".join(fields)))
    return _aggregate_by_source(
        hits, model.CODE_MASKED, "含脱敏信息：原样保留，不还原、不报错、不外泄")


def _amount_outliers(txns: Sequence[model.Txn],
                     ordered: Sequence[model.Txn] | None = None
                     ) -> list[model.AuditFinding]:
    """同分类支出金额 > 该分类 P99 且 > 500 → FLAG_AMOUNT_OUTLIER(warn)。"""
    if ordered is None:
        ordered = sorted(txns, key=lambda t: (t.time, t.txn_id))
    buckets: dict[str, list[float]] = defaultdict(list)
    for txn in txns:
        if txn.direction != model.DIR_EXPENSE:
            continue
        buckets[txn.category or model.FALLBACK_CATEGORY].append(round(txn.amount, 2))

    thresholds: dict[str, float] = {}
    for category, values in buckets.items():
        sorted_values = sorted(values)
        p99 = _quantile(sorted_values, 0.99)
        if len(sorted_values) < 2:
            # 单个样本无法建立分布，P99 记 0：异常与否只由绝对金额下限决定
            p99 = 0.0
        elif p99 >= sorted_values[-1]:
            # 样本太少时线性插值会把 P99 顶到最大值，最大值就不算异常
            p99 = sorted_values[-2]
        thresholds[category] = p99

    out: list[model.AuditFinding] = []
    for txn in ordered:
        if txn.direction != model.DIR_EXPENSE:
            continue
        category = txn.category or model.FALLBACK_CATEGORY
        threshold = thresholds.get(category, 0.0)
        if txn.amount <= threshold or txn.amount <= OUTLIER_MIN_AMOUNT:
            continue
        _append_flag(txn, model.FLAG_AMOUNT_OUTLIER)
        out.append(model.AuditFinding(
            level=model.LEVEL_WARN, code=model.CODE_AMOUNT_OUTLIER,
            message=(f"金额异常：「{category}」支出 {model.fmt_amount(txn.amount)} 元 "
                     f"超过该分类 P99 {model.fmt_amount(threshold)} 元且 > "
                     f"{model.fmt_amount(OUTLIER_MIN_AMOUNT)} 元 "
                     f"（{txn.time.strftime('%Y-%m-%d %H:%M:%S')} "
                     f"{txn.counterparty or '-'}）"),
            txn_ids=[txn.txn_id],
            detail={"category": category, "amount": round(txn.amount, 2),
                    "p99": round(threshold, 2),
                    "min_amount": OUTLIER_MIN_AMOUNT,
                    "file": txn.source_file, "raw_index": txn.raw_index},
        ))
    return out


def _source_warnings(sources: Sequence[model.SourceFile]) -> list[model.AuditFinding]:
    out: list[model.AuditFinding] = []
    for src in sources:
        if not src.warnings:
            continue
        out.append(model.AuditFinding(
            level=model.LEVEL_WARN, code=model.CODE_PARSE_WARNING,
            message=f"{src.name} 解析告警（{len(src.warnings)} 条）：" + "；".join(
                _safe_ref(w) for w in src.warnings[:3]),
            detail={"path": src.path, "source": src.source,
                    "warnings": [_safe_ref(w) for w in src.warnings]},
        ))
    return out


# --------------------------------------------------------------------------
# 入口
# --------------------------------------------------------------------------
def audit(sources: list[model.SourceFile], txns: list[model.Txn]) -> model.AuditReport:
    """执行完整审计。

    返回 ``AuditReport``：``findings``（对账/重复/状态/脱敏/金额/解析）、
    ``reconcile``（逐源逐方向对账明细）、``ok``（无 LEVEL_ERROR 即 True）。
    命中的交易会被追加 ``model.FLAGS`` 里的标记，其余字段一律不改。
    """
    ordered = sorted(txns, key=lambda t: (t.time, t.txn_id))
    reconcile_items, findings = _reconcile(sources, txns)
    findings.extend(_dedupe(txns, ordered))
    findings.extend(_row_checks(txns, ordered))
    findings.extend(_source_warnings(sources))
    # 按级别排序：error → warn → info（稳定排序，同级别保持原有顺序）。
    # 理由：真实数据上「审核」sheet 有 200+ 条发现，其中绝大多数是 info（逐笔的
    # 脱敏/不计收支提示），需要处理的 warn/error 会被淹到末尾（实测最该处理的
    # AMOUNT_OUTLIER 排在最后两行）。第一屏必须是最需要动手的东西。
    findings.sort(key=lambda f: _LEVEL_RANK.get(f.level, 3))
    report = model.AuditReport(
        findings=findings,
        reconcile=reconcile_items,
        ok=not any(f.level == model.LEVEL_ERROR for f in findings),
    )
    return report


__all__ = [
    "audit", "AMOUNT_TOLERANCE", "CROSS_SOURCE_WINDOW_SECONDS",
    "OUTLIER_MIN_AMOUNT", "NAME_SIMILARITY",
]
