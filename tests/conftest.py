"""测试夹具：每个用例一个独立的 SQLite 文件（含 tenants 父表，供外键使用）。"""

from __future__ import annotations

import sqlite3

import pytest

from ops_agent import audit

# docs/垂直Agent数据库-SQLite模式.md §表结构 —— tenants 定义（audit_logs.tenant_id 的外键父表）
TENANTS_DDL = "CREATE TABLE IF NOT EXISTS tenants(id INTEGER PRIMARY KEY, name TEXT, created_at TEXT)"


@pytest.fixture(autouse=True)
def _pin_server_mode(monkeypatch):
    """既有用例跑在 server 模式上（卡 t_c57b1a0a 引入 OPS_AGENT_MODE 后必须显式固定）。

    ``OPS_AGENT_MODE`` 的默认值是 ``single``（单机版：不注册用户/角色路由、登录即
    admin、模型配置作用域固定 tenant_id=0）。既有用例覆盖的恰恰是另一条产品线的
    语义——多用户 + 角色（member 403）+ ``/opsapi/users*`` 路由 + 每租户作用域，
    让它们落在默认 mode 上会全军覆没（61 个用例），而不是「顺手兼容」。

    这里给整个用例集固定 ``server``，等于声明「这套用例是服务器版的验收」。
    单机版的开关骨架（路由 404、登录即 admin、全局作用域、非法值报错）由
    ``tests/test_mode_switch.py`` 单独覆盖——那边的 fixture 会覆盖这个默认值。
    """
    monkeypatch.setenv("OPS_AGENT_MODE", "server")


@pytest.fixture()
def db_path(tmp_path):
    return str(tmp_path / "ops-agent.db")


@pytest.fixture()
def conn(db_path):
    c = audit.connect(db_path)
    c.execute(TENANTS_DDL)
    c.executemany(
        "INSERT INTO tenants (id, name) VALUES (?, ?)",
        [(1, "tenant-a"), (2, "tenant-b")],
    )
    audit.ensure_schema(c)
    try:
        yield c
    finally:
        c.close()


@pytest.fixture()
def sqlite3_module():
    return sqlite3
