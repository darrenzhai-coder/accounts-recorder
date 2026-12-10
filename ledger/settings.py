# -*- coding: utf-8 -*-
"""应用设置模型（契约 §2.6）。

只依赖标准库 + ledger.model。

**本工程只在本地跑**：设置里**没有**任何在线模型 / API Key / Base URL 字段
（按用户要求移除）。分类完全由 ``ledger.decide`` 的离线规则库完成。
这样也就不存在"密钥泄露"这一风险面，旧数据库里遗留的同名字段会在
``from_dict`` 中被忽略（未知键丢弃），不会导致加载失败。
"""
from __future__ import annotations

from dataclasses import dataclass, field, fields
from typing import Any

from . import model


@dataclass
class Settings:
    """全局设置。字段与 docs/接口契约.md §2.6 逐字一致。"""

    theme: str = "auto"            # auto | light | dark
    freq: str = model.FREQ_MONTH
    start: str = ""
    end: str = ""
    fmt: str = model.FMT_XLSX
    layout: str = model.LAYOUT_WORKBOOK
    taxonomy: list[str] = field(default_factory=lambda: list(model.DEFAULT_TAXONOMY))
    low_confidence: float = 0.55
    source_dir: str = "26.9"
    out_dir: str = "out/reports"

    # ---- 序列化 -----------------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        return {f.name: getattr(self, f.name) for f in fields(self)}

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "Settings":
        """从任意 dict 构造；未知键忽略，缺失键用默认值，类型尽力转换。"""
        inst = cls()
        if not isinstance(data, dict):
            return inst
        for spec in fields(cls):
            if spec.name not in data:
                continue
            value = data[spec.name]
            try:
                setattr(inst, spec.name, _coerce(spec.name, value))
            except (TypeError, ValueError):
                continue  # 单字段损坏 -> 保留默认值，不整体失败
        return inst

    def merged(self, patch: dict[str, Any]) -> "Settings":
        """部分更新：只覆盖 patch 里出现且能转换成功的键（坏值保留当前值）。"""
        data = self.to_dict()
        for key, value in (patch or {}).items():
            if key not in data:
                continue
            try:
                data[key] = _coerce(key, value)
            except (TypeError, ValueError):
                continue
        return Settings.from_dict(data)


def _coerce(name: str, value: Any) -> Any:
    if name == "taxonomy":
        if isinstance(value, str):
            return [value] if value.strip() else []
        return [str(v).strip() for v in (value or []) if str(v).strip()]
    if name == "low_confidence":
        return float(value)
    if value is None:
        return ""
    return str(value)


def default_settings() -> Settings:
    return Settings()
