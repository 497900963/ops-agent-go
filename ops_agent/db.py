"""SQLite 数据层入口：建库 / 迁移 + 连接助手。

本模块只留**入口**，实现已经搬进 :mod:`ops_agent.store`（卡 t_04f83b09）：

- 建表 DDL（``SCHEMA_SQL``）与老库列迁移 → ``ops_agent.store.sqlite``；
- 连接助手 → ``ops_agent.store`` 的连接工厂；
- 接口层原来直接拼的 SQL → ``ops_agent.store`` 的仓储接口。

三个入口的行为与搬家前逐字节一致（``tests/test_db.py`` 逐字断言，一条不改）：

1. :func:`init_db` —— 按文档原样建表并带上 kb_chunks（vec0 虚拟表，DDL 在 ops_agent.kb），
   幂等可重复执行，并顺手补 audit_logs 的 append-only 触发器；
2. :func:`connect_readonly` —— 审计日志页的数据源，URI ``mode=ro`` 物理上写不进去；
3. :func:`connect_writable` —— 业务写入用（WAL + 外键）；
4. :func:`connect_auth` —— 鉴权通道，登录 / 会话校验走它，不经过租户 RLS（卡 t_bb5422ac）。

后端由 ``OPS_AGENT_DB_URL`` 选（``sqlite:///path`` / ``postgresql://...``），未设置回落
``OPS_AGENT_DB``（原有口径，见 :func:`ops_agent.config.db_path`）。``postgresql://`` 本卡
尚未实现，:func:`ops_agent.store.get_store` 直接抛 ``BackendNotImplemented``（启动即失败，
不静默降级）。显式传路径时一律当 SQLite 文件处理（诊断脚本、备份脚本、``--db`` 参数）。
"""

from __future__ import annotations

from pathlib import Path

from . import config
from .store import connect_auth as _connect_auth
from .store import connect_readonly as _connect_readonly
from .store import connect_writable as _connect_writable
from .store import init_db as _init_db

#: 默认库位置统一由 config 决定（``OPS_AGENT_DB`` > ``~/.ops-agent/ops-agent.db``），
#: 与 `ops-agent serve` / `scripts/backup-db.sh` 同一口径，避免出现两个库文件。
DEFAULT_DB_PATH = config.db_path()

__all__ = ["DEFAULT_DB_PATH", "connect_auth", "connect_readonly", "connect_writable", "init_db"]


def init_db(path: str | Path | None = None) -> Path:
    """建库建表 + 老库列迁移；WAL 模式 + audit_logs 的 append-only 触发器。

    可重复执行（IF NOT EXISTS + 只补缺的列），重复执行不丢数据、也不改已有账号的角色。
    返回实际用的库路径（显式传什么给什么，不额外 resolve）。
    """
    target = _init_db(path)
    # 角色→服务器授权表（看板卡 t_2dec723c）：DDL 只有一份，在 ops_agent/roles.py。
    # 它不在主 SCHEMA_SQL 里，是因为 ``init-db`` 必须给已有的老库也补出这张表——
    # 单独走一次幂等建表，与 kb_chunks 由 ops_agent.kb 补建是同一套口径。
    # 只建表、不写任何授权行：admin 隐含全部服务器，member 默认一台都看不到。
    # 延迟导入：本模块是 store 后端的入口，别在顶层拉业务模块。
    from . import kb, roles, write_policy

    con = connect_writable(target)
    try:
        roles.ensure_schema(con)
        write_policy.ensure_schema(con)  # 租户写操作开关（卡 t_50c8155c / t_b3feacf9）
    finally:
        con.close()
    # 知识库共享化迁移（看板卡 t_2c93395a）：知识库改为共享后，老库里按租户存的
    # chunk 得统一归到共享池（tenant_id=0），否则它们谁都查不到。幂等——没有非共享
    # 行时只是一次 count 查询；这里不建库不建表（上面已经建好），失败就让 init-db 报错。
    kb.migrate_to_shared(target)
    return target


# 老库列迁移（``CREATE TABLE IF NOT EXISTS`` 不会改已有表的列）都收在
# ``SqliteStore.init_db`` 里，一卡一段：
#
# - ``users.role``           → 卡 t_2dec723c：补列并把迁移前的账号全部置 admin；
# - ``task_steps.server_id`` → 卡 t_3e93b993：跨机器排查要记「步骤在哪台机器上跑的」。
#   只补列不回填——老步骤的执行机器无从考证，一律留 ``NULL``（= 客户级/未指定），
#   历史时间线照旧可读，不编造「都在起始机器上跑的」假事实；
# - ``audit_logs.tenant_id`` → 卡 t_5b50a996：改为可空，系统级（不属于任何租户的）
#   审计事件才能记 ``NULL``。SQLite 就地不能 ``DROP NOT NULL``，重建表（建新表 → 拷贝
#   → DROP → RENAME，逐列直插不改行数据）；Postgres 就地 ``DROP NOT NULL``。
#   两条后端都幂等：tenant_id 已可空 / 表不存在（fresh DB 的 bootstrap 已建出可空列）
#   都是 no-op，重复 ``init-db`` 不动数据。
#
# 两段都幂等：列已存在就什么都不做，重复 ``init-db`` 不动数据。新列一律追加在表尾，
# 保证迁移后的老库与新建库的列顺序逐字一致（tests/test_db.py 逐字断言列顺序）。
#
# 新增的表（卡 t_576eed46 的 ``model_configs`` + 部分唯一索引 ``ux_model_configs_enabled``）
# 不需要迁移，只需要 DDL 幂等：``CREATE TABLE / CREATE UNIQUE INDEX IF NOT EXISTS``
# 对已存在的对象是 no-op，所以老库上重复 ``init-db`` 不报错也不重复建。
# 老库里的 ``tenant_models``（按租户 1:1 的旧模型配置表）**保留原样不删也不回填**——
# DROP TABLE 对已部署的库不可逆，清表得单独一张卡确认没有数据再做。


def connect_readonly(path: str | Path | None = None):
    """只读连接：URI ``mode=ro``，任何写操作在 SQLite 层就会被拒绝。"""
    return _connect_readonly(path)


def connect_auth(path: str | Path | None = None):
    """鉴权通道：登录 / 会话校验走它，**不经过租户 RLS**（卡 t_bb5422ac）。

    Postgres 下用 ``ops_agent_admin`` 全租户角色（不是关 RLS）；SQLite 等同只读连接。
    只给 :mod:`ops_agent.auth` 的 ``find_user_by_username`` / 会话校验用，业务查询
    不走这条通道（继续用 :func:`connect_readonly` / :func:`connect_writable`）。
    显式传路径时一律当 SQLite 文件（与 :func:`connect_readonly` 同口径）。
    """
    return _connect_auth(path)


def connect_writable(path: str | Path | None = None):
    """读写连接：WAL（文档 §运维）+ 外键约束 + 行按列名取值。

    自动提交模式：单条写立即落盘；需要多条语句原子生效时由调用方用
    ``con.transaction()`` 显式开事务。

    库文件不存在直接抛 :class:`FileNotFoundError`——不让 sqlite3 顺手建出一个空库，
    否则后续报的是「no such table」而不是「先跑 init-db」。
    """
    return _connect_writable(path)
