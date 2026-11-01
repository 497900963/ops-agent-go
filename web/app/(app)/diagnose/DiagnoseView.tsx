"use client";

/**
 * 智能排查页（docs/垂直Agent开发方案.md §页面设计 2，核心页）。
 *
 * 用户描述现象 → agent 排查 → 生成报告，全过程可见：
 * - **对话框**：一句话描述现象 + 选机器 → `POST /opsapi/tasks` 发起排查；
 * - **执行时间线**（设计三原则之三：不是纯聊天）：计划 / 只读检查 / 审批 / 处置 / 报告
 *   按 seq 排成时间线，命令与输出原文可展开，历史任务可回放；
 * - **审批卡**：命中危险命令时后端把任务挂成「待审批」并返回 `pending_approval`，
 *   页面渲染审批卡，用户点「批准执行」才调 `POST /opsapi/tasks/{id}/approval`；
 * - **排查报告**：任务进入终态后 `GET /opsapi/tasks/{id}/report`，渲染后端给的
 *   sections / metrics，并可下载 markdown 原文。
 *
 * 页面只做三件事：取数、渲染、把用户动作发回后端。**没有任何业务判断**：
 * 危险标记（`requires_approval` / `risk`）、步骤状态（`status` / `status_label`）、
 * 报告指标分级（`state`）、报告文案与结论全部由 `/opsapi` 算好下发；这里只把
 * 枚举映射成颜色与位置（与总览页 `status_text` / `metrics_status_text` 的口径一致：
 * 文案与分级来自接口，前端只上色排版）。
 */

import { useCallback, useEffect, useRef, useState } from "react";
import { useRouter } from "next/navigation";

import { ApiError, apiFetch, createTask, listEnvironments, onActiveCustomerChange } from "@/lib/api";
import type { Environment } from "@/lib/api";
import { Icon } from "@/components/Icon";
import { useToast } from "@/components/Toast";

import styles from "./diagnose.module.css";

/* ───────────────────────────── 接口返回的类型（字段见 /opsapi/tasks） ───────────────────────────── */

type StepStatus = "done" | "running" | "failed" | "pending_approval" | "rejected";

type TaskStep = {
  id: number;
  seq: number;
  action: string;
  action_label: string;
  title: string;
  command: string | null;
  output: string;
  created_at: string;
  status: StepStatus;
  status_label: string;
  exit_code: number | null;
  requires_approval: boolean;
  risk: string | null;
  /** 这条步骤实际跑在哪台机器上（null = 计划/报告/客户级，不绑机器）。 */
  server_id: number | null;
  server: { id: number | null; name: string; host: string; status: string };
};

/** 预检失败（422 + failed[]）的一行：服务器名 + 原因。页面逐条在表单区渲染，不跳转。 */
type PreflightFailure = { server_id: number; name: string; reason: string };

type PendingApproval = {
  step_id: number;
  seq: number;
  command: string;
  risk: string;
  requested_at: string;
};

type Task = {
  id: number;
  title: string;
  status: string;
  status_label: string;
  created_at: string;
  finished_at: string | null;
  server: { id: number; name: string; host: string };
  /** 多选清单（卡 t_efd396e8）：客户选的机器是权威清单，时间线按它分组。 */
  servers: { id: number; name: string; host: string; status: string }[];
  steps: TaskStep[];
  step_count: number;
  pending_approval: PendingApproval | null;
  report_available: boolean;
  is_terminal: boolean;
};

type TaskSummary = {
  id: number;
  title: string;
  status: string;
  status_label: string;
  server_name: string;
  created_at: string;
  finished_at: string | null;
};

type ReportMetric = { key: string; label: string; value: string; state: "ok" | "warn" | "danger" };

/** 一条结论绑的证据：哪条步骤 + 哪段输出（后端校验过 quote 真在该步输出里）。 */
type ReportEvidence = { step_id: number | null; quote: string; reason?: string };

type ReportSection = {
  key: string;
  title: string;
  body: string;
  evidence: ReportEvidence[];
  source?: "template" | "ai";
  note?: string;
};

/** 证据校验不过的结论：后端不放行进 sections，单独下发让页面标红（不许静默丢弃）。 */
type ReportUnverified = {
  conclusion: string;
  evidence: ReportEvidence[];
  reason: string;
  reason_label: string;
};

type ReportVerification = {
  verified_claims: number;
  unverified_claims: number;
  evidence_items: number;
  all_verified: boolean;
};

type Report = {
  task_id: number;
  title: string;
  headline: string;
  status: string;
  status_label: string;
  server: { id: number; name: string; host: string };
  created_at: string | null;
  finished_at: string | null;
  generated_at: string;
  metrics: ReportMetric[];
  sections: ReportSection[];
  /** 报告正文是模板生成的；模型叙述由用户按需生成，单独标注不替换模板结论。 */
  generated_by?: string;
  verification?: ReportVerification;
  unverified: ReportUnverified[];
  markdown: string;
};

type ServerOption = {
  id: number;
  name: string;
  host: string;
  port: number;
  ssh_user: string;
  /** 环境归属（卡 t_f0e519d0，前端先做；后端未上线时为空，归「未分组」）。 */
  environment_id?: number | null;
  /** 在线状态（来自 /overview，卡 t_efd396e8：每行要显示在线状态）。 */
  status?: string;
  status_text?: string;
};

type HistoryResponse = { items: TaskSummary[]; total: number };

/* ───────────────────────────── 纯样式映射（不含业务判断） ───────────────────────────── */

/** 步骤状态 → 时间线圆点样式（globals.css 的 .tl-item.is-*） */
const STEP_TONE: Record<string, string> = {
  done: "is-done",
  running: "is-running",
  failed: "is-failed",
  pending_approval: "is-waiting",
  rejected: "is-failed",
};

/** 步骤状态 → 徽标样式 */
const STEP_BADGE: Record<string, string> = {
  done: "badge-ok",
  running: "badge-accent",
  failed: "badge-danger",
  pending_approval: "badge-warn",
  rejected: "badge-danger",
};

/** 任务状态 → 徽标样式 */
const TASK_BADGE: Record<string, string> = {
  running: "badge-accent",
  pending_approval: "badge-warn",
  done: "badge-ok",
  failed: "badge-danger",
  rejected: "badge-danger",
};

/** 报告指标分级 → 圆点颜色。`state` 由后端按阈值算好，前端只上色，不自己发明分级文案 */
const METRIC_DOT: Record<string, string> = {
  ok: "metricDotOk",
  warn: "metricDotWarn",
  danger: "metricDotDanger",
};

/** 服务器在线状态（/overview 下发的 status）→ 圆点颜色。前端只上色，不判断含义 */
const STATUS_TONE: Record<string, string> = {
  online: "statusDotOk",
  offline: "statusDotDanger",
  degraded: "statusDotWarn",
  unknown: "statusDotUnknown",
};

/* ───────────────────────────── 展示工具（时间格式化） ───────────────────────────── */

function pad(value: number): string {
  return String(value).padStart(2, "0");
}

/** UTC ISO → 本地 HH:MM:SS（时间线上的时间戳） */
function formatClock(iso: string | null): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

/** UTC ISO → 本地 YYYY-MM-DD HH:MM（历史列表 / 报告抬头） */
function formatDateTime(iso: string | null): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return (
    `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ` +
    `${pad(d.getHours())}:${pad(d.getMinutes())}`
  );
}

/* ───────────────────────────────────── 页面 ───────────────────────────────────── */

export default function DiagnoseView() {
  const router = useRouter();
  const toast = useToast();

  const [servers, setServers] = useState<ServerOption[]>([]);
  const [environments, setEnvironments] = useState<Environment[]>([]);
  // 目标机器多选（卡 t_efd396e8）：Set 避免重复项，提交时转数组
  const [selectedIds, setSelectedIds] = useState<Set<number>>(new Set());
  // 预检失败（422 + failed[]）：逐条在表单区渲染「服务器名 — 原因」，不跳转、不进时间线
  const [preflightFailures, setPreflightFailures] = useState<PreflightFailure[]>([]);
  const [description, setDescription] = useState("");

  const [task, setTask] = useState<Task | null>(null);
  const [report, setReport] = useState<Report | null>(null);
  const [history, setHistory] = useState<TaskSummary[]>([]);

  const [booting, setBooting] = useState(true);
  const [busy, setBusy] = useState(false);
  // 排查页保留内嵌错误条（卡 t_0b1d548f：原 .form-error 可保留），同时所有 API 错误
  // 也走右上角 toast——toast 是统一出口，内嵌条是页面上下文的辅助显示。
  const [error, setError] = useState<string | null>(null);
  const [live, setLive] = useState<"idle" | "live" | "closed" | "reconnecting">("idle");
  const [note, setNote] = useState("");

  /**
   * 上一次看到的任务状态：只在状态真正变化时才刷新右侧历史列表（避免每帧快照都打接口）。
   * 切换 / 发起新任务时必须重置，否则两个同状态的任务之间会漏掉一次状态刷新。
   */
  const lastStatus = useRef<string | null>(null);
  // 时间线自动跟随（GUI 验收反馈：审批卡在长.timeline 底部，发起后停在页首容易漏看）
  const timelineRef = useRef<HTMLDivElement | null>(null);
  const lastFollowedStepCount = useRef(0);
  const lastFollowedStatus = useRef<string | null>(null);

  const onApiError = useCallback(
    (err: unknown, fallback: string) => {
      if (err instanceof ApiError && err.status === 401) {
        router.replace("/login/"); // 会话过期：排查数据不公开
        return;
      }
      // 错误同时落到右上角 toast（统一出口，卡 t_0b1d548f）与页内错误条（上下文可见）。
      const message = err instanceof Error ? err.message : fallback;
      setError(message);
      toast.error(message);
    },
    [router, toast],
  );

  const loadHistory = useCallback(async (): Promise<TaskSummary[]> => {
    const body = await apiFetch<HistoryResponse>("/tasks?limit=20");
    setHistory(body.items);
    return body.items;
  }, []);

  const loadReport = useCallback(async (taskId: number) => {
    try {
      const body = await apiFetch<{ report: Report }>(`/tasks/${taskId}/report`);
      setReport(body.report);
    } catch {
      // 报告要等任务进终态后端才放行（409）：静默失败，用户可点「重新生成报告」重试
    }
  }, []);

  const openTask = useCallback(
    async (taskId: number) => {
      setError(null);
      setReport(null);
      lastStatus.current = null;
      try {
        const body = await apiFetch<{ task: Task }>(`/tasks/${taskId}`);
        setTask(body.task);
        lastStatus.current = body.task.status;
        if (body.task.report_available) void loadReport(taskId);
      } catch (err) {
        onApiError(err, "加载排查记录失败");
      }
    },
    [loadReport, onApiError],
  );

  /**
   * 取目标机器清单（卡 t_efd396e8）：/servers 是权威名单（已按会话租户过滤），
   * /overview 补充在线状态，listEnvironments 提供分组。环境/状态后端未上线时优雅降级：
   * 状态给「未采集」，环境归「未分组」，不整页报错。
   */
  const loadTargets = useCallback(async (): Promise<ServerOption[]> => {
    const body = await apiFetch<{ servers: ServerOption[] }>("/servers");
    const [envs, overview] = await Promise.all([
      listEnvironments().catch(() => [] as Environment[]),
      apiFetch<{ servers?: Array<{ id: number; status: string; status_text: string }> }>("/overview").catch(
        () => null,
      ),
    ]);
    const statusById = new Map<number, { status: string; status_text: string }>();
    for (const s of overview?.servers ?? []) statusById.set(s.id, { status: s.status, status_text: s.status_text });
    const merged = body.servers.map((srv) => {
      const st = statusById.get(srv.id);
      return {
        ...srv,
        status: st?.status ?? "unknown",
        status_text: st?.status_text ?? "未采集",
      };
    });
    setEnvironments(envs);
    setServers(merged);
    return merged;
  }, []);

  /** 首次进页面：目标机器 + 任务历史；有历史就打开最近一次（刷新不丢上下文） */
  useEffect(() => {
    let cancelled = false;
    void (async () => {
      try {
        await loadTargets();
        const items = await loadHistory();
        if (!cancelled && items.length > 0) await openTask(items[0].id);
      } catch (err) {
        if (!cancelled) onApiError(err, "加载页面数据失败");
      } finally {
        if (!cancelled) setBooting(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [loadTargets, loadHistory, onApiError, openTask]);

  /** 切换租户（顶栏 EnvSwitcher，卡 t_139f5317）：可选目标与历史整体换成新租户的。 */
  useEffect(() => {
    return onActiveCustomerChange(() => {
      setBooting(true);
      setServers([]);
      setSelectedIds(new Set());
      setPreflightFailures([]);
      setTask(null);
      void (async () => {
        try {
          await loadTargets();
          await loadHistory();
        } catch (err) {
          onApiError(err, "加载页面数据失败");
        } finally {
          setBooting(false);
        }
      })();
    });
  }, [loadTargets, loadHistory, onApiError]);

  /** SSE：任务未结束时订阅快照直推；收到 end 关闭并补一次全量（报告此时才可生成） */
  useEffect(() => {
    if (!task || task.is_terminal) {
      setLive(task ? "closed" : "idle");
      return;
    }
    const taskId = task.id;
    const source = new EventSource(`/opsapi/tasks/${taskId}/events`);
    // 首次连接与每次自动重连成功都会触发；没有它「重连中…」会一直挂在那儿
    source.addEventListener("open", () => setLive("live"));
    setLive("live");

    source.addEventListener("task", (event) => {
      const data = JSON.parse((event as MessageEvent<string>).data) as Task;
      setTask(data);
      // 任务状态变了（执行中 → 待审批 → 已完成）就同步右侧历史列表的状态徽标
      if (lastStatus.current !== data.status) {
        lastStatus.current = data.status;
        void loadHistory().catch(() => undefined);
      }
    });
    source.addEventListener("end", () => {
      source.close();
      setLive("closed");
      void (async () => {
        try {
          const body = await apiFetch<{ task: Task }>(`/tasks/${taskId}`);
          setTask(body.task);
          lastStatus.current = body.task.status;
          if (body.task.report_available) await loadReport(taskId);
          await loadHistory();
        } catch (err) {
          onApiError(err, "刷新排查结果失败");
        }
      })();
    });
    source.onerror = () => setLive("reconnecting"); // 浏览器会自动重连，这里只反映状态

    return () => source.close();
  }, [task?.id, task?.is_terminal, loadHistory, loadReport, onApiError]); // eslint-disable-line react-hooks/exhaustive-deps

  // 时间线自动跟随：执行中的任务每长出一步就滚到最新一条，审批卡不再沉在首屏外。
  // 只在「步骤数增加」或「转入待审批」且任务未结束时触发——回放已完成的记录、打开历史都不打扰。
  useEffect(() => {
    const count = task?.steps.length ?? 0;
    const previousCount = lastFollowedStepCount.current;
    const enteredApproval = task !== null && task.status === "pending_approval";
    const wasApproval = lastFollowedStatus.current === "pending_approval";
    lastFollowedStepCount.current = count;
    lastFollowedStatus.current = task?.status ?? null;
    if (!task || task.is_terminal) return;
    if (count <= previousCount && !(enteredApproval && !wasApproval)) return;
    // 时间线按机器分组后有多段 <ol>，取最后一段的最后一个 tl-item 滚到位
    const items = timelineRef.current?.querySelectorAll<HTMLElement>(".tl-item");
    const lastItem = items?.[items.length - 1];
    lastItem?.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }, [task]);

  /** 从 422 响应体里取预检失败清单（后端顶层 `failed[]`，不在 detail 里）。 */
  function extractPreflightFailures(err: ApiError): PreflightFailure[] {
    const body = err.body as { failed?: PreflightFailure[] } | null;
    const failed = Array.isArray(body?.failed) ? body.failed : [];
    return failed.filter((f) => f && typeof f.name === "string" && typeof f.reason === "string");
  }

  async function startInvestigation() {
    const text = description.trim();
    const ids = Array.from(selectedIds);
    if (!text || ids.length === 0) return;
    setBusy(true);
    setError(null);
    setPreflightFailures([]);
    setReport(null);
    lastStatus.current = null;
    try {
      const body = await createTask<Task>(ids, text);
      setTask(body.task);
      lastStatus.current = body.task.status;
      setDescription("");
      await loadHistory();
    } catch (err) {
      // 预检失败（422 + failed[]）：表单区逐条列出「服务器名 — 原因」，
      // 停留当前页、不跳转、不渲染时间线；失败不算「发起排查失败」那种全局错误。
      if (err instanceof ApiError && err.status === 422) {
        const failed = extractPreflightFailures(err);
        if (failed.length > 0) {
          setPreflightFailures(failed);
          setError("部分服务器预检未通过，未发起排查");
          return;
        }
      }
      onApiError(err, "发起排查失败");
    } finally {
      setBusy(false);
    }
  }

  async function decide(decision: "approve" | "reject") {
    if (!task) return;
    setBusy(true);
    setError(null);
    try {
      const body = await apiFetch<{ task: Task }>(`/tasks/${task.id}/approval`, {
        method: "POST",
        body: JSON.stringify({ decision, note: note.trim() || null }),
      });
      setTask(body.task);
      lastStatus.current = body.task.status;
      setNote("");
      if (body.task.is_terminal && body.task.report_available) await loadReport(body.task.id);
      await loadHistory();
    } catch (err) {
      onApiError(err, "提交审批失败");
    } finally {
      setBusy(false);
    }
  }

  const hasServers = servers.length > 0;

  // ─────────────────────── 目标机器多选（卡 t_efd396e8）───────────────────────
  // 纯交互：勾选/全选/清空只改本地集合，不做任何业务判断；提交时转 number[]。

  const envById = new Map(environments.map((env) => [env.id, env]));

  /** 服务器按环境分组（后端未上线 environment_id 时全部归「未分组」，与 /servers 页同口径）。 */
  const serverGroups = ((): { key: string; label: string; items: ServerOption[] }[] => {
    const byEnv = new Map<number, ServerOption[]>();
    const ungrouped: ServerOption[] = [];
    for (const srv of servers) {
      if (srv.environment_id != null && envById.has(srv.environment_id)) {
        const list = byEnv.get(srv.environment_id) ?? [];
        list.push(srv);
        byEnv.set(srv.environment_id, list);
      } else {
        ungrouped.push(srv);
      }
    }
    const groups: { key: string; label: string; items: ServerOption[] }[] = [];
    for (const env of environments) {
      const items = byEnv.get(env.id);
      if (items && items.length) groups.push({ key: `env-${env.id}`, label: env.name, items });
    }
    if (ungrouped.length) groups.push({ key: "ungrouped", label: "未分组", items: ungrouped });
    return groups;
  })();

  const selectedCount = selectedIds.size;
  const allSelected = hasServers && servers.every((srv) => selectedIds.has(srv.id));

  function toggleServer(id: number) {
    setSelectedIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }
  function selectAllServers() {
    setSelectedIds(new Set(servers.map((srv) => srv.id)));
  }
  function clearServers() {
    setSelectedIds(new Set());
  }

  // ─────────────────────── 时间线按机器分组 + 汇总（卡 t_efd396e8）───────────────────────
  // 分组只做「把接口已经下发的 steps 按 server_id 归堆」，成功/失败也是按接口给的步骤状态
  // 逐台归拢，不发明阈值或分级文案——业务判断都在后端。

  type ServerBlock = { key: string; server: { id: number; name: string; host: string }; steps: TaskStep[] };
  const serverBlocks: ServerBlock[] = [];
  const ungroupedSteps: TaskStep[] = [];
  if (task) {
    const byServer = new Map<number, TaskStep[]>();
    const order: number[] = [];
    for (const s of task.servers) {
      if (!byServer.has(s.id)) {
        byServer.set(s.id, []);
        order.push(s.id);
      }
    }
    for (const step of task.steps) {
      const sid = step.server_id;
      if (sid == null) {
        ungroupedSteps.push(step);
        continue;
      }
      if (!byServer.has(sid)) {
        byServer.set(sid, []);
        order.push(sid);
      }
      byServer.get(sid)!.push(step);
    }
    const infoOf = new Map(task.servers.map((s) => [s.id, s]));
    for (const sid of order) {
      const info = infoOf.get(sid) ?? { id: sid, name: `服务器#${sid}`, host: "—" };
      serverBlocks.push({ key: String(sid), server: info, steps: byServer.get(sid) ?? [] });
    }
  }

  /** 「共 N 台：成功 X / 失败 Y」：N = 客户选的机器数；每台任一失败步骤即失败，否则成功。 */
  const taskSummary = (() => {
    if (!task || task.servers.length === 0) return null;
    const failedServerIds = new Set<number>();
    for (const step of task.steps) {
      if (step.server_id != null && (step.status === "failed" || step.status === "rejected")) {
        failedServerIds.add(step.server_id);
      }
    }
    const total = task.servers.length;
    const failed = failedServerIds.size;
    return { total, success: total - failed, failed };
  })();

  /** 单条步骤的时间线条目（未分组步骤与每个服务器折叠块共用，复用既有 tl-* 样式）。 */
  const renderStep = (step: TaskStep) => (
    <li key={step.id} className={`tl-item ${STEP_TONE[step.status] ?? ""}`}>
      <span className="tl-dot" aria-hidden="true" />
      <div className="tl-head">
        <span className="tl-title">{step.title}</span>
        <span className={`badge ${STEP_BADGE[step.status] ?? "badge"}`}>{step.status_label}</span>
        <span className="tl-time">{formatClock(step.created_at)}</span>
      </div>
      <div className="tl-body">
        {step.command ? <pre className="cmd">{step.command}</pre> : null}
        {step.output ? <pre className="out">{step.output}</pre> : null}

        {step.status === "pending_approval" && task?.pending_approval ? (
          <div className="approval">
            <div className="approval-head">
              <Icon name="alert" size={16} />
              <span>需要你确认才会执行</span>
            </div>
            <pre className="cmd">{task.pending_approval.command}</pre>
            <p className="approval-why">风险：{task.pending_approval.risk || step.risk || "—"}</p>
            <label className="field">
              <span className="field-label">备注（可选，会写进时间线与审计日志）</span>
              <input
                className="input"
                value={note}
                maxLength={500}
                placeholder="例：业务高峰，先只清理日志"
                onChange={(event) => setNote(event.target.value)}
                disabled={busy}
              />
            </label>
            <div className="approval-actions">
              <button
                className="primary-button"
                type="button"
                onClick={() => void decide("approve")}
                disabled={busy}
              >
                批准执行
              </button>
              <button
                className="ghost-button"
                type="button"
                onClick={() => void decide("reject")}
                disabled={busy}
              >
                拒绝
              </button>
            </div>
            <p className={styles.hint}>
              批准前不会执行任何变更；拒绝则终止该步骤，原因一并记录。
            </p>
          </div>
        ) : null}
      </div>
    </li>
  );

  // 页头的推送状态徽标：状态文字优先复用接口给的 status_label，前端只补推送通道的可见性
  const needsApproval = Boolean(task && task.pending_approval);
  const liveTone = needsApproval || live === "reconnecting" ? "badge-warn" : "badge-accent";
  const liveText = needsApproval
    ? `等你确认（${task?.status_label ?? "待审批"}）· 未批准不执行`
    : live === "reconnecting"
      ? "连接中断，正在重连…"
      : live === "live"
        ? "时间线实时推送中"
        : task
          ? `本次排查${task.status_label}`
          : "直推通道就绪";

  return (
    <main className="page">
      <div className="page-intro">
        <p>描述现象，Agent 给出计划；危险操作先审批，再执行。</p>
        <div className="intro-actions">
          <span className={`badge ${liveTone}`}>{liveText}</span>
        </div>
      </div>

      <section className="panel page-hero-panel">
        <div>
          <span className="eyebrow">HUMAN IN THE LOOP</span>
          <h2>
            让排查过程
            <br />
            <span>变成一条时间线。</span>
          </h2>
          <p>说现象，agent 动手排查；危险操作先问你。时间线按 seq 回放，审批只回传你的决定。</p>
        </div>
        <div className="diagnose-steps">
          {[
            ["01", "描述现象", "贴日志、说症状，或直接选一台机器"],
            ["02", "生成计划", "Agent 拆步骤，标注风险与影响"],
            ["03", "审批执行", "危险操作停下来，等你确认"],
            ["04", "输出报告", "时间线、结论与可回放记录"],
          ].map(([num, title, text]) => (
            <div className="diagnose-step" key={num}>
              <span>{num}</span>
              <div>
                <strong>{title}</strong>
                <small>{text}</small>
              </div>
            </div>
          ))}
        </div>
      </section>

      <div className={styles.layout}>
        <div className={styles.main}>
          {/* ───────────── 对话框：描述现象 ───────────── */}
          <section className="panel composer-panel">
              <div className="panel-head">
                <div>
                  <h3>描述现象</h3>
                  <p>越具体越好：哪台机器、什么时间、什么报错</p>
                </div>
                <span className="mini-tag">排查对话</span>
              </div>
              <textarea
                className="textarea"
                rows={3}
                value={description}
                placeholder="例：web-01 的磁盘快满了，日志写不进去，帮我看看"
                onChange={(event) => setDescription(event.target.value)}
                disabled={busy || !hasServers}
              />
              <div className={styles.composerFoot}>
                <div className={styles.serverPick}>
                  <div className={styles.serverPickHead}>
                    <span className="field-label">目标机器（多选）</span>
                    <span className={styles.serverPickActions}>
                      <button
                        className={styles.linkBtn}
                        type="button"
                        onClick={selectAllServers}
                        disabled={busy || !hasServers || allSelected}
                      >
                        全选
                      </button>
                      <button
                        className={styles.linkBtn}
                        type="button"
                        onClick={clearServers}
                        disabled={busy || selectedCount === 0}
                      >
                        清空
                      </button>
                    </span>
                  </div>
                  <div className={styles.serverList}>
                    {serverGroups.map((group) => (
                      <div key={group.key} className={styles.serverGroup}>
                        <div className={styles.serverGroupLabel}>
                          {group.label} <span className={styles.serverGroupCount}>{group.items.length}</span>
                        </div>
                        {group.items.map((server) => {
                          const checked = selectedIds.has(server.id);
                          return (
                            <label
                              key={server.id}
                              className={`${styles.serverOption}${checked ? ` ${styles.serverOptionChecked}` : ""}`}
                            >
                              <input
                                type="checkbox"
                                className={styles.serverCheckbox}
                                checked={checked}
                                onChange={() => toggleServer(server.id)}
                                disabled={busy}
                              />
                              <span className={styles.serverOptionBody}>
                                <span className={styles.serverOptionName}>{server.name}</span>
                                <span className={styles.serverOptionHost}>{server.host}</span>
                              </span>
                              <span
                                className={`${styles.statusDot} ${STATUS_TONE[server.status ?? "unknown"] ?? ""}`}
                                aria-hidden="true"
                              />
                              <span className={styles.statusText}>{server.status_text ?? "未采集"}</span>
                            </label>
                          );
                        })}
                      </div>
                    ))}
                  </div>
                  <p className={styles.hint}>
                    {selectedCount > 0 ? `已选 ${selectedCount} 台` : "至少选一台服务器"}
                  </p>
                </div>
                <div className={styles.composerActions}>
                  <button
                    className="ghost-button"
                    type="button"
                    onClick={() => setDescription("")}
                    disabled={busy || !description}
                  >
                    清空
                  </button>
                  <button
                    className="primary-button"
                    type="button"
                    onClick={() => void startInvestigation()}
                    disabled={busy || !description.trim() || !hasServers || selectedCount === 0}
                  >
                    {busy ? "提交中…" : "开始排查"}
                  </button>
                </div>
              </div>
              {preflightFailures.length > 0 ? (
                <div className={styles.preflightFailures} role="alert">
                  <p className={styles.preflightFailuresTitle}>预检未通过，未发起排查：</p>
                  <ul className={styles.preflightFailuresList}>
                    {preflightFailures.map((failure) => (
                      <li key={failure.server_id} className={styles.preflightFailure}>
                        <span className={styles.preflightFailureName}>{failure.name}</span>
                        <span className={styles.preflightFailureReason}>{failure.reason}</span>
                      </li>
                    ))}
                  </ul>
                </div>
              ) : null}
              {!hasServers && !booting ? (
                <p className={styles.hint}>
                  还没有登记服务器：先在本租户下登记一台（`POST /opsapi/servers`），再发起排查。
                </p>
              ) : null}
              {error ? <p className="form-error">{error}</p> : null}
          </section>

          {/* ───────────── 执行时间线 ───────────── */}
          <section className="panel">
            <div className="panel-head">
              <div>
                <h3>执行时间线</h3>
                <p>
                  {task
                    ? `${task.step_count} 步 · ${formatDateTime(task.created_at)} 开始`
                    : "每一步的命令与输出都留在这里，可回放"}
                </p>
              </div>
              {task ? <span className="mini-tag">{task.status_label}</span> : null}
            </div>

            {!task ? (
                <div className={`empty ${styles.empty}`}>
                  <span className="empty-icon">
                    <Icon name="spark" size={22} />
                  </span>
                  <h4 className="empty-title">{booting ? "正在加载排查记录…" : "还没有排查记录"}</h4>
                  <p className="empty-desc">
                    {booting
                      ? "从 /opsapi/tasks 读取你在这个租户下的历史排查，稍等。"
                      : "开始一次排查后，这里按时间顺序长出每一步：排查计划、只读检查的命令与输出、审批卡、处置结果和最后的报告；危险操作会停下来等你确认。"}
                  </p>
                </div>
            ) : (
              <>
                <div className={styles.bubbleRow}>
                  <div className={styles.bubble}>
                    <span className={styles.bubbleRole}>你</span>
                    <p className={styles.bubbleText}>{task.title}</p>
                  </div>
                  <div className={styles.agentRow}>
                    <span className={styles.agentName}>agent</span>
                    <span className={`badge ${TASK_BADGE[task.status] ?? "badge"}`}>{task.status_label}</span>
                    {taskSummary ? (
                      <span className={`badge ${styles.summaryBadge}`}>
                        共 {taskSummary.total} 台：成功 {taskSummary.success} / 失败 {taskSummary.failed}
                      </span>
                    ) : (
                      <span className={styles.hint}>
                        {task.server.name}（{task.server.host}）
                      </span>
                    )}
                  </div>
                </div>

                <div className={styles.timelineWrap} ref={timelineRef}>
                  {ungroupedSteps.length > 0 ? (
                    <ol className="timeline">{ungroupedSteps.map(renderStep)}</ol>
                  ) : null}
                  {serverBlocks.map((block) => (
                    <details key={block.key} className={styles.serverBlock} open>
                      <summary className={styles.serverBlockHead}>
                        <span className={styles.serverBlockTitle}>{block.server.name}</span>
                        <span className={styles.serverBlockHost}>{block.server.host}</span>
                        <span className={styles.serverBlockCount}>{block.steps.length} 步</span>
                      </summary>
                      <ol className="timeline">{block.steps.map(renderStep)}</ol>
                    </details>
                  ))}
                </div>

                {task.is_terminal ? (
                  <div className={styles.reportBar}>
                    <button
                      className="ghost-button compact"
                      type="button"
                      onClick={() => void loadReport(task.id)}
                      disabled={busy}
                    >
                      {report ? "重新生成报告" : "生成排查报告"}
                    </button>
                    <a className="ghost-button compact" href={`/opsapi/tasks/${task.id}/report.md`}>
                      下载 Markdown
                    </a>
                  </div>
                ) : null}
              </>
            )}
          </section>

          {/* ───────────── 排查报告 ───────────── */}
          {report ? (
            <section className="panel">
              <div className="panel-head">
                <div>
                  <h3>排查报告</h3>
                  <p>
                    {report.status_label} · 生成于 {formatDateTime(report.generated_at)}
                  </p>
                </div>
              </div>
                <h3 className={styles.reportTitle}>{report.title}</h3>
                <p className={styles.reportMeta}>
                  {report.server.name}（{report.server.host}） · {formatDateTime(report.created_at)} →{" "}
                  {formatDateTime(report.finished_at)}
                </p>
                <p className={styles.reportMeta}>
                  {report.generated_by === "template" ? "模板生成（未调用 LLM）" : report.generated_by}
                  {report.verification
                    ? ` · ${report.verification.verified_claims} 条结论已校验 · ${report.verification.evidence_items} 条证据`
                    : ""}
                </p>

                {report.metrics.length > 0 ? (
                  <div className={styles.metrics}>
                    {report.metrics.map((metric) => (
                      <div key={metric.key} className={styles.metric}>
                        <span className={styles.metricLabel}>{metric.label}</span>
                        <span className={styles.metricValue}>{metric.value}</span>
                        <span
                          className={`${styles.metricDot} ${METRIC_DOT[metric.state] ?? ""}`}
                          aria-label={`指标分级：${metric.state}`}
                          role="img"
                        />
                      </div>
                    ))}
                  </div>
                ) : null}

                {report.sections.map((section) => {
                  const evidence = section.evidence ?? [];
                  const isAi = section.source === "ai";
                  return (
                    <div key={section.key} className={styles.reportSection}>
                      <h4 className={styles.reportSectionTitle}>
                        {section.title}
                        {isAi ? <span className={styles.aiTag}>AI 生成</span> : null}
                      </h4>
                      <pre className={isAi ? `${styles.reportBody} ${styles.aiBody}` : styles.reportBody}>
                        {section.body}
                      </pre>
                      {isAi && section.note ? (
                        <p className={styles.aiNote}>{section.note}</p>
                      ) : null}
                      {evidence.length > 0 ? (
                        <ul className={styles.evidenceList}>
                          {evidence.map((item, index) => (
                            <li key={index} className={styles.evidenceItem}>
                              <span className={styles.evidenceRef}>
                                step {item.step_id ?? "—"}
                              </span>
                              <code className={styles.evidenceQuote}>{item.quote}</code>
                            </li>
                          ))}
                        </ul>
                      ) : null}
                    </div>
                  );
                })}

                {report.unverified?.length ? (
                  <div className={styles.reportSection} role="alert">
                    <h4 className={styles.unverifiedTitle}>未核实结论（不得当作事实）</h4>
                    <p className={styles.unverifiedHint}>
                      证据校验未通过：引用片段不在对应步骤的输出里。系统没有把它们当作事实，也没有静默丢弃。
                    </p>
                    <ul className={styles.unverifiedList}>
                      {report.unverified.map((item, index) => (
                        <li key={index} className={styles.unverifiedItem}>
                          <span className={styles.unverifiedConclusion}>{item.conclusion || "（无结论文本）"}</span>
                          <span className={styles.unverifiedReason}>{item.reason_label || item.reason}</span>
                          {item.evidence?.map((ev, evIndex) => (
                            <code key={evIndex} className={styles.unverifiedQuote}>
                              step {ev.step_id ?? "—"}：{ev.quote}（{ev.reason ?? "未通过"}）
                            </code>
                          ))}
                        </li>
                      ))}
                    </ul>
                  </div>
                ) : null}
            </section>
          ) : null}
        </div>

        {/* ───────────── 任务历史（从排查记录里长出来） ───────────── */}
        <aside className={styles.side}>
          <section className="panel">
            <div className="panel-head">
              <div>
                <h3>排查记录</h3>
                <p>点开任意一条回放全过程。</p>
              </div>
              <span className="mini-tag">{history.length} 条</span>
            </div>
          {history.length === 0 ? (
              <p className={styles.hint}>还没有记录。发起一次排查后，这里可以随时回放。</p>
          ) : (
            <ul className={styles.history}>
              {history.map((item) => (
                <li key={item.id}>
                  <button
                    type="button"
                    className={`${styles.historyItem} ${task?.id === item.id ? styles.historyActive : ""}`}
                    onClick={() => void openTask(item.id)}
                  >
                    <span className={styles.historyTitle}>{item.title}</span>
                    <span className={styles.historyMeta}>
                      <span className={`badge ${TASK_BADGE[item.status] ?? "badge"}`}>{item.status_label}</span>
                      <span>{item.server_name}</span>
                      <span>{formatDateTime(item.created_at)}</span>
                    </span>
                  </button>
                </li>
              ))}
            </ul>
          )}
          </section>

          <div className={`panel ${styles.promise}`}>
            <p className={styles.promiseTitle}>没经你同意，不动手</p>
            <p className={styles.hint}>
              命中危险命令（删除文件、重启服务、改权限…）时，agent 会停下来弹出审批卡；
              批准前不执行任何变更，审批人、时间、结果全部写进审计日志。
            </p>
          </div>
        </aside>
      </div>
    </main>
  );
}
