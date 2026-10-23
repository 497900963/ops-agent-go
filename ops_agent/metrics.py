"""服务器指标采集：在线状态 + CPU / 内存 / 磁盘。

依据：docs/垂直Agent开发方案.md §页面设计 1 —— 总览页的服务器卡片要展示
「在线状态、CPU/内存/磁盘」。

为什么不加表：docs/垂直Agent数据库-SQLite模式.md §表结构 只有 7 张表（servers 表
没有指标列），本卡不改表结构，采集结果落**数据目录下的单文件快照**
``~/.ops-agent/metrics.json``（0600、原子替换），页面接口读快照。

采集方式：对每台服务器用专用运维账号跑**一条只读命令**（/proc/stat、/proc/meminfo、
df -P /、/proc/uptime），SSH 走 ``BatchMode=yes``（不交互、不弹密码），超时即记为
「采集失败」。整个过程没有任何写操作，符合「只读排查、全量审计」的产品口径。

用法：
    ops-agent collect            # 采集一次并刷新快照（页面随即读到新数据）
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from . import config

__all__ = [
    "PROBE_SCRIPT",
    "SNAPSHOT_VERSION",
    "SAMPLE_FIELDS",
    "ProbeError",
    "parse_probe_output",
    "probe_server",
    "collect",
    "snapshot_path",
    "read_snapshot",
    "write_snapshot",
]

SNAPSHOT_VERSION = 1

#: 一条命令拿全部指标。只用 POSIX sh + /proc，不依赖 python、不装任何 agent。
#: CPU 用 /proc/stat 两次采样（间隔 1s）算占用率；内存用 MemAvailable；磁盘取挂载点 /。
PROBE_SCRIPT = r"""
set -e
read_cpu() {
  # idle 计入 iowait（等待 IO 的时间不算 CPU 忙）
  awk '/^cpu /{idle=$5+$6; total=0; for (i=2; i<=NF; i++) total+=$i; print total, idle; exit}' /proc/stat
}
set -- $(read_cpu); t1=$1; i1=$2
sleep 1
set -- $(read_cpu); t2=$1; i2=$2
awk -v t1="$t1" -v i1="$i1" -v t2="$t2" -v i2="$i2" 'BEGIN{
  dt = t2 - t1; di = i2 - i1;
  if (dt <= 0) exit 0
  printf "CPU_PERCENT=%.1f\n", (1 - di / dt) * 100
}'
awk '/^MemTotal:/{t=$2} /^MemAvailable:/{a=$2} END{
  if (t <= 0) { print "MEMORY_PERCENT=0"; exit }
  printf "MEMORY_PERCENT=%.1f\n", (t - a) / t * 100
}' /proc/meminfo
df -P / | awk 'NR==2{gsub("%","",$5); printf "DISK_PERCENT=%s\n", $5}'
awk '{printf "UPTIME_SECONDS=%d\n", $1}' /proc/uptime
"""

#: 快照里每条样本的字段（页面接口直接透出，不再二次加工）
SAMPLE_FIELDS = (
    "server_id",
    "ok",
    "error",
    "cpu_percent",
    "memory_percent",
    "disk_percent",
    "uptime_seconds",
    "collected_at",
)


class ProbeError(RuntimeError):
    """采集失败（SSH 不可达 / 输出无法解析）。错误文案直接给页面展示。"""


def snapshot_path() -> Path:
    """快照文件位置：``OPS_AGENT_METRICS`` > ``~/.ops-agent/metrics.json``。"""
    return config.metrics_path()


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_probe_output(text: str) -> dict[str, float]:
    """解析 ``KEY=VALUE`` 行；缺字段或缺 CPU 直接报错（不猜默认值）。"""
    values: dict[str, float] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or "=" not in line:
            continue
        key, _, raw = line.partition("=")
        key = key.strip()
        if key not in {"CPU_PERCENT", "MEMORY_PERCENT", "DISK_PERCENT", "UPTIME_SECONDS"}:
            continue
        try:
            values[key] = float(raw.strip())
        except ValueError as exc:
            raise ProbeError(f"采集输出无法解析：{key}={raw!r}") from exc
    missing = {"CPU_PERCENT", "MEMORY_PERCENT", "DISK_PERCENT"} - values.keys()
    if missing:
        raise ProbeError(f"采集输出缺少字段：{', '.join(sorted(missing))}")
    return {
        "cpu_percent": round(min(max(values["CPU_PERCENT"], 0.0), 100.0), 1),
        "memory_percent": round(min(max(values["MEMORY_PERCENT"], 0.0), 100.0), 1),
        "disk_percent": round(min(max(values["DISK_PERCENT"], 0.0), 100.0), 1),
        "uptime_seconds": int(values.get("UPTIME_SECONDS") or 0),
    }


def ssh_argv(server: Mapping[str, Any], timeout: float) -> list[str]:
    """只读探测用的 ssh 命令：BatchMode（不交互）、连接超时、端口取自 servers 表。"""
    host = str(server.get("host") or "").strip()
    user = str(server.get("ssh_user") or "").strip()
    port = int(server.get("port") or 22)
    target = f"{user}@{host}" if user else host
    return [
        "ssh",
        "-o", "BatchMode=yes",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", f"ConnectTimeout={max(1, int(timeout))}",
        "-p", str(port),
        target,
        "sh -s",
    ]


Runner = Callable[[Sequence[str], str, float], str]


def _run_ssh(argv: Sequence[str], script: str, timeout: float) -> str:
    """执行 ssh，把脚本从 stdin 送进去；任何失败都翻成 ProbeError（文案给页面用）。"""
    try:
        proc = subprocess.run(
            list(argv),
            input=script,
            capture_output=True,
            text=True,
            timeout=timeout + 5,
            check=False,
        )
    except FileNotFoundError as exc:  # 本机没装 ssh 客户端
        raise ProbeError("本机没有 ssh 客户端，无法采集") from exc
    except subprocess.TimeoutExpired as exc:
        raise ProbeError(f"连接超时（>{int(timeout)}s）") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        reason = detail[-1] if detail else f"ssh 退出码 {proc.returncode}"
        raise ProbeError(reason[:200])
    return proc.stdout


def probe_server(
    server: Mapping[str, Any],
    *,
    timeout: float = 6.0,
    runner: Runner | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """采集单台服务器；成功与失败都返回一条样本（失败样本带 error 文案）。"""
    run = runner or _run_ssh
    stamp = _iso(now or utc_now())
    base: dict[str, Any] = {
        "server_id": int(server["id"]),
        "ok": False,
        "error": None,
        "cpu_percent": None,
        "memory_percent": None,
        "disk_percent": None,
        "uptime_seconds": None,
        "collected_at": stamp,
    }
    try:
        output = run(ssh_argv(server, timeout), PROBE_SCRIPT, timeout)
        base.update(parse_probe_output(output))
        base["ok"] = True
    except ProbeError as exc:
        base["error"] = str(exc)
    except Exception as exc:  # 采集器自身异常也不能让整页 500
        base["error"] = f"采集异常：{exc}"
    return base


def collect(
    servers: Iterable[Mapping[str, Any]],
    *,
    timeout: float = 6.0,
    runner: Runner | None = None,
    workers: int = 8,
    now: datetime | None = None,
) -> dict[str, Any]:
    """并发采集多台服务器，返回可直接落盘的快照结构。"""
    rows = list(servers)
    stamp = _iso(now or utc_now())
    if not rows:
        return {"version": SNAPSHOT_VERSION, "updated_at": stamp, "samples": {}}
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(rows)))) as pool:
        samples = list(
            pool.map(
                lambda s: probe_server(s, timeout=timeout, runner=runner, now=now),
                rows,
            )
        )
    return {
        "version": SNAPSHOT_VERSION,
        "updated_at": stamp,
        "samples": {str(s["server_id"]): s for s in samples},
    }


def read_snapshot(path: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    """读快照；文件不存在 / 损坏都返回空快照 + status，不抛异常（页面据此显示空状态）。"""
    target = Path(path).expanduser() if path is not None else snapshot_path()
    empty = {"version": SNAPSHOT_VERSION, "updated_at": None, "samples": {}, "status": "never", "message": None, "path": str(target)}
    if not target.exists():
        return empty
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {**empty, "status": "corrupt", "message": f"指标快照无法读取：{exc}"}
    samples = raw.get("samples")
    if not isinstance(samples, dict):
        return {**empty, "status": "corrupt", "message": "指标快照格式不正确（缺 samples）"}
    return {
        "version": raw.get("version", SNAPSHOT_VERSION),
        "updated_at": raw.get("updated_at"),
        "samples": {str(k): v for k, v in samples.items() if isinstance(v, dict)},
        "status": "ok",
        "message": None,
        "path": str(target),
    }


def write_snapshot(snapshot: Mapping[str, Any], path: str | os.PathLike[str] | None = None) -> Path:
    """原子写快照（tmp + os.replace，0600）：页面不会读到半个文件。"""
    target = Path(path).expanduser() if path is not None else snapshot_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": snapshot.get("version", SNAPSHOT_VERSION),
        "updated_at": snapshot.get("updated_at") or _iso(utc_now()),
        "samples": snapshot.get("samples", {}),
    }
    tmp = target.with_name(f"{target.name}.{os.getpid()}.{int(time.time()*1000)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
    return target
