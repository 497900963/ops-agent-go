"""引擎检查点：把 LangGraph 的状态落进**现有** SQLite 库的一张 ``engine_checkpoints`` 表。

依据：
- docs/垂直Agent开发方案.md §排查引擎：危险操作走 ``interrupt()``，人批准后从检查点续跑；
  checkpointer 用 SQLite（**不引 Redis**），``thread_id`` = ``tasks.id``；服务重启、盒子挂起后仍能续。
- docs/垂直Agent开发方案.md §排查引擎「可测性」：真实会话逐步落盘，回放时能对上工具调用序列。

硬边界：
1. **不引第二个数据库、不引 Redis**：检查点和业务表在同一个 SQLite 文件里。
2. **只多一张表**（``engine_checkpoints``）。LangGraph 官方的 ``langgraph-checkpoint-sqlite``
   会建 ``checkpoints`` / ``writes`` 两张通用表名，容易和业务表或其它工具撞名，所以这里自己实现
   :class:`BaseCheckpointSaver`：检查点和「这个检查点还没执行完的写操作」合进一张表。
3. **不进 ``db.init_db()``**：检查点表由应用启动时 :func:`ensure_schema` 建（``ops_agent.app``
   的 lifespan 调一次）。``ops-agent init-db`` 的 8 张业务表口径、``tests/test_db.py`` 的表集合
   断言都不受影响。
4. 本模块只写 ``engine_checkpoints``：不碰 ``audit_logs`` / ``tasks`` / ``task_steps``
   （审计是 append-only，检查点不需要第二个写入口）。

实现口径（与官方 ``SqliteSaver`` 逐条对齐，只有存储形状不同）：
- ``put``：一条检查点一行，``checkpoint`` 是 serde 序列化后的 blob；
- ``put_writes``：写操作挂在**同一个** checkpoint_id 的行上（JSON 列；值本身仍是 serde 的 bytes，
  base64 进 JSON）。channel 在 ``WRITES_IDX_MAP`` 里的（``__error__`` / ``__scheduled__`` /
  ``__interrupt__`` / ``__resume__``）按 ``(task_id, idx)`` 覆盖，其余同键去重；
- ``get_tuple``：没有 ``checkpoint_id`` 时取字典序最大的一条（checkpoint id 是时间序 uuid，
  字典序即时间序）；pending writes 按 ``writes_sort_key`` 排序——顺序敏感的 reducer 靠这个还原。
"""

from __future__ import annotations

import base64
import json
import sqlite3
import threading
from collections.abc import Iterator, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import (
    WRITES_IDX_MAP,
    BaseCheckpointSaver,
    Checkpoint,
    CheckpointMetadata,
    CheckpointTuple,
    PendingWrite,
    get_checkpoint_id,
    get_checkpoint_metadata,
    writes_sort_key,
)
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

from .. import config

__all__ = [
    "TABLE",
    "SqliteCheckpointer",
    "connect",
    "ensure_schema",
    "checkpoint_exists",
    "waiting_threads",
]

#: 检查点表名：带引擎前缀，避免和业务表 / 官方 saver 的通用表名撞车
TABLE = "engine_checkpoints"

_AIO_ERROR_MSG = (
    "引擎检查点只支持同步接口（排查是同步执行的后台线程）；"
    "本模块不提供 async 实现。"
)


def _now() -> str:
    """created_at：UTC ISO8601，与 tasks / task_steps 同一口径（字典序即时间序）。"""
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _schema_sql(table: str) -> str:
    """单表 DDL：一条检查点 + 它的 pending writes 都在同一行。

    ``checkpoint`` / ``type`` / ``metadata`` 可空——只有写操作、还没落下检查点的行也允许存在；
    读检查点时按 ``checkpoint IS NOT NULL`` 过滤掉这类行。
    """
    return f"""
CREATE TABLE IF NOT EXISTS {table}(
    thread_id TEXT NOT NULL,
    checkpoint_ns TEXT NOT NULL DEFAULT '',
    checkpoint_id TEXT NOT NULL,
    parent_checkpoint_id TEXT,
    type TEXT,
    checkpoint BLOB,
    metadata BLOB,
    writes BLOB,
    created_at TEXT NOT NULL,
    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
);
CREATE INDEX IF NOT EXISTS idx_{table}_thread
    ON {table}(thread_id, checkpoint_ns, checkpoint_id DESC);
"""

_ROWS_SQL = (
    "SELECT thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, "
    "type, checkpoint, metadata, writes FROM {table}"
)


# ------------------------------------------------------------------ writes 编解码


def _encode_writes(rows: Sequence[dict[str, Any]]) -> bytes:
    """pending writes → JSON blob（serde 的 bytes 走 base64，JSON 里只放字符串）。"""
    return json.dumps(list(rows), ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _decode_writes(blob: bytes | None) -> list[dict[str, Any]]:
    if not blob:
        return []
    try:
        rows = json.loads(blob.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return []
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict)]


def _sort_writes(rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """与官方实现一致的排序：task_path → task_id → idx。"""
    return sorted(
        rows,
        key=lambda r: writes_sort_key(
            str(r.get("task_path") or ""),
            str(r.get("task_id") or ""),
            int(r.get("idx") or 0),
        ),
    )


def _pending_from_rows(rows: Sequence[dict[str, Any]], serde) -> list[PendingWrite]:
    """按排序后的行还原 ``PendingWrite`` 三元组列表。"""
    out: list[PendingWrite] = []
    for row in _sort_writes(rows):
        if row.get("type") is None or row.get("value") is None:
            continue
        out.append(
            (
                str(row["task_id"]),
                str(row["channel"]),
                serde.loads_typed((row["type"], base64.b64decode(row["value"]))),
            )
        )
    return out


# ------------------------------------------------------------------ checkpointer


class SqliteCheckpointer(BaseCheckpointSaver[str]):
    """单表（``engine_checkpoints``）的同步检查点保存器。

    Args:
        conn: 业务库的读写连接（同一个 SQLite 文件，不加第二个数据库）。
        table: 表名，默认 :data:`TABLE`。
        serde: 序列化器，默认 ``JsonPlusSerializer``（LangGraph 官方默认）。

    内部用 ``threading.Lock`` 串行化读写：引擎在后台线程里跑，接口层的 SSE 轮询可能从
    另一个线程读状态（连接必须 ``check_same_thread=False``，见 :func:`connect`）。
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        table: str = TABLE,
        serde=None,
    ) -> None:
        super().__init__(serde=serde or JsonPlusSerializer())
        self.conn = conn
        self.table = table
        # RLock：get_tuple / list 已经持锁，内部还会调 setup() 再取一次锁
        self.lock = threading.RLock()
        self.is_setup = False

    # -- schema / cursor ----------------------------------------------------

    def setup(self) -> None:
        """幂等建表；重复调用不丢数据。"""
        if self.is_setup:
            return
        with self.lock:
            self.conn.executescript(_schema_sql(self.table))
            self.conn.commit()
            self.is_setup = True

    @staticmethod
    def _key(config: RunnableConfig) -> tuple[str, str, str | None]:
        """从 config 取 ``(thread_id, checkpoint_ns, checkpoint_id)``；namespace 缺省空串。"""
        cfg = config["configurable"]
        return (
            str(cfg["thread_id"]),
            str(cfg.get("checkpoint_ns") or ""),
            get_checkpoint_id(config),
        )

    @staticmethod
    def _config_for(thread_id: str, ns: str, checkpoint_id: str) -> RunnableConfig:
        return {
            "configurable": {
                "thread_id": thread_id,
                "checkpoint_ns": ns,
                "checkpoint_id": checkpoint_id,
            }
        }

    def _tuple_for(self, row: sqlite3.Row, serde) -> CheckpointTuple:
        """一行 → ``CheckpointTuple``（含 pending writes）。"""
        thread_id = str(row["thread_id"])
        ns = str(row["checkpoint_ns"])
        parent = row["parent_checkpoint_id"]
        return CheckpointTuple(
            self._config_for(thread_id, ns, str(row["checkpoint_id"])),
            self.serde.loads_typed((row["type"], row["checkpoint"])),
            cast(CheckpointMetadata, json.loads(row["metadata"]) if row["metadata"] else {}),
            self._config_for(thread_id, ns, str(parent)) if parent else None,
            _pending_from_rows(_decode_writes(row["writes"]), serde),
        )

    def _read_writes(self, cur: sqlite3.Cursor, thread_id: str, ns: str, checkpoint_id: str) -> list[dict[str, Any]]:
        """读一行已有的 writes（调用方已持有锁并给出同一个游标）。"""
        cur.execute(
            f"SELECT writes FROM {self.table} "
            f"WHERE thread_id = ? AND checkpoint_ns = ? AND checkpoint_id = ?",
            (thread_id, ns, checkpoint_id),
        )
        row = cur.fetchone()
        if row is None or row["writes"] is None:
            return []
        return _decode_writes(row["writes"])

    # -- BaseCheckpointSaver 接口 ------------------------------------------

    def get_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        """取一条检查点；没有 ``checkpoint_id`` 时取该线程最新的一条。"""
        thread_id, ns, checkpoint_id = self._key(config)
        with self.lock:
            self.setup()
            cur = self.conn.cursor()
            try:
                if checkpoint_id:
                    cur.execute(
                        _ROWS_SQL.format(table=self.table)
                        + " WHERE thread_id = ? AND checkpoint_ns = ? AND checkpoint_id = ?",
                        (thread_id, ns, checkpoint_id),
                    )
                else:
                    cur.execute(
                        _ROWS_SQL.format(table=self.table)
                        + " WHERE thread_id = ? AND checkpoint_ns = ? ORDER BY checkpoint_id DESC LIMIT 1",
                        (thread_id, ns),
                    )
                row = cur.fetchone()
                # 只把真检查点当状态快照：只有写操作的行（checkpoint 为 NULL）不返回
                if row is None or row["checkpoint"] is None:
                    return None
                return self._tuple_for(row, self.serde)
            finally:
                cur.close()

    def list(
        self,
        config: RunnableConfig | None,
        *,
        filter: dict[str, Any] | None = None,
        before: RunnableConfig | None = None,
        limit: int | None = None,
    ) -> Iterator[CheckpointTuple]:
        """按 checkpoint_id 倒序列出检查点（最新在前）；``filter`` 只支持 metadata 的标量字段。"""
        wheres: list[str] = ["checkpoint IS NOT NULL"]
        params: list[Any] = []
        if config is not None:
            cfg = config["configurable"]
            wheres.append("thread_id = ?")
            params.append(str(cfg["thread_id"]))
            if cfg.get("checkpoint_ns") is not None:
                wheres.append("checkpoint_ns = ?")
                params.append(str(cfg.get("checkpoint_ns") or ""))
            if checkpoint_id := get_checkpoint_id(config):
                wheres.append("checkpoint_id = ?")
                params.append(checkpoint_id)
        if before is not None:
            wheres.append("checkpoint_id < ?")
            params.append(get_checkpoint_id(before))
        if filter:
            for key, value in filter.items():
                if not isinstance(key, str) or not all(c.isalnum() or c in "_.-" for c in key):
                    raise ValueError(f"filter 键名不合法：{key!r}")
                if value is None:
                    wheres.append("json_extract(CAST(metadata AS TEXT), '$.' || ?) IS NULL")
                    params.append(key)
                else:
                    wheres.append("json_extract(CAST(metadata AS TEXT), '$.' || ?) = ?")
                    params.append(key)
                    # 数字/布尔按原生类型传：json_extract 返回的数值不能和字符串比（SQLite 跨类型不相等）
                    if isinstance(value, bool):
                        params.append(1 if value else 0)
                    elif isinstance(value, (int, float, str)):
                        params.append(value)
                    else:
                        params.append(json.dumps(value, separators=(",", ":")))

        sql = _ROWS_SQL.format(table=self.table) + " WHERE " + " AND ".join(wheres) + " ORDER BY checkpoint_id DESC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))

        with self.lock:
            self.setup()
            cur = self.conn.cursor()
            try:
                cur.execute(sql, params)
                for row in cur.fetchall():
                    yield self._tuple_for(row, self.serde)
            finally:
                cur.close()

    def put(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions,
    ) -> RunnableConfig:
        """存一条检查点。冲突时只覆盖检查点列，pending writes 保留不动。"""
        thread_id, ns, parent_id = self._key(config)
        checkpoint_id = str(checkpoint["id"])
        type_, blob = self.serde.dumps_typed(checkpoint)
        serialized_metadata = json.dumps(
            get_checkpoint_metadata(config, metadata), ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        with self.lock:
            self.setup()
            self.conn.execute(
                f"INSERT INTO {self.table} "
                f"(thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, type, checkpoint, metadata, created_at) "
                f"VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                f"ON CONFLICT(thread_id, checkpoint_ns, checkpoint_id) DO UPDATE SET "
                f"parent_checkpoint_id = excluded.parent_checkpoint_id, "
                f"type = excluded.type, "
                f"checkpoint = excluded.checkpoint, "
                f"metadata = excluded.metadata",
                (thread_id, ns, checkpoint_id, parent_id, type_, blob, serialized_metadata, _now()),
            )
            self.conn.commit()
        return self._config_for(thread_id, ns, checkpoint_id)

    def put_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        """把这次节点执行产生的写操作挂到当前 checkpoint_id 上。

        覆盖语义和官方实现一致：channel 在 ``WRITES_IDX_MAP`` 里的按 ``(task_id, idx)`` 覆盖
        （同一个中断点重放时 ``__interrupt__`` 只留一条），其余 channel 同键去重不重复写。
        """
        thread_id, ns, checkpoint_id = self._key(config)
        if not checkpoint_id or not writes:
            return
        # 读-改-写必须原子，而且游标必须在持锁的线程里创建（SQLite 连接跨线程会报错）
        with self.lock:
            self.setup()
            cur = self.conn.cursor()
            try:
                rows = self._read_writes(cur, thread_id, ns, checkpoint_id)
                for idx, (channel, value) in enumerate(writes):
                    key = WRITES_IDX_MAP.get(channel, idx)
                    type_, blob = self.serde.dumps_typed(value)
                    row = {
                        "task_id": str(task_id),
                        "task_path": str(task_path or ""),
                        "idx": int(key),
                        "channel": str(channel),
                        "type": type_,
                        "value": base64.b64encode(blob).decode("ascii"),
                    }
                    replaced = False
                    for existing in rows:
                        if existing.get("task_id") != row["task_id"] or int(existing.get("idx") or 0) != row["idx"]:
                            continue
                        if channel in WRITES_IDX_MAP:
                            existing.update(row)  # 覆盖：重放同一个中断点
                        replaced = True
                        break
                    if not replaced:
                        rows.append(row)
                cur.execute(
                    f"INSERT INTO {self.table} "
                    f"(thread_id, checkpoint_ns, checkpoint_id, writes, created_at) "
                    f"VALUES (?, ?, ?, ?, ?) "
                    f"ON CONFLICT(thread_id, checkpoint_ns, checkpoint_id) "
                    f"DO UPDATE SET writes = excluded.writes",
                    (thread_id, ns, checkpoint_id, _encode_writes(_sort_writes(rows)), _now()),
                )
                self.conn.commit()
            finally:
                cur.close()

    def delete_thread(self, thread_id: str) -> None:
        """删掉一个线程（task）的全部检查点；tasks / task_steps 的历史记录不受影响。"""
        with self.lock:
            self.setup()
            self.conn.execute(f"DELETE FROM {self.table} WHERE thread_id = ?", (str(thread_id),))
            self.conn.commit()

    # -- async 接口：引擎是同步的，明确不支持 ------------------------------

    async def aget_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        raise NotImplementedError(_AIO_ERROR_MSG)

    async def alist(
        self,
        config: RunnableConfig | None,
        *,
        filter: dict[str, Any] | None = None,
        before: RunnableConfig | None = None,
        limit: int | None = None,
    ) -> Any:
        raise NotImplementedError(_AIO_ERROR_MSG)

    async def aput(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions,
    ) -> RunnableConfig:
        raise NotImplementedError(_AIO_ERROR_MSG)

    async def aput_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        raise NotImplementedError(_AIO_ERROR_MSG)


# ------------------------------------------------------------------ 连接 / 工具


def connect(path: str | Path | None = None) -> sqlite3.Connection:
    """业务库的读写连接（WAL + 外键 + 行按列名取 + ``check_same_thread=False``）。

    检查点表和业务表共库，连接必须能被多个线程共用（引擎后台线程 + 接口层 SSE 轮询）。
    """
    p = config.db_path(path).resolve()
    if not p.exists():
        raise FileNotFoundError(f"数据库不存在：{p}（先执行 ops-agent init-db）")
    conn = sqlite3.connect(p, isolation_level=None, check_same_thread=False, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def ensure_schema(path: str | Path | None = None) -> Path:
    """幂等建 ``engine_checkpoints``：应用启动时调一次。

    刻意**不**进 ``db.init_db``：``ops-agent init-db`` 的 8 张业务表口径、
    ``tests/test_db.py`` 的表集合断言、以及 init-db 输出的表数都不受影响。
    """
    con = connect(path)
    try:
        SqliteCheckpointer(con).setup()
    finally:
        con.close()
    return db_path(path)


def db_path(path: str | Path | None = None) -> Path:
    """库文件路径（与 ``ops_agent.config`` 同一口径）。"""
    return config.db_path(path)


def checkpoint_exists(path: str | Path | None = None, *, thread_id: str) -> bool:
    """这个线程（task）在检查点表里有没有任何记录。"""
    con = connect(path)
    try:
        SqliteCheckpointer(con).setup()
        row = con.execute(
            f"SELECT 1 FROM {TABLE} WHERE thread_id = ? LIMIT 1", (str(thread_id),)
        ).fetchone()
        return row is not None
    finally:
        con.close()


def waiting_threads(path: str | Path | None = None) -> list[str]:
    """还挂在 ``interrupt()`` 上的线程 id 列表（= 还在等审批的任务）。

    判定口径：线程**最新一条**检查点的 pending writes 里有 ``__interrupt__`` 写操作。
    服务重启后用它找出「能续跑、不该重跑」的任务。
    """
    con = connect(path)
    try:
        saver = SqliteCheckpointer(con)
        with saver.lock:
            saver.setup()
            cur = saver.conn.cursor()
            try:
                # 按 checkpoint_id 升序扫一遍，字典里后写的覆盖先写的 → 每个线程只剩最新一条
                latest = {
                    (str(row["thread_id"]), str(row["checkpoint_ns"])): str(row["checkpoint_id"])
                    for row in cur.execute(
                        f"SELECT thread_id, checkpoint_ns, checkpoint_id FROM {TABLE} "
                        f"ORDER BY thread_id, checkpoint_ns, checkpoint_id"
                    ).fetchall()
                }
            finally:
                cur.close()
        waiting: list[str] = []
        for (thread_id, ns), checkpoint_id in latest.items():
            tup = saver.get_tuple(
                {"configurable": {"thread_id": thread_id, "checkpoint_ns": ns, "checkpoint_id": checkpoint_id}}
            )
            if tup is not None and any(channel == "__interrupt__" for _, channel, _ in tup.pending_writes):
                waiting.append(thread_id)
        return sorted(waiting, key=lambda value: int(value) if value.isdigit() else value)
    finally:
        con.close()
