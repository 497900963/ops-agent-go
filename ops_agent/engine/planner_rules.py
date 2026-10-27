"""规则 planner：现象 → 检查项 / 知识库查询 / 危险处置建议。

依据：docs/垂直Agent开发方案.md §排查引擎「降级：没配模型 / 模型不可用 → 退回规则表
（``diagnose.py`` 现有实现），保证『至少还能查』」。

:class:`RulesPlanner` 复用 :func:`ops_agent.diagnose.build_plan`（规则表）产出计划，
再把计划翻译成像素 ``Action``（引擎图可以直接执行的动作）。

它是**降级路径**：LLM 模式（看板卡 t_d07dedc8）由 :mod:`ops_agent.engine.planner_llm` 提供，
解析失败 / 模型不可用都会回落到这个 planner，所以它必须永远可用、不能被删。
LLM planner 走逐步决策（:class:`planner_llm.StepwisePlanner`），不是本模块的一次性 ``build()``。

规则表（关键词 → 检查项 / 处置建议）本身在 :mod:`ops_agent.diagnose`，本模块不复制一份——
规则只有一处口径，改规则不用动两处。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .. import diagnose

__all__ = [
    "ACTIONS",
    "MAX_KB_QUERIES",
    "KB_QUERY_MAX_LEN",
    "Action",
    "EnginePlan",
    "Planner",
    "RulesPlanner",
    "planner_for",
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

#: 一次排查最多发起几条知识库查询：查询越多 token 越多，规则阶段没必要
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
    """planner 接口：下一张卡的 LLM planner 也实现同一个方法即可替换。"""

    def build(self, description: str) -> EnginePlan:
        raise NotImplementedError


class RulesPlanner(Planner):
    """规则表 planner（本卡唯一实现）：复用 :func:`diagnose.build_plan`，行为与老引擎一致。"""

    def build(self, description: str) -> EnginePlan:
        plan = diagnose.build_plan(description)

        checks = tuple(
            Action(kind="run_readonly", command=check.command, label=check.title)
            for check in plan.checks
        )
        queries = tuple(
            Action(kind="kb_search", query=query, label=f"知识库检索：{query}")
            for query in _knowledge_queries(description, plan)
        )
        proposal: Action | None = None
        if plan.proposal is not None:
            proposal = Action(
                kind="propose_fix",
                command=plan.proposal.command,
                risk=plan.proposal.risk,
                label=plan.proposal.title,
            )
        return EnginePlan(
            text=plan.as_text(),
            checks=checks,
            queries=queries,
            proposal=proposal,
            matched=plan.matched,
        )


def _knowledge_queries(description: str, plan: diagnose.Plan) -> tuple[str, ...]:
    """从现象和计划里派生知识库查询（最多 :data:`MAX_KB_QUERIES` 条）。

    两条来源，顺序即优先级：
    1. **现象本身**——客户怎么描述问题，就按原话检索 SOP / 历史案例；
    2. **打算做的处置**——动手前先查有没有对应的 SOP（审批卡上有依据比没有强）。
    """
    queries: list[str] = []
    seen: set[str] = set()

    phenomenon = (description or "").strip()
    if phenomenon:
        queries.append(_clip_query(phenomenon))
        seen.add(phenomenon)

    if plan.proposal is not None:
        candidate = f"{phenomenon} {plan.proposal.title}".strip() if phenomenon else plan.proposal.title
        candidate = _clip_query(candidate)
        if candidate not in seen:
            queries.append(candidate)
            seen.add(candidate)

    return tuple(queries[:MAX_KB_QUERIES])


def _clip_query(text: str) -> str:
    return " ".join((text or "").split())[:KB_QUERY_MAX_LEN]


def planner_for(engine: str, ctx=None) -> Planner:
    """按 ``OPS_AGENT_ENGINE`` 取 planner。

    - ``rules`` → :class:`RulesPlanner`（规则表，降级路径，永远可用）；
    - ``llm``   → :class:`ops_agent.engine.planner_llm.LlmPlanner`（看板卡 t_d07dedc8）。

    取值校验在 :func:`ops_agent.engine.graph.engine_mode`（拼错直接报错，不静默降级）。
    ``llm`` 分支的导入必须放在函数体里：``planner_llm`` 反过来 import 本模块（回退要用
    :class:`RulesPlanner`），模块顶层互相对导会撞出「partially initialized module」。
    """
    name = (engine or "").strip().lower()
    if name == "rules":
        return RulesPlanner()

    from . import ENGINE_ENV, ENGINE_LLM
    from .planner_llm import LlmPlanner

    if name == ENGINE_LLM:
        if ctx is None:
            # 没有工具上下文就没法调工具、也没法落 llm_call 步骤：明确报错，不猜一个
            raise ValueError(
                f"{ENGINE_ENV}=llm 需要 EngineContext（工具上下文）；请通过 graph.Engine 使用，"
                "或者直接注入 planner 参数"
            )
        return LlmPlanner(ctx)
    raise ValueError(f"{ENGINE_ENV} 取值不合法：{name!r}（只支持 rules / llm）")
