"""阈值触发排查验收（看板卡 t_b50caf96）。

覆盖卡面验收点：
1. CPU 95% 连续 3 次（假采集）→ 触发一次，``patrol_runs`` 有 ``kind=threshold`` 记录；
2. ``cooldown_seconds`` 内再次超限 → 不触发；
3. 阈值规则 ``server_id`` 为空 = 全部机器生效；指定机器只对该机生效；
4. ``metric`` 值域与 ``crosses`` / ``metric_sample_field`` 的判定口径。

这些用例走仓储层（``repo_con`` / ``repo_store`` 夹具），不碰采集器本身——采集语义
（间隔 / 锁 / 快照格式）不是本卡要改的。``evaluate_thresholds`` 触发时会起后台线程跑
``diagnose.start_investigation``，测试里把 ``_spawn_investigation`` 换掉，只断言
「任务 + patrol_run 落库」这个触发结果。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from ops_agent import patrol, store


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _now() -> datetime:
    return datetime.now(timezone.utc)


@pytest.fixture()
def patrol_backend_env(request, test_backend, monkeypatch):
    """让 ``store.get_store()`` 解析到与 ``repo_store`` 相同的后端。

    ``repo_store`` 夹具已经按 ``--backend`` 选好后端，但 ``store.get_store()``（无参）
    只认环境变量。Postgres 下不设 ``OPS_AGENT_DB_URL`` 会默认回落成 SQLite，于是
    ``patrol`` 内部那套仓储实现（要 ``INSERT ... RETURNING`` 拿 id）会跑错后端。
    这里把环境变量钉到 Postgres 测试库，SQLite 默认即可，不动。
    """
    if test_backend == "postgres":
        pg_env = request.getfixturevalue("pg_env")
        monkeypatch.setenv("OPS_AGENT_DB_URL", pg_env.app_url)
        monkeypatch.setenv("OPS_AGENT_DB_ADMIN_URL", pg_env.install_url)
    yield


@pytest.fixture()
def no_spawn(monkeypatch):
    """阈值触发的后台排查线程换成空操作：只验证「任务 + patrol_run 落库」。"""
    monkeypatch.setattr(patrol, "_spawn_investigation", lambda **kwargs: None)


def _seed_rule(
    con: store.StoreConnection,
    *,
    tenant_id: int = 1,
    server_id: int | None = None,
    metric: str = "cpu",
    operator: str = ">",
    value: float = 90,
    duration_seconds: int = 60,
    cooldown_seconds: int = 300,
    enabled: bool = True,
) -> int:
    rule_id = store.get_store().patrol_thresholds.create(
        con,
        tenant_id=tenant_id,
        server_id=server_id,
        metric=metric,
        operator=operator,
        value=value,
        duration_seconds=duration_seconds,
        cooldown_seconds=cooldown_seconds,
        enabled=enabled,
        created_at=_iso(_now()),
    )
    con.commit()
    return rule_id


def _snapshot(*pairs: tuple[int, float]) -> dict[str, Any]:
    """构造一个采集快照：``(server_id, cpu_percent)`` 对 → ``samples`` 按 str(id) 建索引。"""
    samples = {
        str(sid): {"ok": True, "cpu_percent": value, "memory_percent": 0.0, "disk_percent": 0.0}
        for sid, value in pairs
    }
    return {"samples": samples}


def _threshold_runs(con: store.StoreConnection, *, tenant_id: int = 1) -> list[dict[str, Any]]:
    rows = con.execute(
        "SELECT * FROM patrol_runs WHERE tenant_id = ? AND kind = 'threshold' ORDER BY id",
        (int(tenant_id),),
    ).fetchall()
    return [dict(r) for r in rows]


def _task_count(con: store.StoreConnection, *, tenant_id: int = 1) -> int:
    return int(
        con.execute("SELECT COUNT(*) FROM tasks WHERE tenant_id = ?", (int(tenant_id),)).fetchone()[0]
    )


# ---------------------------------------------------------------- 1. 连续三次触发一次


def test_cpu_three_consecutive_crossings_triggers_once(
    patrol_backend_env, no_spawn, repo_con
):
    """CPU 95% 连续 3 次（每次 30s）达到 duration_seconds=60 → 恰好触发一次。"""
    con = repo_con
    _seed_rule(con, metric="cpu", operator=">", value=90, duration_seconds=60, cooldown_seconds=300)

    base = datetime(2026, 10, 29, 8, 0, 0, tzinfo=timezone.utc)
    # 30s 采集周期 → 断连容差 1.5× = 45s（与生产口径一致，只是把 300s 周期压缩到 30s 便于用例）
    gap = 45.0
    # 第 1、2 次：连击起点在 base，时长 0 / 30s，未到 60s → 只记采集异常，不触发
    first = patrol.evaluate_thresholds(_snapshot((1, 95.0)), now=base, gap_tolerance=gap, con=con)
    assert first["triggered"] == 0 and first["crossed"] == 1
    second = patrol.evaluate_thresholds(
        _snapshot((1, 95.0)), now=base + timedelta(seconds=30), gap_tolerance=gap, con=con
    )
    assert second["triggered"] == 0 and second["crossed"] == 1
    # 第 3 次：从 base 起已连续 60s → 触发一次
    third = patrol.evaluate_thresholds(
        _snapshot((1, 95.0)), now=base + timedelta(seconds=60), gap_tolerance=gap, con=con
    )
    assert third["triggered"] == 1

    runs = _threshold_runs(con)
    assert len(runs) == 1
    assert runs[0]["kind"] == "threshold"
    assert runs[0]["metric"] == "cpu"
    assert runs[0]["value"] == pytest.approx(95.0)
    assert runs[0]["status"] == patrol.RUN_TRIGGERED
    assert runs[0]["task_id"] is not None
    # 触发的同时建了一条任务（source=threshold 语义：标题/描述带指标与当前值）
    assert _task_count(con) == 1


def test_cpu_dips_below_threshold_breaks_streak(patrol_backend_env, no_spawn, repo_con):
    """中间一次没越限 → 连击断掉，时长从新一次越限重新起算，不触发。

    30s 采集周期 + 断连容差 45s：base+30 越限后隔了 60s（base+90）才再越限，
    超过容差 → 连击重开，之前的 90s「连续」作废。
    """
    con = repo_con
    _seed_rule(con, metric="cpu", operator=">", value=90, duration_seconds=60, cooldown_seconds=300)

    base = datetime(2026, 10, 29, 8, 0, 0, tzinfo=timezone.utc)
    gap = 45.0
    patrol.evaluate_thresholds(_snapshot((1, 95.0)), now=base, gap_tolerance=gap, con=con)
    patrol.evaluate_thresholds(_snapshot((1, 95.0)), now=base + timedelta(seconds=30), gap_tolerance=gap, con=con)
    # 第 3 次 CPU 降到 50：没跨过阈值（这条不算，也不记越限事件）
    result = patrol.evaluate_thresholds(
        _snapshot((1, 50.0)), now=base + timedelta(seconds=60), gap_tolerance=gap, con=con
    )
    assert result["crossed"] == 0 and result["triggered"] == 0
    # 重新越限：距上一条越限（base+30）已 60s > 45s 容差 → 连击重开，时长 0s，不触发
    result = patrol.evaluate_thresholds(
        _snapshot((1, 95.0)), now=base + timedelta(seconds=90), gap_tolerance=gap, con=con
    )
    assert result["triggered"] == 0
    # 再连续 60s（到 base+150）才触发
    result = patrol.evaluate_thresholds(
        _snapshot((1, 95.0)), now=base + timedelta(seconds=120), gap_tolerance=gap, con=con
    )
    assert result["triggered"] == 0
    result = patrol.evaluate_thresholds(
        _snapshot((1, 95.0)), now=base + timedelta(seconds=150), gap_tolerance=gap, con=con
    )
    assert result["triggered"] == 1


# ---------------------------------------------------------------- 2. cooldown 内不重复


def test_cooldown_blocks_repeat(patrol_backend_env, no_spawn, repo_con):
    """触发一次后，cooldown_seconds 内再次连续越限 → 不触发（同一规则）。"""
    con = repo_con
    rule_id = _seed_rule(
        con, metric="cpu", operator=">", value=90, duration_seconds=60, cooldown_seconds=300
    )

    base = datetime(2026, 10, 29, 8, 0, 0, tzinfo=timezone.utc)
    gap = 45.0
    patrol.evaluate_thresholds(_snapshot((1, 95.0)), now=base, gap_tolerance=gap, con=con)
    patrol.evaluate_thresholds(_snapshot((1, 95.0)), now=base + timedelta(seconds=30), gap_tolerance=gap, con=con)
    triggered = patrol.evaluate_thresholds(
        _snapshot((1, 95.0)), now=base + timedelta(seconds=60), gap_tolerance=gap, con=con
    )
    assert triggered["triggered"] == 1
    runs = _threshold_runs(con)
    assert len(runs) == 1
    run_id = int(runs[0]["id"])
    # 把 run 收成 done：清掉「已有活跃触发」这个去重条件，单独验证 cooldown 挡不挡
    store.get_store().patrol_runs.finish(
        con, run_id=run_id, status=patrol.RUN_DONE, finished_at=_iso(base + timedelta(seconds=65))
    )
    con.commit()

    # cooldown 内（触发后 90s < 300s）：不再触发
    within = patrol.evaluate_thresholds(
        _snapshot((1, 95.0)), now=base + timedelta(seconds=90), gap_tolerance=gap, con=con
    )
    assert within["triggered"] == 0
    assert len(_threshold_runs(con)) == 1


def test_cooldown_expires_allows_retrigger(patrol_backend_env, no_spawn, repo_con):
    """cooldown 期满后再连续越限 → 可再次触发（同机同指标可再有新 run）。"""
    con = repo_con
    _seed_rule(con, metric="cpu", operator=">", value=90, duration_seconds=60, cooldown_seconds=300)

    base = datetime(2026, 10, 29, 8, 0, 0, tzinfo=timezone.utc)
    gap = 45.0
    patrol.evaluate_thresholds(_snapshot((1, 95.0)), now=base, gap_tolerance=gap, con=con)
    patrol.evaluate_thresholds(_snapshot((1, 95.0)), now=base + timedelta(seconds=30), gap_tolerance=gap, con=con)
    first = patrol.evaluate_thresholds(
        _snapshot((1, 95.0)), now=base + timedelta(seconds=60), gap_tolerance=gap, con=con
    )
    assert first["triggered"] == 1
    run_id = int(_threshold_runs(con)[0]["id"])
    store.get_store().patrol_runs.finish(
        con, run_id=run_id, status=patrol.RUN_DONE, finished_at=_iso(base + timedelta(seconds=65))
    )
    con.commit()

    # 越过 cooldown（>300s）后重新连击 60s：再次触发
    # later 距上次越限（base+60）340s > 45s 容差 → 连击重开，重新从 later 起算 60s
    later = base + timedelta(seconds=400)
    patrol.evaluate_thresholds(_snapshot((1, 95.0)), now=later, gap_tolerance=gap, con=con)
    patrol.evaluate_thresholds(_snapshot((1, 95.0)), now=later + timedelta(seconds=30), gap_tolerance=gap, con=con)
    second = patrol.evaluate_thresholds(
        _snapshot((1, 95.0)), now=later + timedelta(seconds=60), gap_tolerance=gap, con=con
    )
    assert second["triggered"] == 1
    assert len(_threshold_runs(con)) == 2


# ---------------------------------------------------------------- 3. server_id 作用域


def test_rule_server_id_null_applies_to_all_machines(patrol_backend_env, no_spawn, repo_con):
    """``server_id`` 为空 = 规则对本租户全部机器生效：两台都越限 → 各触发一次。"""
    con = repo_con
    _seed_rule(con, server_id=None, metric="cpu", operator=">", value=90, duration_seconds=0)
    # duration=0：首次越限即触发，快速验证「规则展开到多台」
    base = datetime(2026, 10, 29, 8, 0, 0, tzinfo=timezone.utc)
    result = patrol.evaluate_thresholds(_snapshot((1, 95.0), (2, 96.0)), now=base, con=con)
    assert result["triggered"] == 2
    runs = _threshold_runs(con)
    assert {int(r["server_id"]) for r in runs} == {1, 2}


def test_rule_server_id_specific_only_that_machine(patrol_backend_env, no_spawn, repo_con):
    """``server_id`` 指定 = 只对该机器生效：另一台同指标越限不受该规则影响。"""
    con = repo_con
    _seed_rule(con, server_id=1, metric="cpu", operator=">", value=90, duration_seconds=0)
    base = datetime(2026, 10, 29, 8, 0, 0, tzinfo=timezone.utc)
    result = patrol.evaluate_thresholds(_snapshot((1, 95.0), (2, 96.0)), now=base, con=con)
    assert result["triggered"] == 1
    runs = _threshold_runs(con)
    assert [int(r["server_id"]) for r in runs] == [1]


def test_disabled_rule_does_not_trigger(patrol_backend_env, no_spawn, repo_con):
    """``enabled=0`` 的规则不参与比对（``list_all_active_cross_tenant`` 只取启用中）。"""
    con = repo_con
    _seed_rule(
        con, server_id=None, metric="cpu", operator=">", value=90,
        duration_seconds=0, enabled=False,
    )
    base = datetime(2026, 10, 29, 8, 0, 0, tzinfo=timezone.utc)
    result = patrol.evaluate_thresholds(_snapshot((1, 95.0)), now=base, con=con)
    assert result["triggered"] == 0
    assert _threshold_runs(con) == []


# ---------------------------------------------------------------- 4. 判定口径


def test_crosses_operator_semantics():
    """``crosses`` 只认 ``>`` / ``>=``；其它 operator 一律按不跨过。"""
    assert patrol.crosses(95, ">", 90) is True
    assert patrol.crosses(90, ">", 90) is False
    assert patrol.crosses(90, ">=", 90) is True
    assert patrol.crosses(95, ">=", 90) is True
    assert patrol.crosses(95, "<", 90) is False  # 不支持的 operator → 不跨过
    assert patrol.crosses(95, "=", 90) is False


def test_metric_sample_field_mapping():
    """快照字段映射：cpu / mem / disk 有对应字段，``load`` 无快照字段（不误报）。"""
    assert patrol.metric_sample_field("cpu") == "cpu_percent"
    assert patrol.metric_sample_field("mem") == "memory_percent"
    assert patrol.metric_sample_field("disk") == "disk_percent"
    assert patrol.metric_sample_field("load") is None


def test_load_metric_never_triggers(patrol_backend_env, no_spawn, repo_con):
    """``load`` 指标快照里没有对应字段 → 规则跳过，不触发（不误报）。"""
    con = repo_con
    _seed_rule(con, server_id=None, metric="load", operator=">", value=1, duration_seconds=0)
    base = datetime(2026, 10, 29, 8, 0, 0, tzinfo=timezone.utc)
    result = patrol.evaluate_thresholds(_snapshot((1, 95.0)), now=base, con=con)
    assert result["triggered"] == 0 and result["crossed"] == 0
    assert _threshold_runs(con) == []
