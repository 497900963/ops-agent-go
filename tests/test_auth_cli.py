"""管理员建号 CLI 验收：`ops-agent create-user` 是唯一建号途径（没有注册接口、没有 OAuth）。

依据 docs/垂直Agent数据库-SQLite模式.md §表结构（users 注释「账号由管理员建，不做注册/OAuth」）。
"""

from __future__ import annotations

import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ops_agent import auth, db
from ops_agent.app import create_app

EXE = Path(sys.executable).parent / "ops-agent"
CLI = [str(EXE)] if EXE.exists() else [sys.executable, "-m", "ops_agent.cli"]


def _run(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run([*CLI, *args], capture_output=True, text=True, input=stdin, timeout=120)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    db_file = tmp_path / "ops-agent.db"
    monkeypatch.setenv("OPS_AGENT_DB", str(db_file))
    monkeypatch.setenv("OPS_AGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("OPS_AGENT_SECRET", raising=False)
    db.init_db(db_file)
    con = sqlite3.connect(db_file)
    try:
        con.execute("INSERT INTO tenants (id, name, created_at) VALUES (1, 'acme', '2026-10-23')")
        con.commit()
    finally:
        con.close()
    auth.reset_caches()
    yield db_file
    auth.reset_caches()


def _user(db_file: Path, username: str):
    con = sqlite3.connect(db_file)
    con.row_factory = sqlite3.Row
    try:
        return con.execute(
            "SELECT id, username, password_hash, tenant_id FROM users WHERE username = ?", (username,)
        ).fetchone()
    finally:
        con.close()


def test_create_user_writes_hash_and_can_login(env: Path):
    out = _run(
        "create-user",
        "--username",
        "carol",
        "--tenant-id",
        "1",
        "--db",
        str(env),
        "--password-stdin",
        stdin="carol-password\n",
    )
    assert out.returncode == 0, out.stderr
    assert "已建号" in out.stdout
    assert "carol-password" not in out.stdout

    row = _user(env, "carol")
    assert row is not None
    assert row["tenant_id"] == 1
    assert "carol-password" not in row["password_hash"]
    assert row["password_hash"].startswith("pbkdf2_sha256$")
    assert auth.verify_password("carol-password", row["password_hash"])

    # 建号后能真正登进去（同一个库）
    with TestClient(create_app()) as client:
        resp = client.post("/opsapi/auth/login", json={"username": "carol", "password": "carol-password"})
        assert resp.status_code == 200, resp.text
        assert resp.json()["user"] == {"id": row["id"], "username": "carol", "tenant_id": 1}
        assert client.get("/opsapi/auth/me").status_code == 200


def test_create_user_rejects_duplicate_username(env: Path):
    first = _run(
        "create-user", "--username", "dave", "--tenant-id", "1", "--db", str(env), "--password-stdin", stdin="pw-one\n"
    )
    assert first.returncode == 0, first.stderr
    second = _run(
        "create-user", "--username", "dave", "--tenant-id", "1", "--db", str(env), "--password-stdin", stdin="pw-two\n"
    )
    assert second.returncode == 2
    assert "建号失败" in second.stderr
    assert auth.verify_password("pw-one", _user(env, "dave")["password_hash"])


def test_create_user_rejects_unknown_tenant(env: Path):
    out = _run(
        "create-user", "--username", "erin", "--tenant-id", "99", "--db", str(env), "--password-stdin", stdin="pw\n"
    )
    assert out.returncode == 2
    assert "tenants" in out.stderr


def test_create_user_rejects_empty_password(env: Path):
    out = _run(
        "create-user", "--username", "frank", "--tenant-id", "1", "--db", str(env), "--password-stdin", stdin="\n"
    )
    assert out.returncode == 2
    assert _user(env, "frank") is None


def test_create_user_initialises_missing_database(tmp_path: Path):
    """库还没 init-db 也能建号（幂等建表后再写），不用先手工建库。"""
    target = tmp_path / "fresh" / "ops-agent.db"
    out = _run(
        "create-user", "--username", "gina", "--db", str(target), "--password-stdin", stdin="gina-pw\n"
    )
    assert out.returncode == 0, out.stderr
    assert _user(target, "gina") is not None


def test_cli_help_lists_create_user():
    out = _run("--help")
    assert out.returncode == 0, out.stderr
    assert "create-user" in out.stdout
