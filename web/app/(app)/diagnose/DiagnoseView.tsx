"use client";

/**
 * 智能排查页（docs/垂直Agent开发方案.md §页面设计 2，核心页）。
 *
 * 客户描述现象 → agent 排查 → 生成报告，全过程可见：
 * - **对话框**：一句话描述现象 + 选机器 → `POST /opsapi/tasks` 发起排查；
 * - **执行时间线**（设计三原则之三：不是纯聊天）：计划 / 只读检查 / 审批 / 处置 / 报告
 *   按 seq 排成时间线，命令与输出原文可展开，历史任务可回放；
 * - **审批卡**：命中危险命令时后端把任务挂成「待审批」并返回 `pending_approval`，
 *   页面渲染审批卡，客户点「批准执行」才调 `POST /opsapi/tasks/{id}/approval`；
 * - **排查报告**：任务进入终态后 `GET /opsapi/tasks/{id}/report`，渲染后端给的
 *   sections / metrics，并可下载 markdown 原文。
 *
 * 页面只做三件事：取数、渲染、把用户动作发回后端。**没有任何业务判断**：
 * 危险标记（`requires_approval` / `risk`）、步骤状态（`status` / `status_label`）、
 * 报告结论全部由 `/opsapi` 算好；这里的状态→颜色映射只是样式。
 */

import { useCallback, useEffect, useRef, useState } from "react";
import { useRouter } from "next/navigation";

import { ApiError, apiFetch } from "@/lib/api";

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
};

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
type ReportSection = { key: string; title: string; body: string };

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
  markdown: string;
};

type ServerOption = { id: number; name: string; host: string; port: number; ssh_user: string };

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

const METRIC_BADGE: Record<string, string> = { ok: "badge-ok", warn: "badge-warn", danger: "badge-danger" };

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

  const [servers, setServers] = useState<ServerOption[]>([]);
  const [serverId, setServerId] = useState<string>("");
  const [description, setDescription] = useState("");

  const [task, setTask] = useState<Task | null>(null);
  const [report, setReport] = useState<Report | null>(null);
  const [history, setHistory] = useState<TaskSummary[]>([]);

  const [booting, setBooting] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [live, setLive] = useState<"idle" | "live" | "closed" | "reconnecting">("idle");
  const [note, setNote] = useState("");

  /** 已经拉过报告的任务 id：避免 SSE 每次快照都重复请求 */
  const reportLoaded = useRef<number | null>(null);

  const onApiError = useCallback(
    (err: unknown, fallback: string) => {
      if (err instanceof ApiError && err.status === 401) {
        router.replace("/login/"); // 会话过期：排查数据不公开
        return;
      }
      setError(err instanceof Error ? err.message : fallback);
    },
    [router],
  );

  const loadHistory = useCallback(async (): Promise<TaskSummary[]> => {
    const body = await apiFetch<HistoryResponse>("/tasks?limit=20");
    setHistory(body.items);
    return body.items;
  }, []);

  const loadReport = useCallback(async (taskId: number) => {
    try {
      const body = await apiFetch<{ report: Report }>(`/tasks/${taskId}/report`);
      reportLoaded.current = taskId;
      setReport(body.report);
    } catch {
      // 报告可能还没落盘（任务刚进终态）：静默失败，用户可点「生成报告」重试
      reportLoaded.current = null;
    }
  }, []);

  const openTask = useCallback(
    async (taskId: number) => {
      setError(null);
      setReport(null);
      reportLoaded.current = null;
      try {
        const body = await apiFetch<{ task: Task }>(`/tasks/${taskId}`);
        setTask(body.task);
        if (body.task.report_available) void loadReport(taskId);
      } catch (err) {
        onApiError(err, "加载排查记录失败");
      }
    },
    [loadReport, onApiError],
  );

  /** 首次进页面：服务器下拉 + 任务历史；有历史就打开最近一次（刷新不丢上下文） */
  useEffect(() => {
    let cancelled = false;
    void (async () => {
      try {
        const body = await apiFetch<{ servers: ServerOption[] }>("/servers");
        if (cancelled) return;
        setServers(body.servers);
        if (body.servers.length > 0) setServerId(String(body.servers[0].id));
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
  }, [loadHistory, onApiError, openTask]);

  /** SSE：任务未结束时订阅快照直推；收到 end 关闭并补一次全量（报告此时才可生成） */
  useEffect(() => {
    if (!task || task.is_terminal) {
      setLive(task ? "closed" : "idle");
      return;
    }
    const taskId = task.id;
    const source = new EventSource(`/opsapi/tasks/${taskId}/events`);
    setLive("live");

    source.addEventListener("task", (event) => {
      const data = JSON.parse((event as MessageEvent<string>).data) as Task;
      setTask(data);
    });
    source.addEventListener("end", () => {
      source.close();
      setLive("closed");
      void (async () => {
        try {
          const body = await apiFetch<{ task: Task }>(`/tasks/${taskId}`);
          setTask(body.task);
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

  async function startInvestigation() {
    const text = description.trim();
    if (!text || !serverId) return;
    setBusy(true);
    setError(null);
    setReport(null);
    reportLoaded.current = null;
    try {
      const body = await apiFetch<{ task: Task }>("/tasks", {
        method: "POST",
        body: JSON.stringify({ server_id: Number(serverId), description: text }),
      });
      setTask(body.task);
      setDescription("");
      await loadHistory();
    } catch (err) {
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

  return (
    <main className="page">
      <div className="page-head">
        <div>
          <h1 className="page-title">智能排查</h1>
          <p className="page-sub">说现象，agent 动手排查；危险操作先问你。</p>
        </div>
        <div className="page-actions">
          <span className={`badge ${task && task.pending_approval ? "badge-warn" : "badge-accent"}`}>
            {live === "live" ? "时间线实时推送中" : live === "reconnecting" ? "重连中…" : "SSE 直推"}
          </span>
        </div>
      </div>

      <div className={styles.layout}>
        <div className={styles.main}>
          {/* ───────────── 对话框：描述现象 ───────────── */}
          <section className="section" style={{ marginTop: 0 }}>
            <div className="card card-pad">
              <div className={styles.composerHead}>
                <span className={styles.composerLabel}>描述现象</span>
                <span className={styles.hint}>越具体越好：哪台机器、什么时间、什么报错</span>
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
                <label className={styles.serverPick}>
                  <span className="field-label">目标机器</span>
                  <select
                    className="input"
                    value={serverId}
                    onChange={(event) => setServerId(event.target.value)}
                    disabled={busy || !hasServers}
                  >
                    {servers.map((server) => (
                      <option key={server.id} value={server.id}>
                        {server.name}（{server.host}）
                      </option>
                    ))}
                  </select>
                </label>
                <div className={styles.composerActions}>
                  <button
                    className="btn"
                    type="button"
                    onClick={() => setDescription("")}
                    disabled={busy || !description}
                  >
                    清空
                  </button>
                  <button
                    className="btn btn-primary"
                    type="button"
                    onClick={() => void startInvestigation()}
                    disabled={busy || !description.trim() || !hasServers}
                  >
                    {busy ? "提交中…" : "开始排查"}
                  </button>
                </div>
              </div>
              {!hasServers && !booting ? (
                <p className={styles.hint}>
                  还没有登记服务器：先在本租户下登记一台（`POST /opsapi/servers`），再发起排查。
                </p>
              ) : null}
              {error ? <p className="form-error">{error}</p> : null}
            </div>
          </section>

          {/* ───────────── 执行时间线 ───────────── */}
          <section className="section">
            <div className="section-head">
              <h2 className="section-title">执行时间线</h2>
              <span className="section-note">
                {task ? `${task.step_count} 步 · ${formatDateTime(task.created_at)} 开始` : "每一步的命令与输出都留在这里，可回放"}
              </span>
            </div>

            {!task ? (
              <div className="card card-pad">
                <div className={styles.empty}>
                  <p className="empty-title">还没有排查记录</p>
                  <p className="empty-desc">
                    开始一次排查后，这里按时间顺序长出每一步：排查计划、只读检查的命令与输出、审批卡、
                    处置结果和最后的报告；危险操作会停下来等你确认。
                  </p>
                </div>
              </div>
            ) : (
              <div className="card card-pad">
                <div className={styles.bubbleRow}>
                  <div className={styles.bubble}>
                    <span className={styles.bubbleRole}>你</span>
                    <p className={styles.bubbleText}>{task.title}</p>
                  </div>
                  <div className={styles.agentRow}>
                    <span className={styles.agentName}>agent</span>
                    <span className={`badge ${TASK_BADGE[task.status] ?? "badge"}`}>{task.status_label}</span>
                    <span className={styles.hint}>
                      {task.server.name}（{task.server.host}）
                    </span>
                  </div>
                </div>

                <ol className="timeline">
                  {task.steps.map((step) => (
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

                        {step.status === "pending_approval" && task.pending_approval ? (
                          <div className="approval">
                            <div className="approval-head">
                              <span aria-hidden="true">⚠</span> 需要你确认才会执行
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
                                className="btn btn-primary"
                                type="button"
                                onClick={() => void decide("approve")}
                                disabled={busy}
                              >
                                批准执行
                              </button>
                              <button
                                className="btn btn-ghost"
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
                  ))}
                </ol>

                {task.is_terminal ? (
                  <div className={styles.reportBar}>
                    <button
                      className="btn btn-sm"
                      type="button"
                      onClick={() => void loadReport(task.id)}
                      disabled={busy}
                    >
                      {report ? "重新生成报告" : "生成排查报告"}
                    </button>
                    <a className="btn btn-ghost btn-sm" href={`/opsapi/tasks/${task.id}/report.md`}>
                      下载 Markdown
                    </a>
                  </div>
                ) : null}
              </div>
            )}
          </section>

          {/* ───────────── 排查报告 ───────────── */}
          {report ? (
            <section className="section">
              <div className="section-head">
                <h2 className="section-title">排查报告</h2>
                <span className="section-note">
                  {report.status_label} · 生成于 {formatDateTime(report.generated_at)}
                </span>
              </div>
              <div className="card card-pad">
                <h3 className={styles.reportTitle}>{report.title}</h3>
                <p className={styles.reportMeta}>
                  {report.server.name}（{report.server.host}） · {formatDateTime(report.created_at)} →{" "}
                  {formatDateTime(report.finished_at)}
                </p>

                {report.metrics.length > 0 ? (
                  <div className={styles.metrics}>
                    {report.metrics.map((metric) => (
                      <div key={metric.key} className={styles.metric}>
                        <span className={styles.metricLabel}>{metric.label}</span>
                        <span className={styles.metricValue}>{metric.value}</span>
                        <span className={`badge ${METRIC_BADGE[metric.state] ?? "badge"}`}>
                          {metric.state === "ok" ? "正常" : metric.state === "warn" ? "偏高" : "危险"}
                        </span>
                      </div>
                    ))}
                  </div>
                ) : null}

                {report.sections.map((section) => (
                  <div key={section.key} className={styles.reportSection}>
                    <h4 className={styles.reportSectionTitle}>{section.title}</h4>
                    <pre className={styles.reportBody}>{section.body}</pre>
                  </div>
                ))}
              </div>
            </section>
          ) : null}
        </div>

        {/* ───────────── 任务历史（从排查记录里长出来） ───────────── */}
        <aside className={styles.side}>
          <div className="section-head">
            <h2 className="section-title">排查记录</h2>
            <span className="section-note">{history.length} 条</span>
          </div>
          {history.length === 0 ? (
            <div className="card card-pad">
              <p className={styles.hint}>还没有记录。发起一次排查后，这里可以随时回放。</p>
            </div>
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

          <div className={`card card-pad ${styles.promise}`}>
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
