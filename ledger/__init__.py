# -*- coding: utf-8 -*-
"""记账账单系统 · 核心库。

模块划分（契约见 docs/接口契约.md）：
    model      冻结数据契约（所有模块共享的数据结构）
    loaders    源文件识别与解析（微信 xlsx / 支付宝 csv）
    normalize  字段归一化
    rules      分类规则库
    decide     DecisionAgent 分类决策
    audit      对账、去重、异常复核
    report     xlsx / csv / zip 输出
    settings   设置模型
    store      SQLite 持久化（设置 / 纠正 / 运行记录）
    pipeline   端到端编排
    cli        命令行入口
"""

__version__ = "1.0.0"

from . import model  # noqa: F401  （仅导出契约模块，避免 import 期副作用）

__all__ = ["model", "__version__"]
