"""总览数据：服务器卡片（在线状态 / CPU / 内存 / 磁盘）+ 待处理告警。

依据：docs/垂直Agent开发方案.md §页面设计 1 ——
「总览：服务器卡片（在线状态、CPU/内存/磁盘）+ 待处理告警——客户打开先看到『机器都好着』」。

数据来源（全部是后端 API 组装，前端不做业务判断）：
- 服务器清单：``servers`` 表（按租户过滤）；
- 指标与在线状态：``ops_agent.metrics`` 的采集快照（见该模块说明，不进 db）；
- 待处理告警：**派生**，不新增表——
  ① 主机失联（快照里最近一次采集失败）；
  ② 命令执行失败（``audit_logs.result`` 非 ok，窗口内按「服务器 + 命令」聚合）。

状态口径（页面直接展示，不在前端算）：
- ``online``   最近一次采集成功，且 CPU/内存/磁盘都低于阈值；
- ``degraded`` 采集成功但任一指标越过阈值（CPU≥85% / 内存≥90% / 磁盘≥90%）；
- ``offline``  最近一次采集失败（SSH 不通、超时、输出无法解析）；
- ``unknown``  还没有采集数据。

硬边界（租户隔离）：
- ``build_overview`` 的每一条查询都带 ``WHERE tenant_id = ?``，**没有不过滤的分支**；
  无租户的调用直接抛 ``ValueError``，由接口层翻成 403（servers / audit_logs 都是多租户数据，
  宁可报错也不能把别家租户的机器和命令记录混在下发的 payload 里）。
- 指标快照是全局文件、按 ``server_id`` 建索引，但只遍历本租户的服务器行取样本，
  别家租户的机器即使有指标也不会出现在响应里。
"""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

from . import config, db, metrics

__all__ = ["build_overview", "THRESHOLDS", "STATUS_TEXT"]

#: 越线即「负载偏高」（degraded），阈值写死在这里，页面只负责上色
THRESHOLDS: dict[str, float] = {"cpu_percent": 85.0, "memory_percent": 90.0, "disk_percent": 90.0}

STATUS_TEXT = {
    "online": "在线",
    "degraded": "负载偏高",
    "offline": "离线",
    "unknown": "未采集",
}

METRICS_STATUS_TEXT = {
    "ok": "指标正常",
    "stale": "数据已过期",
    "missing": "尚未采集",
    "error": "采集失败",
}

#: audit_logs.result 里这些值算「成功」，其余（failed / denied / error / 空）都进告警
SUCCESS_RESULTS = {"ok", "success", "done", "0"}


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _parse_iso(value: Any) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    text = value.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _server_status(sample: Mapping[str, Any] | None) -> str:
    if not sample:
        return "unknown"
    if not sample.get("ok"):
        return "offline"
    for key, limit in THRESHOLDS.items():
        value = sample.get(key)
        if isinstance(value, (int, float)) and value >= limit:
            return "degraded"
    return "online"


def _alert_window_hours() -> int:
    try:
        return max(1, int(os.environ.get("OPS_AGENT_ALERT_WINDOW_HOURS", "24")))
    except ValueError:
        return 24


def _list_servers(con: sqlite3.Connection, tenant_id: int) -> list[sqlite3.Row]:
    """本租户的服务器（按 id 升序）。

    租户隔离在数据层强制：``tenant_id`` 是必传的隔离键，不存在「不过滤」的分支——
    无租户的调用在 :func:`build_overview` 入口就被拒掉，不让它退化成全表扫描。
    """
    return list(
        con.execute(
            "SELECT id, tenant_id, name, host, port, ssh_user FROM servers "
            "WHERE tenant_id = ? ORDER BY id",
            (int(tenant_id),),
        )
    )


def _failed_commands(
    con: sqlite3.Connection, tenant_id: int, since: str, limit: int = 200
) -> list[sqlite3.Row]:
    """本租户窗口内失败的命令记录（告警的数据源）；时间窗之外和别家租户一律不读。"""
    rows = list(
        con.execute(
            "SELECT id, server_id, command, result, created_at FROM audit_logs "
            "WHERE tenant_id = ? AND created_at >= ? ORDER BY created_at DESC LIMIT ?",
            (int(tenant_id), since, limit),
        )
    )
    return [r for r in rows if str(r["result"] or "").strip().lower() not in SUCCESS_RESULTS]


def _command_alerts(
    rows: list[sqlite3.Row], server_names: Mapping[int, str], offline_ids: set[int]
) -> list[dict[str, Any]]:
    """按「服务器 + 命令」聚合窗口内的失败记录：同一条命令反复失败只算一条告警。"""
    grouped: dict[tuple[int | None, str], dict[str, Any]] = {}
    for row in rows:
        server_id = row["server_id"]
        if server_id in offline_ids:
            continue  # 机器都失联了，命令失败是同一个根因，只报「主机失联」
        key = (server_id, str(row["command"] or "").strip())
        entry = grouped.get(key)
        if entry is None:
            grouped[key] = {
                "id": f"audit-{row['id']}",
                "level": "warning",
                "kind": "command_failed",
                "title": "命令执行失败",
                "detail": f"{row['command']} → {row['result']}",
                "server_id": server_id,
                "server": server_names.get(server_id) if server_id is not None else None,
                "created_at": row["created_at"],
                "count": 1,
            }
            continue
        entry["count"] += 1
    alerts = list(grouped.values())
    for alert in alerts:
        if alert["count"] > 1:
            alert["detail"] = f"{alert['detail']}（窗口内失败 {alert['count']} 次）"
    return alerts


def build_overview(
    tenant_id: int | None,
    *,
    db_path: str | None = None,
    snapshot: Mapping[str, Any] | None = None,
    now: datetime | None = None,
    user: object | None = None,
) -> dict[str, Any]:
    """组装总览页 payload（**只组装该租户看到的东西**）。

    ``tenant_id`` 是多租户隔离键，来自会话（接口层 ``Depends(auth.current_user)``），
    不接受前端传入；为空直接抛 ``ValueError``，不做「不过滤就返回全部」的兜底——
    那等于把别家租户的机器和命令记录一并下发。

    ``db_path`` / ``snapshot`` 仅供测试注入；生产走 config 默认库 + 采集快照文件。
    库文件不存在时抛 ``FileNotFoundError``（接口层翻成 503 并给操作指引）。

    ``user`` 仅供接口层传入会话用户以设 Postgres RLS 租户上下文（卡 t_c5e1bac0 缺陷 B）：
    传入则对连接调 :func:`ops_agent.api.tenant_scope.scope_connection`（SQLite 下空操作，
    Postgres 下 ``set_tenant`` 让 ``servers`` / ``audit_logs`` 的 RLS 放行本租户行）；
    不传（测试直接调 ``build_overview(tenant_id, ...)``）则跳过，行为与之前逐字一致。
    """
    if tenant_id is None:
        raise ValueError("tenant_id is required (multi-tenant isolation key)")
    moment = now or datetime.now(timezone.utc)
    snap = snapshot if snapshot is not None else metrics.read_snapshot()
    samples = snap.get("samples") or {}
    stale_after = config.metrics_stale_seconds()

    con = db.connect_readonly(db_path)
    try:
        if user is not None:
            # 延迟导入：本模块是核心数据层，顶层 ``from .api.tenant_scope import`` 会经
            # ``ops_agent/api/__init__.py`` 拉起整条 api 子模块链，与 ``api.overview``
            # 反向依赖本模块形成循环导入。请求期调用时 api 包已加载完毕，懒导入安全。
            from .api.tenant_scope import scope_connection

            scope_connection(con, user)
        server_rows = _list_servers(con, tenant_id)
        since = _iso(moment - timedelta(hours=_alert_window_hours()))
        failed = _failed_commands(con, tenant_id, since)
    finally:
        con.close()

    servers: list[dict[str, Any]] = []
    alerts: list[dict[str, Any]] = []
    names: dict[int, str] = {}

    for row in server_rows:
        server_id = int(row["id"])
        name = row["name"] or row["host"] or f"server-{server_id}"
        names[server_id] = name
        sample = samples.get(str(server_id))
        status = _server_status(sample)

        collected_at = sample.get("collected_at") if sample else None
        stamp = _parse_iso(collected_at)
        if not sample:
            metrics_status = "missing"
            metrics_message = "尚未采集：运行 ops-agent collect"
        elif not sample.get("ok"):
            metrics_status = "error"
            metrics_message = str(sample.get("error") or "采集失败")
        elif stamp is not None and (moment - stamp) > timedelta(seconds=stale_after):
            metrics_status = "stale"
            metrics_message = f"快照超过 {stale_after} 秒没刷新（最后一次采集：{collected_at}）"
        else:
            metrics_status = "ok"
            metrics_message = None

        servers.append(
            {
                "id": server_id,
                "name": name,
                "host": row["host"],
                "port": int(row["port"] or 22),
                "ssh_user": row["ssh_user"],
                "status": status,
                "status_text": STATUS_TEXT[status],
                "cpu_percent": sample.get("cpu_percent") if sample and sample.get("ok") else None,
                "memory_percent": sample.get("memory_percent") if sample and sample.get("ok") else None,
                "disk_percent": sample.get("disk_percent") if sample and sample.get("ok") else None,
                "uptime_seconds": sample.get("uptime_seconds") if sample and sample.get("ok") else None,
                "collected_at": collected_at,
                "metrics_status": metrics_status,
                "metrics_status_text": METRICS_STATUS_TEXT[metrics_status],
                "metrics_message": metrics_message,
                "alerts": 0,
            }
        )

    offline_ids = {s["id"] for s in servers if s["status"] == "offline"}
    for server in servers:
        if server["status"] != "offline":
            continue
        sample = samples.get(str(server["id"])) or {}
        alerts.append(
            {
                "id": f"server-{server['id']}-unreachable",
                "level": "critical",
                "kind": "host_unreachable",
                "title": "主机失联",
                "detail": str(sample.get("error") or "最近一次采集失败"),
                "server_id": server["id"],
                "server": server["name"],
                "created_at": sample.get("collected_at") or _iso(moment),
                "count": 1,
            }
        )

    alerts.extend(_command_alerts(failed, names, offline_ids))
    alerts.sort(key=lambda a: (str(a.get("created_at") or ""), a["id"]), reverse=True)

    counts = {s["id"]: 0 for s in servers}
    for alert in alerts:
        if alert["server_id"] in counts:
            counts[alert["server_id"]] += 1
    for server in servers:
        server["alerts"] = counts[server["id"]]

    summary = {
        "servers_total": len(servers),
        "online": sum(1 for s in servers if s["status"] == "online"),
        "degraded": sum(1 for s in servers if s["status"] == "degraded"),
        "offline": sum(1 for s in servers if s["status"] == "offline"),
        "unknown": sum(1 for s in servers if s["status"] == "unknown"),
        "alerts": len(alerts),
        "critical": sum(1 for a in alerts if a["level"] == "critical"),
        "warning": sum(1 for a in alerts if a["level"] == "warning"),
    }

    warnings: list[str] = []
    collector_status = snap.get("status", "never")
    if collector_status == "corrupt":
        warnings.append(str(snap.get("message") or "指标快照无法读取"))
    elif collector_status == "never":
        warnings.append("还没有采集数据：运行 ops-agent collect 采集一次（页面会显示真实 CPU/内存/磁盘）")
    elif summary["unknown"]:
        warnings.append(f"{summary['unknown']} 台服务器还没有采集数据：运行 ops-agent collect")

    return {
        "generated_at": _iso(moment),
        "tenant_id": tenant_id,
        "data_status": "empty" if not servers else "ok",
        "summary": summary,
        "servers": servers,
        "alerts": alerts,
        "collector": {
            "status": collector_status,
            "updated_at": snap.get("updated_at"),
            "path": snap.get("path"),
            "message": snap.get("message"),
            "stale_after_seconds": stale_after,
        },
        "warnings": warnings,
    }
