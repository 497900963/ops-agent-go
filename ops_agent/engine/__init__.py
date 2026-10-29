"""排查引擎：LangGraph 图 + SQLite 检查点 + 6 个工具 + LLM planner（唯一）。

依据：docs/垂直Agent开发方案.md §排查引擎（工具集 / 编排 / 四条硬约束）

- :mod:`ops_agent.engine.checkpoint`    检查点：单张 ``engine_checkpoints`` 表落在**现有** SQLite 库，
  不引 Redis、不引第二个数据库；``thread_id`` = ``tasks.id``。
- :mod:`ops_agent.engine.tools`         工具层：6 个工具（严格不膨胀）+ 危险命令闸门 +
  输出截断（头 50 行 + 尾 200 行 + 总行数）+ ``task_steps`` 时间线。
  工具全部带 ``server_id``，另有 ``list_servers()`` 做机器发现（看板卡 t_3e93b993）。
- :mod:`ops_agent.engine.plan_types`    planner 公共类型（``Action`` / ``EnginePlan`` / ``Planner`` /
  动作常量），规则表 planner 已删除（看板卡 t_565ef296），类型与实现解耦。
- :mod:`ops_agent.engine.planner_llm`   LLM planner：模型看工具结果自己决定下一步
  （看板卡 t_d07dedc8）——唯一的 planner；解析失败直接收尾，超限强制收尾。
- :mod:`ops_agent.engine.prompts`       系统提示词单独一处：角色 / 可用工具 / 输出格式 / 禁止事项。
- :mod:`ops_agent.engine.graph`         StateGraph：``plan → act ⇄ decide → propose(interrupt) → finish``。
- :mod:`ops_agent.engine.report`        报告「证据」段：机器 + 命令 + 输出片段。
  刻意不依赖 langgraph——接口层在请求路径上懒导入它，不把 langgraph 拖进启动路径。
- :mod:`ops_agent.engine.evidence`      报告「结论 ↔ 证据」绑定与校验 + 模板报告（看板卡
  t_94a82fa1）：每条结论的 ``quote``` 必须真出现在对应 ``task_steps.output``` 里（去空白后
  子串匹配），校验不过的结论进 ``unverified``` 而不进 ``sections```；报告正文由模板生成，不调 LLM。
  同样刻意不依赖 langgraph。
- :mod:`ops_agent.engine.record`        LLM 会话录制 / 回放（同上）：``OPS_AGENT_RECORD=1`` 落
  ``~/.ops-agent/recordings/<task_id>.jsonl```（输入摘要 + 输出，0600），
  ``OPS_AGENT_REPLAY=<file>``` 按录制顺序喂模型输出、不发真实请求；trace 比对保证工具调用与
  审批行为一致。挂在 ``planner_llm.LlmPlanner`` 的模型调用注入点上，图与工具层不感知。

LLM 是唯一 planner（规则表 planner 已删除，看板卡 t_565ef296）。模型永远提不出绕过审批的
执行通道——危险动作只能走 ``propose_fix``；解析失败收尾（不抛栈、不 500、不静默降级）。
"""

from __future__ import annotations

from .checkpoint import SqliteCheckpointer, TABLE as CHECKPOINT_TABLE, ensure_schema
from .graph import (
    DEFAULT_RECURSION_LIMIT,
    Engine,
    build_graph,
    resume_approval,
    run_investigation,
    thread_config,
    waiting_tasks,
)
from .plan_types import Action, EnginePlan, Planner
from .planner_llm import (
    DEFAULT_MAX_STEPS,
    MAX_PARSE_RETRIES,
    PARSE_FINISH_MARKER,
    UNCONVERGED_MARKER,
    Decision,
    LlmPlanner,
    StepwisePlanner,
)
from .report import EVIDENCE_SECTION_KEY, EVIDENCE_SECTION_TITLE, UNBOUND_SERVER_NAME, attach_evidence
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
    "DEFAULT_MAX_STEPS",
    "DEFAULT_RECURSION_LIMIT",
    "Decision",
    "EVIDENCE_SECTION_KEY",
    "EVIDENCE_SECTION_TITLE",
    "LlmPlanner",
    "MAX_PARSE_RETRIES",
    "PARSE_FINISH_MARKER",
    "UNBOUND_SERVER_NAME",
    "UNCONVERGED_MARKER",
    "Action",
    "Engine",
    "EngineContext",
    "EnginePlan",
    "Planner",
    "SqliteCheckpointer",
    "StepwisePlanner",
    "TOOLS",
    "ToolResult",
    "attach_evidence",
    "build_graph",
    "build_report_text",
    "ensure_schema",
    "format_output",
    "insert_step",
    "make_toolkit",
    "pending_approvals",
    "record_audit",
    "resume_approval",
    "run_investigation",
    "set_status",
    "thread_config",
    "truncate_output",
    "waiting_tasks",
]
