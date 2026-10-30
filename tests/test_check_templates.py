"""检查模板单一来源 + 知识库导出（看板卡 t_8287e42a）。

- 模板覆盖度：``diagnose.BASE_CHECKS / KEYWORD_CHECKS / FIX_RULES`` 仍在时，
  断言「常量里的每条命令都能在模板中找到同一条、且集合相等」；拆卡 2/3 删掉旧常量后
  退化为模板自洽断言（key 唯一、字段非空、``readonly=False`` 恰好是原 FIX 两条、
  ``layer`` 取值合法）——本测试在拆卡 2/3 落地后仍全绿，无需改动。
- 导出脚本：``export_check_templates.py`` 的 ``--check`` 与生成物一致返回 0，
  手改一个字符后返回非 0（用例全走 tmp 路径，不污染仓库）。
- 知识库：``kb.ingest`` 摄入生成物后 ``kb.search("磁盘 inode")`` 命中。
"""

from __future__ import annotations

import importlib.util
import sqlite3
import sys
from pathlib import Path

import pytest

from ops_agent import db, kb
from ops_agent.engine import check_templates as ct

import kb_fakes

REPO_ROOT = Path(__file__).resolve().parent.parent
EXPORT_SCRIPT = REPO_ROOT / "scripts" / "export_check_templates.py"

#: 原 ``FIX_RULES`` 的两条处置命令（readonly=False 的模板命令集必须恰好等于它）
FIX_COMMANDS = frozenset(
    {
        "find /var/log -type f -name '*.gz' -mtime +7 -delete",
        "sync && echo 3 > /proc/sys/vm/drop_caches",
    }
)

#: 模板允许的层（产品定位：业务层入口 / 中间件层扩 / 系统层底座）
VALID_LAYERS = frozenset({"business", "middleware", "system"})


def _load_export():
    """用 importlib 加载脚本（``scripts/`` 不是包，不能 ``import scripts.*``）。"""
    spec = importlib.util.spec_from_file_location("export_check_templates", EXPORT_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def export_module():
    return _load_export()


@pytest.fixture()
def kb_db(tmp_path, monkeypatch):
    """独立库 + 替身 embedding（快、离线、确定性）。"""
    kb_fakes.install(monkeypatch)
    path = db.init_db(tmp_path / "ops-agent.db")
    con = sqlite3.connect(path)
    try:
        con.execute("INSERT INTO tenants (id, name) VALUES (1, 'acme')")
        con.commit()
    finally:
        con.close()
    return path


# ------------------------------------------------------------------- 覆盖度


def test_templates_cover_diagnose_constants():
    """拆卡 2/3 删旧常量前：模板命令集与 ``diagnose`` 常量命令集**集合相等**。

    每条命令逐字符照搬（模板里只有命令字符串本身，集合相等即命令无漂移）。
    """
    from ops_agent import diagnose

    if not (
        hasattr(diagnose, "BASE_CHECKS")
        and hasattr(diagnose, "KEYWORD_CHECKS")
        and hasattr(diagnose, "FIX_RULES")
    ):
        pytest.skip("拆卡 2/3 已删旧常量：退化为模板自洽断言")

    original: set[str] = set()
    for check in diagnose.BASE_CHECKS:
        original.add(check.command)
    for _, check in diagnose.KEYWORD_CHECKS:
        original.add(check.command)
    for _, proposal in diagnose.FIX_RULES:
        original.add(proposal.command)

    template_commands = {template.command for template in ct.CHECK_TEMPLATES}
    # 集合相等 ⇔ 模板覆盖全部常量命令、且没有多余命令（既不少也不多）
    assert original == template_commands


def test_templates_self_consistent():
    """模板自洽（拆卡 2/3 之后也全绿）：key 唯一、字段非空、层合法、FIX 恰好两条。"""
    keys = [template.key for template in ct.CHECK_TEMPLATES]
    assert len(keys) == len(set(keys)), "key 必须唯一（COMMAND_TO_TEMPLATE / 导出都按 key 索引）"

    for template in ct.CHECK_TEMPLATES:
        assert template.key, "key 非空"
        assert template.title, "title 非空"
        assert template.command, "command 非空"
        assert template.layer in VALID_LAYERS, f"layer 取值非法：{template.layer}"
        assert template.keywords, "keywords 非空"
        assert template.interpretation, "interpretation 非空"

    fix_commands = {
        template.command for template in ct.CHECK_TEMPLATES if not template.readonly
    }
    assert fix_commands == FIX_COMMANDS, "readonly=False 的恰好是原 FIX_RULES 那两条命令"

    # 处置建议必须带风险与处置标题（审批卡 / 报告要用）
    for template in ct.CHECK_TEMPLATES:
        if not template.readonly:
            assert template.risk, "处置建议必须有 risk"
            assert template.fix_title, "处置建议必须有 fix_title"


def test_command_to_template_maps_one_to_one():
    """命令 → 模板双向唯一：库里只存 command，反查必须命中且不歧义。"""
    assert len(ct.COMMAND_TO_TEMPLATE) == len(ct.CHECK_TEMPLATES)
    for template in ct.CHECK_TEMPLATES:
        assert ct.COMMAND_TO_TEMPLATE[template.command] is template


# ------------------------------------------------------------------- 导出


def test_export_check_matches_when_consistent(export_module, tmp_path):
    """生成物与模板一致 → ``--check`` 返回 0。"""
    output = tmp_path / "检查模板.md"
    assert export_module.main(["--output", str(output)]) == 0
    assert export_module.main(["--check", "--output", str(output)]) == 0


def test_export_check_fails_on_drift(export_module, tmp_path):
    """手改一个字符 → ``--check`` 返回非 0（tmp 路径，不污染仓库）。"""
    output = tmp_path / "检查模板.md"
    assert export_module.main(["--output", str(output)]) == 0
    output.write_text(output.read_text(encoding="utf-8") + "x", encoding="utf-8")
    assert export_module.main(["--check", "--output", str(output)]) == 1


def test_export_output_contains_all_templates(export_module, tmp_path):
    """渲染文档必须覆盖全部 11 条的 key / title / 命令 / 判读要点。"""
    output = tmp_path / "检查模板.md"
    assert export_module.main(["--output", str(output)]) == 0
    text = output.read_text(encoding="utf-8")
    for template in ct.CHECK_TEMPLATES:
        assert template.key in text
        assert template.title in text
        assert template.command in text
        assert template.interpretation in text


# ------------------------------------------------------------------- 知识库


def test_kb_ingest_generated_doc_and_search_hits(kb_db, tmp_path, export_module):
    """``kb.ingest`` 摄入生成物后 ``kb.search("磁盘 inode")`` 命中。"""
    doc = tmp_path / "docs" / "检查模板.md"
    doc.parent.mkdir(parents=True, exist_ok=True)
    doc.write_text(export_module.render(), encoding="utf-8")

    report = kb.ingest([doc], db=kb_db, root=tmp_path / "docs")
    assert report.chunks > 0, "生成物应切出至少一个 chunk 入库"

    hits = kb.search("磁盘 inode", k=20, db=kb_db)
    assert hits, "检索必须命中"
    assert any("inode" in hit["content"] for hit in hits), "命中片段应含 inode 判读要点"
    assert all(hit["tenant_id"] == 0 for hit in hits), "知识库是共享池（tenant_id=0）"


# ------------------------------------------------------------------- 中间件数据库（t_10b04ab7）

DB_FAMILY_PREFIXES = {
    "mysql": "middleware_mysql_",
    "postgres": "middleware_pg_",
    "redis": "middleware_redis_",
}

DB_DEFAULTS = {
    "mysql": ("db1", "3306"),
    "postgres": ("db1", "5432"),
    "redis": ("db1", "6379"),
}


def _db_templates() -> list[tuple[str, ct.CheckTemplate]]:
    """全部中间件数据库模板，按数据库家族分组（key 前缀判定）。"""
    out: list[tuple[str, ct.CheckTemplate]] = []
    for template in ct.CHECK_TEMPLATES:
        for family, prefix in DB_FAMILY_PREFIXES.items():
            if template.key.startswith(prefix):
                out.append((family, template))
    return out


def test_db_middleware_template_counts_at_least_four_each():
    """MySQL / PostgreSQL / Redis 每族至少 4 条只读模板（卡片要求）。"""
    counts = {family: 0 for family in DB_FAMILY_PREFIXES}
    for family, _ in _db_templates():
        counts[family] += 1
    assert counts["mysql"] >= 4
    assert counts["postgres"] >= 4
    assert counts["redis"] >= 4
    assert all(template.readonly for _, template in _db_templates()), "数据库模板必须全部只读"


def test_db_middleware_templates_render_readonly():
    """渲染后每条必须免审批（psql/redis-cli 走新只读分支；mysql 走既有 SHOW 分支）。

    占位替换成具体 host/port 后再判：白名单闸门不能把中间件检查自己挡住。
    """
    from ops_agent import diagnose

    for family, template in _db_templates():
        host, port = DB_DEFAULTS[family]
        rendered = ct.render_template(template, host=host, port=port)
        assert rendered == template.command.replace("{host}", host).replace("{port}", port)
        assert diagnose.classify_command(rendered) == (False, None), (
            f"{template.key} 渲染后仍需审批：{rendered}"
        )


def test_render_command_substitutes_only_known_placeholders():
    """占位替换只认 host/port/database；别的花括号原样保留，不抛错。"""
    assert ct.render_command("mysql -h {host} -P {port} -e 'SHOW STATUS'", host="h1", port="3306") == (
        "mysql -h h1 -P 3306 -e 'SHOW STATUS'"
    )
    # 没有 {database} 占位时不报错；有则替换
    assert ct.render_command("psql -h {host} -d {database}", host="h1", port="5432", database="app") == (
        "psql -h h1 -d app"
    )
    # 未知花括号原样保留（模板命令是受控文本，不应含别的花括号）
    assert ct.render_command("echo {literal}", host="h1", port="3306") == "echo {literal}"


def test_db_middleware_templates_never_contain_password():
    """数据库模板命令不得出现密码字样（口令走环境变量，命令只含 host/port/库名）。"""
    import re

    for _, template in _db_templates():
        low = template.command.lower()
        assert "password" not in low, f"{template.key} 命令含 password 字样：{template.command}"
        assert "pwd" not in low, f"{template.key} 命令含 pwd 字样：{template.command}"
        assert not re.search(r"-p\S+", template.command.replace("-p {port}", "")), (
            f"{template.key} 疑似把口令写进 -p 参数：{template.command}"
        )


# ------------------------------------------------------- 中间件输出解析用例
# 解析器的输入是 tests/fixtures/db_outputs.py 固化的真实片段（来源：官方文档 / 真实采集，
# 见该文件模块 docstring）；每条断言「裸输出 → 结构化事实」正确，解析失败不抛、回 None/空。


def test_parse_mysql_connections():
    """``SHOW GLOBAL STATUS LIKE 'Threads_connected'`` → 当前连接数。"""
    from fixtures import db_outputs

    assert ct.parse_mysql_connections(db_outputs.MYSQL_THREADS_CONNECTED) == 42
    assert ct.parse_mysql_connections("") is None
    assert ct.parse_mysql_connections("Variable_name\tValue\n") is None


def test_parse_mysql_max_connections():
    """``SHOW GLOBAL VARIABLES LIKE 'max_connections'`` → 连接上限。"""
    from fixtures import db_outputs

    assert ct.parse_mysql_max_connections(db_outputs.MYSQL_MAX_CONNECTIONS) == 151
    assert ct.parse_mysql_max_connections("Variable_name\tValue\nmax_connections\tabc\n") is None


def test_parse_mysql_slow_queries():
    """``SHOW GLOBAL STATUS LIKE 'Slow_queries'`` → 慢查询累计。"""
    from fixtures import db_outputs

    assert ct.parse_mysql_slow_queries(db_outputs.MYSQL_SLOW_QUERIES) == 3
    assert ct.parse_mysql_slow_queries("Variable_name\tValue\n") is None


def test_parse_mysql_processlist():
    """``SHOW FULL PROCESSLIST`` → 每行连接（Id/User/Host/db/Command/Time/State/Info）。"""
    from fixtures import db_outputs

    rows = ct.parse_mysql_processlist(db_outputs.MYSQL_PROCESSLIST)
    assert len(rows) == 3
    assert rows[0] == {
        "Id": "1", "User": "root", "Host": "localhost:54321", "db": "null",
        "Command": "Query", "Time": "0", "State": "executing", "Info": "SELECT * FROM orders",
    }
    assert rows[2]["Time"] == "300" and rows[2]["State"] == "updating"
    assert ct.parse_mysql_processlist("") == []


def test_parse_pg_count_and_connectivity():
    """``SELECT 1`` / ``count(*)`` 的裸值（-Atc 未对齐）→ int / 连通布尔。"""
    from fixtures import db_outputs

    assert ct.parse_pg_count(db_outputs.PG_CONNECTIONS) == 7
    assert ct.parse_pg_connectivity(db_outputs.PG_CONNECTIVITY) is True
    assert ct.parse_pg_connectivity("0\n") is False
    assert ct.parse_pg_count("") is None
    assert ct.parse_pg_count("not-a-number\n") is None


def test_parse_pg_connection_states():
    """``SELECT state,count(*) ... GROUP BY 1`` → {state: count}（state 可含空格）。"""
    from fixtures import db_outputs

    assert ct.parse_pg_connection_states(db_outputs.PG_CONNECTION_STATES) == {
        "active": 3,
        "idle": 4,
        "idle in transaction": 1,
    }
    assert ct.parse_pg_connection_states("") == {}


def test_parse_pg_active_queries():
    """``... WHERE state='active' ORDER BY 1 DESC LIMIT 5`` → [(耗时, SQL)]（耗时升序）。"""
    from fixtures import db_outputs

    rows = ct.parse_pg_active_queries(db_outputs.PG_ACTIVE_QUERIES)
    assert len(rows) == 2
    assert rows[0] == ("00:01:23.456789", "SELECT * FROM orders WHERE status='pending'")
    assert rows[1][1] == "UPDATE users SET last_seen=now() WHERE id=42"
    assert ct.parse_pg_active_queries("") == []


def test_parse_redis_memory():
    """``INFO memory`` → 关键内存指标（used / max，raw 与 human 两版）。"""
    from fixtures import db_outputs

    info = ct.parse_redis_memory(db_outputs.REDIS_MEMORY)
    assert info["used_memory"] == "1048576"
    assert info["used_memory_human"] == "1.00M"
    assert info["maxmemory"] == "1073741824"
    assert info["maxmemory_human"] == "1.00G"
    assert ct.parse_redis_memory("") == {
        "used_memory": None, "used_memory_human": None,
        "maxmemory": None, "maxmemory_human": None,
    }


def test_parse_redis_hit_rate():
    """``INFO stats`` → hits/misses 与命中率（hits/(hits+misses)）。"""
    from fixtures import db_outputs

    stats = ct.parse_redis_hit_rate(db_outputs.REDIS_STATS)
    assert stats["keyspace_hits"] == 980
    assert stats["keyspace_misses"] == 20
    assert stats["hit_rate"] == 980 / 1000
    assert ct.parse_redis_hit_rate("") == {"keyspace_hits": 0, "keyspace_misses": 0, "hit_rate": None}


def test_parse_redis_dbsize():
    """``DBSIZE`` 的裸值 → int。"""
    from fixtures import db_outputs

    assert ct.parse_redis_dbsize(db_outputs.REDIS_DBSIZE) == 12345
    assert ct.parse_redis_dbsize("") is None


def test_parse_redis_slowlog():
    """``SLOWLOG GET 10`` 的 CLI 嵌套数组 → [{id, timestamp, duration_usec, command}]。"""
    from fixtures import db_outputs

    entries = ct.parse_redis_slowlog(db_outputs.REDIS_SLOWLOG)
    assert len(entries) == 2
    assert entries[0] == {
        "id": 6, "timestamp": 1730000000, "duration_usec": 12345,
        "command": ["SET", "foo", "bar"],
    }
    assert entries[1]["command"] == ["GET", "session:abc"]
    assert entries[1]["duration_usec"] == 6789
    assert ct.parse_redis_slowlog("") == []
