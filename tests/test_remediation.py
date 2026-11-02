"""写操作白名单验收（卡 t_50c8155c）：可逆动作经审批真修、不可逆只给方案、按客户开关。

本文件只验 :mod:`ops_agent.remediation` 的纯决策逻辑（不碰 DB / 不碰执行器）：
- 开关关（默认）→ 批准后仍不执行，note 写「该客户未开启真修」；
- 开关开 + 白名单动作 + 范围满足 → 真执行（``should_execute=True``）；
- 白名单外危险命令 / 不可逆动作 → 批准后仍拒执行，只输出方案；
- 范围约束：unit / dir / container 不在该租户纳管资产里 → 不执行。
"""

from __future__ import annotations

from ops_agent import remediation as r


# ------------------------------------------------------------- 可逆白名单命中


def test_reversible_whitelist_actions_are_classified_reversible():
    for command in (
        "systemctl restart order-api",
        "systemctl reload nginx",
        "find /var/log -name '*.log.*' -mtime +7 -delete",
        "docker restart web",
    ):
        cls = r.classify_remediation(command)
        assert cls.reversibility == r.REVERSIBLE, command
        assert cls.action is not None, command


def test_switch_on_whitelisted_action_executes():
    """开关开 + 白名单动作 + 范围满足 → 真执行。"""
    policy = r.WritePolicy(enabled=True)
    scope = dict(allowed_units={"order-api"}, allowed_containers={"web"})

    assert r.decide_execution("systemctl restart order-api", policy=policy, **scope).should_execute
    assert r.decide_execution("systemctl reload nginx", policy=policy).should_execute
    assert r.decide_execution(
        "find /var/log -name '*.log.*' -mtime +7 -delete", policy=policy
    ).should_execute
    assert r.decide_execution("docker restart web", policy=policy, **scope).should_execute


def test_switch_off_blocks_even_reversible_action():
    """开关关（默认）：批准后仍不执行，note 写「该客户未开启真修」。"""
    decision = r.decide_execution(
        "systemctl restart order-api",
        policy=r.WritePolicy(enabled=False),
        allowed_units={"order-api"},
    )
    assert decision.should_execute is False
    assert "该客户未开启真修" in decision.note


def test_default_policy_is_disabled():
    """默认策略 = 不开真修（与表默认 enabled=0 一致）。"""
    assert r.WritePolicy.default().enabled is False
    assert r.decide_execution("systemctl restart order-api", policy=r.WritePolicy.default()).should_execute is False


# ------------------------------------------------------------- 不可逆 / 高风险


def test_irreversible_actions_are_plan_only():
    """不可逆动作：批准后仍拒执行，只输出方案与人工步骤。"""
    policy = r.WritePolicy(enabled=True)
    for command in (
        "docker system prune -af",
        "docker rm web",
        "truncate -s 0 /var/log/syslog",
        "mysql -e 'drop database prod'",
        "mysql -e 'drop table users'",
        "kill -9 1234",
        "sed -i 's/listen 80/listen 8080/' /etc/nginx/nginx.conf",
        "echo x > /etc/passwd",
    ):
        decision = r.decide_execution(command, policy=policy)
        assert decision.should_execute is False, command
        assert decision.reversibility == r.IRREVERSIBLE, command
        assert decision.plan_text, command  # 必须有人工步骤


def test_unknown_command_is_treated_as_irreversible():
    """白名单外的命令一律按不可逆处理（最保守）：不执行。"""
    decision = r.decide_execution("mv a b", policy=r.WritePolicy(enabled=True))
    assert decision.should_execute is False
    assert decision.reversibility == r.IRREVERSIBLE
    assert "非白名单命令" in decision.note


def test_irreversible_blocked_even_with_switch_on():
    """开关开也不许执行不可逆动作——代码层面拒绝任何执行路径。"""
    decision = r.decide_execution(
        "docker system prune -af", policy=r.WritePolicy(enabled=True, allowed_actions=None)
    )
    assert decision.should_execute is False


# ------------------------------------------------------------- 范围约束


def test_scope_rejects_unmanaged_unit():
    """unit 不在该租户纳管服务资产里 → 不执行。"""
    decision = r.decide_execution(
        "systemctl restart not-managed",
        policy=r.WritePolicy(enabled=True),
        allowed_units={"order-api"},
    )
    assert decision.should_execute is False
    assert "not-managed" in decision.note


def test_scope_without_asset_context_allows_unit():
    """没有资产上下文时放行 restart（server 已按租户隔离 + 审批卡是主闸门；资产校验待 t_a37aa9af）。"""
    decision = r.decide_execution(
        "systemctl restart order-api", policy=r.WritePolicy(enabled=True), allowed_units=None
    )
    assert decision.should_execute is True


def test_scope_rejects_dir_outside_var_log():
    """日志目录不在 /var/log 或资产登记目录里 → 不执行。"""
    decision = r.decide_execution(
        "find /home/alice -name '*.log.*' -mtime +7 -delete",
        policy=r.WritePolicy(enabled=True),
    )
    assert decision.should_execute is False
    assert "/home/alice" in decision.note


def test_scope_rejects_small_days():
    """days < 7 → 不执行（卡面要求 ≥ 7）。"""
    decision = r.decide_execution(
        "find /var/log -name '*.log.*' -mtime +3 -delete",
        policy=r.WritePolicy(enabled=True),
    )
    assert decision.should_execute is False
    assert "days" in decision.note


def test_scope_rejects_unregistered_container():
    """container 不在资产登记里 → 不执行。"""
    decision = r.decide_execution(
        "docker restart stranger",
        policy=r.WritePolicy(enabled=True),
        allowed_containers={"web"},
    )
    assert decision.should_execute is False


def test_allowed_actions_subset_blocks_unlisted_key():
    """allowed_actions 配置了子集时，不在子集里的白名单动作也不执行。"""
    decision = r.decide_execution(
        "systemctl restart order-api",
        policy=r.WritePolicy(enabled=True, allowed_actions=frozenset({"cleanup_old_logs"})),
        allowed_units={"order-api"},
    )
    assert decision.should_execute is False
    assert "未授权" in decision.note


# ------------------------------------------------------------- 审批卡文案


def test_approval_card_text_for_reversible_action():
    text = r.approval_card_text("systemctl restart order-api")
    assert "systemctl restart order-api" in text
    assert "风险" in text
    assert "回滚" in text
    assert "order-api" in text  # unit 渲染进文案


def test_approval_card_text_for_irreversible_action():
    text = r.approval_card_text("docker system prune -af")
    assert "不可逆" in text
    assert "不执行" in text
