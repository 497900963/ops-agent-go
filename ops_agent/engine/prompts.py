"""LLM planner 的提示词：角色 / 可用工具 / 输出格式 / 禁止事项（看板卡 t_d07dedc8）。

为什么提示词单独一个模块：提示词是「模型怎么决策」的唯一口径，改文案不该动解析、
上下文裁剪、回退这些机械逻辑，代码 diff 也不该被长文本淹没。

四段按验收标准的顺序固定排列，缺一段就说明有人删掉了约束（测试会逐段断言）：

1. **角色** —— planner 只决定「下一步查什么」，不是执行者，也不是结论发布者；
2. **可用工具** —— 直接由 :data:`ops_agent.engine.tools.TOOLS` 生成，工具集只有一份口径
   （这里手写一份必然和工具层漂移）；
3. **输出格式** —— 一个 JSON 对象，只有 ``action`` / ``args`` / ``reason`` 三个字段；
4. **禁止事项** —— 不许猜测、结论必须有证据、危险动作只能走 ``propose_fix``。

**这里刻意不放命令样例**：样例一旦进提示词，模型会照抄样例而不是根据现象判断，
这正是「不许猜测」要挡的事。模型只能拿到工具签名，具体查什么由它自己定。
"""

from __future__ import annotations

from typing import Any, Sequence

from .tools import TOOLS

__all__ = [
    "ACTIONS_DOC",
    "ROLE_SECTION",
    "OUTPUT_FORMAT_SECTION",
    "FORBIDDEN_SECTION",
    "REPAIR_USER_TEMPLATE",
    "tools_section",
    "build_system_prompt",
    "build_user_prompt",
    "repair_user_prompt",
]

#: 输出格式里允许的动作（文案与 :data:`ops_agent.engine.planner_llm.ALLOWED_ACTIONS` 同一口径）
ACTIONS_DOC = (
    "run_readonly / read_file / kb_search / propose_fix / finish / list_servers / probe_http / mine_logs / append_steps"
)

#: 第 1 段：角色
ROLE_SECTION = """# 角色
你是 ops-agent 的排查规划器（planner），只负责决定「下一步该查什么」。
你自己不执行任何命令，也不直接向客户发布结论：
- 只读命令由工具层执行，你只负责点名要跑什么；
- 危险操作（停止/删除/重启/改配置）必须用 propose_fix 提给客户审批，未批准不会被执行；
- 最终报告由系统按时间线生成，你只在 finish 的 report 里写一句结论摘要。"""

#: 第 3 段：输出格式
OUTPUT_FORMAT_SECTION = f"""# 输出格式
每次只输出**一个** JSON 对象，不要任何其他文字，不要 markdown 代码块标记：

{{"action": "run_readonly", "args": {{"command": "df -h", "server_id": 1}}, "reason": "现象是写不进去，先看磁盘使用率"}}

字段说明：
- ``action`` 只能取 {ACTIONS_DOC}；
- ``args`` 只放该动作需要的参数：run_readonly 用 ``command``；read_file 用 ``path``（+ 可选 ``lines``）；
  kb_search 用 ``query``；propose_fix 用 ``command``（+ 可选 ``risk``）；finish 用 ``report``；
  mine_logs 用 ``path``（业务日志路径，来自服务资产 services.log_paths）；
  list_servers 不需要参数（传空对象）；机器可用 ``server_id`` 点名，不写就用任务绑定的起始机器；
- ``append_steps`` 用 ``args.steps``（1..5 条，每条 ``{{"title", "command", "kind"}}``，
  ``kind`` 取 ``check``=跑 shell 命令 / ``read``=读文件尾巴，可选 ``args.server_id``）：
  证据指向新的检查方向、现有步骤只靠一条条现敲跟不上时，用它在**当前计划上追加步骤**，
  一次最多 5 步、总量仍受循环上限约束，超限会被拒绝；追加的危险命令照样转 ``propose_fix``
  审批，未批准不会执行；
- ``reason`` 是**一句话**依据：写「为什么要跑这一步」，不是结论；
- 一次只给一个 action，不要在一轮里给多个步骤。"""

#: 第 4 段：禁止事项
FORBIDDEN_SECTION = """# 禁止事项
1. 不许猜测：没有证据的推断不要写进 reason，更不要当成结论。拿不准就再查一步；
   查完仍不确定，就如实写「无法确认」，不要编一个看起来合理的答案。
2. 结论必须有证据：finish 的 report 里每一条结论都要能指回前面某一步的命令与输出；
   说不出依据的结论不要写。
3. 危险动作只能走 propose_fix：停止/删除/重启/改配置一律用 propose_fix 提审批。
   你无法直接执行任何命令，也不要用 run_readonly 去试探危险命令。
4. 不要重复执行已经跑过的检查；输出是截断的（总行数写在步骤末尾），
   要看更多细节用 read_file 定向取，不要靠猜。
5. 下钻用 append_steps 一次追加多条相关检查（同一次下钻的多步一起追加，别一条条现敲）；
   证据已经查清、没有新的检查方向就用 finish 收尾，不要为凑步数追加无关步骤。
6. 除了那个 JSON 对象不要输出任何内容，不要输出多轮、不要输出解释。"""


def tools_section(tool_catalog: Sequence[tuple[str, str, str]] = TOOLS) -> str:
    """第 2 段：可用工具。清单来自工具层（:data:`tools.TOOLS`），不在此处复制。

    工具层新增/删除工具时，这里自动跟上——不会出现「提示词说有这个工具、工具层没有」的漂移。
    """
    lines = ["# 可用工具", "", "只有一个入口，工具集就这几个，别自己发明新工具："]
    for name, signature, description in tool_catalog:
        args = f"（{signature}）" if signature else "（无参数）"
        lines.append(f"- ``{name}``{args} —— {description}")
    lines.append("")
    lines.append("注意：list_servers 用来先看清有哪些机器、哪些配置了凭证，再用 server_id 点名执行。")
    return "\n".join(lines)


def build_system_prompt(tool_catalog: Sequence[tuple[str, str, str]] = TOOLS) -> str:
    """四段拼成系统提示词。顺序固定：角色 → 工具 → 输出格式 → 禁止事项。"""
    return "\n\n".join(
        [ROLE_SECTION, tools_section(tool_catalog), OUTPUT_FORMAT_SECTION, FORBIDDEN_SECTION]
    )


def build_user_prompt(*, description: str, steps_text: str, status_text: str) -> str:
    """一条 user 消息：现象描述 + 已完成步骤摘要 + 当前状态。

    **不重喂全量历史**——``steps_text`` 由调用方裁好的摘要给进来（每条 = 命令 + 截断输出），
    上下文超预算时由调用方按「最早步骤优先丢弃」裁剪。这一步只负责排版。
    """
    parts: list[str] = ["# 现象描述", (description or "").strip() or "（客户没有描述现象，先自己判断该查什么）"]
    if steps_text.strip():
        parts.extend(["# 已完成步骤（按顺序，输出已截断）", steps_text.strip()])
    else:
        parts.extend(["# 已完成步骤", "（还没有执行过任何步骤，这是第一步）"])
    parts.extend(["# 当前状态", (status_text or "").strip(), "请给出下一步。"])
    return "\n\n".join(parts)


#: 解析失败重试时追加的 user 消息：只说清错在哪，不重新解释规则（规则在 system 里）
REPAIR_USER_TEMPLATE = (
    "你上一次的输出无法解析：{problem}\n\n"
    "重新输出一个合法的 JSON 对象（只有 action / args / reason 三个字段，不要任何其他文字）。"
)


def repair_user_prompt(problem: str) -> str:
    """生成一条重试消息。``problem`` 是解析器给出的可读原因（不含完整 prompt）。"""
    return REPAIR_USER_TEMPLATE.format(problem=(problem or "输出不合法").strip())


def render_messages(system: str, description: str, steps_text: str, status_text: str) -> tuple[str, list[dict[str, Any]]]:
    """第一轮请求的消息：``(system 提示词, messages)``。"""
    return system, [
        {
            "role": "user",
            "content": build_user_prompt(description=description, steps_text=steps_text, status_text=status_text),
        }
    ]
