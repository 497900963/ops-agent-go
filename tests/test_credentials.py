"""凭证加密保管验收（卡 t_e63ff53e）：库里只有 age 密文，解密后可直接建 SSH 连接。

依据：
- docs/垂直Agent开发方案.md §架构要求（差异化卖点：凭证加密保管）
- docs/垂直Agent数据库-SQLite模式.md §表结构

  ```sql
  credentials(id INTEGER PRIMARY KEY, tenant_id INTEGER REFERENCES tenants(id),
              server_id INTEGER REFERENCES servers(id),
              encrypted_blob BLOB, created_at TEXT);   -- age 加密后的 blob，不存明文
  ```

验收标准 → 用例对照：
1. 写入后 ``encrypted_blob`` 是 age 二进制、db 文件搜不到明文
   → ``test_db_file_contains_no_plaintext`` / ``test_put_credential_stores_age_blob``
2. 解密后可建 SSH 连接（与执行后端联调）
   → ``test_ssh_load_credential_returns_usable_material`` / ``test_ssh_executor_*``
3. age 密钥不在 db 内
   → ``test_db_file_contains_no_plaintext``（含密钥与公钥）
4. 加密/解密各一条单测，含错误密钥解密失败
   → ``test_encrypt_then_decrypt_roundtrip`` / ``test_decrypt_with_wrong_key_fails``
"""

from __future__ import annotations

import io
import json
import re
import shutil
import sqlite3
import subprocess
from types import SimpleNamespace
from pathlib import Path

import pytest

from ops_agent import cli, config, credentials, crypto, db, ssh

# ------------------------------------------------------------------ 数据


PASSWORD = "correct-horse-battery-staple-42!"
PASSWORD_WITH_KEY = "wrongpass-777"
PRIVATE_KEY = (
    "-----BEGIN OPENSSH PRIVATE KEY-----\n"
    "b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQAAAAAAAAABAAABFwAAAAdzc2gt\n"
    "cnNhAAABAQC9\n"
    "-----END OPENSSH PRIVATE KEY-----\n"
)
STAMP = "2026-01-01T00:00:00+00:00"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """独立库 + 独立数据目录 + 独立 age 身份；两个租户、四台机器。"""
    data_dir = tmp_path / "data"
    db_file = data_dir / "ops-agent.db"
    identity = data_dir / "age-identity.txt"
    monkeypatch.setenv("OPS_AGENT_DATA_DIR", str(data_dir))
    monkeypatch.setenv("OPS_AGENT_DB", str(db_file))
    monkeypatch.setenv("OPS_AGENT_AGE_IDENTITY", str(identity))

    db.init_db(db_file)
    info = crypto.ensure_identity(identity)

    con = db.connect_writable(db_file)
    try:
        con.execute("PRAGMA foreign_keys=ON")
        con.executemany(
            "INSERT INTO tenants (id, name, created_at) VALUES (?, ?, ?)",
            [(1, "acme", STAMP), (2, "globex", STAMP)],
        )
        con.executemany(
            "INSERT INTO servers (id, tenant_id, name, host, port, ssh_user, created_at) "
            "VALUES (?, ?, ?, ?, 22, 'deploy', ?)",
            [
                (1, 1, "web-1", "10.0.0.10", STAMP),
                (2, 1, "web-2", "10.0.0.11", STAMP),
                (3, 2, "db-1", "10.0.1.10", STAMP),
                (4, 2, "db-2", "10.0.1.11", STAMP),
            ],
        )
    finally:
        con.close()

    return SimpleNamespace(
        tmp_path=tmp_path,
        data_dir=data_dir,
        db_file=db_file,
        identity=identity,
        identity_text=Path(info["path"]).read_text(encoding="utf-8").strip(),
        recipient=info["recipient"],
    )


def open_db(env) -> sqlite3.Connection:
    return db.connect_writable(env.db_file)


def db_bytes(env) -> bytes:
    """把 WAL 刷回主库文件，再连主文件与残留 WAL 一起读成原始字节。"""
    con = db.connect_writable(env.db_file)
    try:
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        con.close()
    parts = [env.db_file.read_bytes()]
    wal = env.db_file.with_suffix(".db-wal")
    if wal.exists() and wal.stat().st_size:
        parts.append(wal.read_bytes())
    return b"".join(parts)


def db_text(env) -> str:
    return db_bytes(env).decode("utf-8", "replace")


def put_key(env, tenant_id: int, server_id: int, private_key: str = PRIVATE_KEY, passphrase: str | None = None):
    con = open_db(env)
    try:
        secret = {"kind": "ssh_key", "private_key": private_key}
        if passphrase:
            secret["passphrase"] = passphrase
        return credentials.put_credential(con, tenant_id=tenant_id, server_id=server_id,
                                          identity=env.identity, secret=secret)
    finally:
        con.close()


def put_password(env, tenant_id: int, server_id: int, password: str = PASSWORD):
    con = open_db(env)
    try:
        return credentials.put_credential(con, tenant_id=tenant_id, server_id=server_id,
                                          identity=env.identity,
                                          secret={"kind": "password", "password": password})
    finally:
        con.close()


def raw_blob(env, server_id: int) -> bytes:
    con = open_db(env)
    try:
        row = con.execute(
            "SELECT encrypted_blob FROM credentials WHERE server_id = ?", (server_id,)
        ).fetchone()
        assert row is not None
        return bytes(row["encrypted_blob"])
    finally:
        con.close()


# ------------------------------------------------------------------ 1) age 加密本体


def test_encrypt_then_decrypt_roundtrip(env):
    """单测①：加密 → 解密回到原文，产物是 age v1 二进制且不含明文。"""
    plaintext = json.dumps({"kind": "password", "password": PASSWORD}).encode("utf-8")
    blob = crypto.encrypt(plaintext, env.identity)

    assert blob.startswith(crypto.AGE_MAGIC)
    assert crypto.is_age_blob(blob)
    assert crypto.decrypt(blob, env.identity) == plaintext
    assert plaintext not in blob

    for bad in (b"", "plain text" ):
        with pytest.raises((TypeError, ValueError)):
            crypto.encrypt(bad, env.identity)


def test_encrypt_is_randomized_but_still_readable(env):
    """两次加密产物不同（随机 nonce），但都能解开——库里不会因相同凭证出现相同密文。"""
    blob_a = crypto.encrypt(b"same secret", env.identity)
    blob_b = crypto.encrypt(b"same secret", env.identity)
    assert blob_a != blob_b
    assert crypto.decrypt(blob_a, env.identity) == b"same secret" == crypto.decrypt(blob_b, env.identity)


def test_decrypt_with_wrong_key_fails(env, tmp_path):
    """单测②：换一把 age 密钥解不出，且错误文案里不带明文。"""
    other = tmp_path / "other-identity.txt"
    crypto.ensure_identity(other)
    blob = crypto.encrypt(b"the secret material", env.identity)

    with pytest.raises(crypto.DecryptFailed) as excinfo:
        crypto.decrypt(blob, other)
    assert "the secret material" not in str(excinfo.value)
    # 同一把错误密钥解别的密文同样失败（不是「碰巧解开了」）
    with pytest.raises(crypto.DecryptFailed):
        crypto.decrypt(crypto.encrypt(b"another secret", env.identity), other)


@pytest.mark.parametrize("mutate", ["short", "truncated", "tampered", "text"])
def test_decrypt_rejects_garbage(env, mutate):
    blob = crypto.encrypt(b"secret payload", env.identity)
    if mutate == "short":
        bad = b"age-encryption.org/v1\nrecipient=age1\n"
    elif mutate == "truncated":
        bad = blob[: len(blob) // 2]
    elif mutate == "tampered":
        bad = blob[:40] + b"X" * 40 + blob[80:]
    else:
        bad = b"this is not an age blob"
    with pytest.raises(crypto.DecryptFailed):
        crypto.decrypt(bad, env.identity)


@pytest.mark.skipif(shutil.which("age") is None, reason="本机没有 age 客户端")
def test_blob_is_real_age_format_readable_by_age_cli(env):
    """pyrage 产的密文能被 age 官方命令行解开——不是自造的格式。"""
    blob = crypto.encrypt(b"portable secret", env.identity)
    proc = subprocess.run(
        ["age", "-d", "-i", str(env.identity)], input=blob, capture_output=True, check=False
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == b"portable secret"


def test_identity_file_is_0600_and_never_overwritten(env):
    path = Path(env.identity)
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    before = path.read_text(encoding="utf-8")

    again = crypto.ensure_identity(env.identity)
    assert again["created"] == "false"
    assert path.read_text(encoding="utf-8") == before  # 覆盖会让已入库凭证永久解不开

    crypto.ensure_identity(env.identity, overwrite=True)
    assert Path(env.identity).read_text(encoding="utf-8") != before


def test_age_identity_path_has_one_source(monkeypatch, tmp_path):
    custom = tmp_path / "custom-age.key"
    monkeypatch.setenv("OPS_AGENT_AGE_IDENTITY", str(custom))
    assert config.age_identity_path() == custom
    assert crypto.identity_path() == custom
    # 执行后端与凭证模块必须共用同一份口径，两套默认路径 = 「解不开」查不出来
    assert ssh.age_identity_path() == custom

    monkeypatch.delenv("OPS_AGENT_AGE_IDENTITY")
    monkeypatch.setenv("OPS_AGENT_DATA_DIR", str(tmp_path / "data"))
    assert config.age_identity_path() == tmp_path / "data" / "age-identity.txt"


def test_missing_identity_raises_helpful_error(env, tmp_path):
    missing = tmp_path / "no-such-identity.txt"
    with pytest.raises(crypto.IdentityMissing) as enc_exc:
        crypto.encrypt(b"secret", missing)
    assert str(missing) in str(enc_exc.value)

    with pytest.raises(crypto.IdentityMissing):
        credentials.put_credential(open_db(env), tenant_id=1, server_id=1, identity=missing,
                                   secret={"kind": "password", "password": PASSWORD})
    # 失败不留下半条记录
    con = open_db(env)
    try:
        assert credentials.list_credentials(con, tenant_id=1) == []
    finally:
        con.close()


# ------------------------------------------------------------------ 2) 数据层：库里只有密文


def test_credentials_table_matches_doc(env):
    con = open_db(env)
    try:
        columns = [row["name"] for row in con.execute("PRAGMA table_info(credentials)")]
    finally:
        con.close()
    assert columns == list(credentials.COLUMNS)
    assert columns == ["id", "tenant_id", "server_id", "encrypted_blob", "created_at"]


def test_put_credential_stores_age_blob(env):
    meta = put_key(env, 1, 1)
    blob = raw_blob(env, 1)

    assert blob.startswith(crypto.AGE_MAGIC)
    assert crypto.is_age_blob(blob)
    assert meta["encrypted_bytes"] == len(blob)
    assert meta["server_id"] == 1 and meta["tenant_id"] == 1
    assert "encrypted_blob" not in meta  # 元信息不含密文，更不含明文


def test_db_file_contains_no_plaintext(env):
    """验收①③：db 文件（含 WAL）里搜不到私钥、密码，也搜不到 age 密钥。"""
    put_key(env, 1, 1)
    put_password(env, 1, 2)
    put_key(env, 2, 3)

    text = db_text(env)
    for needle in (
        PRIVATE_KEY,
        PRIVATE_KEY.strip(),
        PASSWORD,
        "PRIVATE KEY-----",
        json.dumps({"kind": "ssh_key", "private_key": PRIVATE_KEY}, sort_keys=True),
        env.identity_text,        # age 私钥（AGE-SECRET-KEY-...）
        env.recipient,            # 公钥
        "AGE-SECRET-KEY",
    ):
        assert needle not in text, f"db 里出现了不该有的内容：{needle[:24]!r}…"
    assert crypto.AGE_MAGIC in db_bytes(env)  # 密文确实落进去了


def test_decrypt_roundtrip_and_material(env):
    put_key(env, 1, 1)
    put_password(env, 1, 2)
    con = open_db(env)
    try:
        secret = credentials.decrypt_secret(con, tenant_id=1, server_id=1, identity=env.identity)
        assert secret == {"kind": "ssh_key", "private_key": PRIVATE_KEY}

        pwd = credentials.decrypt_secret(con, tenant_id=1, server_id=2, identity=env.identity)
        assert pwd == {"kind": "password", "password": PASSWORD}

        # 执行后端要的是「材料本身」，不是 JSON 包裹
        assert credentials.decrypt_blob(raw_blob(env, 1), env.identity) == PRIVATE_KEY.strip()
        assert credentials.decrypt_blob(raw_blob(env, 2), env.identity) == PASSWORD
    finally:
        con.close()


def test_stored_credential_fails_with_wrong_key(env, tmp_path, monkeypatch):
    """验收④（落库层）：换了密钥之后已入库的凭证解不开，文案里也不带明文。"""
    put_key(env, 1, 1)
    other = tmp_path / "wrong-identity.txt"
    crypto.ensure_identity(other)

    con = open_db(env)
    try:
        # 显式传错密钥
        with pytest.raises(crypto.DecryptFailed):
            credentials.decrypt_secret(con, tenant_id=1, server_id=1, identity=other)

        # 换成「当前」的错误密钥（默认身份来自 OPS_AGENT_AGE_IDENTITY）
        monkeypatch.setenv("OPS_AGENT_AGE_IDENTITY", str(other))
        with pytest.raises(crypto.DecryptFailed):
            credentials.decrypt_secret(con, tenant_id=1, server_id=1)
        with pytest.raises(ssh.CredentialError) as excinfo:
            ssh.load_credential(con, tenant_id=1, server_id=1)
        assert PRIVATE_KEY not in str(excinfo.value)
        assert PASSWORD not in str(excinfo.value)
    finally:
        con.close()


def test_put_credential_rotates_one_row_per_server(env):
    put_key(env, 1, 1)
    second = put_key(env, 1, 1, private_key=PRIVATE_KEY.replace("Q9", "Q1"))

    con = open_db(env)
    try:
        assert credentials.list_credentials(con, tenant_id=1) == [second]
        assert con.execute(
            "SELECT COUNT(*) AS n FROM credentials WHERE server_id = ?", (1,)
        ).fetchone()["n"] == 1
        assert credentials.decrypt_secret(con, tenant_id=1, server_id=1, identity=env.identity)["private_key"] \
            == PRIVATE_KEY.replace("Q9", "Q1")
    finally:
        con.close()


def test_delete_credential_is_scoped_to_tenant(env):
    put_key(env, 1, 1)
    con = open_db(env)
    try:
        assert credentials.delete_credential(con, tenant_id=2, server_id=1) == 0
        assert credentials.has_credential(con, tenant_id=1, server_id=1) is True
        assert credentials.delete_credential(con, tenant_id=1, server_id=1) == 1
        assert credentials.has_credential(con, tenant_id=1, server_id=1) is False
        assert credentials.delete_credential(con, tenant_id=1, server_id=1) == 0
    finally:
        con.close()


def test_meta_never_exposes_secret(env):
    put_key(env, 1, 1)
    put_password(env, 1, 2)
    con = open_db(env)
    try:
        rows = credentials.list_credentials(con, tenant_id=1)
    finally:
        con.close()
    assert len(rows) == 2
    for row in rows:
        assert set(row) == {"id", "tenant_id", "server_id", "created_at", "encrypted_bytes"}
        assert row["encrypted_bytes"] > 0
        blob_text = json.dumps(row, ensure_ascii=False)
        assert PRIVATE_KEY not in blob_text and PASSWORD not in blob_text


# ------------------------------------------------------------------ 3) 租户隔离


def test_other_tenant_cannot_touch_credential(env):
    put_key(env, 1, 1)
    con = open_db(env)
    try:
        assert credentials.get_credential(con, tenant_id=2, server_id=1) is None
        assert credentials.has_credential(con, tenant_id=2, server_id=1) is False
        with pytest.raises(credentials.CredentialNotFound):
            credentials.decrypt_secret(con, tenant_id=2, server_id=1, identity=env.identity)
        with pytest.raises(credentials.CredentialNotFound):
            credentials.ssh_target(con, tenant_id=2, server_id=1, identity=env.identity)
        # 往别人机器上挂凭证也要被拒
        with pytest.raises(credentials.CredentialNotFound):
            credentials.put_credential(con, tenant_id=2, server_id=1, identity=env.identity,
                                       secret={"kind": "password", "password": PASSWORD})
        # 执行后端同样拿不到（当成「没有凭证」而不是报错泄漏）
        assert ssh.load_credential(con, tenant_id=2, server_id=1).kind == "agent"
    finally:
        con.close()


def test_tenant_id_is_required(env):
    with pytest.raises(ValueError):
        credentials.put_credential(open_db(env), tenant_id=None, server_id=1, identity=env.identity,
                                   secret={"kind": "password", "password": PASSWORD})


def test_secret_format_validation(env):
    for args in (
        dict(kind="token"),
        dict(kind="ssh_key", private_key="not a real key"),
        dict(kind="ssh_key", private_key=""),
        dict(kind="password", password=""),
    ):
        with pytest.raises(credentials.CredentialFormatError):
            credentials.build_secret(**args)

    for raw in (b"not json", b"[]", b'{"kind": "token"}', b'{"kind": "password"}'):
        with pytest.raises(credentials.CredentialFormatError):
            credentials.parse_secret(raw)

    con = open_db(env)
    try:
        # 写库入口也拦：烂输入不会变成一条解不开的 blob
        with pytest.raises(credentials.CredentialFormatError):
            credentials.put_credential(con, tenant_id=1, server_id=1, identity=env.identity,
                                       secret={"kind": "token", "token": "abc"})
        assert credentials.list_credentials(con, tenant_id=1) == []
    finally:
        con.close()


# ------------------------------------------------------------------ 4) 与执行后端联调


def test_ssh_load_credential_returns_usable_material(env):
    """验收②：执行后端按 (tenant_id, server_id) 取到的就是能直接用的材料。"""
    put_key(env, 1, 1)
    put_password(env, 1, 2)
    con = open_db(env)
    try:
        key_cred = ssh.load_credential(con, tenant_id=1, server_id=1)
        assert key_cred.kind == "key"
        assert key_cred.secret == PRIVATE_KEY.strip()
        assert key_cred.passphrase is None

        pwd_cred = ssh.load_credential(con, tenant_id=1, server_id=2)
        assert pwd_cred.kind == "password"
        assert pwd_cred.secret == PASSWORD
    finally:
        con.close()


def test_ssh_target_gives_executor_ready_credential(env):
    put_key(env, 1, 1, passphrase=PASSWORD_WITH_KEY)
    con = open_db(env)
    try:
        target = credentials.ssh_target(con, tenant_id=1, server_id=1, identity=env.identity)
    finally:
        con.close()

    assert target["server"]["host"] == "10.0.0.10"
    assert target["credential"].kind == "key"
    assert target["credential"].secret == PRIVATE_KEY.strip()
    assert target["credential"].passphrase == PASSWORD_WITH_KEY
    # 带口令的私钥单字符串装不下：decrypt_blob 明确报错，而不是悄悄丢掉口令
    with pytest.raises(credentials.CredentialAuthError):
        credentials.decrypt_blob(raw_blob(env, 1), env.identity)


def test_ssh_executor_uses_decrypted_key_and_cleans_up(env, monkeypatch):
    """验收②：解密出的私钥真的被 ``ssh -i`` 用到，临时密钥文件用完即删。"""
    put_key(env, 1, 1)
    calls: list[dict] = []

    def fake_runner(argv, command, timeout, env_):
        argv = list(argv)
        key_path = argv[argv.index("-i") + 1]
        calls.append(
            {
                "argv": argv,
                "command": command,
                "env": dict(env_ or {}),
                "key_body": Path(key_path).read_text(encoding="utf-8"),
                "key_path": key_path,
            }
        )
        return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")

    monkeypatch.setattr(ssh, "_default_runner", fake_runner)
    con = open_db(env)
    try:
        target = credentials.ssh_target(con, tenant_id=1, server_id=1, identity=env.identity)
    finally:
        con.close()

    executor = ssh.SshExecutor(target["server"], credential=target["credential"], runner=fake_runner)
    result = executor.run("echo ops-agent-ok")

    assert result.exit_code == 0 and result.note is None
    call = calls[0]
    argv = call["argv"]
    assert argv[0] == "ssh"
    assert "-i" in argv and "IdentitiesOnly=yes" in argv and "BatchMode=yes" in argv
    assert "deploy@10.0.0.10" in argv
    # 执行后端拿到的就是入库前那把私钥（_write_key 会补回结尾换行）
    assert call["key_body"] == PRIVATE_KEY
    assert PASSWORD not in call["env"]  # 私钥登录不需要 SSHPASS
    assert not Path(call["key_path"]).exists()  # 用完即删


def test_ssh_executor_password_goes_through_sshpass_env(env, monkeypatch):
    """密码类凭证：走 ``sshpass -e`` + 环境变量，不进 argv。"""
    put_password(env, 1, 2)
    calls: list[dict] = []
    monkeypatch.setattr(
        ssh.shutil, "which", lambda name: "/usr/bin/sshpass" if name == "sshpass" else None
    )

    def fake_runner(argv, command, timeout, env_):
        calls.append({"argv": list(argv), "env": dict(env_ or {})})
        return subprocess.CompletedProcess(list(argv), 0, stdout="hi\n", stderr="")

    monkeypatch.setattr(ssh, "_default_runner", fake_runner)
    con = open_db(env)
    try:
        row = con.execute(
            "SELECT id, tenant_id, name, host, port, ssh_user, created_at FROM servers "
            "WHERE tenant_id = ? AND id = ?",
            (1, 2),
        ).fetchone()
        server = {key: row[key] for key in row.keys()}
        credential = ssh.load_credential(con, tenant_id=1, server_id=2)
    finally:
        con.close()

    executor = ssh.SshExecutor(server, credential=credential, runner=fake_runner)
    assert executor.run("echo hi").exit_code == 0

    argv = calls[0]["argv"]
    assert argv[:2] == ["sshpass", "-e"]
    assert calls[0]["env"]["SSHPASS"] == PASSWORD
    assert PASSWORD not in " ".join(argv)  # 密码不进命令行


def test_ssh_load_credential_without_row_falls_back_to_agent(env):
    """库里没有凭证行 → 执行后端退化为「agent 主机自己的 ssh 密钥」，不误报凭证错误。"""
    con = open_db(env)
    try:
        assert ssh.load_credential(con, tenant_id=1, server_id=1).kind == "agent"
    finally:
        con.close()


# ------------------------------------------------------------------ 5) 命令行


def test_cli_init_age_key_creates_key_only_prints_public(tmp_path, monkeypatch, capsys):
    target = tmp_path / "fresh-age.key"
    monkeypatch.setenv("OPS_AGENT_AGE_IDENTITY", str(target))

    assert cli.main(["init-age-key"]) == 0
    out = capsys.readouterr().out
    assert target.exists()
    assert oct(target.stat().st_mode & 0o777) == "0o600"
    assert "已生成" in out
    assert re.search(r"age1[a-z0-9]{20,}", out)  # 公钥可以打印
    assert "AGE-SECRET-KEY" not in out and target.read_text(encoding="utf-8").strip() not in out


def test_cli_init_age_key_refuses_to_overwrite(tmp_path, monkeypatch, capsys):
    target = tmp_path / "age.key"
    monkeypatch.setenv("OPS_AGENT_AGE_IDENTITY", str(target))
    assert cli.main(["init-age-key"]) == 0
    secret = target.read_text(encoding="utf-8").strip()

    capsys.readouterr()
    assert cli.main(["init-age-key"]) == 0
    out = capsys.readouterr().out
    assert "已存在" in out and target.read_text(encoding="utf-8").strip() == secret


def test_cli_credential_set_writes_only_ciphertext(env, tmp_path, capsys):
    key_file = tmp_path / "id_ed25519"
    key_file.write_text(PRIVATE_KEY, encoding="utf-8")

    assert (
        cli.main(
            [
                "credential-set",
                "--tenant-id", "1",
                "--server-id", "1",
                "--kind", "ssh_key",
                "--key-file", str(key_file),
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "凭证已写入" in out and "age 加密" in out
    assert PRIVATE_KEY not in out

    text = db_text(env)
    assert PRIVATE_KEY not in text and PRIVATE_KEY.strip() not in text


def test_cli_credential_set_from_stdin(env, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    assert cli.main(["credential-set", "--tenant-id", "1", "--server-id", "2", "--kind", "password"]) == 2
    assert "需要" in capsys.readouterr().err  # 缺参数直接拒绝，不写库

    monkeypatch.setattr("sys.stdin", io.StringIO(PASSWORD + "\n"))
    assert (
        cli.main(
            ["credential-set", "--tenant-id", "1", "--server-id", "2", "--kind", "password", "--password-stdin"]
        )
        == 0
    )
    assert PASSWORD not in capsys.readouterr().out
    con = open_db(env)
    try:
        assert credentials.decrypt_secret(con, tenant_id=1, server_id=2, identity=env.identity) == {
            "kind": "password",
            "password": PASSWORD,
        }
    finally:
        con.close()


def test_cli_credential_set_rejects_bad_input(env, tmp_path, capsys):
    assert (
        cli.main(["credential-set", "--tenant-id", "1", "--server-id", "1", "--kind", "ssh_key"]) == 2
    )
    err = capsys.readouterr().err
    assert "ssh_key" in err and "--key-file" in err
    con = open_db(env)
    try:
        assert credentials.list_credentials(con, tenant_id=1) == []
    finally:
        con.close()


def test_cli_credential_set_missing_identity(env, tmp_path, capsys):
    key_file = tmp_path / "id_rsa"
    key_file.write_text(PRIVATE_KEY, encoding="utf-8")
    missing = tmp_path / "no-such-age.key"

    assert (
        cli.main(
            [
                "credential-set",
                "--tenant-id", "1",
                "--server-id", "1",
                "--key-file", str(key_file),
                "--identity", str(missing),
            ]
        )
        == 2
    )
    err = capsys.readouterr().err
    assert "age 身份文件不存在" in err
    con = open_db(env)
    try:
        assert credentials.list_credentials(con, tenant_id=1) == []
    finally:
        con.close()


def test_cli_credential_test_success(env, monkeypatch, capsys):
    put_key(env, 1, 1)
    calls: list[tuple] = []

    def fake_runner(argv, command, timeout, env_):
        calls.append((list(argv), command, dict(env_ or {})))
        return subprocess.CompletedProcess(list(argv), 0, stdout="ops-agent-ok\n", stderr="")

    monkeypatch.setattr(ssh, "_default_runner", fake_runner)
    assert cli.main(["credential-test", "--tenant-id", "1", "--server-id", "1"]) == 0
    out = capsys.readouterr().out
    assert "登录成功" in out and PRIVATE_KEY not in out

    argv, command, env_ = calls[0]
    assert command == "echo ops-agent-ok"
    assert argv[0] == "ssh" and "-i" in argv and "BatchMode=yes" in argv


def test_cli_credential_test_redacts_secret_on_failure(env, monkeypatch, capsys):
    """连不上时屏幕上的原因文案也不能带出密码。"""
    put_password(env, 1, 2)
    monkeypatch.setattr(
        ssh.shutil, "which", lambda name: "/usr/bin/sshpass" if name == "sshpass" else None
    )
    monkeypatch.setattr(
        ssh,
        "_default_runner",
        lambda argv, command, timeout, env_: subprocess.CompletedProcess(
            list(argv), 255, stdout="", stderr=f"Permission denied (publickey,password) {PASSWORD}\n"
        ),
    )

    assert cli.main(["credential-test", "--tenant-id", "1", "--server-id", "2"]) == 1
    out = capsys.readouterr().out
    assert PASSWORD not in out and "***" in out


def test_cli_credential_test_missing_credential(env, capsys):
    assert cli.main(["credential-test", "--tenant-id", "2", "--server-id", "3"]) == 2
    err = capsys.readouterr().err
    assert "还没有凭证" in err and PASSWORD not in err


