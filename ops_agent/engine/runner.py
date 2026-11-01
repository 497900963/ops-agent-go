"""建任务后的后台排查入口：LLM planner（engine graph）优先，显式降级为规则路径。

看板卡 t_69e39537：以前 ``api/tasks.py`` 的建任务线程直接调
:func:`ops_agent.diagnose.start_investigation`（规则路径），LLM planner 只在引擎里
存在、从不接进 API 层——用户问「当前运行的服务有哪些」，跑的却永远是固定的
``uptime / free -m / df -h / systemctl --failed`` 四条，报告回「基础检查未发现明显异常」，
答非所问。

本模块把 API 的建任务线程接到引擎图（``graph.run_investigation``，``thread_id =
tasks.id``），并保证降级**显式**：

1. **没有启用的模型** → 回规则路径，计划文案写「规则降级：没有启用任何模型配置」；
2. **模型调用失败**（配置在但网关连不上 / 超时 / 报错）→ 回规则路径，计划文案写
   「规则降级：模型调用失败（…）」——探活在做任何引擎步骤之前完成，时间线上不会
   残留半截 LLM 计划再叠一份规则计划（不许静默混用）；
3. 引擎本身抛异常 → 同样回规则路径，任务不 500、不卡在 running。

规则路径本身不在这里实现（在 :mod:`ops_agent.diagnose`），本模块只决定「走 LLM 还是
降级」并把降级原因传给 :func:`ops_agent.diagnose.start_investigation`。
"""

from __future__ import annotations

from typing import Any

from langgraph.errors import GraphInterrupt

from .. import db, diagnose
from . import graph, planner_llm, tools

#: 降级原因：没有启用任何模型（与 ``model_config.active_config`` 返回 None 对应）
DEGRADE_NO_MODEL = "没有启用任何模型配置"

#: 探活用的系统提示词前缀（只用于探测模型可不可达，不会进时间线 / 报告）。
#: 测试里用它区分「探活调用」与「图里的真实决策调用」。
PROBE_SYSTEM = (
    "__runner_probe__ 你是一个运维排查助手。"
    "只回一个字即可，不要展开。"
)
PROBE_MESSAGES: list[dict[str, str]] = [{"role": "user", "content": "回复 OK"}]

__all__ = [
    "DEGRADE_NO_MODEL",
    "PROBE_MESSAGES",
    "PROBE_SYSTEM",
    "run_task_investigation",
]


def _db_path() -> str | Any | None:
    """业务库路径：优先取全局仓储的 sqlite 路径，取不到让引擎用默认路径。

    Postgres 后端（``OPS_AGENT_DB_URL=postgresql://…``）没有可落地成路径的
    ``db_path``，此时 ``EngineContext.db_path`` 保持 ``None``——引擎的检查点表
    落在 SQLite 上（``ops_agent.engine.checkpoint``），本卡只覆盖 SQLite 单机 /
    服务器版，Postgres 下建任务照旧走规则路径（探活取不到模型配置时自然降级）。
    """
    from ..store import get_store

    try:
        store_ = get_store()
    except Exception:  # noqa: BLE001 —— 后端没初始化时让引擎用默认路径
        return None
    path = getattr(store_, "db_path", None)
    return str(path) if path is not None else None


def _build_context(
    *, task_id: int, tenant_id: int, user_id: int | None, description: str
) -> tools.EngineContext:
    """从任务行构造引擎上下文：``server_id`` 取任务绑定的起始机器（客户级为 None）。"""
    con = db.connect_writable(_db_path())
    try:
        task = diagnose.load_task(con, task_id, tenant_id=tenant_id)
    finally:
        con.close()
    return tools.EngineContext(
        task_id=int(task_id),
        tenant_id=int(tenant_id),
        user_id=int(user_id) if user_id is not None else None,
        description=description,
        server_id=(task or {}).get("server_id"),
        db_path=_db_path(),
    )


def _planner_degrade_reason(
    ctx: tools.EngineContext, *, model_call: Any | None = None
) -> str | None:
    """模型不可用 → 降级原因；可用 → ``None``。

    两步都在**任何引擎步骤落库之前**完成，保证降级后时间线上只有规则路径的内容：

    - ``load_active_config`` 读不到启用模型（或读配置异常）→ ``DEGRADE_NO_MODEL``；
    - 配置在，但真实调用一次失败（网关连不上 / 超时 / 模型报错）→ 「模型调用失败（…）」。

    探活不落 ``llm_call`` 步骤（步骤只在 ``LlmPlanner.decide`` 里由 ``_record_call``
    写），所以降级时不会留下「模型调用失败」的半截时间线。

    ``model_call``：测试注入的假模型调用；``None`` 时用 :func:`planner_llm.default_model_call`。
    """
    try:
        config = planner_llm.load_active_config(ctx)
    except Exception as exc:  # noqa: BLE001 —— 配置读不出来按「没有可用模型」降级
        return f"模型配置读取失败（{planner_llm.safe_error(exc)}）"
    if config is None:
        return DEGRADE_NO_MODEL
    call = model_call or planner_llm.default_model_call(ctx)
    try:
        call(PROBE_SYSTEM, PROBE_MESSAGES)
    except Exception as exc:  # noqa: BLE001 —— 模型调不通按「模型调用失败」降级
        return f"模型调用失败（{planner_llm.safe_error(exc)}）"
    return None


def _run_rule_path(
    *,
    task_id: int,
    tenant_id: int,
    user_id: int | None,
    description: str,
    reason: str,
) -> None:
    """显式降级：走规则路径，计划文案标注「规则降级：<原因>」，绝不静默混用。"""
    diagnose.start_investigation(
        task_id=task_id,
        tenant_id=tenant_id,
        user_id=user_id,
        description=description,
        degrade_reason=reason,
    )


def run_task_investigation(
    *,
    task_id: int,
    tenant_id: int,
    user_id: int | None,
    description: str,
    engine_ctx: tools.EngineContext | None = None,
    model_call: Any | None = None,
) -> None:
    """建任务后的后台入口（由 ``api/tasks.py`` 丢进线程）。

    优先引擎图（LLM planner）；显式降级见模块 docstring。本函数**不抛异常**——
    任何失败都收在降级路径里，任务总能进终态（done / pending_approval / rejected / failed），
    不 500、不卡在 running。

    ``engine_ctx`` / ``model_call``：测试注入点（假执行器 / 假模型，不起网关），
    生产路径两者都是 ``None``。
    """
    try:
        ctx = engine_ctx or _build_context(
            task_id=task_id, tenant_id=tenant_id, user_id=user_id, description=description
        )
    except Exception as exc:  # noqa: BLE001 —— 上下文都建不起来也降级，任务不能卡死
        _run_rule_path(
            task_id=task_id,
            tenant_id=tenant_id,
            user_id=user_id,
            description=description,
            reason=f"引擎上下文构建失败（{planner_llm.safe_error(exc)}）",
        )
        return

    reason = _planner_degrade_reason(ctx, model_call=model_call)
    if reason is not None:
        _run_rule_path(
            task_id=task_id,
            tenant_id=tenant_id,
            user_id=user_id,
            description=description,
            reason=reason,
        )
        return

    # 测试注入假模型时 planner 用它；生产 ``model_call=None`` → ``Engine`` 内部默认
    try:
        planner = (
            planner_llm.LlmPlanner(ctx, model_call=model_call) if model_call is not None else None
        )
        _snapshot, engine = graph.run_investigation(ctx, description, planner=planner)
    except GraphInterrupt:
        # 危险操作触发 interrupt()：任务已由 propose_fix 置为 pending_approval，
        # 等客户审批后由 Engine.resume 从检查点续跑。审批是显式人机闸门——在这里
        # **绝不降级**（降级会把危险命令改走规则路径、绕过审批卡）。
        return
    except Exception as exc:  # noqa: BLE001 —— 引擎异常也降级（不 500、不卡住）
        _run_rule_path(
            task_id=task_id,
            tenant_id=tenant_id,
            user_id=user_id,
            description=description,
            reason=f"引擎异常（{planner_llm.safe_error(exc)}）",
        )
        return
    engine.close()
