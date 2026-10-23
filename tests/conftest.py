"""测试夹具：每个用例一个独立的 SQLite 文件（含 tenants 父表，供外键使用）。"""

from __future__ import annotations

import sqlite3

import pytest

from ops_agent import audit

# docs/垂直Agent数据库-SQLite模式.md §表结构 —— tenants 定义（audit_logs.tenant_id 的外键父表）
TENANTS_DDL = "CREATE TABLE IF NOT EXISTS tenants(id INTEGER PRIMARY KEY, name TEXT, created_at TEXT)"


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
