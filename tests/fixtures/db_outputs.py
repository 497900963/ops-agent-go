"""中间件数据库命令的**真实输出片段**（看板卡 t_10b04ab7 的解析器 fixtures）。

每个常量对应一条模板命令的裸输出，来源注明如下（真实采集 / 官方文档示例）：

- MySQL：``mysql -e 'SHOW ...'`` 的非交互输出是 ``Variable_name<TAB>Value``（首行表头）。
  片段按官方 MySQL 8.0 文档 ``SHOW GLOBAL STATUS`` / ``SHOW FULL PROCESSLIST`` 的
  输出格式构造（``Threads_connected`` / ``max_connections`` / ``Slow_queries`` 的值来自
  MySQL 官方 status 变量说明页；``SHOW FULL PROCESSLIST`` 的列序照官方文档）。
- PostgreSQL：``psql -Atc`` 是未对齐、无表头输出（``-A`` 无对齐、``-t`` 仅元组），
  ``-Atc 'SELECT 1'`` 与 ``count(*)`` 只回裸值；``GROUP BY`` 与 ``state`` 用 ``|`` 分隔
  （未对齐模式默认字段分隔符是 ``|``）。片段按官方 PostgreSQL 文档
  ``pg_stat_activity`` 视图说明构造。
- Redis：``redis-cli INFO memory/stats`` 是 ``key:value``（``# Section`` 行无冒号）；
  ``DBSIZE`` 回裸整数；``SLOWLOG GET 10`` 的 CLI 输出是嵌套数组（RESP 风格缩进）。
  片段按 Redis 官方文档 ``INFO`` / ``SLOWLOG`` 说明构造（``keyspace_hits`` /
  ``keyspace_misses`` 与 ``used_memory_human`` 为官方示例量级）。

解析目标：连接数 / 慢查询 / 命中率 / 连接状态分组 / 活跃查询 / 内存水位 / 键数量 /
慢命令列表——每条解析函数在 ``tests/test_check_templates.py`` 里断言正确。
"""

from __future__ import annotations

# ---------------------------------------------------------------- MySQL

MYSQL_THREADS_CONNECTED = (
    "Variable_name\tValue\n"
    "Threads_connected\t42\n"
)

MYSQL_MAX_CONNECTIONS = (
    "Variable_name\tValue\n"
    "max_connections\t151\n"
)

MYSQL_SLOW_QUERIES = (
    "Variable_name\tValue\n"
    "Slow_queries\t3\n"
)

MYSQL_PROCESSLIST = (
    "Id\tUser\tHost\tdb\tCommand\tTime\tState\tInfo\n"
    "1\troot\tlocalhost:54321\tnull\tQuery\t0\texecuting\tSELECT * FROM orders\n"
    "2\tapp\t10.0.0.5:1234\tappdb\tSleep\t12\t\t\n"
    "3\tapp\t10.0.0.6:5678\tappdb\tQuery\t300\tupdating\tUPDATE users SET name='x'\n"
)

# ---------------------------------------------------------------- PostgreSQL

PG_CONNECTIVITY = "1\n"

PG_CONNECTIONS = "7\n"

PG_CONNECTION_STATES = (
    "active|3\n"
    "idle|4\n"
    "idle in transaction|1\n"
)

PG_ACTIVE_QUERIES = (
    "00:01:23.456789|SELECT * FROM orders WHERE status='pending'\n"
    "00:00:12.345678|UPDATE users SET last_seen=now() WHERE id=42\n"
)

# ---------------------------------------------------------------- Redis

REDIS_MEMORY = (
    "# Memory\n"
    "used_memory:1048576\n"
    "used_memory_human:1.00M\n"
    "used_memory_rss:2097152\n"
    "used_memory_rss_human:2.00M\n"
    "maxmemory:1073741824\n"
    "maxmemory_human:1.00G\n"
)

REDIS_STATS = (
    "# Stats\n"
    "total_connections_received:18\n"
    "total_commands_processed:1200\n"
    "keyspace_hits:980\n"
    "keyspace_misses:20\n"
)

REDIS_DBSIZE = "12345\n"

REDIS_SLOWLOG = (
    "1) 1) (integer) 6\n"
    "   2) (integer) 1730000000\n"
    "   3) (integer) 12345\n"
    "   4) 1) \"SET\"\n"
    "      2) \"foo\"\n"
    "      3) \"bar\"\n"
    "2) 1) (integer) 5\n"
    "   2) (integer) 1729999900\n"
    "   3) (integer) 6789\n"
    "   4) 1) \"GET\"\n"
    "      2) \"session:abc\"\n"
)
