"""远程升级与版本可见验收（卡 t_1d997a58：服务器版由我们自己运维）。

覆盖卡面的四条验收：
1. ``GET /opsapi/version`` 的字段与「不需要登录」；
2. 升级主路径（两个测试 wheel 模拟一次真实升级：备份 → 装包 → init-db → 重启）；
3. 失败回滚（装包失败 / 迁移失败 / 没有上一版）；
4. 备份产物真的存在且可用，升级前后留审计。

哪些是真的、哪些被替换掉了
---------------------------
**走真实现**：SQLite 在线备份（含 ``scripts/backup-db.sh`` 与内置 API 两条路）、
wheel 制品与版本解析、升级缓存、``init-db`` 子进程迁移、审计写入。

**唯一被替换的**：``pip install`` 与「重启服务」——它们会真的改线上环境、重装依赖、
重启进程，不能进测试。用假实现替掉后，仍然验证的是完整的编排逻辑：调用顺序、
失败分支、回滚顺序、退出码、审计内容。
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ops_agent import __version__, cli, db
from ops_agent.app import create_app
from ops_agent.api import version as version_api

EXE = Path(sys.executable).parent / "ops-agent"
CLI = [str(EXE)] if EXE.exists() else [sys.executable, "-m", "ops_agent.cli"]


# ------------------------------------------------------------------ 工具


def make_wheel(directory: Path, version: str, name: str = "ops-agent") -> Path:
    """做一个最小但合法的 wheel（dist-info + METADATA 就够 pip 认）。

    不打包 ops_agent 代码：升级测试里真正的 pip 调用被替换掉了，这里只要 wheel 的
    **元信息**与**制品形态**是真的——版本解析、升级缓存、回滚全部依赖它们。
    """
    wheel = directory / f"{name}-{version}-py3-none-any.whl"
    dist_info = f"{name.replace('-', '_')}-{version}.dist-info"
    with zipfile.ZipFile(wheel, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{dist_info}/METADATA", f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n")
        zf.writestr(
            f"{dist_info}/WHEEL",
            "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        zf.writestr(f"{dist_info}/RECORD", "")
    return wheel


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """独立的库 / 数据目录 / 备份目录；绝不碰真实环境。"""
    db_file = tmp_path / "ops-agent.db"
    monkeypatch.setenv("OPS_AGENT_DB", str(db_file))
    monkeypatch.setenv("OPS_AGENT_DATA_DIR", str(tmp_path / "data"))
    for key in ("OPS_AGENT_DB_URL", "OPS_AGENT_BACKUP_DIR", "OPS_AGENT_BACKUP_SCRIPT",
                "OPS_AGENT_SERVICE", "OPS_AGENT_PYTHON"):
        monkeypatch.delenv(key, raising=False)

    db.init_db(db_file)
    # 放两条业务数据：用来证明备份真的把数据带出来了
    con = sqlite3.connect(db_file)
    con.execute("INSERT INTO tenants (id, name, created_at) VALUES (1, 'acme', '2026-10-23')")
    con.execute(
        "INSERT INTO servers (id, tenant_id, name, host) VALUES (7, 1, 'prod-web-01', '10.0.1.11')"
    )
    con.commit()
    con.close()
    return {"db": db_file, "data": tmp_path / "data", "tmp": tmp_path}


def upgrade_rows(db_file: Path) -> list[dict]:
    """读升级留下的审计记录（系统级记录 tenant_id 为 NULL，直接查库拿全量）。"""
    con = sqlite3.connect(db_file)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            "SELECT command, tenant_id, result FROM audit_logs WHERE command = ?",
            (cli.UPGRADE_AUDIT_COMMAND,),
        ).fetchall()
    finally:
        con.close()
    return [dict(row) for row in rows]


def backups_of(env: dict) -> list[Path]:
    backup_dir = env["data"] / "backups"
    return sorted(backup_dir.glob("ops-agent-*.db"), key=lambda p: p.stat().st_mtime) if backup_dir.is_dir() else []


# ------------------------------------------------------ 1. 版本探针（免登录）


def test_version_endpoint_returns_the_five_fields_without_login(env):
    client = TestClient(create_app())
    response = client.get("/opsapi/version")  # 不带 session cookie

    assert response.status_code == 200, response.text
    payload = response.json()
    assert set(payload) == set(version_api.FIELDS) == {
        "version", "git_sha", "build_time", "mode", "db_backend",
    }
    assert payload["version"] == __version__
    assert payload["mode"] == "server"  # conftest 固定 server 模式
    assert payload["db_backend"] == "sqlite"
    assert isinstance(payload["git_sha"], str) and payload["git_sha"]


def test_version_endpoint_needs_no_login_but_the_rest_do(env):
    """免登录的只有探针本身：其余 /opsapi/* 没登录仍是 401。"""
    client = TestClient(create_app())
    assert client.get("/opsapi/version").status_code == 200
    assert client.get("/opsapi/audit-logs").status_code == 401
    assert client.get("/opsapi/overview").status_code == 401


def test_version_endpoint_survives_a_missing_database(tmp_path, monkeypatch):
    """探针的用途就是「机器出问题前先看一眼」，所以库不存在也必须 200。"""
    monkeypatch.setenv("OPS_AGENT_DB", str(tmp_path / "does-not-exist.db"))
    client = TestClient(create_app())

    response = client.get("/opsapi/version")
    assert response.status_code == 200, response.text
    assert response.json()["db_backend"] == "sqlite"


def test_version_endpoint_leaks_no_environment_detail(env):
    """探针只回 5 个字段：不回库路径 / 主机 / 端口 / 用户这类机器配置。"""
    payload = TestClient(create_app()).get("/opsapi/version").json()

    forbidden = {"db", "db_path", "db_url", "host", "port", "service", "user", "pid", "python", "path"}
    assert not (forbidden & set(payload))
    # 任何路径都带 "/"，这里一个都不该出现
    assert all("/" not in str(value) for value in payload.values())


def test_build_info_reads_the_build_time_file(tmp_path):
    """构建时写进去的信息优先于现场 git 查询（装到客户机器后没有 git 仓库）。"""
    (tmp_path / "version.json").write_text(
        json.dumps({"version": "9.9.9", "git_sha": "deadbee", "build_time": "2026-10-26T00:00:00+00:00"}),
        encoding="utf-8",
    )

    info = version_api.build_info(str(tmp_path))
    assert info["git_sha"] == "deadbee"
    assert info["build_time"] == "2026-10-26T00:00:00+00:00"


def test_build_info_degrades_gracefully_without_any_source(tmp_path):
    """构建信息读不到时给 unknown，绝不抛错（探针不能因为元信息缺失而 500）。"""
    info = version_api.build_info(str(tmp_path))  # 空目录，不是 git 仓库
    assert info["git_sha"] == "unknown"
    assert info["build_time"] is None
    assert info["version"] == __version__


def test_build_info_ignores_a_corrupt_build_file(tmp_path):
    (tmp_path / "version.json").write_text("{not json", encoding="utf-8")
    info = version_api.build_info(str(tmp_path))
    assert info["version"] == __version__


def test_update_check_source_is_off_by_default(monkeypatch):
    """「有新版本」的检查源默认关闭：内网机器不该自己出网。"""
    monkeypatch.delenv(version_api.CHECK_UPDATE_ENV, raising=False)
    assert version_api.update_check_source() is None
    monkeypatch.setenv(version_api.CHECK_UPDATE_ENV, "   ")
    assert version_api.update_check_source() is None
    monkeypatch.setenv(version_api.CHECK_UPDATE_ENV, "http://mirror.internal/ops-agent/version.json")
    assert version_api.update_check_source() == "http://mirror.internal/ops-agent/version.json"


def test_version_endpoint_has_no_write_route():
    """探针只有读：没有 POST/PUT/PATCH/DELETE，也不该有任何别的操作。"""
    spec = TestClient(create_app()).get("/opsapi/openapi.json").json()
    assert spec["paths"]["/opsapi/version"]["get"]["summary"].startswith("版本探针")
    assert [m for m in spec["paths"]["/opsapi/version"] if m != "get"] == []


# -------------------------------------------------------------- 2. wheel 处理


def test_wheel_metadata_reads_name_and_version(tmp_path):
    wheel = make_wheel(tmp_path, "0.1.1")
    assert cli.wheel_metadata(wheel) == {"name": "ops-agent", "version": "0.1.1"}
    assert cli.wheel_version(wheel) == "0.1.1"


def test_resolve_wheel_copies_into_the_cache(tmp_path):
    src = make_wheel(tmp_path, "0.1.2")
    cache = tmp_path / "wheels"

    resolved = cli.resolve_wheel(str(src), cache)

    assert resolved == cache / src.name
    assert resolved.is_file()
    assert cli.wheel_version(resolved) == "0.1.2"


def test_resolve_wheel_rejects_a_missing_or_wrong_file(tmp_path):
    cache = tmp_path / "wheels"
    for bad in (str(tmp_path / "nope.whl"), str(tmp_path / "README.md")):
        (tmp_path / "README.md").write_text("readme", encoding="utf-8")
        with pytest.raises(cli.UpgradeError):
            cli.resolve_wheel(bad, cache)


def test_resolve_wheel_rejects_a_non_wheel_url(tmp_path):
    with pytest.raises(cli.UpgradeError):
        cli.resolve_wheel("https://mirror.example/ops-agent.tar.gz", tmp_path / "wheels")


def test_resolve_wheel_rejects_a_truncated_artifact(tmp_path):
    (tmp_path / "broken.whl").write_bytes(b"not a zip")
    with pytest.raises(cli.UpgradeError):
        cli.resolve_wheel(str(tmp_path / "broken.whl"), tmp_path / "wheels")


def test_pip_install_command_defaults_to_no_deps(tmp_path):
    wheel = tmp_path / "ops_agent-0.1.1-py3-none-any.whl"

    cmd = cli.pip_install_command("/opt/ops-agent/venv/bin/python", wheel)
    assert cmd[0:4] == ["/opt/ops-agent/venv/bin/python", "-m", "pip", "install"]
    assert "--force-reinstall" in cmd and "--no-cache-dir" in cmd
    assert "--no-deps" in cmd          # 默认不动依赖：内网不出网、不重装 torch
    assert cmd[-1] == str(wheel)

    assert "--no-deps" not in cli.pip_install_command("/p", wheel, with_deps=True)


# -------------------------------------------------------------- 3. 升级主路径


def test_upgrade_success_backs_up_installs_migrates_restarts_and_audits(env, capsys):
    old, new = make_wheel(env["tmp"], "0.1.0"), make_wheel(env["tmp"], "0.1.1")
    installed, migrated, restarted = [], [], []

    def fake_install(python, wheel, with_deps):
        installed.append((python, str(wheel), with_deps))

    def fake_migrate(python, db_file):
        migrated.append((python, str(db_file)))

    def fake_restart(service):
        restarted.append(service)

    code = cli.run_upgrade(
        wheel=str(new),
        db=str(env["db"]),
        service="ops-agent-test",
        install=fake_install,
        migrate=fake_migrate,
        restart_service_fn=fake_restart,
    )

    assert code == 0
    # 顺序：只装一次新包、迁一次、重启一次；只 reinstall 本身（--no-deps）
    assert len(installed) == 1 and Path(installed[0][1]).name == new.name
    assert installed[0][2] is False
    assert migrated == [(sys.executable, str(env["db"].resolve()))]
    assert restarted == ["ops-agent-test"]

    # 备份产物：存在，且把业务数据完整带出来了（不是一份空库）
    backups = backups_of(env)
    assert backups, "升级没有产生备份产物"
    con = sqlite3.connect(str(backups[-1]))
    assert con.execute("SELECT host FROM servers WHERE id = 7").fetchall() == [("10.0.1.11",)]
    con.close()

    # 审计：一条 system.upgrade，from / to / result / backup 齐全
    rows = upgrade_rows(env["db"])
    assert len(rows) == 1
    assert rows[0]["command"] == "system.upgrade"
    detail = json.loads(rows[0]["result"])
    assert detail["from_version"] == cli.current_version()
    assert detail["to_version"] == "0.1.1"
    assert detail["result"] == "success"
    assert detail["backup"] == str(backups[-1])
    assert {"started_at", "finished_at"} <= set(detail)

    # 升级缓存：留下这次装的 wheel，供下次升级回滚
    state = json.loads(cli.upgrade_state_path().read_text(encoding="utf-8"))
    assert state["version"] == "0.1.1"
    assert Path(state["wheel"]).name == new.name
    assert Path(state["wheel"]).is_file()

    # 备份路径必须打出来（回滚时的救命信息）
    assert str(backups[-1]) in capsys.readouterr().out


def test_upgrade_backup_uses_the_script_when_available(env, monkeypatch):
    """卡面要求：SQLite 走 scripts/backup-db.sh——脚本在时确实调它，参数是库 + 备份目录。"""
    log = env["tmp"] / "script.log"
    script = env["tmp"] / "backup-db.sh"
    script.write_text(
        "#!/usr/bin/env bash\n"
        f"echo \"$1 $2\" >> {log}\n"
        'cp "$1" "$2/ops-agent-script.db"\n',
        encoding="utf-8",
    )
    script.chmod(0o755)
    monkeypatch.setattr(cli, "find_backup_script", lambda: script)

    out = cli.backup_database(env["db"], env["data"] / "bk")

    assert out == env["data"] / "bk" / "ops-agent-script.db"
    assert out.is_file() and out.stat().st_size > 0
    args = log.read_text(encoding="utf-8").split()
    assert args == [str(env["db"]), str(env["data"] / "bk")]
    con = sqlite3.connect(out)
    assert con.execute("SELECT host FROM servers WHERE id = 7").fetchall() == [("10.0.1.11",)]
    con.close()


def test_upgrade_backup_falls_back_to_inline_when_no_script(env, monkeypatch):
    """wheel 里不带 scripts/，线上常常找不到脚本：退回内置在线备份 API（同一套实现）。"""
    monkeypatch.setattr(cli, "find_backup_script", lambda: None)

    out = cli.backup_database(env["db"], env["data"] / "bk2")

    assert out.is_file() and out.stat().st_size > 0
    assert out.suffix == ".db" and out.stat().st_mode & 0o777 == 0o600  # 备份里有密码哈希
    con = sqlite3.connect(out)
    assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert con.execute("SELECT host FROM servers WHERE id = 7").fetchall() == [("10.0.1.11",)]
    con.close()


def test_upgrade_runs_the_installed_interpreters_init_db(tmp_path):
    """第 3 步必须用**刚装上的**解释器跑 init-db——这里用真子进程验证命令是通的。"""
    target = tmp_path / "fresh.db"
    assert not target.exists()

    cli.migrate_database(sys.executable, target)

    con = sqlite3.connect(target)
    tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    con.close()
    assert {"tenants", "users", "servers", "audit_logs"} <= tables


def test_upgrade_rolls_back_when_install_fails(env, capsys):
    old, new = make_wheel(env["tmp"], "0.1.0"), make_wheel(env["tmp"], "0.1.1")
    installed, migrated = [], []

    def fake_install(python, wheel, with_deps):
        installed.append(Path(wheel).name)
        if Path(wheel).name == new.name:
            raise cli.UpgradeError("boom: 依赖冲突")

    def fake_migrate(python, db_file):
        migrated.append(db_file)

    code = cli.run_upgrade(
        wheel=str(new),
        db=str(env["db"]),
        previous_wheel=str(old),
        install=fake_install,
        migrate=fake_migrate,
        restart_service_fn=lambda service: None,
    )

    assert code == 1
    assert installed == [new.name, old.name]     # 先装新的，失败后装回旧的
    assert migrated == []                        # 安装失败就不该跑迁移
    rows = upgrade_rows(env["db"])
    assert len(rows) == 1
    detail = json.loads(rows[0]["result"])
    assert detail["result"] == "rolled_back"
    assert detail["to_version"] == "0.1.1"
    assert detail["backup"]
    assert "回滚" in capsys.readouterr().out
    # 数据没被动过（迁移没跑，装包失败也没碰库）
    con = sqlite3.connect(env["db"])
    assert con.execute("SELECT host FROM servers WHERE id = 7").fetchall() == [("10.0.1.11",)]
    con.close()


def test_upgrade_rolls_back_when_migration_fails(env):
    old, new = make_wheel(env["tmp"], "0.1.0"), make_wheel(env["tmp"], "0.1.1")
    installed, migrated = [], []

    def fake_install(python, wheel, with_deps):
        installed.append(Path(wheel).name)

    def fake_migrate(python, db_file):
        migrated.append(db_file)
        raise cli.UpgradeError("init-db 迁移失败：no such table")

    code = cli.run_upgrade(
        wheel=str(new),
        db=str(env["db"]),
        previous_wheel=str(old),
        install=fake_install,
        migrate=fake_migrate,
        restart_service_fn=lambda service: None,
    )

    assert code == 1
    assert installed == [new.name, old.name]
    assert len(migrated) == 1                    # 迁移只试了一次，不重试
    detail = json.loads(upgrade_rows(env["db"])[0]["result"])
    assert detail["result"] == "rolled_back"
    assert "init-db 迁移失败" in detail["error"]


def test_upgrade_without_a_previous_wheel_reports_failed(env, capsys):
    new = make_wheel(env["tmp"], "0.1.1")

    code = cli.run_upgrade(
        wheel=str(new),
        db=str(env["db"]),
        install=lambda python, wheel, with_deps: (_ for _ in ()).throw(cli.UpgradeError("装不上")),
        migrate=lambda python, db_file: None,
        restart_service_fn=lambda service: None,
    )

    assert code == 1
    detail = json.loads(upgrade_rows(env["db"])[0]["result"])
    assert detail["result"] == "failed"
    captured = capsys.readouterr()
    assert "无法回滚" in captured.err
    assert "备份" in captured.out


def test_upgrade_aborts_before_any_change_when_backup_fails(env):
    new = make_wheel(env["tmp"], "0.1.1")
    installed = []

    code = cli.run_upgrade(
        wheel=str(new),
        db=str(env["tmp"] / "no-such-db.db"),     # 备份必然失败
        install=lambda python, wheel, with_deps: installed.append(wheel),
        migrate=lambda python, db_file: None,
        restart_service_fn=lambda service: None,
    )

    assert code == 2                              # 没动过环境
    assert installed == []
    assert upgrade_rows(env["db"]) == []          # 没做成功也没做失败，不写审计
    assert cli.upgrade_state_path().exists() is False


def test_upgrade_rejects_a_wheel_that_is_not_ops_agent(env):
    other = make_wheel(env["tmp"], "1.2.3", name="other-package")
    installed = []

    code = cli.run_upgrade(
        wheel=str(other),
        db=str(env["db"]),
        install=lambda python, wheel, with_deps: installed.append(wheel),
        migrate=lambda python, db_file: None,
        restart_service_fn=lambda service: None,
    )

    assert code == 2
    assert installed == []                        # 拒绝在备份之前
    assert cli.upgrade_state_path().exists() is False


def test_upgrade_in_a_container_only_prints_the_compose_hint(env, monkeypatch, capsys):
    """卡面要求：Docker 里只提示 docker compose up -d，不自己重启容器。"""
    monkeypatch.setattr(cli, "in_container", lambda: True)
    restarted = []
    new = make_wheel(env["tmp"], "0.1.1")

    code = cli.run_upgrade(
        wheel=str(new),
        db=str(env["db"]),
        install=lambda python, wheel, with_deps: None,
        migrate=lambda python, db_file: None,
        restart_service_fn=lambda service: restarted.append(service),
    )

    assert code == 0
    assert restarted == []
    assert "docker compose up -d" in capsys.readouterr().out


def test_upgrade_no_restart_flag_skips_the_restart(env, capsys):
    restarted = []
    new = make_wheel(env["tmp"], "0.1.1")

    code = cli.run_upgrade(
        wheel=str(new),
        db=str(env["db"]),
        restart=False,
        install=lambda python, wheel, with_deps: None,
        migrate=lambda python, db_file: None,
        restart_service_fn=lambda service: restarted.append(service),
    )

    assert code == 0
    assert restarted == []
    assert "--no-restart" in capsys.readouterr().out


def test_upgrade_restarts_after_a_successful_rollback(env, monkeypatch):
    """回滚后必须再重启一次，让服务真正跑回旧代码。"""
    monkeypatch.setattr(cli, "in_container", lambda: False)
    old, new = make_wheel(env["tmp"], "0.1.0"), make_wheel(env["tmp"], "0.1.1")
    restarted = []

    def fake_restart(service):
        restarted.append(service)
        raise cli.UpgradeError("systemctl restart ops-agent 失败：new code is broken")

    code = cli.run_upgrade(
        wheel=str(new),
        db=str(env["db"]),
        previous_wheel=str(old),
        service="ops-agent",
        install=lambda python, wheel, with_deps: None,
        migrate=lambda python, db_file: None,
        restart_service_fn=fake_restart,
    )

    assert code == 1
    # 第一次重启失败 → 回滚 → 回滚后再重启一次
    assert restarted == ["ops-agent", "ops-agent"]
    detail = json.loads(upgrade_rows(env["db"])[0]["result"])
    assert detail["result"] == "rolled_back"


def test_upgrade_audit_rows_are_tenant_less(env):
    """系统级记录 tenant_id 为 NULL：平台事件对所有租户的读视图都可见（卡 t_4363d4e2）。"""
    new = make_wheel(env["tmp"], "0.1.1")
    assert cli.run_upgrade(
        wheel=str(new), db=str(env["db"]),
        install=lambda python, wheel, with_deps: None,
        migrate=lambda python, db_file: None,
        restart_service_fn=lambda service: None,
    ) == 0

    con = sqlite3.connect(env["db"])
    try:
        con.row_factory = sqlite3.Row
        assert con.execute("SELECT tenant_id FROM audit_logs WHERE command = ?",
                           (cli.UPGRADE_AUDIT_COMMAND,)).fetchone()[0] is None
        # 租户视图（一律带 tenant_id 过滤）也看得到它——平台级事件对每个租户都可见
        from ops_agent import audit

        assert any(row["command"] == cli.UPGRADE_AUDIT_COMMAND for row in audit.list_logs(con, tenant_id=1))
    finally:
        con.close()


def test_upgrade_audit_row_cannot_be_changed_or_deleted(env):
    """升级审计同样受 append-only 触发器保护：只插不改。"""
    import sqlite3 as _sqlite3

    from ops_agent import audit

    new = make_wheel(env["tmp"], "0.1.1")
    cli.run_upgrade(
        wheel=str(new), db=str(env["db"]),
        install=lambda python, wheel, with_deps: None,
        migrate=lambda python, db_file: None,
        restart_service_fn=lambda service: None,
    )
    con = audit.connect(str(env["db"]))
    try:
        row_id = con.execute("SELECT id FROM audit_logs WHERE command = ?",
                             (cli.UPGRADE_AUDIT_COMMAND,)).fetchone()[0]
        with pytest.raises(_sqlite3.IntegrityError):
            con.execute("UPDATE audit_logs SET result = 'tampered' WHERE id = ?", (row_id,))
        with pytest.raises(_sqlite3.IntegrityError):
            con.execute("DELETE FROM audit_logs WHERE id = ?", (row_id,))
        assert con.execute("SELECT result FROM audit_logs WHERE id = ?", (row_id,)).fetchone()[0] != "tampered"
    finally:
        con.close()


def test_upgrade_audit_survives_a_missing_audit_table(env, capsys):
    """审计写不进去不能把「已经升级成功」变成失败：只提示，退出码仍是 0。"""
    import sqlite3 as _sqlite3

    new = make_wheel(env["tmp"], "0.1.1")
    con = _sqlite3.connect(env["db"])
    con.execute("DROP TABLE audit_logs")
    con.commit()
    con.close()

    code = cli.run_upgrade(
        wheel=str(new), db=str(env["db"]),
        install=lambda python, wheel, with_deps: None,
        migrate=lambda python, db_file: None,
        restart_service_fn=lambda service: None,
    )

    assert code == 0
    assert "审计日志写入失败" in capsys.readouterr().err


# ------------------------------------------------------------- 4. CLI 接线


def test_cli_upgrade_requires_the_wheel_argument():
    out = subprocess.run([*CLI, "upgrade"], capture_output=True, text=True, timeout=60)
    assert out.returncode == 2
    assert "--wheel" in out.stderr


def test_cli_help_lists_upgrade():
    out = subprocess.run([*CLI, "--help"], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0
    assert "upgrade" in out.stdout


def test_cli_upgrade_help_exposes_rollback_and_docker_hints():
    out = subprocess.run([*CLI, "upgrade", "--help"], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0
    for flag in ("--wheel", "--backup-dir", "--previous-wheel", "--service", "--no-restart", "--with-deps"):
        assert flag in out.stdout
    assert "docker compose up -d" in out.stdout
