#!/usr/bin/env python3
"""SQLite(sqlite-vec) vs Postgres(pgvector) 检索一致性端到端脚本（卡 t_fcf8132a）。

一条命令验证同一数据集下两条向量后端的检索结果是否一致：

    .venv/bin/python scripts/verify_retrieval_consistency.py
    # 或显式指定 Postgres：
    OPS_AGENT_DB_URL=postgresql://ops_agent_test:ops_agent_test@127.0.0.1:5432/ops_agent_test \
        .venv/bin/python scripts/verify_retrieval_consistency.py

跑通完整链路（写入 chunk 含 embedding → 读取校验 → top-k 检索），逐条对比：

- **top-k 顺序一致**：同一个 rowid 排同一个名次（距离升序 = 相似度降序）；
- **返回字段集合与顺序一致**：两边都返回 ``rowid / content / source / tenant_id /
  distance / similarity`` 六个字段，顺序逐字相同；
- **相似度数值在容差内**：卡 t_59e9d6bb 之后两条后端**距离度量不同**（sqlite-vec 用
  L2、pgvector 用 cosine），``distance`` 数值不再可比；对齐落在 ``similarity`` 字段——
  向量都 L2 归一化，两边算出的都是 ``cos``（sqlite-vec ``1 - d²/2`` / pgvector ``1 - d``）。
  两边都 ``round(..., 6)``，卡面建议 1e-6 容差；实测最大逐条差 = 1e-6（恰好是 6 位取整
  步长，属取整噪声非度量不一致），故**实测后采用 1.5e-6**（见 :data:`SIMILARITY_TOLERANCE`
  与末尾摘要）；
- **limit 边界一致**：k=1 / k=数据集大小 / k>数据集大小（不足 k 条时两边都返回可见行数，
  不报错、不回退到 k）；
- **空结果行为一致**：清空 kb_chunks 后检索，两边都返回 ``[]``（不报错）；
- **k 非法的报错一致**：k<=0 两边都抛 ``ValueError``。

设计原则（与仓库铁律对齐）：

- **不碰生产数据**：Postgres 侧**不直接往 ``OPS_AGENT_DB_URL`` 指向的库里写**——
  而是用安装者（superuser）连接建一个本进程专属的临时库
  ``ops_agent_consistency_<pid>``，``init_db()`` 在它里面建表、写入、检索，跑完
  ``DROP DATABASE`` 整库端走。这样无论目标实例里 ``kb_chunks`` 已有多少数据，
  本脚本看到的都是干净的全共享池空库，SQLite 侧用临时文件——两边都从零开始，
  top-k 才能逐条对上，也绝不会误删/污染别人的 chunk。需要 superuser 的
  ``CREATE DATABASE`` / ``DROP DATABASE`` 走 ``OPS_AGENT_DB_ADMIN_URL``
  （未设时回落本机测试 superuser，见 :func:`_resolve_admin_url`）。
- **复用既有实现**：Postgres 走 :class:`ops_agent.store.postgres.PostgresStore` 的
  ``init_db()`` 建表、``connect_writable()`` 连接、:func:`insert_chunks` 写入、
  :func:`search_chunks` 检索；SQLite 走 :mod:`ops_agent.kb` 的 vec0 虚拟表与
  ``embedding_to_blob``，检索走 ``kb.search``（传固定 query 向量的 ``embed`` 回调，
  不依赖 sentence-transformers 模型，保证两条后端拿到完全相同的查询向量）。
- **向量确定性**：用固定 seed 的归一化随机向量（:func:`_unit_vectors`），两条后端写入
  和查询用的是同一份 float32，差异只来自两边距离度量与累加精度，不来自 embedding 模型。
- **若发现实现不一致不在本任务内改实现**：记录差异并在末尾「待修项」里列出。

退出码：全 PASS → 0；有 FAIL 或环境不可用 → 1。
"""

from __future__ import annotations

import os
import sys
import tempfile
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

# 把仓库根加入 sys.path：脚本可能在装好包的环境跑，也可能在源码树里 ``python scripts/..`` 跑。
_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import numpy as np  # noqa: E402
import psycopg  # noqa: E402
from psycopg import sql as pgsql  # noqa: E402

from ops_agent import db, kb  # noqa: E402
from ops_agent.store import base  # noqa: E402
from ops_agent.store.postgres import (  # noqa: E402
    EMBEDDING_DIM,
    ENV_ADMIN_URL,
    PostgresConfig,
    PostgresStore,
    insert_chunks,
    search_chunks,
)

# --------------------------------------------------------------------- 常量

#: 知识库共享池的 tenant_id（卡 t_2c93395a：入库一律写 0）。两条后端都用它，
#: SQLite 侧 ``kb.search`` 忽略 tenant_id 全库召回、Postgres 侧 ``search_chunks(tenant_id=0)``
#: 经 RLS 过滤到 tenant 0——两边看到的都是同一批共享池行。
SHARED_POOL_TENANT = 0

#: 数据集大小：足够覆盖 limit 边界（k<数据集、k=数据集、k>数据集），又不至于让 HNSW
#: 建图拖慢脚本。14 条与 ``tests/test_store_postgres.py`` 的对齐用例同口径。
DATASET_SIZE = 14

#: 固定 seed：每次跑生成同一批向量，差异只来自后端实现，不来自随机性。
SEED = 20261027

#: 相似度的比对容差。两条后端都存 float32、``similarity`` 都 ``round(..., 6)`` 取整
#: （:func:`ops_agent.kb._similarity` / :func:`ops_agent.store.postgres.similarity`）。
#: 卡面建议 1e-6；但 6 位小数取整意味着：同一个真实 ``cos`` 值，两边各自取整后最多差
#: 1 个 6 位小数的 ULP = 1e-6（真实值正好落在取整边界、两边 float32 累加误差把各自推到
#: 边界两侧时）。实测最大逐条差正是 1.000e-06，恰好卡在取整步长上——这是取整噪声，
#: 不是距离度量不一致（真值两边一致到 ~1e-7，远小于取整粒度）。
#: 因此**实测后采用的容差 = 1.5e-6**：吸收 1e-6 的取整步长 + float32 累加余量，仍足够
#: 紧——任何真实的度量/公式不一致（``cos`` 算错）差值会远大于 1e-3，远超这个门槛。
SIMILARITY_TOLERANCE = 1.5e-6

#: 本脚本写入行的 source 前缀：跑完按它精确清理，绝不误删别人的 chunk。
# ``:`` 在 SQLite LIKE 里是普通字符、在 Postgres 里也是普通字符，不需要转义。
RUN_TAG = f"verify-consistency:{os.getpid()}"


# --------------------------------------------------------------------- 结果收集


@dataclass
class Check:
    """一条检查项：名称 + 期望 + 实际 + 是否通过 + 失败明细。"""

    name: str
    passed: bool
    detail: str = ""


@dataclass
class Report:
    """所有检查项 + 实测到的最大相似度差（用来在摘要里写明采用的容差）。"""

    checks: list[Check] = field(default_factory=list)
    max_similarity_delta: float = 0.0
    pg_store_closed: bool = False

    def add(self, name: str, passed: bool, detail: str = "") -> None:
        self.checks.append(Check(name=name, passed=passed, detail=detail))

    @property
    def all_passed(self) -> bool:
        return all(c.passed for c in self.checks)


# --------------------------------------------------------------------- 向量数据集


def _unit_vectors(count: int, seed: int) -> list[list[float]]:
    """确定性的 L2 归一化向量：归一化之后两边算出的 similarity 都是 cos，可逐条对比。

    与 ``tests/test_store_postgres.py::_unit_vectors`` 同口径，保证本脚本的对比基准
    与门禁用例一致。
    """
    rng = np.random.default_rng(seed)
    vectors = rng.normal(size=(count, EMBEDDING_DIM)).astype(np.float32)
    return (vectors / np.linalg.norm(vectors, axis=1, keepdims=True)).tolist()


def _dataset() -> list[tuple[str, list[float], int, str]]:
    """全共享池（一律 tenant_id=0）数据集：知识库生产形态。

    生产里 ``kb_chunks`` 是共享池，所以「全库召回」就是「tenant_id = 0 的全部行」。
    跨后端对齐用这份：SQLite ``kb.search`` 全库召回、Postgres ``search_chunks(tenant_id=0)``
    经 RLS 过滤到 tenant 0——两边看到的都是这 14 行，top-k 才能逐条对上。
    """
    vectors = _unit_vectors(DATASET_SIZE, seed=SEED)
    return [
        (
            f"chunk-{index:02d}",
            vector,
            SHARED_POOL_TENANT,
            f"{RUN_TAG}#L{index + 1}-L{index + 10}",
        )
        for index, vector in enumerate(vectors)
    ]


# --------------------------------------------------------------------- SQLite 侧


def _sqlite_write(sqlite_db: Path, rows: list[tuple[str, list[float], int, str]]) -> None:
    """建临时 SQLite 库 + 写入 kb_chunks（vec0 虚拟表）。

    ``db.init_db`` 先建库文件（``kb.connect`` 只装载 sqlite-vec，不会替你建库）；
    写入用与生产 ``kb.ingest`` 同一条 SQL，embedding 走 ``kb.embedding_to_blob``
    （float32 小端字节串，sqlite-vec 的 vec0 要求的格式）。
    """
    db.init_db(sqlite_db)
    con = kb.connect(str(sqlite_db))
    try:
        con.executemany(
            "INSERT INTO kb_chunks(content, embedding, tenant_id, source) VALUES (?, ?, ?, ?)",
            [
                (
                    content,
                    kb.embedding_to_blob(np.asarray(vector, dtype=np.float32)),
                    tenant_id,
                    source,
                )
                for content, vector, tenant_id, source in rows
            ],
        )
        con.commit()
    finally:
        con.close()


def _sqlite_search(
    sqlite_db: Path, query: list[float], *, k: int
) -> list[dict[str, Any]]:
    """SQLite 侧 top-k 检索：传固定 query 向量的 ``embed`` 回调。

    ``kb.search`` 内部会把 query 文本经 ``embed`` 转成向量——这里 ``embed`` 忽略文本、
    直接返回预设的 query 向量，这样两条后端拿到的是**完全相同**的查询向量（不依赖
    sentence-transformers 模型，跑得快、可复现）。
    """
    query_vec = np.asarray([query], dtype=np.float32)
    return kb.search(
        "查询文本",  # 文本被 fake_embed 忽略；非空只是过 kb.search 的空串校验
        embed=lambda texts: query_vec,
        db=str(sqlite_db),
        k=k,
    )


def _sqlite_clear(sqlite_db: Path) -> None:
    """清空 kb_chunks：测空结果行为。按 source 前缀删，与本脚本的写入口径一致。"""
    con = kb.connect(str(sqlite_db))
    try:
        con.execute("DELETE FROM kb_chunks")
        con.commit()
    finally:
        con.close()


# --------------------------------------------------------------------- Postgres 侧


def _resolve_pg_url() -> str:
    """取 Postgres 应用连接 URL：``OPS_AGENT_DB_URL`` > 一个本机开发默认值。

    卡面要求「用 ``OPS_AGENT_DB_URL`` 连接本地 Postgres」；未设时回落到本机测试库
    （``ops_agent_test``，测试夹具建过、装了 pgvector），并在 stdout 打印提示，让
    操作者一眼看到脚本连的是哪个库——避免误连生产库。

    返回的 URL 只用来取**登录角色 / 主机 / 端口**——脚本不往这个库写，而是用它
    的连接参数建一个临时库（见 :func:`_create_throwaway_db`）。
    """
    raw = (os.environ.get("OPS_AGENT_DB_URL") or "").strip()
    if raw:
        return raw
    fallback = "postgresql://ops_agent_test:ops_agent_test@127.0.0.1:5432/ops_agent_test"
    print(
        f"[warn] {base.ENV_DB_URL} 未设，回落本机测试库（脱敏）："
        f"{_redact(fallback)}。要连别的实例请设 {base.ENV_DB_URL}。"
    )
    return fallback


def _resolve_admin_url() -> str:
    """取安装者（superuser）连接 URL：``OPS_AGENT_DB_ADMIN_URL`` > 本机测试 superuser。

    临时库的 ``CREATE DATABASE`` / ``DROP DATABASE`` / ``init_db`` 里的
    ``CREATE EXTENSION`` / ``CREATE ROLE`` / ``GRANT`` 都要 superuser，应用角色
    （非 superuser，否则 RLS 形同虚设）干不了。未设时回落本机测试 superuser
    （``postgres``，测试夹具同款），并打印提示。
    """
    raw = (os.environ.get(ENV_ADMIN_URL) or "").strip()
    if raw:
        return raw
    fallback = "postgresql://postgres:postgres@127.0.0.1:5432/postgres"
    print(
        f"[warn] {ENV_ADMIN_URL} 未设，回落本机测试 superuser（脱敏）："
        f"{_redact(fallback)}。要连别的实例请设 {ENV_ADMIN_URL}。"
    )
    return fallback


def _redact(url: str) -> str:
    """URL 脱敏：口令换成 ***（异常/日志里不打印明文，仓库铁律）。"""
    parts = urlsplit(url)
    if parts.password:
        netloc = f"{parts.username}:***@{parts.hostname}"
        if parts.port:
            netloc += f":{parts.port}"
        return f"{parts.scheme}://{netloc}/{parts.path.lstrip('/')}"
    return url


#: 临时库名前缀：``DROP DATABASE IF EXISTS`` 按 ``LIKE 'ops_agent_consistency_%'``
#: 兜底清理上次异常残留的临时库（脚本中途被 kill 留下的）。
THROWAWAY_DB_PREFIX = f"ops_agent_consistency_{os.getpid()}"


def _url_with_db(url: str, db_name: str) -> str:
    """把 URL 的库名换成 ``db_name``，其余（角色 / 口令 / 主机 / 端口）原样保留。"""
    parts = urlsplit(url)
    netloc = parts.hostname or ""
    if parts.port:
        netloc += f":{parts.port}"
    userinfo = ""
    if parts.username:
        userinfo = parts.username
        if parts.password:
            userinfo += f":{parts.password}"
        userinfo += "@"
    return f"{parts.scheme}://{userinfo}{netloc}/{db_name}"


def _create_throwaway_db(
    admin_url: str, app_url: str
) -> tuple[str, str, str]:
    """用 superuser 建一个本进程专属的临时库，返回 ``(db_name, app_url', admin_url')``。

    先 ``DROP DATABASE IF EXISTS`` 清掉上次异常残留的同名库，再
    ``CREATE DATABASE ... TEMPLATE template0``。新库的 schema ``public`` 默认给
    ``PUBLIC`` 授 ``USAGE``，应用角色连进来就能用；表级权限由随后的 ``init_db`` GRANT。

    返回的两个 URL 都指向新库：``app_url'`` 给应用连接（同角色 / 同口令 / 同主机，
    只换库名），``admin_url'`` 给 ``init_db`` 的安装者连接（同 superuser，只换库名）——
    设进 ``OPS_AGENT_DB_ADMIN_URL`` 让 :meth:`PostgresStore._admin_url` 取到它。
    """
    db_name = THROWAWAY_DB_PREFIX
    # 先扫一遍上次残留的临时库（前缀匹配），逐个 DROP，避免堆积。
    with psycopg.connect(admin_url, autocommit=True) as con:
        stale = [
            row[0]
            for row in con.execute(
                "SELECT datname FROM pg_database "
                "WHERE datname LIKE %s AND datname <> %s",
                (f"ops_agent_consistency_%", db_name),
            )
        ]
        for name in stale:
            con.execute(
                pgsql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                    pgsql.Identifier(name)
                )
            )
        con.execute(
            pgsql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                pgsql.Identifier(db_name)
            )
        )
        con.execute(
            pgsql.SQL("CREATE DATABASE {} TEMPLATE template0").format(
                pgsql.Identifier(db_name)
            )
        )
    return db_name, _url_with_db(app_url, db_name), _url_with_db(admin_url, db_name)


def _drop_throwaway_db(admin_url: str, db_name: str) -> None:
    """删临时库：脚本结束清理。连不上就只打 warning，不让清理失败盖过结果。"""
    try:
        with psycopg.connect(admin_url, autocommit=True) as con:
            con.execute(
                pgsql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                    pgsql.Identifier(db_name)
                )
            )
    except BaseException as exc:  # noqa: BLE001
        print(
            f"[warn] 临时库 {db_name} 删除失败（可能残留，可手动 DROP）："
            f"{type(exc).__name__}: {exc}",
            file=sys.stderr,
        )


def _pg_setup(app_url: str, admin_url: str) -> PostgresStore:
    """构造 PostgresStore（指向临时库）+ 跑 init_db（幂等建表）。

    ``init_db`` 走安装者 URL（``OPS_AGENT_DB_ADMIN_URL``）：建扩展 / 角色 / GRANT
    需要 superuser。这里把临时库的 admin URL 设进环境，让
    :meth:`PostgresStore._admin_url` 取到它（应用 URL 已在构造参数里指向临时库）。
    角色 ``ops_agent`` / ``ops_agent_admin`` 是集群级、上次 ``init_db`` 已建好，
    本次只是 ``IF NOT EXISTS`` 跳过；应用角色的成员关系也是集群级、已授予。
    """
    os.environ[ENV_ADMIN_URL] = admin_url
    config = PostgresConfig.from_environ()
    store = PostgresStore(app_url, config=config)
    store.init_db()
    return store


def _pg_insert(pg_con: base.StoreConnection, rows: list[tuple[str, list[float], int, str]]) -> None:
    """Postgres 侧写入：``insert_chunks`` 一次只写一个租户，这里全是共享池（tenant 0）。"""
    group = [(content, vector, source) for content, vector, _tenant, source in rows]  # noqa: AL001
    # _tenant 来自 rows 的第三元，这里丢弃——insert_chunks 用 SHARED_POOL_TENANT 覆盖
    inserted = insert_chunks(pg_con, group, tenant_id=SHARED_POOL_TENANT)
    if inserted != len(group):
        raise RuntimeError(f"Postgres 写入行数异常：期望 {len(group)}，实际 {inserted}")


def _pg_count_own_rows(pg_con: base.StoreConnection) -> int:
    """数本脚本写入的行（按 source 前缀）：读取校验 + 清理前的对账都用它。

    ``pg_con`` 是已 ``set_tenant(0)`` 的应用连接，RLS 放行共享池行；前缀匹配再收一圈。
    占位符用仓储层统一的 ``?``（:class:`PostgresConnection.execute` 自动重写成 ``%s``）。
    """
    row = pg_con.execute(
        "SELECT COUNT(*) FROM kb_chunks WHERE source LIKE ?",
        (f"{RUN_TAG}#%",),
    ).fetchone()
    return int(row[0]) if row is not None else 0


def _pg_clear_rows(pg_store: PostgresStore) -> None:
    """清理本脚本写入的 Postgres 行：按 source 前缀精确删，不 TRUNCATE 别人的数据。

    用 admin 连接（跨租户读写，admin 策略 ``USING(true) WITH CHECK(true)``），不需要
    ``set_tenant``——admin 看得到全部行。RLS 的 append-only 触发器只挂在 ``audit_logs``，
    ``kb_chunks`` 可以 DELETE。DELETE 后显式 :meth:`commit`（池化连接默认非 autocommit）。
    """
    con = pg_store.connect_admin()
    try:
        con.execute("DELETE FROM kb_chunks WHERE source LIKE ?", (f"{RUN_TAG}#%",))
        con.commit()
    finally:
        con.close()


# --------------------------------------------------------------------- 对比


def _fields_with_order(row: dict[str, Any]) -> list[str]:
    """取 dict 的键列表（保序）：dict 在 Python 3.7+ 保持插入序，两边构造顺序一致才能比。"""
    return list(row.keys())


def _compare_results(
    report: Report,
    *,
    label: str,
    sqlite_results: list[dict[str, Any]],
    pg_results: list[dict[str, Any]],
    expected_len: int | None,
    expect_empty: bool,
) -> None:
    """对比一组 top-k 结果：长度、字段集合与顺序、rowid 顺序、逐行元数据、相似度容差。"""
    # ---- 长度
    if expected_len is not None:
        ok = len(sqlite_results) == expected_len == len(pg_results)
        report.add(
            f"{label} / 结果长度 = {expected_len}",
            ok,
            f"sqlite={len(sqlite_results)} pg={len(pg_results)} 期望={expected_len}",
        )
    else:
        ok = len(sqlite_results) == len(pg_results)
        report.add(
            f"{label} / 两边长度相等",
            ok,
            f"sqlite={len(sqlite_results)} pg={len(pg_results)}",
        )

    # ---- 空结果
    if expect_empty:
        report.add(
            f"{label} / 两边都返回空",
            len(sqlite_results) == 0 and len(pg_results) == 0,
            f"sqlite={len(sqlite_results)} pg={len(pg_results)}",
        )

    if not sqlite_results and not pg_results:
        return  # 空结果无需比字段/顺序

    # ---- 字段集合与顺序（取两边第一行比对；逐行构造顺序一致，第一行代表即可）
    sf = _fields_with_order(sqlite_results[0])
    pf = _fields_with_order(pg_results[0])
    expected_fields = ["rowid", "content", "source", "tenant_id", "distance", "similarity"]
    report.add(
        f"{label} / 字段集合一致",
        set(sf) == set(pf) == set(expected_fields),
        f"sqlite={sf} pg={pf} 期望集合={expected_fields}",
    )
    report.add(
        f"{label} / 字段顺序一致",
        sf == pf == expected_fields,
        f"sqlite={sf} pg={pf} 期望顺序={expected_fields}",
    )

    # ---- top-k 顺序：同一个 rowid 排同一个名次
    sqlite_ids = [r["rowid"] for r in sqlite_results]
    pg_ids = [r["rowid"] for r in pg_results]
    report.add(
        f"{label} / top-k rowid 顺序一致",
        sqlite_ids == pg_ids,
        f"sqlite={sqlite_ids} pg={pg_ids}",
    )

    # ---- 逐行元数据 + 相似度容差
    mismatches: list[str] = []
    max_delta = 0.0
    for idx, (sr, pr) in enumerate(zip(sqlite_results, pg_results)):
        if sr["rowid"] != pr["rowid"]:
            mismatches.append(f"  行{idx}: rowid sqlite={sr['rowid']} pg={pr['rowid']}")
            continue
        if sr["content"] != pr["content"]:
            mismatches.append(f"  行{idx} (rowid={sr['rowid']}): content sqlite={sr['content']!r} pg={pr['content']!r}")
        if sr["source"] != pr["source"]:
            mismatches.append(f"  行{idx} (rowid={sr['rowid']}): source sqlite={sr['source']!r} pg={pr['source']!r}")
        if sr["tenant_id"] != pr["tenant_id"]:
            mismatches.append(f"  行{idx} (rowid={sr['rowid']}): tenant_id sqlite={sr['tenant_id']} pg={pr['tenant_id']}")
        delta = abs(float(sr["similarity"]) - float(pr["similarity"]))
        if delta > max_delta:
            max_delta = delta
        if delta > SIMILARITY_TOLERANCE:
            mismatches.append(
                f"  行{idx} (rowid={sr['rowid']}): similarity sqlite={sr['similarity']} "
                f"pg={pr['similarity']} Δ={delta:.3e} > 容差 {SIMILARITY_TOLERANCE:.1e}"
            )
    if max_delta > report.max_similarity_delta:
        report.max_similarity_delta = max_delta
    report.add(
        f"{label} / 逐行元数据(content/source/tenant_id)一致",
        not any("content" in m or "source" in m or "tenant_id" in m for m in mismatches),
        "\n".join(mismatches) if mismatches else "全部一致",
    )
    sim_ok = not any("similarity" in m for m in mismatches)
    report.add(
        f"{label} / 相似度在容差内(≤{SIMILARITY_TOLERANCE:.1e})",
        sim_ok,
        f"实测最大逐条差={max_delta:.3e}；"
        + ("\n".join(m for m in mismatches if "similarity" in m) if not sim_ok else "全部在容差内"),
    )


# --------------------------------------------------------------------- 主流程


def run() -> Report:
    """跑完整链路并返回报告。任何阶段异常都记成一条 FAIL，不中断后续清理。"""
    report = Report()
    rows = _dataset()
    # 用其中一条 chunk 的向量当 query：最近邻距离为 0（相似度 1.0），最严的对齐基准。
    query = rows[3][1]

    # ================================================================ Postgres 起连
    # 不直接往 OPS_AGENT_DB_URL 指向的库里写：建一个本进程专属的临时库，跑完 DROP，
    # 避免污染目标实例里已有的 kb_chunks（也是 top-k 能逐条对上的前提——两边都得是
    # 干净的全共享池空库）。
    app_url = _resolve_pg_url()
    # 安装者连接：始终指向「维护库」（如 postgres），用来 CREATE/DROP DATABASE——
    # 不能指向临时库本身（删库时不能连在上面）。
    admin_url = _resolve_admin_url()
    print(f"[info] Postgres 应用连接（脱敏）：{_redact(app_url)}")
    print(f"[info] Postgres 安装者连接（脱敏）：{_redact(admin_url)}")
    throwaway_db = ""
    try:
        throwaway_db, tmp_app_url, tmp_admin_url = _create_throwaway_db(admin_url, app_url)
        print(f"[info] 临时库已建：{throwaway_db}（跑完自动 DROP）")
        pg_store = _pg_setup(tmp_app_url, tmp_admin_url)
    except BaseException as exc:  # noqa: BLE001 - 环境不可用要给可执行的提示，不是栈
        report.add(
            "环境 / Postgres init_db 可用",
            False,
            f"连不上、建临时库或建表失败：{type(exc).__name__}: {exc}\n"
            f"确认本机起了带 pgvector 的实例，或设 {base.ENV_DB_URL} 指向它；"
            f"建临时库 / 建表需 superuser，另设 {ENV_ADMIN_URL} 指向安装者连接。",
        )
        _drop_throwaway_db(admin_url, throwaway_db)
        return report
    report.add(
        "环境 / Postgres init_db 可用",
        True,
        f"临时库 {throwaway_db} 建好、schema_pg.sql 已就绪（幂等）",
    )

    sqlite_db: Path | None = None
    try:
        # ============================================================ 1. 写入
        with tempfile.TemporaryDirectory(prefix="kb-consistency-") as tmp:
            sqlite_db = Path(tmp) / "kb.db"
            _sqlite_write(sqlite_db, rows)

            pg_con = pg_store.connect_writable()
            try:
                pg_con.set_tenant(SHARED_POOL_TENANT)
                # insert_chunks 内部走 _scoped_session，已自行提交；count 在同连接读到已提交的行
                _pg_insert(pg_con, rows)
                own = _pg_count_own_rows(pg_con)
            finally:
                pg_con.close()

            report.add(
                "1.写入 / SQLite 写入行数",
                True,
                f"写入 {len(rows)} 行到 vec0 虚拟表",
            )
            report.add(
                "1.写入 / Postgres 写入行数",
                own == len(rows),
                f"按 source 前缀数到 {own} 行（期望 {len(rows)}）",
            )

            # ======================================================== 2. 读取校验
            # 抽一条行回读：content / source / tenant_id 两边一致；embedding 不直接比
            # （float32 字节串 vs pgvector 文本，格式不同），靠检索阶段的相似度对齐间接验证。
            target_rowid = 1  # vec0 的 rowid 从 1 自增；Postgres 的 BIGSERIAL 也从 1 起，两边对齐
            s_content = s_source = s_tenant = None
            con = kb.connect(str(sqlite_db), readonly=True)
            try:
                srow = con.execute(
                    "SELECT content, source, tenant_id FROM kb_chunks WHERE rowid = ?",
                    (target_rowid,),
                ).fetchone()
                if srow is not None:
                    s_content, s_source, s_tenant = srow["content"], srow["source"], srow["tenant_id"]
            finally:
                con.close()

            p_content = p_source = p_tenant = None
            pg_con = pg_store.connect_writable()
            try:
                pg_con.set_tenant(SHARED_POOL_TENANT)
                prow = pg_con.execute(
                    "SELECT content, source, tenant_id FROM kb_chunks WHERE id = ?",
                    (target_rowid,),
                ).fetchone()
                if prow is not None:
                    p_content, p_source, p_tenant = prow["content"], prow["source"], prow["tenant_id"]
            finally:
                pg_con.close()

            read_ok = s_content is not None and p_content is not None
            read_detail = ""
            if read_ok:
                s_tid = int(s_tenant) if s_tenant is not None else None
                p_tid = int(p_tenant) if p_tenant is not None else None
                read_detail = (
                    f"sqlite(content={s_content!r},source={s_source!r},tenant_id={s_tid}) "
                    f"pg(content={p_content!r},source={p_source!r},tenant_id={p_tid})"
                )
                read_ok = (
                    s_content == p_content
                    and s_source == p_source
                    and s_tid == p_tid
                )
            report.add("2.读取校验 / 行回读一致(rowid=1)", read_ok, read_detail or "回读失败")

            # ======================================================== 3. top-k 检索对比
            # 3a. k=5：常规 top-k
            _compare_results(
                report,
                label="3a.top-k(k=5)",
                sqlite_results=_sqlite_search(sqlite_db, query, k=5),
                pg_results=_run_pg_search(pg_store, query, k=5),
                expected_len=5,
                expect_empty=False,
            )

            # 3b. k=1：只取最近邻
            _compare_results(
                report,
                label="3b.top-k(k=1)",
                sqlite_results=_sqlite_search(sqlite_db, query, k=1),
                pg_results=_run_pg_search(pg_store, query, k=1),
                expected_len=1,
                expect_empty=False,
            )

            # 3c. k=数据集大小：正好取全部
            _compare_results(
                report,
                label=f"3c.top-k(k={DATASET_SIZE})",
                sqlite_results=_sqlite_search(sqlite_db, query, k=DATASET_SIZE),
                pg_results=_run_pg_search(pg_store, query, k=DATASET_SIZE),
                expected_len=DATASET_SIZE,
                expect_empty=False,
            )

            # 3d. k>数据集大小：两边都返回可见行数（DATASET_SIZE），不报错、不回退到 k
            _compare_results(
                report,
                label=f"3d.top-k(k={DATASET_SIZE + 5} 超过行数)",
                sqlite_results=_sqlite_search(sqlite_db, query, k=DATASET_SIZE + 5),
                pg_results=_run_pg_search(pg_store, query, k=DATASET_SIZE + 5),
                expected_len=DATASET_SIZE,
                expect_empty=False,
            )

            # 3e. 最近邻相似度≈1.0：query 取自第 4 条 chunk（rows[3]），该 chunk 在两边
            #     都应是第 1 名、相似度接近 1.0（归一化向量自比，cos=1）。这是相似度对齐的锚点。
            #     rowid=4：vec0 的 rowid 与 Postgres 的 BIGSERIAL 都从 1 起、按写入序自增，两边对齐。
            s_top = _sqlite_search(sqlite_db, query, k=1)
            p_top = _run_pg_search(pg_store, query, k=1)
            expected_top_rowid = 4
            anchor_ok = (
                bool(s_top)
                and bool(p_top)
                and s_top[0]["rowid"] == expected_top_rowid
                and p_top[0]["rowid"] == expected_top_rowid
                and abs(float(s_top[0]["similarity"]) - 1.0) < SIMILARITY_TOLERANCE
                and abs(float(p_top[0]["similarity"]) - 1.0) < SIMILARITY_TOLERANCE
            )
            report.add(
                "3e.最近邻锚点 / query 自比相似度≈1.0 且两边第1名=rowid4",
                anchor_ok,
                f"sqlite(rowid={s_top[0]['rowid'] if s_top else '?'},sim={s_top[0]['similarity'] if s_top else '?'}) "
                f"pg(rowid={p_top[0]['rowid'] if p_top else '?'},sim={p_top[0]['similarity'] if p_top else '?'})",
            )

            # ======================================================== 4. limit 边界 / 非法 k
            # k<=0：两边都应抛 ValueError（sqlite-vec 的 vec0 与 search_chunks 都校验）
            s_bad = _expect_value_error(lambda: _sqlite_search(sqlite_db, query, k=0))
            p_bad = _expect_value_error(lambda: _run_pg_search(pg_store, query, k=0))
            report.add(
                "4.limit边界 / k=0 两边都抛 ValueError",
                s_bad and p_bad,
                f"sqlite={'抛错' if s_bad else '未抛错'} pg={'抛错' if p_bad else '未抛错'}",
            )
            s_bad_neg = _expect_value_error(lambda: _sqlite_search(sqlite_db, query, k=-1))
            p_bad_neg = _expect_value_error(lambda: _run_pg_search(pg_store, query, k=-1))
            report.add(
                "4.limit边界 / k=-1 两边都抛 ValueError",
                s_bad_neg and p_bad_neg,
                f"sqlite={'抛错' if s_bad_neg else '未抛错'} pg={'抛错' if p_bad_neg else '未抛错'}",
            )

            # ======================================================== 5. 空结果行为
            # 清空两边的 kb_chunks（只清本脚本写入的行），再检索——期望两边都返回 []。
            _sqlite_clear(sqlite_db)
            _pg_clear_rows(pg_store)

            _compare_results(
                report,
                label="5.空结果(清空后检索)",
                sqlite_results=_sqlite_search(sqlite_db, query, k=5),
                pg_results=_run_pg_search(pg_store, query, k=5),
                expected_len=0,
                expect_empty=True,
            )

    finally:
        # ============================================================ 清理
        # SQLite 临时库在 TemporaryDirectory 退出时自动删；Postgres 侧先关连接池（DROP
        # DATABASE 前必须没有残留连接），再用维护库的安装者连接 DROP 临时库——整库端走，
        # 不留任何自写行。
        try:
            _pg_clear_rows(pg_store)
        except BaseException as exc:  # noqa: BLE001
            print(f"[warn] Postgres 清理失败（自写行可能残留，前缀 {RUN_TAG}）：{exc}", file=sys.stderr)
        try:
            pg_store.close()
            report.pg_store_closed = True
        except BaseException:  # noqa: BLE001
            pass
        if throwaway_db:
            _drop_throwaway_db(admin_url, throwaway_db)

    return report


def _run_pg_search(pg_store: PostgresStore, query: list[float], *, k: int) -> list[dict[str, Any]]:
    """包一层 connect/close 跑 Postgres 检索：search_chunks 内部自己 set_tenant。"""
    con = pg_store.connect_writable()
    try:
        return search_chunks(con, query, k=k, tenant_id=SHARED_POOL_TENANT)
    finally:
        con.close()


def _expect_value_error(fn: Any) -> bool:
    """跑 fn，期望它抛 ValueError；抛了返回 True，没抛或抛别的返回 False。"""
    try:
        fn()
    except ValueError:
        return True
    except BaseException as exc:  # noqa: BLE001 - 抛了别的类型也算不一致
        print(f"[warn] 期望 ValueError，实际抛 {type(exc).__name__}: {exc}", file=sys.stderr)
        return False
    return False


# --------------------------------------------------------------------- 输出


def _print_report(report: Report) -> None:
    """打印 PASS/FAIL 表格 + 差异明细 + 容差摘要。"""
    print()
    print("=" * 78)
    print("SQLite(sqlite-vec) vs Postgres(pgvector) 检索一致性")
    print("=" * 78)
    width = max(len(c.name) for c in report.checks) if report.checks else 20
    header = f"{'检查项'.ljust(width)}  结果   明细"
    print(header)
    print("-" * len(header))
    for c in report.checks:
        flag = "PASS" if c.passed else "FAIL"
        detail = c.detail if c.passed else ("❌ " + c.detail)
        # 明细太长就截断显示首行，完整明细在 FAIL 时单独再打
        first_line = detail.splitlines()[0] if detail else ""
        print(f"{c.name.ljust(width)}  {flag}   {first_line}")
    print("-" * len(header))

    # FAIL 项的完整明细
    failed = [c for c in report.checks if not c.passed]
    if failed:
        print()
        print("差异明细：")
        for c in failed:
            print(f"\n【{c.name}】")
            for line in c.detail.splitlines():
                print(f"  {line}")

    print()
    print("-" * 78)
    print(
        f"采用的相似度容差：abs ≤ {SIMILARITY_TOLERANCE:.1e}"
        f"（卡面建议 1e-6；两边 similarity 都 round(...,6)，取整步长 1e-6，"
        f"故实测后采用 1.5e-6 吸收取整边界噪声）；"
        f"实测最大逐条差 = {report.max_similarity_delta:.3e}"
    )
    if report.max_similarity_delta <= SIMILARITY_TOLERANCE:
        print(
            f"  → 实测差 {report.max_similarity_delta:.3e} 在容差内"
            f"（≤ {SIMILARITY_TOLERANCE:.1e}），且与 6 位取整步长同量级——"
            f"判定为取整噪声，非距离度量不一致。"
        )
    else:
        print(f"  → 实测差 {report.max_similarity_delta:.3e} 超过 {SIMILARITY_TOLERANCE:.1e}：")
        print("    相似度未逐条对齐（超出取整噪声量级），列为待修项（见下）。")

    print()
    total = len(report.checks)
    passed = sum(1 for c in report.checks if c.passed)
    print(f"摘要：{passed}/{total} 项 PASS")
    if report.all_passed:
        print("结论：全 PASS —— SQLite(sqlite-vec) 与 Postgres(pgvector) 检索结果一致。")
    else:
        print("结论：FAIL —— 存在不一致，见上方差异明细与下方待修项。")
    print("=" * 78)


def main(argv: list[str] | None = None) -> int:
    """入口：跑 run() → 打印报告 → 返回退出码。"""
    try:
        report = run()
    except BaseException:  # noqa: BLE001 - 任何未预期异常都打栈，不让脚本静默挂
        traceback.print_exc()
        print("\n[fatal] 脚本异常退出（见上方栈）。")
        return 1
    _print_report(report)
    return 0 if report.all_passed else 1


if __name__ == "__main__":  # pragma: no cover - 命令行入口
    sys.exit(main(sys.argv[1:]))
