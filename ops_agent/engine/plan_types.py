"""planner 公共类型（看板卡 t_565ef296 从 ``planner_rules`` 迁出）。

规则表 planner 已删除（LLM 是唯一 planner），但图 / LLM planner / 测试仍引用这些
类型，所以把它们独立成 ``plan_types``——planner 不再有「规则表」实现，类型与实现解耦。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

__all__ = [
    "ACTIONS",
    "MAX_KB_QUERIES",
    "KB_QUERY_MAX_LEN",
    "Action",
    "EnginePlan",
    "Planner",
]

#: 动作类型（引擎图里一个动作 = 一次工具调用）
ACTIONS: tuple[str, ...] = (
    "run_readonly",
    "read_file",
    "kb_search",
    "propose_fix",
    "finish",
    "list_servers",
)

#: 一次排查最多发起几条知识库查询：查询越多 token 越多
MAX_KB_QUERIES = 3
#: 单条查询长度上限（查询不是日志，两百字符足够表达一个现象）
KB_QUERY_MAX_LEN = 200


@dataclass(frozen=True)
class Action:
    """一个可执行动作（引擎图按它调用对应的工具）。

    字段全可空是因为不同动作只用其中几个：
    - ``run_readonly`` 用 ``command``
    - ``read_file``    用 ``path`` + ``lines``
    - ``kb_search``    用 ``query``
    - ``propose_fix``  用 ``command`` + ``risk``
    - ``finish``       用 ``report``
    - ``list_servers`` 不需要字段（它就是机器发现）

    ``server_id`` 可选：跨机器排查（看板卡 t_3e93b993）时一个动作点名要跑哪台机器；
    不写就用任务绑定的起始机器。
    """

    kind: str
    command: str | None = None
    path: str | None = None
    lines: int | None = None
    query: str | None = None
    report: str | None = None
    risk: str | None = None
    label: str | None = None
    server_id: int | None = None

    def to_dict(self) -> dict[str, Any]:
        """进图状态的紧凑版（JSON 可序列化，检查点要存它）。"""
        return {
            key: value
            for key, value in {
                "kind": self.kind,
                "command": self.command,
                "path": self.path,
                "lines": self.lines,
                "query": self.query,
                "report": self.report,
                "risk": self.risk,
                "label": self.label,
                "server_id": self.server_id,
            }.items()
            if value is not None
        }


@dataclass(frozen=True)
class EnginePlan:
    """一次排查的计划：先跑哪些只读检查 / 知识库查询，最后要不要提危险处置。"""

    text: str
    checks: tuple[Action, ...]
    queries: tuple[Action, ...]
    proposal: Action | None
    matched: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_text": self.text,
            "checks": [action.to_dict() for action in self.checks],
            "queries": [action.to_dict() for action in self.queries],
            "proposal": self.proposal.to_dict() if self.proposal is not None else None,
            "matched": list(self.matched),
        }


class Planner:
    """planner 接口：LLM planner 实现 ``decide``（逐步决策），``build`` 留给测试用的桩 planner。"""

    def build(self, description: str) -> EnginePlan:
        raise NotImplementedError
