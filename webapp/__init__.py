# -*- coding: utf-8 -*-
"""记账账单系统 · Web 层。

模块划分（契约见 docs/接口契约.md §3）：
    api     框架无关的纯函数 handle()/configure()，可脱离服务器被 unittest 直接调用
    server  标准库 http.server 入口（零第三方依赖），可选 fastapi 适配层

本包**不在 import 期执行任何网络或写盘操作**（契约 §5 硬规则 3）。
"""
from __future__ import annotations

__version__ = "1.0.0"

__all__ = ["__version__"]
