"""骨架期的示例数据。

真实数据由 SQLite 模式（docs/垂直Agent数据库-SQLite模式.md）的表结构接管：
servers / audit_logs / tasks / task_steps。这里只为把页面与接口接通，
不引入任何新的数据模型——字段名与数据库文档保持一致。
"""

from __future__ import annotations

STEP_DELAY = 0.6  # 演示用：每步间隔，模拟执行耗时

SERVERS = [
    {
        "id": 1,
        "name": "prod-web-01",
        "host": "10.0.1.11",
        "status": "online",
        "cpu": 23,
        "memory": 48,
        "disk": 61,
        "uptime": "126 天",
        "os": "Ubuntu 22.04",
    },
    {
        "id": 2,
        "name": "prod-web-02",
        "host": "10.0.1.12",
        "status": "online",
        "cpu": 31,
        "memory": 55,
        "disk": 58,
        "uptime": "126 天",
        "os": "Ubuntu 22.04",
    },
    {
        "id": 3,
        "name": "prod-db-01",
        "host": "10.0.2.21",
        "status": "degraded",
        "cpu": 74,
        "memory": 82,
        "disk": 91,
        "uptime": "41 天",
        "os": "Ubuntu 22.04",
    },
    {
        "id": 4,
        "name": "staging-01",
        "host": "10.0.3.31",
        "status": "offline",
        "cpu": 0,
        "memory": 0,
        "disk": 0,
        "uptime": "—",
        "os": "Debian 12",
    },
]

ALERTS = [
    {
        "id": 101,
        "server": "prod-db-01",
        "level": "critical",
        "title": "磁盘使用率 91%",
        "detail": "/var/lib/postgresql 剩余 8.4 GB，按当前写入速度约 3 天写满。",
        "created_at": "2026-10-23T09:12:00+00:00",
    },
    {
        "id": 102,
        "server": "prod-db-01",
        "level": "warning",
        "title": "慢查询数上升",
        "detail": "近 1 小时 pg_stat_statements 中 >2s 查询 37 条，高于基线 5 条。",
        "created_at": "2026-10-23T08:40:00+00:00",
    },
    {
        "id": 103,
        "server": "staging-01",
        "level": "warning",
        "title": "主机失联 26 分钟",
        "detail": "SSH 探测连续 3 次失败，最后一次成功 08:06。",
        "created_at": "2026-10-23T08:32:00+00:00",
    },
]

AUDIT_LOGS = [
    {
        "id": 9001,
        "created_at": "2026-10-23T09:14:22+00:00",
        "user": "ops@customer",
        "server": "prod-db-01",
        "command": "df -h /var/lib/postgresql",
        "result": "ok",
        "summary": "只读检查，返回磁盘占用 91%",
    },
    {
        "id": 9002,
        "created_at": "2026-10-23T09:14:55+00:00",
        "user": "ops@customer",
        "server": "prod-db-01",
        "command": "du -sh /var/lib/postgresql/* | sort -h",
        "result": "ok",
        "summary": "定位到 pg_wal 目录 12 GB",
    },
    {
        "id": 9003,
        "created_at": "2026-10-23T09:16:10+00:00",
        "user": "agent",
        "server": "prod-db-01",
        "command": "sudo journalctl --vacuum-time=7d",
        "result": "ok",
        "summary": "审批通过后执行，释放 3.1 GB",
    },
    {
        "id": 9004,
        "created_at": "2026-10-23T09:17:02+00:00",
        "user": "agent",
        "server": "prod-db-01",
        "command": "systemctl reload postgresql",
        "result": "failed",
        "summary": "审批被拒绝，未执行",
    },
    {
        "id": 9005,
        "created_at": "2026-10-23T08:05:41+00:00",
        "user": "ops@customer",
        "server": "prod-web-01",
        "command": "systemctl status nginx",
        "result": "ok",
        "summary": "服务 active (running)，运行 126 天",
    },
    {
        "id": 9006,
        "created_at": "2026-10-23T08:06:12+00:00",
        "user": "ops@customer",
        "server": "prod-web-02",
        "command": "uptime",
        "result": "ok",
        "summary": "负载 0.42 / 0.38 / 0.31",
    },
    {
        "id": 9007,
        "created_at": "2026-10-23T08:31:58+00:00",
        "user": "agent",
        "server": "staging-01",
        "command": "ssh -o ConnectTimeout=5 ops@10.0.3.31 true",
        "result": "failed",
        "summary": "连接超时，已记入告警",
    },
    {
        "id": 9008,
        "created_at": "2026-10-23T07:58:03+00:00",
        "user": "ops@customer",
        "server": "prod-db-01",
        "command": "SELECT * FROM pg_stat_activity LIMIT 20",
        "result": "ok",
        "summary": "只读查询，发现 2 条长事务",
    },
]

# 演示排查脚本：needs_approval 的步骤会先弹审批卡
TRIAGE_SCRIPT = [
    {
        "action": "连接服务器",
        "command": "ssh ops@10.0.2.21 -p 22",
        "output": "已连接 prod-db-01（专用运维账号 ops，非 root）。",
        "status": "done",
    },
    {
        "action": "查看磁盘使用",
        "command": "df -h",
        "output": "Filesystem      Size  Used Avail Use% Mounted on\n/dev/sda1       100G   91G  8.4G  91% /\n/dev/sdb1       500G  210G  265G  42% /var/lib/postgresql",
        "status": "done",
    },
    {
        "action": "定位大文件",
        "command": "du -sh /var/lib/postgresql/* | sort -h | tail -5",
        "output": "1.1G  /var/lib/postgresql/15/base\n12G   /var/lib/postgresql/15/pg_wal\n18G   /var/lib/postgresql/15/pg_logical",
        "status": "done",
    },
    {
        "action": "清理系统日志",
        "command": "sudo journalctl --vacuum-time=7d",
        "output": "Vacuuming done, freed 3.1G of archived journals from /var/log/journal.",
        "status": "approval",
        "needs_approval": True,
        "risk": "会删除 7 天前的系统日志（不可恢复），预计释放 3.1 GB。",
    },
    {
        "action": "复核磁盘",
        "command": "df -h /",
        "output": "Filesystem      Size  Used Avail Use% Mounted on\n/dev/sda1       100G   88G  7.9G  88% /",
        "status": "done",
    },
]


def triage_steps() -> list[dict]:
    return [dict(step) for step in TRIAGE_SCRIPT]


def report(steps: list[dict]) -> dict:
    """排查报告：从执行步骤长出来（任务历史页的数据源）。"""
    executed = [s for s in steps if s.get("status") == "done"]
    skipped = [s for s in steps if s.get("status") == "skipped"]
    return {
        "conclusion": "根因：/var/log/journal 归档日志膨胀占用根分区；已清理并复核，磁盘回到 88%。",
        "executed": len(executed),
        "skipped": len(skipped),
        "next_action": "建议为 journald 配置 SystemMaxUse=2G，并把 pg_wal 归档策略改为 1 天。",
    }
