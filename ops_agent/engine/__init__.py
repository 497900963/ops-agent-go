"""排查引擎：LangGraph 图 + SQLite 检查点 + 5 个工具 + 规则表 planner。

依据：docs/垂直Agent开发方案.md §排查引擎（工具集 / 编排 / 四条硬约束）

- :mod:`ops_agent.engine.checkpoint`  检查点：单张 ``engine_checkpoints`` 表落在**现有** SQLite 库，
  不引 Redis、不引第二个数据库；``thread_id`` = ``tasks.id``。
- :mod:`ops_agent.engine.tools`       工具层：5 个工具（严格不膨胀）+ 危险命令闸门 +
  输出截断（头 50 行 + 尾 200 行 + 总行数）+ ``task_steps`` 时间线。
- :mod:`ops_agent.engine.planner_rules` 规则表 planner（复用 ``diagnose.build_plan``）。
- :mod:`ops_agent.engine.graph`       StateGraph：``plan → act → propose(interrupt) → finish``。

降级开关 ``OPS_AGENT_ENGINE=rules|llm``：本卡只实现 ``rules``；``llm`` 是占位，
调用 :func:`graph.run_investigation` 时抛 :class:`EngineNotImplemented`（不静默降级）。
"""

from __future__ import annotations

from .checkpoint import SqliteCheckpointer, TABLE as CHECKPOINT_TABLE, ensure_schema
from .graph import (
    ENGINE_ENV,
    ENGINE_LLM,
    ENGINE_LLM_NOT_IMPLEMENTED,
    ENGINE_MODES,
    ENGINE_RULES,
    DEFAULT_RECURSION_LIMIT,
    Engine,
    EngineNotImplemented,
    build_graph,
    engine_mode,
    resume_approval,
    run_investigation,
    thread_config,
    waiting_tasks,
)
from .planner_rules import Action, EnginePlan, Planner, RulesPlanner, planner_for
from .tools import (
    TOOLS,
    EngineContext,
    ToolResult,
    build_report_text,
    format_output,
    insert_step,
    make_toolkit,
    pending_approvals,
    record_audit,
    set_status,
    truncate_output,
)

__all__ = [
    "CHECKPOINT_TABLE",
    "DEFAULT_RECURSION_LIMIT",
    "ENGINE_ENV",
    "ENGINE_LLM",
    "ENGINE_LLM_NOT_IMPLEMENTED",
    "ENGINE_MODES",
    "ENGINE_RULES",
    "Action",
    "Engine",
    "EngineContext",
    "EngineNotImplemented",
    "EnginePlan",
    "Planner",
    "RulesPlanner",
    "SqliteCheckpointer",
    "TOOLS",
    "ToolResult",
    "build_graph",
    "build_report_text",
    "engine_mode",
    "ensure_schema",
    "format_output",
    "insert_step",
    "make_toolkit",
    "pending_approvals",
    "planner_for",
    "record_audit",
    "resume_approval",
    "run_investigation",
    "set_status",
    "thread_config",
    "truncate_output",
    "waiting_tasks",
]
