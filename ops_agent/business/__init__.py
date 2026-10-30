"""业务层排查（看板卡 t_65515e45）。

产品定位里「业务层」是入口：订单接口 500、Java 堆栈、Python traceback 这类问题
不能再靠客户自己贴日志或运维 SSH ``grep``。本包从服务资产的日志路径出发，读尾 →
抽异常块 → 聚类 → 归因到代码位置，把「这个服务的日志在哪、异常长什么样」结构化
交给 planner。

子模块：
- :mod:`ops_agent.business.logs` —— 纯解析：异常块抽取 / 聚类 / 归因 / 预算摘要 /
  日志读不到的明确结论。不查库、不执行命令、不引依赖（输入是日志文本，输出是结构）。

边界：本包**只解析**，不碰审批闸门 / 执行器 / task_steps 落库（那是引擎层的职责，
四件底座不动）。执行日志读取由 ``ops_agent.engine.tools.mine_logs`` 走执行器，
原文落 ``task_steps`` 当证据，本模块只负责把原文挖成结构化摘要。
"""

from __future__ import annotations

from . import logs
from .logs import (
    ExceptionCluster,
    MineReport,
    ReadConclusion,
    classify_log_read,
    mine_log_text,
)

__all__ = [
    "logs",
    "ExceptionCluster",
    "MineReport",
    "ReadConclusion",
    "classify_log_read",
    "mine_log_text",
]
