"""服务器指标采集：在线状态 + CPU / 内存 / 磁盘。

依据：docs/垂直Agent开发方案.md §页面设计 1 —— 总览页的服务器卡片要展示
「在线状态、CPU/内存/磁盘」。

为什么不加表：docs/垂直Agent数据库-SQLite模式.md §表结构 只有 7 张表（servers 表
没有指标列），本卡不改表结构，采集结果落**数据目录下的单文件快照**
``~/.ops-agent/metrics.json``（0600、原子替换），页面接口读快照。

采集方式：对每台服务器用专用运维账号跑**一条只读命令**（/proc/stat、/proc/meminfo、
df -P /、/proc/uptime），SSH 走 ``BatchMode=yes``（不交互、不弹密码），超时即记为
「采集失败」。整个过程没有任何写操作，符合「只读排查、全量审计」的产品口径——
采集**不写 audit_logs**（只读探测不是「操作」，与 ``ops-agent collect`` 同口径）。

三个触发口（共用同一个 :func:`run_collection`，所以摘要口径完全一致）：
- ``ops-agent collect``：CLI 手动一次；
- ``CollectionScheduler``：``serve`` 进程内的定时线程（默认 300s，
  ``OPS_AGENT_COLLECT_INTERVAL_SECONDS`` 可调，``0`` = 关闭）；
- ``POST /opsapi/overview/collect``：页面上「立即采集」。

采集范围：CLI 与定时线程按**全租户**采（快照是全局单文件、按 server_id 建索引，
要覆盖所有机器，与 ``ops-agent collect`` 的默认口径一致）；页面按钮按**调用方自己的
租户**采，并把结果并进已有快照（见 :func:`merge_snapshots`），既不把别家机器的指标
写进本机快照，也不把别的租户的样本从快照里抹掉。谁看数据都只看到自己租户的样本
（``ops_agent.overview.build_overview`` 按 tenant_id 过滤）。

并发口径：快照是单文件，同一次采集不能被两份写。多 worker（``uvicorn --workers N``）
是**不同进程**，进程内 ``threading.Lock`` 管不了，所以用数据目录下的锁文件
``collect.lock`` + ``flock(LOCK_EX|LOCK_NB)``（标准库，不加依赖、不加表）：抢不到锁
不排队、直接报 ``busy``，下一轮定时或下一次点击再试。

用法：
    ops-agent collect            # 采集一次并刷新快照（页面随即读到新数据）
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Generator, Iterable, Mapping, Sequence

from . import config

__all__ = [
    "PROBE_SCRIPT",
    "SNAPSHOT_VERSION",
    "SAMPLE_FIELDS",
    "DEFAULT_COLLECT_INTERVAL_SECONDS",
    "COLLECT_INTERVAL_ENV",
    "COLLECT_LOCK_FILENAME",
    "ProbeError",
    "parse_probe_output",
    "probe_server",
    "collect",
    "snapshot_path",
    "read_snapshot",
    "write_snapshot",
    "collect_interval_seconds",
    "collect_lock_path",
    "collect_lock",
    "servers_for_collection",
    "merge_snapshots",
    "run_collection",
    "CollectionScheduler",
]

logger = logging.getLogger("ops_agent.collect")

#: 定时采集间隔的默认值（秒）与开关名
DEFAULT_COLLECT_INTERVAL_SECONDS = 300
COLLECT_INTERVAL_ENV = "OPS_AGENT_COLLECT_INTERVAL_SECONDS"

#: 采集锁文件（与快照同目录；只用来抢锁，内容没有意义）
COLLECT_LOCK_FILENAME = "collect.lock"

#: 进程内串行化：同一进程里定时器线程和 API 线程也可能同时想采集。
#: 跨进程由 flock 兜（下面的 _FileLock），这里先挡同进程。
_process_lock = threading.Lock()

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


def collect_interval_seconds() -> int:
    """定时采集间隔（秒）。默认 300；``0`` = 关闭定时采集；负数与非法值一律按关闭/默认处理。

    每次读环境变量（不缓存）：测试和运维都能不重启就调。
    """
    raw = os.environ.get(COLLECT_INTERVAL_ENV)
    if raw is None or not raw.strip():
        return DEFAULT_COLLECT_INTERVAL_SECONDS
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_COLLECT_INTERVAL_SECONDS


def collect_lock_path() -> Path:
    """采集锁文件位置：``OPS_AGENT_COLLECT_LOCK`` > 数据目录下的 ``collect.lock``。

    锁文件与 db / 快照同目录（0600 数据目录），多 worker 共享同一个文件才挡得住重复采集。
    """
    override = os.environ.get("OPS_AGENT_COLLECT_LOCK")
    if override:
        return Path(override).expanduser()
    return config.data_dir() / COLLECT_LOCK_FILENAME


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


# ------------------------------------------------------------------ 触发口与并发
#
# ``run_collection`` 是 CLI / 定时线程 / 页面按钮三个触发口共用的实现，
# 所以三处的摘要字段口径完全一致（成功/失败台数 + 耗时）。


#: 文件锁的平台实现（POSIX = ``fcntl.flock``，Windows = ``msvcrt.locking``）
_fcntl: Any | None = None
_msvcrt: Any | None = None
if sys.platform.startswith("win"):
    _msvcrt = __import__("msvcrt")
else:
    _fcntl = __import__("fcntl")


def _flock_try_acquire(fd: int) -> bool:
    """非阻塞抢文件锁：POSIX 用 ``flock(LOCK_EX|LOCK_NB)``，Windows 用 ``msvcrt``。

    两个 fd 之间（同进程也算）会互斥——这正是我们要的多 worker 互斥语义。
    """
    try:
        if _fcntl is not None:
            _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
            return True
        if _msvcrt is None:  # pragma: no cover - 两个平台实现二选一，不应发生
            raise RuntimeError("没有可用的文件锁实现（fcntl / msvcrt 都缺）")
        # Windows 的 locking 只能锁「已经存在的字节」，空文件先垫一个
        if os.fstat(fd).st_size == 0:
            os.write(fd, b"\0")
            os.lseek(fd, 0, os.SEEK_SET)
        _msvcrt.locking(fd, _msvcrt.LK_NBLCK, 1)
        return True
    except OSError:
        return False


def _flock_release(fd: int) -> None:
    try:
        if _fcntl is not None:
            _fcntl.flock(fd, _fcntl.LOCK_UN)
        elif _msvcrt is not None and os.fstat(fd).st_size > 0:
            _msvcrt.locking(fd, _msvcrt.LK_UNLCK, 1)
    except OSError:
        pass  # 解锁失败不影响正确性：fd 关闭 / 进程退出都会释放


@contextmanager
def collect_lock(path: str | os.PathLike[str] | None = None) -> Generator[bool, None, None]:
    """非阻塞地抢「采集独占权」，yield 抢到与否。

    - 抢到 → ``yield True``，退出 with 时自动释放；
    - 抢不到 → ``yield False``，**不排队不重试**：调用方直接报 ``busy``，等下一轮。

    两道锁都非阻塞：进程内 ``threading.Lock``（同一个 worker 里定时器线程 vs API 线程），
    跨进程 ``flock``（``uvicorn --workers N`` 是不同进程，进程内锁管不到）。
    锁文件打不开会抛 ``OSError``，由调用方翻成 503。
    """
    if not _process_lock.acquire(blocking=False):
        yield False
        return
    try:
        target = Path(path).expanduser() if path is not None else collect_lock_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(target), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            yield _flock_try_acquire(fd)
        finally:
            _flock_release(fd)
            try:
                os.close(fd)
            except OSError:
                pass
    finally:
        _process_lock.release()


def servers_for_collection(
    con: sqlite3.Connection, tenant_id: int | None = None
) -> list[dict[str, Any]]:
    """待采集的服务器清单（只要 ssh 连接四要素）。

    ``tenant_id`` 为空 = 全租户（``ops-agent collect`` 与定时采集的默认口径：快照是
    全局文件、按 server_id 建索引，需要覆盖所有机器）；传了就 ``WHERE tenant_id = ?``，
    页面接口走这个分支，不把别家机器的 host / 指标写进本机快照。
    """
    if tenant_id is None:
        rows = con.execute("SELECT id, name, host, port, ssh_user FROM servers ORDER BY id")
    else:
        rows = con.execute(
            "SELECT id, name, host, port, ssh_user FROM servers WHERE tenant_id = ? ORDER BY id",
            (int(tenant_id),),
        )
    return [dict(row) for row in rows]


def merge_snapshots(existing: Mapping[str, Any], new: Mapping[str, Any]) -> dict[str, Any]:
    """把本次采集并进已有快照：只覆盖自己采到的 ``server_id``，别家的样本保留。

    快照是全局单文件、按 server_id 建索引，但页面接口是**按调用方租户**采的；
    不合并的话，A 租户点一次「立即采集」就会把 B 租户的指标从快照里抹掉。
    """
    merged: dict[str, Any] = {
        "version": SNAPSHOT_VERSION,
        "updated_at": new.get("updated_at") or _iso(utc_now()),
        "samples": {
            str(k): v for k, v in (existing.get("samples") or {}).items() if isinstance(v, dict)
        },
    }
    merged["samples"].update(
        {str(k): v for k, v in (new.get("samples") or {}).items() if isinstance(v, dict)}
    )
    return merged


def _finalize(
    result: dict[str, Any],
    started: float,
    *,
    status: str,
    error: str | None,
    extra: Mapping[str, Any] | None = None,
) -> None:
    result["status"] = status
    result["error"] = error
    result["finished_at"] = _iso(utc_now())
    result["duration_seconds"] = round(max(0.0, time.monotonic() - started), 3)
    if extra:
        result.update(extra)


def run_collection(
    *,
    tenant_id: int | None = None,
    timeout: float = 6.0,
    runner: Runner | None = None,
    workers: int = 8,
    db_path: str | Path | None = None,
    snapshot_file: str | Path | None = None,
    lock_file: str | Path | None = None,
    acquire_lock: bool = True,
    now: datetime | None = None,
) -> dict[str, Any]:
    """采集一次 + 落快照，返回摘要。三个触发口（CLI / 定时器 / 页面按钮）共用。

    摘要字段：``status``（ok / partial / failed / busy / no_servers）、
    ``servers_total`` / ``ok`` / ``failed``（成功/失败台数）、``duration_seconds``（耗时）、
    ``started_at`` / ``finished_at`` / ``updated_at`` / ``path``、``tenant_id``。

    失败口径（验收：采集失败不影响服务，不抛 500）：
    - **单台**失败只记在该机器样本的 ``error`` 字段里（沿用 :func:`probe_server`），
      本次调用不抛异常，摘要里 ``status`` 变成 ``partial`` / ``failed``；
    - 只有两种情况往上抛：库不存在（``FileNotFoundError``）和快照写不进（``OSError``），
      接口层翻成 503——那是环境问题，不该伪装成「采集成功」。
    """
    target = Path(snapshot_file).expanduser() if snapshot_file is not None else snapshot_path()
    result: dict[str, Any] = {
        "status": "ok",
        "tenant_id": tenant_id,
        "started_at": _iso(now or utc_now()),
        "finished_at": None,
        "duration_seconds": 0.0,
        "servers_total": 0,
        "ok": 0,
        "failed": 0,
        "updated_at": None,
        "path": str(target),
        "error": None,
    }
    lock_cm: AbstractContextManager[bool] = (
        collect_lock(lock_file) if acquire_lock else contextlib.nullcontext(True)
    )
    started = time.monotonic()
    with lock_cm as locked:
        if not locked:
            _finalize(
                result,
                started,
                status="busy",
                error="已有采集正在进行，本次跳过（稍后再试）",
            )
            return result

        from . import db  # 延迟导入：避免无谓地把 sqlite-vec 一起拉进来

        try:
            con = db.connect_readonly(db_path)
        except FileNotFoundError:
            raise
        try:
            servers = servers_for_collection(con, tenant_id)
        finally:
            con.close()

        if not servers:
            _finalize(result, started, status="no_servers", error=None)
            return result

        fresh = collect(servers, timeout=timeout, runner=runner, workers=workers, now=now)
        samples = fresh["samples"]
        ok = sum(1 for s in samples.values() if s.get("ok"))
        failed = len(samples) - ok
        # 按租户采的时候要合并，别把其它租户已有的样本抹掉
        snapshot = fresh if tenant_id is None else merge_snapshots(read_snapshot(target), fresh)
        write_snapshot(snapshot, target)

        # 阈值触发排查钩子（看板卡 t_b50caf96）：采集完成、快照写盘后比对规则。
        # 钩子自身异常不影响采集结果——阈值判定失败只记日志，采集摘要照常返回。
        try:
            from . import patrol  # 延迟导入：避免把调度器连带拉进采集路径

            patrol.evaluate_thresholds(snapshot, now=now)
        except Exception:  # noqa: BLE001 —— 阈值判定是旁路，不能因为它把采集打挂
            logger.exception("阈值规则比对失败（不影响本次采集结果）")

        _finalize(
            result,
            started,
            status="ok" if failed == 0 else ("partial" if ok else "failed"),
            error=None,
            extra={
                "servers_total": len(samples),
                "ok": ok,
                "failed": failed,
                "updated_at": fresh.get("updated_at"),
            },
        )
        return result


class CollectionScheduler:
    """进程内定时采集：``serve`` 起来就挂着，默认每 300 秒跑一轮。

    - 为什么是线程而不是 asyncio task：采集走 subprocess(ssh) + ThreadPoolExecutor，
      放进事件循环会挡请求；放线程里，接口照常响应。
    - 多 worker 只有一份在采：:func:`run_collection` 内部抢 ``collect.lock``，
      抢不到的 worker 这一轮直接 ``busy`` 跳过，不会重复写快照。
    - 首轮延迟一个完整间隔（而不是启动就采）：启动期不塞一堆 SSH 探测；
      要立刻看数据就用页面「立即采集」按钮或 ``ops-agent collect``。
    - 定时器自己出错（库没了、快照写不进）只记日志 + 写进 ``last_summary``，
      下一轮照常重试，绝不抛出来影响服务。
    """

    def __init__(
        self,
        *,
        interval_seconds: int | float | None = None,
        job: Callable[[], Any] | None = None,
    ) -> None:
        # 显式传入优先（测试用）；没传就每轮读 OPS_AGENT_COLLECT_INTERVAL_SECONDS
        self._interval = None if interval_seconds is None else max(0.0, float(interval_seconds))
        self._job: Callable[[], Any] = job if job is not None else run_collection
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.ticks = 0
        self.last_summary: dict[str, Any] | None = None

    @property
    def interval_seconds(self) -> float:
        """当前间隔：显式值优先，否则读环境变量（改 env 不用重启）。"""
        value = self._interval if self._interval is not None else collect_interval_seconds()
        return max(0.0, float(value))

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> bool:
        """起线程并返回是否真的起了。间隔为 0（=关闭）不起；重复 start 幂等。"""
        if self.interval_seconds <= 0:
            return False
        if self.is_running:
            return False
        self._stop.clear()
        thread = threading.Thread(target=self._loop, name="ops-agent-collect", daemon=True)
        self._thread = thread
        thread.start()
        return True

    def stop(self, timeout: float = 3.0) -> None:
        """请求停止并等线程退出（超时不等：线程是 daemon，不挡进程退出）。"""
        if self._thread is None:
            return
        self._stop.set()
        self._thread.join(timeout=timeout)
        self._thread = None

    def _loop(self) -> None:
        while not self._stop.is_set():
            if self._stop.wait(self.interval_seconds):  # 被 stop() 唤醒
                return
            try:
                summary = self._job()
            except Exception as exc:  # 定时器炸了也不能影响服务
                self.last_summary = {"status": "error", "error": f"定时采集异常：{exc}"}
                logger.warning("定时采集失败（下一轮重试）：%s", exc)
            else:
                self.ticks += 1
                self.last_summary = summary
