"""定时巡检调度器（看板卡 t_79a9c7be）。

为什么需要它：只有定时**采集**（``metrics.Collector``），没有定时**排查**。用户要的
「每天自动巡一遍、出结论」完全不存在，值守只能靠人手动点。本模块补上「定时发起
排查任务」的实体与调度器。

设计口径（与 ``metrics.Collector`` 同一套，不引框架）：
- **daemon 线程** + **跨进程文件锁**（``patrol.lock`` + ``flock``）+ **每轮读库**
  （库里改了 schedule 下一轮生效）；
- ``OPS_AGENT_PATROL_INTERVAL_SECONDS`` 控制调度轮询（默认 60，``0`` = 关闭）；
- **不引任何调度框架 / 消息队列 / 图编排**；不写 cron 表达式解析器（只用
  ``interval_seconds`` 与 ``daily_at``，自己算 next_run）。

触发口径：
- 到点 → 用**现有**建任务路径（``diagnose.start_investigation`` 同一套，
  preflight + LLM planner + task_steps）建一条 ``tasks``；``patrol_runs`` 记
  ``task_id`` 与状态；
- **防雪崩**：同一 schedule 上一轮未结束（有 ``triggered`` / ``running`` 的
  patrol_run）→ 本轮跳过并记 ``skipped``；每轮最多触发 ``MAX_TRIGGERS_PER_ROUND`` 条；
- 模型未配 → ``skipped`` + ``reason="请先配置模型"``（不建任务、不报错刷屏）。

**DDL 等待说明（监工 2026-10-28 22:57 放行口径）**：``t_5b50a996`` 的建表提交
（dfe976d）目前只在 ``main``，尚未合入 ``feat/positioning-v2``。涉及 ``patrol_schedules``
/ ``patrol_runs`` 的建表 DDL 等它合入后再补，本模块先做调度器与逻辑，**不在旧基线上建表**。
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import sys
import threading
import time
from contextlib import AbstractContextManager, contextmanager
from datetime import datetime, time as dtime, timezone
from pathlib import Path
from typing import Any, Callable, Generator, Mapping

from . import config, store
from .llm import Timeouts, make_adapter

__all__ = [
    "DEFAULT_PATROL_INTERVAL_SECONDS",
    "PATROL_INTERVAL_ENV",
    "PATROL_LOCK_FILENAME",
    "MAX_TRIGGERS_PER_ROUND",
    "SCOPE_SYSTEM",
    "SCOPE_MIDDLEWARE",
    "SCOPE_BUSINESS",
    "SCOPE_LABELS",
    "RUN_TRIGGERED",
    "RUN_RUNNING",
    "RUN_DONE",
    "RUN_FAILED",
    "RUN_SKIPPED",
    "ACTIVE_RUN_STATUSES",
    "MODEL_MISSING_REASON",
    "PREVIOUS_RUNNING_REASON",
    "patrol_interval_seconds",
    "patrol_lock_path",
    "patrol_lock",
    "compute_next_run",
    "parse_daily_at",
    "build_title",
    "run_patrol_round",
    "PatrolScheduler",
    # ---- 阈值触发（看板卡 t_b50caf96）----
    "METRIC_FIELDS",
    "THRESHOLD_GAP_FACTOR",
    "THRESHOLD_MAX_TRIGGERS_PER_ROUND",
    "crosses",
    "metric_sample_field",
    "evaluate_thresholds",
    # ---- 日结报告（看板卡 t_b50caf96）----
    "DAY_REPORT_TITLE_PREFIX",
    "DAY_REPORT_MAX_TOKENS",
    "DAY_REPORT_TEMPERATURE",
    "DAY_REPORT_TIMEOUTS",
    "DAILY_REPORT_KIND_LABELS",
    "DailyReportModelMissing",
    "DailyReportLlmError",
    "build_daily_report_prompt",
    "generate_daily_report",
    "create_daily_report_task",
]

logger = logging.getLogger("ops_agent.patrol")

#: 定时巡检轮询间隔的默认值（秒）与开关名
DEFAULT_PATROL_INTERVAL_SECONDS = 60
PATROL_INTERVAL_ENV = "OPS_AGENT_PATROL_INTERVAL_SECONDS"

#: 巡检锁文件（与库同目录；只用来抢锁，内容没有意义）
PATROL_LOCK_FILENAME = "patrol.lock"

#: 每轮最多触发的巡检计划条数（防雪崩：一次唤醒别把几十个 schedule 全打出去）
MAX_TRIGGERS_PER_ROUND = 3

#: 巡检层级（scope）值域与展示名
SCOPE_SYSTEM = "system"
SCOPE_MIDDLEWARE = "middleware"
SCOPE_BUSINESS = "business"
SCOPE_LABELS: dict[str, str] = {
    SCOPE_SYSTEM: "系统层",
    SCOPE_MIDDLEWARE: "中间件层",
    SCOPE_BUSINESS: "业务层",
}

#: patrol_runs.status 值域
RUN_TRIGGERED = "triggered"
RUN_RUNNING = "running"
RUN_DONE = "done"
RUN_FAILED = "failed"
RUN_SKIPPED = "skipped"

#: 未结束（还在跑）的状态：防雪崩判定用
ACTIVE_RUN_STATUSES = frozenset({RUN_TRIGGERED, RUN_RUNNING})

#: 模型未配的 skipped 原因（与 api/tasks.py 的 MODEL_REQUIRED_DETAIL 同口径，页面直接展示）
MODEL_MISSING_REASON = "请先配置模型"

#: 上一轮未结束的 skipped 原因
PREVIOUS_RUNNING_REASON = "上一轮巡检未结束，本轮跳过"

#: 进程内串行化：同一进程里定时器线程和 API 线程也可能同时想跑一轮。
#: 跨进程由 flock 兜（下面的 _FileLock），这里先挡同进程。
_process_lock = threading.Lock()

#: 文件锁的平台实现（POSIX = ``fcntl.flock``，Windows = ``msvcrt.locking``）
_fcntl: Any | None = None
_msvcrt: Any | None = None
if sys.platform.startswith("win"):
    _msvcrt = __import__("msvcrt")
else:
    _fcntl = __import__("fcntl")


def _flock_try_acquire(fd: int) -> bool:
    """非阻塞抢文件锁：POSIX 用 ``flock(LOCK_EX|LOCK_NB)``，Windows 用 ``msvcrt``。"""
    try:
        if _fcntl is not None:
            _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
            return True
        if _msvcrt is None:  # pragma: no cover - 两个平台实现二选一，不应发生
            raise RuntimeError("没有可用的文件锁实现（fcntl / msvcrt 都缺）")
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


def utc_now() -> datetime:
    """当前 UTC 时间。"""
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def patrol_interval_seconds() -> int:
    """定时巡检轮询间隔（秒）。默认 60；``0`` = 关闭定时巡检；负数与非法值按关闭/默认处理。

    每次读环境变量（不缓存）：测试和运维都能不重启就调。
    """
    raw = os.environ.get(PATROL_INTERVAL_ENV)
    if raw is None or not raw.strip():
        return DEFAULT_PATROL_INTERVAL_SECONDS
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_PATROL_INTERVAL_SECONDS


def patrol_lock_path() -> Path:
    """巡检锁文件位置：``OPS_AGENT_PATROL_LOCK`` > 数据目录下的 ``patrol.lock``。"""
    override = os.environ.get("OPS_AGENT_PATROL_LOCK")
    if override:
        return Path(override).expanduser()
    return config.data_dir() / PATROL_LOCK_FILENAME


@contextmanager
def patrol_lock(path: str | Path | None = None) -> Generator[bool, None, None]:
    """非阻塞地抢「巡检独占权」，yield 抢到与否。

    两道锁都非阻塞：进程内 ``threading.Lock``（同一个 worker 里定时器线程 vs 其它线程），
    跨进程 ``flock``（``uvicorn --workers N`` 是不同进程）。抢不到不排队不重试，
    调用方报 ``busy``，等下一轮。
    """
    if not _process_lock.acquire(blocking=False):
        yield False
        return
    try:
        target = Path(path).expanduser() if path is not None else patrol_lock_path()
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


def parse_daily_at(value: str | None) -> dtime | None:
    """解析 ``HH:MM`` 为 ``datetime.time``；空 / 非法值返回 None（按 interval 调度）。

    ``daily_at`` 只在 ``[00:00, 23:59]`` 区间合法；超出或格式不对一律按 None
    （调用方在创建/更新时也校验，这里兜底不抛异常——调度器不能因为一条脏配置崩掉）。
    """
    if not value:
        return None
    text = str(value).strip()
    if ":" not in text:
        return None
    hour_s, _, minute_s = text.partition(":")
    try:
        hour = int(hour_s)
        minute = int(minute_s)
    except ValueError:
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return dtime(hour=hour, minute=minute)


def compute_next_run(
    *,
    interval_seconds: int,
    daily_at: str | None,
    now: datetime,
) -> datetime:
    """计算 ``next_run_at``。

    口径（不写 cron 解析器，只用两种参数自己算）：

    - ``daily_at`` 有值（``HH:MM``，按 UTC）：取「严格晚于 ``now`` 的下一个 HH:MM」。
      今天这个时刻已过就取明天；正好等于 now 时算「下一个」而不是「今天这个」
      （避免同一时刻连打两轮）；
    - ``daily_at`` 为空：``now + interval_seconds``（首轮建任务时 next_run_at 为
      NULL → 立即触发，之后按间隔滚动）。

    ``now`` 可以是任何时区（测试用「三个时区/跨天」用例），一律归一到 UTC 计算。
    """
    stamp = now.astimezone(timezone.utc)
    parsed = parse_daily_at(daily_at)
    if parsed is None:
        return stamp + timezone_timedelta(interval_seconds)
    candidate = datetime.combine(stamp.date(), parsed, tzinfo=timezone.utc)
    if candidate <= stamp:
        # 今天这个时刻已过（或刚好等于），取明天
        candidate = datetime.combine(
            stamp.date(), parsed, tzinfo=timezone.utc
        ).replace(day=stamp.day + 1) if False else _next_day(stamp, parsed)
    return candidate


def timezone_timedelta(seconds: int) -> Any:
    """返回一个可加到 datetime 上的时间差（秒）。"""
    import datetime as _dt

    return _dt.timedelta(seconds=seconds)


def _next_day(base: datetime, target: dtime) -> datetime:
    """base 的次日 ``target`` 时刻（UTC）。跨月/跨年由 ``datetime`` 自己进位。"""
    import datetime as _dt

    return datetime.combine(
        (base + _dt.timedelta(days=1)).date(), target, tzinfo=timezone.utc
    )


def build_title(schedule: Mapping[str, Any]) -> str:
    """由 schedule 生成任务标题，例如「定时巡检 · 订单服务 · 中间件层」。"""
    name = str(schedule.get("name") or "").strip() or "未命名巡检"
    scope = str(schedule.get("scope") or "")
    label = SCOPE_LABELS.get(scope, scope)
    return f"定时巡检 · {name} · {label}"


def _connect_scheduler() -> store.StoreConnection:
    """调度器专用连接：跨租户（要巡检所有租户的 schedule）。

    - Postgres：``ops_agent_admin`` 角色（跨租户策略，不是关 RLS）；
    - SQLite：``connect_writable``（SQLite 没有库级 RLS，天然跨租户）。
    """
    backend = store.get_store()
    if hasattr(backend, "connect_admin"):
        return backend.connect_admin()  # pyright: ignore[reportAttributeAccessIssue]
    return backend.connect_writable()


def _model_is_configured(con: store.StoreConnection) -> bool:
    """当前是否启用了模型（全局模型池，不按租户）。

    读配置异常按「没有可用模型」处理（与 api/tasks.py 的 ``_ensure_model_configured``
    同一口径）：age 密钥丢失 / 密文损坏 / pyrage 缺失都不该把巡检调度器打挂，
    只记日志留原因。
    """
    try:
        from . import model_config

        return model_config.active_config(con) is not None
    except Exception:  # noqa: BLE001 —— 读配置失败按「无模型」处理，留日志不冒异常
        logger.exception("读取启用中的模型配置失败，按「没有可用模型」处理巡检跳过")
        return False


def _create_patrol_task(
    con: store.StoreConnection,
    *,
    schedule: Mapping[str, Any],
    now: datetime,
) -> int:
    """用现有建任务路径建一条 ``tasks``（title 由 schedule 生成），返回 task_id。"""
    from . import diagnose

    repo = store.get_store().tasks
    tenant_id = int(schedule["tenant_id"])
    server_ids = _json_list(schedule.get("server_ids"))
    target_server_id = int(server_ids[0]) if server_ids else None
    title = build_title(schedule)
    task_id = repo.insert(
        con,
        tenant_id=tenant_id,
        server_id=target_server_id,
        user_id=int(schedule.get("created_by") or 0) if schedule.get("created_by") else None,
        title=title,
        status=diagnose.TASK_RUNNING,
        created_at=_iso(now),
    )
    if server_ids:
        repo.add_task_servers(con, task_id=task_id, server_ids=server_ids)
    return task_id


def _json_list(value: Any) -> list[int]:
    """解析 JSON 数组列（target_service_ids / server_ids）为 int 列表。"""
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [int(v) for v in value if v is not None]
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        try:
            parsed = json.loads(text)
        except (ValueError, TypeError):
            return []
        if isinstance(parsed, list):
            return [int(v) for v in parsed if v is not None]
    return []


def _spawn_investigation(
    *,
    run_id: int,
    task_id: int,
    tenant_id: int,
    user_id: int | None,
    description: str,
) -> None:
    """后台线程跑 ``diagnose.start_investigation``，结束后更新 patrol_run 状态。"""
    from . import diagnose

    def _runner() -> None:
        try:
            diagnose.start_investigation(
                task_id=task_id,
                tenant_id=tenant_id,
                user_id=user_id,
                description=description,
            )
        except Exception:  # noqa: BLE001 —— 巡检线程不能因为异常死掉
            logger.exception("定时巡检任务 #%s 执行异常", task_id)
        _finish_run(run_id, task_id, tenant_id)

    thread = threading.Thread(
        target=_runner,
        name=f"patrol-{run_id}",
        daemon=True,
    )
    thread.start()


def _finish_run(run_id: int, task_id: int, tenant_id: int) -> None:
    """任务执行完后把 patrol_run 收成 done / failed（按 tasks.status）。"""
    try:
        from . import diagnose

        con = _connect_scheduler()
        try:
            task = diagnose.load_task(con, task_id, tenant_id=tenant_id)
            status = str(task.get("status") or "") if task else diagnose.TASK_FAILED
            final = RUN_DONE if status in diagnose.TERMINAL_STATUSES and status == diagnose.TASK_DONE else RUN_FAILED
            if status == diagnose.TASK_FAILED or status == diagnose.TASK_REJECTED:
                final = RUN_FAILED
            store.get_store().patrol_runs.finish(
                con, run_id=run_id, status=final, finished_at=_iso(utc_now())
            )
        finally:
            con.close()
    except Exception:  # noqa: BLE001 —— 收尾失败只记日志，不影响下一轮
        logger.exception("定时巡检 #%s 收尾失败（run_id=%s）", task_id, run_id)


def run_patrol_round(
    *,
    now: datetime | None = None,
    lock_file: str | Path | None = None,
    acquire_lock: bool = True,
    max_triggers: int | None = None,
) -> dict[str, Any]:
    """跑一轮定时巡检：读库 → 找 due 的 schedule → 逐条触发 / 跳过。

    摘要字段：``status``（ok / busy / error）、``due`` / ``triggered`` / ``skipped``
    （本轮分别命中多少条）、``ticks``、``started_at`` / ``finished_at``。
    """
    stamp = now.astimezone(timezone.utc) if now is not None else utc_now()
    result: dict[str, Any] = {
        "status": "ok",
        "due": 0,
        "triggered": 0,
        "skipped": 0,
        "started_at": _iso(stamp),
        "finished_at": None,
        "error": None,
    }
    started = time.monotonic()
    lock_cm: AbstractContextManager[bool] = (
        patrol_lock(lock_file) if acquire_lock else contextlib.nullcontext(True)
    )
    limit = MAX_TRIGGERS_PER_ROUND if max_triggers is None else max(0, int(max_triggers))
    with lock_cm as locked:
        if not locked:
            result["status"] = "busy"
            result["error"] = "已有巡检正在进行，本轮跳过（稍后再试）"
            result["finished_at"] = _iso(utc_now())
            return result

        try:
            con = _connect_scheduler()
        except FileNotFoundError:
            result["status"] = "error"
            result["error"] = "数据库不存在（先执行 ops-agent init-db）"
            result["finished_at"] = _iso(utc_now())
            return result
        try:
            schedules = store.get_store().patrol_schedules.list_due(con, now=_iso(stamp))
            result["due"] = len(schedules)
            triggered = 0
            for schedule in schedules:
                if triggered >= limit:
                    break
                sid = int(schedule["id"])
                tenant_id = int(schedule["tenant_id"])
                # schedule 的 server_ids 是 JSON 数组；首台是任务的起始机器（可为 None = 客户级）
                target_server_id = _json_list(schedule.get("server_ids"))
                target_server_id = int(target_server_id[0]) if target_server_id else None
                # 防雪崩：同一 schedule 上一轮未结束 → 跳过并记 skipped
                if store.get_store().patrol_runs.has_active(con, schedule_id=sid):
                    store.get_store().patrol_runs.insert(
                        con,
                        schedule_id=sid,
                        tenant_id=tenant_id,
                        server_id=target_server_id,
                        task_id=None,
                        kind="schedule",
                        status=RUN_SKIPPED,
                        reason=PREVIOUS_RUNNING_REASON,
                        summary=None,
                        started_at=_iso(stamp),
                        finished_at=_iso(stamp),
                    )
                    result["skipped"] += 1
                    continue
                # 模型未配 → skipped + 原因「请先配置模型」，不建任务、不报错刷屏
                if not _model_is_configured(con):
                    store.get_store().patrol_runs.insert(
                        con,
                        schedule_id=sid,
                        tenant_id=tenant_id,
                        server_id=target_server_id,
                        task_id=None,
                        kind="schedule",
                        status=RUN_SKIPPED,
                        reason=MODEL_MISSING_REASON,
                        summary=None,
                        started_at=_iso(stamp),
                        finished_at=_iso(stamp),
                    )
                    result["skipped"] += 1
                    continue
                # 触发：建任务 + 记 triggered run + 后台跑 start_investigation
                task_id = _create_patrol_task(con, schedule=schedule, now=stamp)
                run_id = store.get_store().patrol_runs.insert(
                    con,
                    schedule_id=sid,
                    tenant_id=tenant_id,
                    server_id=target_server_id,
                    task_id=task_id,
                    kind="schedule",
                    status=RUN_TRIGGERED,
                    reason=None,
                    summary=f"已创建任务 #{task_id}",
                    started_at=_iso(stamp),
                    finished_at=None,
                )
                # 更新 next_run / last_run
                next_run = compute_next_run(
                    interval_seconds=int(schedule.get("interval_seconds") or 0),
                    daily_at=schedule.get("daily_at"),
                    now=stamp,
                )
                store.get_store().patrol_schedules.mark_ran(
                    con,
                    schedule_id=sid,
                    last_run_at=_iso(stamp),
                    next_run_at=_iso(next_run),
                )
                con.commit()
                result["triggered"] += 1
                triggered += 1
                _spawn_investigation(
                    run_id=run_id,
                    task_id=task_id,
                    tenant_id=int(schedule["tenant_id"]),
                    user_id=(
                        int(schedule["created_by"]) if schedule.get("created_by") else None
                    ),
                    description=build_title(schedule),
                )
        finally:
            con.close()
    result["finished_at"] = _iso(utc_now())
    result["duration_seconds"] = round(max(0.0, time.monotonic() - started), 3)
    return result


class PatrolScheduler:
    """进程内定时巡检：``serve`` 起来就挂着，默认每 60 秒跑一轮。

    - 为什么是线程而不是 asyncio task：巡检走 ``diagnose.start_investigation``
      （同步 + 子步骤），放进事件循环会挡请求；放线程里，接口照常响应。
    - 多 worker 只有一份在巡检：:func:`run_patrol_round` 内部抢 ``patrol.lock``，
      抢不到的 worker 这一轮直接 ``busy`` 跳过，不会重复建任务。
    - 首轮延迟一个完整间隔（而不是启动就巡检）：启动期不塞一堆排查；
    - 定时器自己出错（库没了）只记日志 + 写进 ``last_summary``，
      下一轮照常重试，绝不抛出来影响服务。
    """

    def __init__(
        self,
        *,
        interval_seconds: int | float | None = None,
        job: Callable[[], Any] | None = None,
    ) -> None:
        # 显式传入优先（测试用）；没传就每轮读 OPS_AGENT_PATROL_INTERVAL_SECONDS
        self._interval = None if interval_seconds is None else max(0.0, float(interval_seconds))
        self._job: Callable[[], Any] = job if job is not None else run_patrol_round
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.ticks = 0
        self.last_summary: dict[str, Any] | None = None

    @property
    def interval_seconds(self) -> float:
        """当前间隔：显式值优先，否则读环境变量（改 env 不用重启）。"""
        value = self._interval if self._interval is not None else patrol_interval_seconds()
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
        thread = threading.Thread(target=self._loop, name="ops-agent-patrol", daemon=True)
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
                self.last_summary = {"status": "error", "error": f"定时巡检异常：{exc}"}
                logger.warning("定时巡检失败（下一轮重试）：%s", exc)
            else:
                self.ticks += 1
                self.last_summary = summary


# ================================================================== 阈值触发排查
#
# 看板卡 t_b50caf96：采集完成后比对阈值规则，连续越过阈值超过 duration_seconds
# 就触发一条排查任务（source=threshold），cooldown_seconds 内不重复。
#
# 口径（与采集器同一套，不引框架）：
# - 数据源是采集快照（metrics.json），**不是** DB 表——采集语义/快照格式不动；
# - 每次采集后由 ``metrics.run_collection`` 在快照写盘后调用 :func:`evaluate_thresholds`；
# - 规则 ``server_id`` 为 NULL = 对本租户全部机器生效；指定 = 只对该机器生效；
# - metric 值域 cpu / mem / disk / load，但快照只采了 cpu / mem / disk 三个字段，
#   ``load`` 没有数据，一律跳过（不误报）；
# - 「连续越过」的连击状态记在 ``patrol_events``（每条越限样本一条事件，
#   ``streak_started_at`` 是本段连击起点），间隔超过一个采集周期的样本视为断连，
#   连击重开；duration_seconds 从连击起点算起；
# - 触发去重：同一规则 cooldown_seconds 内不重复；同租户同机器同指标已有活跃
#   （triggered / running）阈值触发的不再触发（``has_active_threshold``）。

#: 快照指标字段映射：metric 值域 → 快照样本字段名。``load`` 快照没有对应字段，
#: 取到 None 表示「该指标无法判定」，阈值比对直接跳过。
METRIC_FIELDS: dict[str, str | None] = {
    "cpu": "cpu_percent",
    "mem": "memory_percent",
    "disk": "disk_percent",
    "load": None,
}

#: 连击容差系数：两条越限事件间隔 > ``采集周期 × 系数`` 视为断连（中间有采样没越限，
#: 或采集停了）。采集周期默认 300s，1.5 倍能容纳一次抖动的采集间隔，又不会把一次
#: 中途转好又转坏的越限误当成连续。
THRESHOLD_GAP_FACTOR = 1.5

#: 每轮采集最多触发的阈值排查条数（防雪崩：一次采集别把几十条规则全打出去）。
THRESHOLD_MAX_TRIGGERS_PER_ROUND = 3


def _iso_parse(text: str | None) -> datetime | None:
    """解析 ISO 时间戳；非法 / 空返回 None。"""
    if not text:
        return None
    try:
        return datetime.fromisoformat(str(text))
    except (ValueError, TypeError):
        return None


def _seconds_between(start_iso: str | None, end_iso: str | None) -> float:
    """``end - start`` 的秒数；任一端解析失败返回正无穷（视为不满足连击 / 冷却）。"""
    start = _iso_parse(start_iso)
    end = _iso_parse(end_iso)
    if start is None or end is None:
        return float("inf")
    return max(0.0, (end - start).total_seconds())


def crosses(value: float, operator: str, threshold: float) -> bool:
    """指标值是否跨过阈值（operator 只收 ``>`` / ``>=``；其它按不跨过处理）。"""
    if operator == ">=":
        return float(value) >= float(threshold)
    if operator == ">":
        return float(value) > float(threshold)
    return False


def metric_sample_field(metric: str) -> str | None:
    """metric 值域 → 快照样本字段名；``load`` 无对应字段返回 None。"""
    return METRIC_FIELDS.get(metric)


def _server_map(con: store.StoreConnection) -> tuple[dict[int, list[int]], dict[int, str]]:
    """租户 → 其服务器 id 列表，以及 server_id → name（规则 server_id=NULL 的展开用）。"""
    rows = con.execute("SELECT id, tenant_id, name FROM servers").fetchall()
    tenant_servers: dict[int, list[int]] = {}
    names: dict[int, str] = {}
    for row in rows:
        sid = int(row["id"])
        tenant = int(row["tenant_id"]) if row["tenant_id"] is not None else 0
        tenant_servers.setdefault(tenant, []).append(sid)
        names[sid] = str(row["name"] or "")
    return tenant_servers, names


def _build_threshold_title(rule: Mapping[str, Any], server_id: int, value: float) -> str:
    """阈值触发任务标题，例如「阈值触发 · CPU > 80 · 服务器 #3」。"""
    metric = str(rule.get("metric") or "")
    label = str(rule.get("metric") or "").upper()
    op = str(rule.get("operator") or "")
    thr = float(rule.get("value") or 0)
    return f"阈值触发 · {label} {op} {thr} · 服务器 #{server_id}"


def _build_threshold_description(
    rule: Mapping[str, Any], server_name: str, value: float, streak_start: str
) -> str:
    """start_investigation 的描述：携带 metric + 当前值（卡面要求）。"""
    metric = str(rule.get("metric") or "")
    label = str(rule.get("metric") or "").upper()
    op = str(rule.get("operator") or "")
    thr = float(rule.get("value") or 0)
    where = f"服务器 {server_name}" if server_name else f"服务器 #{rule.get('server_id')}"
    return (
        f"阈值触发排查：{where} 的 {label} 当前 {value}%，"
        f"已连续 {int(_seconds_between(streak_start, _iso(utc_now())))} 秒超过阈值"
        f"（规则：{metric} {op} {thr}）"
    )


def _create_threshold_task(
    con: store.StoreConnection,
    *,
    tenant_id: int,
    server_id: int,
    rule: Mapping[str, Any],
    value: float,
    now: datetime,
) -> int:
    """用现有建任务路径建一条 ``tasks``（阈值触发，单机），返回 task_id。"""
    from . import diagnose

    repo = store.get_store().tasks
    title = _build_threshold_title(rule, server_id, value)
    task_id = repo.insert(
        con,
        tenant_id=tenant_id,
        server_id=int(server_id),
        user_id=None,
        title=title,
        status=diagnose.TASK_RUNNING,
        created_at=_iso(now),
    )
    return task_id


def evaluate_thresholds(
    snapshot: Mapping[str, Any],
    *,
    now: datetime | None = None,
    gap_tolerance: float | None = None,
    max_triggers: int | None = None,
    con: store.StoreConnection | None = None,
) -> dict[str, Any]:
    """比对快照与阈值规则，按需触发排查任务。

    由 ``metrics.run_collection`` 在快照写盘后调用（**不改采集语义**，只挂一个钩子）。
    也可以独立调用（测试直接喂快照）。

    参数：
    - ``snapshot``：采集快照（``samples`` 按 ``str(server_id)`` 建索引，与 metrics.json 一致）；
    - ``now``：判定时间（默认当前 UTC）；
    - ``gap_tolerance``：连击断连容差（秒），默认 ``THRESHOLD_GAP_FACTOR × 采集周期``；
    - ``max_triggers``：本轮最多触发的条数，默认 ``THRESHOLD_MAX_TRIGGERS_PER_ROUND``；
    - ``con``：注入连接（测试用），不传则自己开跨租户调度连接。

    摘要字段：``status`` / ``rules`` / ``checked`` / ``crossed`` / ``triggered`` /
    ``skipped``（duration 未到 / 冷却中 / 已有活跃触发都算 skipped）。
    """
    stamp = now.astimezone(timezone.utc) if now is not None else utc_now()
    iso_now = _iso(stamp)
    samples = snapshot.get("samples") or {}
    limit = (
        THRESHOLD_MAX_TRIGGERS_PER_ROUND if max_triggers is None else max(0, int(max_triggers))
    )
    result: dict[str, Any] = {
        "status": "ok",
        "rules": 0,
        "checked": 0,
        "crossed": 0,
        "triggered": 0,
        "skipped": 0,
        "started_at": iso_now,
    }
    if not samples:
        return result

    if gap_tolerance is None:
        from . import metrics

        gap_tolerance = max(60.0, THRESHOLD_GAP_FACTOR * metrics.collect_interval_seconds())

    owns = con is None
    if owns:
        try:
            con = _connect_scheduler()
        except FileNotFoundError:
            result["status"] = "error"
            result["error"] = "数据库不存在（先执行 ops-agent init-db）"
            return result
    try:
        assert con is not None
        tenant_servers, server_names = _server_map(con)
        rules = store.get_store().patrol_thresholds.list_all_active_cross_tenant(con)
        result["rules"] = len(rules)
        triggered = 0
        for rule in rules:
            if triggered >= limit:
                break
            tenant_id = int(rule["tenant_id"])
            metric = str(rule.get("metric") or "")
            field = metric_sample_field(metric)
            if field is None:
                continue  # load 没有快照字段，无法判定
            rule_id = int(rule["id"])
            # server_id 为 NULL = 对本租户全部机器生效
            if rule.get("server_id") is not None:
                candidate_servers: list[int] = [int(rule["server_id"])]
            else:
                candidate_servers = tenant_servers.get(tenant_id, [])
            for server_id in candidate_servers:
                if triggered >= limit:
                    break
                sample = samples.get(str(server_id))
                if not sample or not isinstance(sample, Mapping) or not sample.get("ok"):
                    continue  # 没采到 / 采集失败，本轮不判定（连击由断连逻辑处理）
                value = sample.get(field)
                if value is None:
                    continue
                result["checked"] += 1
                if not crosses(float(value), str(rule.get("operator") or ""), float(rule.get("value") or 0)):
                    continue
                result["crossed"] += 1
                # --- 连击：上一条同规则同机同指标事件在容差内 → 连击延续；否则重开 ---
                prev = store.get_store().patrol_events.latest_crossing(
                    con,
                    tenant_id=tenant_id,
                    server_id=server_id,
                    metric=metric,
                    rule_id=rule_id,
                )
                if prev is not None and _seconds_between(prev["created_at"], iso_now) <= gap_tolerance:
                    streak_start = prev.get("streak_started_at") or prev["created_at"]
                else:
                    streak_start = iso_now
                summary = (
                    f"{metric} {rule.get('operator')} {rule.get('value')}"
                    f"（当前 {value}%，连续 {int(_seconds_between(streak_start, iso_now))}s）"
                )
                store.get_store().patrol_events.append(
                    con,
                    tenant_id=tenant_id,
                    server_id=server_id,
                    kind="collection",
                    rule_id=rule_id,
                    metric=metric,
                    value=float(value),
                    streak_started_at=streak_start,
                    summary=summary,
                    created_at=iso_now,
                )
                # --- duration：连击时长达到才算触发 ---
                duration = float(rule.get("duration_seconds") or 0)
                if _seconds_between(streak_start, iso_now) < duration:
                    result["skipped"] += 1
                    continue
                # --- cooldown：同一规则 cooldown_seconds 内不重复 ---
                cooldown = float(rule.get("cooldown_seconds") or 0)
                last = store.get_store().patrol_runs.last_threshold_trigger(
                    con,
                    tenant_id=tenant_id,
                    server_id=server_id,
                    metric=metric,
                    rule_id=rule_id,
                )
                if last is not None and _seconds_between(last["started_at"], iso_now) < cooldown:
                    result["skipped"] += 1
                    continue
                # --- 活跃触发去重：同租户同机器同指标只保留一条活跃 ---
                if store.get_store().patrol_runs.has_active_threshold(
                    con, tenant_id=tenant_id, server_id=server_id, metric=metric
                ):
                    result["skipped"] += 1
                    continue
                # --- 触发：建任务 + 记 threshold run + 后台跑 start_investigation ---
                task_id = _create_threshold_task(
                    con,
                    tenant_id=tenant_id,
                    server_id=server_id,
                    rule=rule,
                    value=float(value),
                    now=stamp,
                )
                run_id = store.get_store().patrol_runs.insert(
                    con,
                    schedule_id=None,
                    tenant_id=tenant_id,
                    server_id=server_id,
                    task_id=task_id,
                    kind="threshold",
                    status=RUN_TRIGGERED,
                    rule_id=rule_id,
                    metric=metric,
                    value=float(value),
                    reason=f"rule#{rule_id}",
                    summary=f"已创建任务 #{task_id}（{summary}）",
                    started_at=iso_now,
                    finished_at=None,
                )
                con.commit()  # 触发必须落库再起线程（后台线程会另开连接读任务）
                result["triggered"] += 1
                triggered += 1
                server_name = server_names.get(server_id, "")
                _spawn_investigation(
                    run_id=run_id,
                    task_id=task_id,
                    tenant_id=tenant_id,
                    user_id=None,
                    description=_build_threshold_description(
                        rule, server_name, float(value), streak_start
                    ),
                )
        if owns:
            con.commit()
    finally:
        if owns:
            con.close()
    return result


# ================================================================== 日结报告
#
# 看板卡 t_b50caf96：``POST /opsapi/patrol/daily-report?date=YYYY-MM-DD`` 建一条汇总
# 任务（走 LLM planner，输入是当天时间线摘要），报告落 ``task_steps``（action=report）。
# 失败不影响时间线接口——两者是独立端点，互不依赖。
#
# 口径（轻量状态机 tasks.status + task_steps，不引图编排 / 不改现有落库函数）：
# - 模型未配 → 抛 :class:`DailyReportModelMissing`（API 层转 409，与建任务同口径），
#   **不建任务**（前置拦截，零副作用）；
# - 建任务用现有 ``tasks`` 仓储 + ``task_steps`` 追加：
#   ``plan`` 步骤 = 当天时间线摘要（审计可追溯「喂给模型的输入」）；
#   ``report`` 步骤 = 模型生成的日结报告（:data:`diagnose.STEP_REPORT`）；
# - LLM 调用失败 → 任务置 ``failed``，返回 ``status=failed`` + ``error``（不抛 500，
#   报告缺失有据可查——失败也留在时间线里，不是无声无息）。

#: 日结报告任务标题前缀（后面拼 `` · YYYY-MM-DD``）
DAY_REPORT_TITLE_PREFIX = "日结报告"

#: 日结报告模型调用的 token / 温度 / 超时（报告要读全量时间线，给足上下文与等待）
DAY_REPORT_MAX_TOKENS = 4000
DAY_REPORT_TEMPERATURE = 0.2
DAY_REPORT_TIMEOUTS = Timeouts(connect=10.0, read=120.0)

#: 时间线 kind → 中文类别（日结报告摘要的行首标签；前端时间线页也用它渲染类别）
DAILY_REPORT_KIND_LABELS: dict[str, str] = {
    "collection": "采集异常",
    "patrol": "巡检任务",
    "threshold": "阈值触发",
    "approval": "审批执行",
    "audit": "审计操作",
}


class DailyReportModelMissing(Exception):
    """没有启用模型，无法生成日结报告（API 层转 409，与建任务同口径）。"""


class DailyReportLlmError(Exception):
    """模型调用失败（返回错误 / 超时 / 空文本），日结报告生成不了。"""


def _run_async(coro: Any, *, join_timeout: float = 130.0) -> Any:
    """把异步模型调用收拢成同步返回值（与 :func:`engine.planner_llm.run_sync` 同口径，
    但本模块刻意不 import planner_llm——它带着整套图编排依赖，日结报告不该把它拉进来）。

    在事件循环里（接口层直接调）另起线程跑，别把整个进程卡住；没有循环就 ``asyncio.run``。
    """
    import asyncio
    import threading as _threading

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    box: list[Any] = []

    def _worker() -> None:
        try:
            box.append(asyncio.run(coro))
        except BaseException as exc:  # noqa: BLE001 —— 异常也要带回主线程
            box.append(exc)

    thread = _threading.Thread(target=_worker, daemon=True, name="daily-report-llm")
    thread.start()
    thread.join(join_timeout)
    if thread.is_alive():
        raise DailyReportLlmError(f"日结报告模型调用超时（>{join_timeout:.0f}s）")
    if not box:
        raise DailyReportLlmError("日结报告模型调用线程没有返回结果")
    result = box[0]
    if isinstance(result, BaseException):
        raise result
    return result


def _format_timeline_summary(items: list[dict[str, Any]]) -> str:
    """时间线行 → 日结报告摘要文本（每行一条，按时间升序已是库层排好的）。

    字段：``time / kind / tenant / server_id / service / summary / task_id``。
    只取可展示字段，不打印任何凭证 / 密钥（时间线本身已脱敏，这里只做行格式化）。
    """
    lines: list[str] = []
    for item in items:
        time_s = str(item.get("time") or "")
        kind = str(item.get("kind") or "")
        label = DAILY_REPORT_KIND_LABELS.get(kind, kind)
        summary = str(item.get("summary") or "")
        server_id = item.get("server_id")
        task_id = item.get("task_id")
        where = []
        if server_id is not None:
            where.append(f"server#{server_id}")
        if task_id is not None:
            where.append(f"task#{task_id}")
        suffix = f"（{'，'.join(where)}）" if where else ""
        lines.append(f"- {time_s} [{label}] {summary}{suffix}")
    return "\n".join(lines) if lines else "（当天无事件）"


def build_daily_report_prompt(
    day_label: str, items: list[dict[str, Any]]
) -> tuple[str, str]:
    """日结报告的提示词：返回 ``(system, user)`` 两段。

    ``day_label`` 是 ``YYYY-MM-DD``；``items`` 是 :meth:`store.TimelineRepository.for_day`
    返回的当天事件。system 固定说明角色与格式要求，user 是当天时间线摘要原文。
    """
    system = (
        "你是 ops-agent 的运维日结报告撰写者。给你某一天的全量时间线（采集异常、"
        "巡检任务、阈值触发、审批执行、审计操作），你写一份**当天运维日结**。\n"
        "要求：\n"
        "1. 用 markdown，先一行总述（当天发生了多少类事件、整体是否平稳），再按类别分小节；\n"
        "2. 只依据给定时间线事实，**不猜测**没出现的事件，不编造机器名 / 任务号；\n"
        "3. 结论里点出**值得第二天关注的异常**（持续超限的指标、审批未决、审计失败），"
        "没有就写「无明显异常」；\n"
        "4. 全文不超过 1500 字。只输出报告正文，不要客套话。"
    )
    summary = _format_timeline_summary(items)
    user = (
        f"日期：{day_label}\n\n"
        f"以下是 {day_label} 当天的完整时间线（按时间升序）：\n\n{summary}"
    )
    return system, user


def generate_daily_report(
    con: store.StoreConnection,
    *,
    tenant_id: int,
    day_label: str,
    items: list[dict[str, Any]],
) -> str:
    """调用模型生成当天日结报告，返回报告正文。

    - 没有启用模型 → 抛 :class:`DailyReportModelMissing`（前置拦截，调用方先查库）；
    - 模型返回错误 / 空文本 → 抛 :class:`DailyReportLlmError`。
    明文密钥只活在 ``complete()`` 期间（adapter 内部），不进任务步骤也不进日志。
    """
    from . import model_config

    active = model_config.active_config(con)
    if active is None:
        raise DailyReportModelMissing("没有启用任何模型配置（设置 → 模型池启用一套后再生成日结报告）")
    system, user = build_daily_report_prompt(day_label, items)
    adapter = make_adapter(active)
    completion = _run_async(
        adapter.complete(
            [{"role": "user", "content": user}],
            system=system,
            max_tokens=DAY_REPORT_MAX_TOKENS,
            temperature=DAY_REPORT_TEMPERATURE,
            timeouts=DAY_REPORT_TIMEOUTS,
            retries=1,
        )
    )
    if completion.error:
        raise DailyReportLlmError(
            f"模型返回错误（{completion.error_kind or 'unknown'}）：{completion.error}"
        )
    text = (completion.text or "").strip()
    if not text:
        raise DailyReportLlmError("模型返回空文本，未生成日结报告")
    return text


def _insert_patrol_step(
    con: store.StoreConnection,
    *,
    task_id: int,
    action: str,
    command: str | None,
    output: str | None,
) -> int:
    """追加一条 ``task_steps``（与 :func:`diagnose._insert_step` 同 SQL 口径，
    但不 import 那个私有函数——它签名面向 ``sqlite3.Connection``，这里统一走仓储连接）。

    ``seq`` 在同一句 INSERT 里取 MAX+1：取号与写入一个写事务，并发不会撞号
    （时间线 seq 必须严格递增，SSE 的 Last-Event-ID 续传靠它）。
    """
    from . import diagnose

    cur = con.execute(
        "INSERT INTO task_steps (task_id, seq, action, command, output, created_at, server_id) "
        "VALUES (?, (SELECT COALESCE(MAX(seq), 0) + 1 FROM task_steps WHERE task_id = ?), ?, ?, ?, ?, ?)",
        (
            int(task_id),
            int(task_id),
            action,
            command,
            output,
            _iso(utc_now()),
            None,
        ),
    )
    return int(cur.lastrowid or 0)


def create_daily_report_task(
    con: store.StoreConnection,
    *,
    tenant_id: int,
    user_id: int | None,
    day_label: str,
    items: list[dict[str, Any]],
    now: datetime | None = None,
) -> dict[str, Any]:
    """建一条日结汇总任务：``tasks`` + ``plan`` 步骤（时间线摘要）+ LLM 报告 + ``report`` 步骤。

    返回 ``{task_id, title, status, report, error}``：
    - 模型生成成功 → ``status='done'``、``report`` 为报告正文；
    - 模型调用失败 → ``status='failed'``、``error`` 为可读文案（任务留在库里可审计，
      不抛 500——失败也进时间线，不是无声无息）。

    模型未配（前置拦截，**零副作用**）：**不建任务**，直接抛
    :class:`DailyReportModelMissing`——接口层转 409，与建任务同口径。

    ``items`` 是当天时间线；``user_id`` 为发起人（None = 系统自动，与阈值触发同口径）。
    """
    from . import diagnose, model_config

    # 前置拦截：模型没配就不建任务（零副作用），别让「没配模型」留一条永远跑不完的假任务
    if model_config.active_config(con) is None:
        raise DailyReportModelMissing(
            "没有启用任何模型配置（设置 → 模型池启用一套后再生成日结报告）"
        )
    stamp = now.astimezone(timezone.utc) if now is not None else utc_now()
    title = f"{DAY_REPORT_TITLE_PREFIX} · {day_label}"
    task_id = store.get_store().tasks.insert(
        con,
        tenant_id=tenant_id,
        server_id=None,
        user_id=user_id,
        title=title,
        status=diagnose.TASK_RUNNING,
        created_at=_iso(stamp),
    )
    # plan 步骤 = 当天时间线摘要（审计可追溯喂给模型的输入）
    _insert_patrol_step(
        con,
        task_id=task_id,
        action=diagnose.STEP_PLAN,
        command=None,
        output=f"日结报告输入（{day_label} 时间线，共 {len(items)} 条）：\n"
        f"{_format_timeline_summary(items)}",
    )
    con.commit()
    try:
        report = generate_daily_report(con, tenant_id=tenant_id, day_label=day_label, items=items)
    except (DailyReportModelMissing, DailyReportLlmError) as exc:
        # 模型没配 / 调用失败：任务置 failed，报告缺失有据可查（不抛 500）
        _insert_patrol_step(
            con,
            task_id=task_id,
            action=diagnose.STEP_REPORT,
            command=None,
            output=f"日结报告生成失败：{exc}",
        )
        store.get_store().tasks.set_status(
            con, task_id=task_id, tenant_id=tenant_id, status=diagnose.TASK_FAILED,
            finished_at=_iso(stamp),
        )
        con.commit()
        return {"task_id": task_id, "title": title, "status": diagnose.TASK_FAILED,
                "report": None, "error": str(exc)}
    _insert_patrol_step(
        con,
        task_id=task_id,
        action=diagnose.STEP_REPORT,
        command=None,
        output=report,
    )
    store.get_store().tasks.set_status(
        con, task_id=task_id, tenant_id=tenant_id, status=diagnose.TASK_DONE,
        finished_at=_iso(stamp),
    )
    con.commit()
    return {"task_id": task_id, "title": title, "status": diagnose.TASK_DONE,
            "report": report, "error": None}
