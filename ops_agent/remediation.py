"""写操作白名单与「批准后是否真执行」决策（看板卡 t_50c8155c）。

骨架期的安全模型是「一律不执行」（最保守），没有引入「可逆性」这一维度；
``OPS_AGENT_EXEC_ALLOW_WRITES`` 是**本地执行器**的进程级开关，被误当成「能不能真修」
的总开关。本模块把「可逆性」这一维度补上：

- :data:`REVERSIBLE_ACTIONS` 是**可逆动作白名单**（数据驱动表）：``systemctl restart`` /
  ``systemctl reload nginx`` / 清理过期日志 / ``docker restart``——这些动作可回滚、影响面
  有限，客户开启真修后**批准即可真执行**；
- :data:`IRREVERSIBLE_ACTIONS` 是**不可逆 / 高风险**清单（``docker system prune`` / ``rm`` /
  ``truncate`` / ``DROP`` / ``kill -9`` / 改配置文件）——**只给方案不执行**，代码层面拒绝；
- :func:`classify_remediation` 判定一条命令属于哪一类（不改 :func:`diagnose.classify_command`
  的判定结果，白名单是上层判断）；
- :func:`decide_execution` 是「批准后是否真执行」的唯一决策点：先看客户开关，再看可逆性与
  白名单，最后看范围约束（unit / dir / container 是否在该租户纳管资产里）。

审批闸门本身（是否需要审批）**不在这里**：仍由 :func:`diagnose.classify_command` 决定，
本模块只决定「批准之后要不要真动手」。开关关 → 批准后仍只出方案 + 说明「该客户未开启真修」。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# ------------------------------------------------------------------ 可逆性常量

#: 可逆：影响面有限、能回滚，客户开启真修后批准即可真执行。
REVERSIBLE = "reversible"

#: 不可逆 / 高风险：删了 / 清了 / 改了就回不来，**只给方案不执行**。
IRREVERSIBLE = "irreversible"


@dataclass(frozen=True)
class RemediationAction:
    """一条白名单 / 黑名单动作的判定与文案。

    ``pattern`` 命中即归到这一类；``reversibility`` 决定「批准后能否真执行」；
    ``impact`` / ``rollback`` / ``approval_template`` 供审批卡与报告引用；
    ``plan_template`` 是不可逆动作的人工步骤（只出方案时用）。
    """

    key: str
    pattern: re.Pattern[str]
    reversibility: str
    impact: str
    rollback: str
    approval_template: str
    plan_template: str
    #: 范围约束的人话说明（unit 须在资产里 / dir 限 /var/log 等）。
    scope: str


# ------------------------------------------------------------------ 可逆白名单
#: 可逆动作白名单：批准 + 客户开关开 + 范围约束满足 → 真执行。
#: 数据驱动表：加一条动作先在这里加一行，再补 :func:`check_scope` 的范围约束与测试。
REVERSIBLE_ACTIONS: tuple[RemediationAction, ...] = (
    RemediationAction(
        key="systemctl_restart",
        pattern=re.compile(r"^systemctl restart (?P<unit>\S+)$"),
        reversibility=REVERSIBLE,
        impact="重启会中断该服务正在处理的请求（秒级~分钟级），不影响同机其它服务。",
        rollback="systemctl start {unit}（若重启后起不来，旧进程已停，需按应急预案拉起）；"
                 "重启前可先 systemctl status {unit} 留一份状态快照。",
        approval_template=(
            "处置建议：systemctl restart {unit}\n"
            "风险：{impact}\n"
            "回滚：{rollback}\n"
            "范围约束：unit 须在本租户纳管服务的依赖资产里。"
        ),
        plan_template="人工重启：登录目标机执行 systemctl restart {unit}，确认服务恢复。",
        scope="unit 须在该服务的依赖资产里登记（本租户纳管）。",
    ),
    RemediationAction(
        key="systemctl_reload_nginx",
        pattern=re.compile(r"^systemctl reload nginx$"),
        reversibility=REVERSIBLE,
        impact="平滑重载配置，不断开现有连接；仅在配置未变更时用于平滑生效。",
        rollback="reload 是无损的，无需回滚；若配置本身有误请改用 restart 前先 nginx -t 验证。",
        approval_template=(
            "处置建议：systemctl reload nginx\n"
            "风险：{impact}\n"
            "回滚：{rollback}\n"
            "范围约束：仅 nginx 服务，配置未变更时的平滑重载。"
        ),
        plan_template="人工重载：登录目标机执行 systemctl reload nginx。",
        scope="固定 nginx，无额外资产约束。",
    ),
    RemediationAction(
        key="cleanup_old_logs",
        pattern=re.compile(
            r"^find (?P<dir>\S+) -name '\*\.log\.\*' -mtime \+(?P<days>\d+) -delete$"
        ),
        reversibility=REVERSIBLE,
        impact="删除过期（> {days} 天）的轮转日志，释放磁盘空间；不影响正在写入的当前日志。",
        rollback="过期日志已删不可恢复，但这是可预期的清理；如需保留请调大 days 或先归档。",
        approval_template=(
            "处置建议：find {dir} -name '*.log.*' -mtime +{days} -delete\n"
            "风险：{impact}\n"
            "回滚：{rollback}\n"
            "范围约束：dir 限 /var/log 或资产里登记的日志目录，days ≥ 7。"
        ),
        plan_template="人工清理：登录目标机执行原命令，或先 du -sh {dir} 看占用再决定。",
        scope="dir 限 /var/log 或资产登记的日志目录；days ≥ 7。",
    ),
    RemediationAction(
        key="docker_restart",
        pattern=re.compile(r"^docker restart (?P<container>\S+)$"),
        reversibility=REVERSIBLE,
        impact="重启容器会中断该容器内的进程（秒级），不影响同机其它容器。",
        rollback="docker start {container}（重启失败时按容器编排的重启策略拉起）。",
        approval_template=(
            "处置建议：docker restart {container}\n"
            "风险：{impact}\n"
            "回滚：{rollback}\n"
            "范围约束：container 须在资产里登记。"
        ),
        plan_template="人工重启：登录目标机执行 docker restart {container}。",
        scope="container 须在资产里登记（本租户纳管）。",
    ),
)

# ------------------------------------------------------------------ 不可逆清单
#: 不可逆 / 高风险动作：**只给方案不执行**，代码层面拒绝任何执行路径。
IRREVERSIBLE_ACTIONS: tuple[RemediationAction, ...] = (
    RemediationAction(
        key="docker_system_prune",
        pattern=re.compile(r"^docker system prune"),
        reversibility=IRREVERSIBLE,
        impact="删除所有未使用的镜像 / 容器 / 网络，可能清掉别人正在用的镜像层。",
        rollback="不可逆：prune 掉的镜像需重新拉取，数据卷默认不删但悬空资源不可恢复。",
        approval_template="不可逆动作：docker system prune 只给方案不执行。",
        plan_template="人工执行：docker system prune -af 前先 docker system df 看可回收量，"
                      "并确认没有其他团队在用这些镜像。",
        scope="不执行。",
    ),
    RemediationAction(
        key="docker_rm",
        pattern=re.compile(r"^docker rm\b"),
        reversibility=IRREVERSIBLE,
        impact="删除容器，容器内未持久化的数据丢失。",
        rollback="不可逆：容器删除后数据不可恢复（除非挂载了卷）。",
        approval_template="不可逆动作：docker rm 只给方案不执行。",
        plan_template="人工执行：docker rm <container> 前先 docker inspect 确认无重要数据。",
        scope="不执行。",
    ),
    RemediationAction(
        key="truncate",
        pattern=re.compile(r"^truncate\b"),
        reversibility=IRREVERSIBLE,
        impact="把文件截断为 0（或指定大小），文件内容丢失。",
        rollback="不可逆：截断后原内容不可恢复（除非有备份）。",
        approval_template="不可逆动作：truncate 只给方案不执行。",
        plan_template="人工执行：truncate 前先备份文件。",
        scope="不执行。",
    ),
    RemediationAction(
        key="mysql_drop",
        pattern=re.compile(r"(?i)\bdrop\b.*\b(database|table)\b"),
        reversibility=IRREVERSIBLE,
        impact="删除数据库 / 表，数据不可恢复。",
        rollback="不可逆：DROP 后需从备份恢复。",
        approval_template="不可逆动作：DROP 只给方案不执行。",
        plan_template="人工执行：DROP 前先备份，并走变更审批。",
        scope="不执行。",
    ),
    RemediationAction(
        key="kill_sigkill",
        pattern=re.compile(r"^kill -9\b"),
        reversibility=IRREVERSIBLE,
        impact="强制杀死进程，进程无机会清理资源（锁 / 临时文件 / 半写数据）。",
        rollback="不可逆：进程被 SIGKILL 无法自行恢复，需按服务预案重新拉起。",
        approval_template="不可逆动作：kill -9 只给方案不执行。",
        plan_template="人工执行：优先 kill <pid>（SIGTERM）让进程优雅退出，不行再 kill -9。",
        scope="不执行。",
    ),
    RemediationAction(
        key="edit_config",
        pattern=re.compile(r"^(sed -i|perl -i|cp .* /etc/|mv .* /etc/|>\s*/etc/|tee /etc/)"),
        reversibility=IRREVERSIBLE,
        impact="直接修改系统配置文件，改错可能让服务起不来。",
        rollback="不可逆：原文件内容丢失（除非先备份）。",
        approval_template="不可逆动作：改配置文件只给方案不执行。",
        plan_template="人工执行：改前先 cp /etc/xxx /etc/xxx.bak，改后用 nginx -t / 语法检查验证。",
        scope="不执行。",
    ),
)

# ------------------------------------------------------------------ 分类


@dataclass(frozen=True)
class RemediationClass:
    """一条命令的可逆性分类结果。"""

    action: RemediationAction | None
    reversibility: str  # REVERSIBLE / IRREVERSIBLE
    #: 命中的关键参数（unit / dir / days / container），供范围校验与文案渲染。
    params: dict[str, str]


def _match(actions: tuple[RemediationAction, ...], command: str) -> tuple[RemediationAction, dict[str, str]] | None:
    text = (command or "").strip()
    if not text:
        return None
    for action in actions:
        # search 而非 match：锚定模式（^...$）行为不变，未锚定的（如 DROP 子句）
        # 能在 ``mysql -e 'drop database x'`` 这类带前缀的命令里命中。
        m = action.pattern.search(text)
        if m:
            return action, {k: v for k, v in m.groupdict().items()}
    return None


def classify_remediation(command: str) -> RemediationClass:
    """判定一条命令的可逆性（不改 :func:`diagnose.classify_command` 的判定）。

    - 命中 :data:`REVERSIBLE_ACTIONS` → :data:`REVERSIBLE`（可逆，可真修）；
    - 命中 :data:`IRREVERSIBLE_ACTIONS` → :data:`IRREVERSIBLE`（只给方案不执行）；
    - 都未命中 → :data:`IRREVERSIBLE`（白名单外一律按不可逆处理，最保守）。
    """
    hit = _match(REVERSIBLE_ACTIONS, command)
    if hit is not None:
        action, params = hit
        return RemediationClass(action=action, reversibility=REVERSIBLE, params=params)
    hit = _match(IRREVERSIBLE_ACTIONS, command)
    if hit is not None:
        action, params = hit
        return RemediationClass(action=action, reversibility=IRREVERSIBLE, params=params)
    return RemediationClass(action=None, reversibility=IRREVERSIBLE, params={})


# ------------------------------------------------------------------ 范围约束

#: 清理日志允许的目录根：/var/log 或资产里登记的日志目录。
ALLOWED_LOG_DIRS_ROOT = "/var/log"

#: 清理日志的最小天数（卡面要求 ≥ 7）。
MIN_LOG_DAYS = 7


def check_scope(
    command: str,
    *,
    allowed_units: set[str] | None = None,
    allowed_dirs: set[str] | None = None,
    allowed_containers: set[str] | None = None,
) -> tuple[bool, str]:
    """校验白名单动作的**范围约束**：目标是否在该租户纳管资产里。

    - ``systemctl restart {unit}``：unit 须在 ``allowed_units`` 里；
    - ``find {dir} ... -delete``：dir 须在 ``/var/log`` 或 ``allowed_dirs`` 里，且 days ≥ 7；
    - ``docker restart {container}``：container 须在 ``allowed_containers`` 里；
    - ``systemctl reload nginx``：无额外约束。

    ``allowed_*`` 为 ``None`` 表示「调用方没给资产上下文」——依赖卡 t_a37aa9af 的
    服务 / 容器资产识别尚未落地，此时对**有资产约束**的动作（restart unit / docker
    restart）按「放行」处理（server 已由 ``resolve_server`` 按租户隔离、审批卡是主闸门），
    并在 ``reason`` 里写明「未做资产校验」；目录约束（/var/log）与 days 下限是固定安全
    边界，**不因缺资产上下文而放松**。返回 ``(ok, reason)``。
    """
    cls = classify_remediation(command)
    action = cls.action
    if action is None:
        return False, "该命令不在可逆白名单内"
    if action.reversibility != REVERSIBLE:
        return False, "该动作不可逆，只给方案不执行"

    if action.key == "systemctl_restart":
        unit = cls.params.get("unit", "")
        if allowed_units is None:
            return True, "未提供资产上下文，跳过 unit 资产校验（依赖 t_a37aa9af）"
        if unit not in allowed_units:
            return False, f"unit {unit!r} 不在该租户纳管的服务资产里"
        return True, ""

    if action.key == "cleanup_old_logs":
        dir_ = cls.params.get("dir", "")
        try:
            days = int(cls.params.get("days", "0"))
        except ValueError:
            return False, "days 不是合法整数"
        if days < MIN_LOG_DAYS:
            return False, f"days 须 ≥ {MIN_LOG_DAYS}（当前 {days}）"
        if not dir_.startswith(ALLOWED_LOG_DIRS_ROOT + "/") and dir_ != ALLOWED_LOG_DIRS_ROOT:
            if allowed_dirs is None or dir_ not in allowed_dirs:
                return False, f"目录 {dir_!r} 不在 /var/log 或资产登记的日志目录里"
        return True, ""

    if action.key == "docker_restart":
        container = cls.params.get("container", "")
        if allowed_containers is None:
            return True, "未提供资产上下文，跳过 container 资产校验（依赖 t_a37aa9af）"
        if container not in allowed_containers:
            return False, f"container {container!r} 不在资产登记的容器里"
        return True, ""

    # systemctl_reload_nginx：无额外约束
    return True, ""


# ------------------------------------------------------------------ 客户开关


@dataclass(frozen=True)
class WritePolicy:
    """一个租户的写操作开关（来自 ``tenant_write_policies`` 表）。

    ``enabled=False``（默认）= 不开真修：批准后仍只出方案 + 说明「该客户未开启真修」。
    ``allowed_actions`` 是允许真修的动作 key 集合（白名单子集）；为空 / ``None`` 时
    只要 ``enabled`` 即放行白名单内全部动作（由 :func:`decide_execution` 决定）。
    """

    enabled: bool = False
    allowed_actions: frozenset[str] | None = None

    @classmethod
    def default(cls) -> "WritePolicy":
        """默认：不开真修（与表默认 ``enabled=0`` 一致）。"""
        return cls(enabled=False, allowed_actions=None)


# ------------------------------------------------------------------ 决策


@dataclass(frozen=True)
class ExecutionDecision:
    """「批准后是否真执行」的决策结果。

    ``should_execute`` 为 ``True`` 才会真的调 ``run_approved``；为 ``False`` 时
    ``note`` 是落 ``task_steps.output`` 的说明，``plan_text`` 是不可逆动作的人工步骤。
    """

    should_execute: bool
    note: str
    plan_text: str = ""
    reversibility: str = IRREVERSIBLE
    action_key: str = ""


def _render(template: str, *, action: RemediationAction, params: dict[str, str]) -> str:
    """把 ``{impact}`` / ``{rollback}`` / ``{unit}`` 等占位渲染成文案。"""
    mapping = {"impact": action.impact, "rollback": action.rollback, **params}
    try:
        return template.format(**mapping)
    except KeyError:
        return template


def decide_execution(
    command: str,
    *,
    policy: WritePolicy,
    allowed_units: set[str] | None = None,
    allowed_dirs: set[str] | None = None,
    allowed_containers: set[str] | None = None,
) -> ExecutionDecision:
    """「批准后是否真执行」的唯一决策点（卡 t_50c8155c）。

    决策顺序（**不可逆动作在任何情况下都没有执行路径**）：
    1. 客户开关关 → 不执行，note 写「该客户未开启真修」；
    2. 不可逆 / 白名单外 → 不执行，note 写「不可逆动作只给方案不执行」+ plan_text；
    3. 白名单内但范围约束不满足 → 不执行，note 写范围原因；
    4. 白名单内 + 开关开 + 范围满足 → ``should_execute=True``。

    本函数**不改**「是否需要审批」：审批闸门仍由 :func:`diagnose.classify_command` 决定，
    这里只看「批准之后要不要真动手」。
    """
    # 1) 客户开关：关 → 一律不执行（即使动作可逆）
    if not policy.enabled:
        cls0 = classify_remediation(command)
        return ExecutionDecision(
            should_execute=False,
            note="该客户未开启真修（tenant_write_policies.enabled=0），批准后仅输出方案，未真实执行。",
            reversibility=cls0.reversibility,
            action_key=cls0.action.key if cls0.action else "",
        )

    cls = classify_remediation(command)
    action = cls.action

    # 2) 不可逆 / 白名单外 → 只给方案不执行（代码层面拒绝任何执行路径）
    if action is None or action.reversibility != REVERSIBLE:
        plan = _render(action.plan_template, action=action, params=cls.params) if action else (
            f"该命令不在可逆白名单内，仅输出方案不执行。人工执行前请人工复核风险。"
        )
        label = action.key if action else "非白名单命令"
        return ExecutionDecision(
            should_execute=False,
            note=f"不可逆 / 高风险动作（{label}）：只给方案不执行。",
            plan_text=plan,
            reversibility=cls.reversibility,
            action_key=label,
        )

    # 白名单内：校验 allowed_actions 子集（若配置了）
    if policy.allowed_actions is not None and action.key not in policy.allowed_actions:
        return ExecutionDecision(
            should_execute=False,
            note=f"该客户未授权此动作（{action.key} 不在 allowed_actions 里），仅输出方案。",
            plan_text=_render(action.plan_template, action=action, params=cls.params),
            reversibility=cls.reversibility,
            action_key=action.key,
        )

    # 3) 范围约束
    ok, reason = check_scope(
        command,
        allowed_units=allowed_units,
        allowed_dirs=allowed_dirs,
        allowed_containers=allowed_containers,
    )
    if not ok:
        return ExecutionDecision(
            should_execute=False,
            note=f"范围约束不满足，未执行：{reason}",
            plan_text=_render(action.plan_template, action=action, params=cls.params),
            reversibility=cls.reversibility,
            action_key=action.key,
        )

    # 4) 放行
    return ExecutionDecision(
        should_execute=True,
        note="",
        reversibility=cls.reversibility,
        action_key=action.key,
    )


def approval_card_text(command: str) -> str:
    """审批卡文案（可逆动作）：风险 + 回滚 + 范围约束。

    不可逆动作的审批卡由 :func:`decide_execution` 的 plan_text 覆盖——审批卡本身
    仍会弹（是否需要审批由 :func:`diagnose.classify_command` 决定），但批准后不会执行。
    """
    cls = classify_remediation(command)
    action = cls.action
    if action is None or action.reversibility != REVERSIBLE:
        return (
            f"处置建议：{command}\n"
            "风险：不可逆 / 高风险动作，批准后也只给方案不执行。\n"
            "状态：等待客户审批（不可逆动作不执行，仅输出人工步骤）"
        )
    return _render(action.approval_template, action=action, params=cls.params)


__all__ = [
    "REVERSIBLE",
    "IRREVERSIBLE",
    "RemediationAction",
    "REVERSIBLE_ACTIONS",
    "IRREVERSIBLE_ACTIONS",
    "RemediationClass",
    "classify_remediation",
    "check_scope",
    "WritePolicy",
    "ExecutionDecision",
    "decide_execution",
    "approval_card_text",
    "ALLOWED_LOG_DIRS_ROOT",
    "MIN_LOG_DAYS",
]




