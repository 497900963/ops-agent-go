"use client";

/**
 * 总览页（docs/垂直Agent开发方案.md §页面设计 1）：服务器卡片 + 待处理告警。
 *
 * 数据源只有一个：`GET /opsapi/overview`（后端组装：servers 表 + 指标采集快照 +
 * audit_logs 里的失败记录）。页面**不做业务判断**——状态文案（在线/负载偏高/离线/
 * 未采集）、告警标题与级别、空状态提示全部来自接口，前端只负责上色和排版。
 *
 * 三种「不是白屏」的状态（本卡验收标准第 3 条）：
 * 1. 加载中 → 骨架卡片；
 * 2. 接口失败 → 红色横幅 + 重试按钮 + 原因文案（401 则跳登录页）；
 * 3. 没有机器 / 还没采集 / 采集失败 → 明确的空状态与逐台机器的原因。
 *
 * 自动刷新 60 秒一次：客户开着页面就能看到机器状态变化，不用手点。
 */

import { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";

import { ApiError, apiFetch } from "@/lib/api";

import styles from "./overview.module.css";

type ServerStatus = "online" | "degraded" | "offline" | "unknown";
type MetricsStatus = "ok" | "stale" | "missing" | "error";

type ServerCard = {
  id: number;
  name: string;
  host: string | null;
  port: number;
  ssh_user: string | null;
  status: ServerStatus;
  status_text: string;
  cpu_percent: number | null;
  memory_percent: number | null;
  disk_percent: number | null;
  uptime_seconds: number | null;
  collected_at: string | null;
  metrics_status: MetricsStatus;
  metrics_status_text: string;
  metrics_message: string | null;
  alerts: number;
};

type Alert = {
  id: string;
  level: "critical" | "warning";
  kind: string;
  title: string;
  detail: string;
  server_id: number | null;
  server: string | null;
  created_at: string;
  count: number;
};

type Overview = {
  generated_at: string;
  tenant_id: number | null;
  data_status: "ok" | "empty";
  summary: {
    servers_total: number;
    online: number;
    degraded: number;
    offline: number;
    unknown: number;
    alerts: number;
    critical: number;
    warning: number;
  };
  servers: ServerCard[];
  alerts: Alert[];
  collector: {
    status: "ok" | "never" | "corrupt";
    updated_at: string | null;
    path: string | null;
    message: string | null;
    stale_after_seconds: number;
  };
  warnings: string[];
};

const REFRESH_MS = 60_000;

/** 状态 → 徽标配色（.badge-ok / .badge-warn / .badge-danger 来自 globals.css） */
const STATUS_BADGE: Record<ServerStatus, string> = {
  online: "badge badge-ok",
  degraded: "badge badge-warn",
  offline: "badge badge-danger",
  unknown: "badge",
};

const STATUS_DOT: Record<ServerStatus, string> = {
  online: "dot",
  degraded: "dot",
  offline: "dot",
  unknown: "dot",
};

function pad(value: number): string {
  return String(value).padStart(2, "0");
}

/** UTC ISO → 浏览器本地时间（给人看的那一列） */
function formatLocal(iso: string | null): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return (
    `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ` +
    `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
  );
}

/** 「3 分钟前」这类相对时间：卡片脚注用，鼠标悬停看绝对时间 */
function formatRelative(iso: string | null): string {
  if (!iso) return "—";
  const then = new Date(iso).getTime();
  if (Number.isNaN(then)) return iso;
  const diff = Date.now() - then;
  if (diff < 0) return "刚刚";
  const minutes = Math.floor(diff / 60_000);
  if (minutes < 1) return "刚刚";
  if (minutes < 60) return `${minutes} 分钟前`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours} 小时前`;
  return `${Math.floor(hours / 24)} 天前`;
}

function formatUptime(seconds: number | null): string {
  if (!seconds || seconds <= 0) return "—";
  const days = Math.floor(seconds / 86_400);
  const hours = Math.floor((seconds % 86_400) / 3_600);
  return days > 0 ? `${days} 天 ${hours} 小时` : `${hours} 小时`;
}

function percent(value: number | null): string {
  return value == null ? "—" : `${value.toFixed(1)}%`;
}

/** 指标条：数值来自接口，颜色只是「离阈值多远」的视觉提示 */
function Meter({ label, value }: { label: string; value: number | null }) {
  const width = value == null ? 0 : Math.min(100, Math.max(0, value));
  const tone = value == null ? "mute" : value >= 90 ? "danger" : value >= 85 ? "warn" : "ok";
  return (
    <div className={styles.meter}>
      <div className={styles.meterTop}>
        <span className={styles.meterLabel}>{label}</span>
        <span className={styles.meterValue}>{percent(value)}</span>
      </div>
      <div
        className={styles.bar}
        role="progressbar"
        aria-label={label}
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={value == null ? undefined : Math.round(width)}
        aria-valuetext={percent(value)}
      >
        <span className={`${styles.fill} ${styles[`fill_${tone}`]}`} style={{ width: `${width}%` }} />
      </div>
    </div>
  );
}

function ServerTile({ server }: { server: ServerCard }) {
  return (
    <article className={`card ${styles.tile}`} aria-label={`服务器 ${server.name}`}>
      <header className={styles.tileHead}>
        <div className={styles.tileTitleWrap}>
          <h3 className={styles.tileName}>{server.name}</h3>
          <span className={styles.tileHost}>
            {server.ssh_user ? `${server.ssh_user}@` : ""}
            {server.host ?? "—"}:{server.port}
          </span>
        </div>
        <span className={STATUS_BADGE[server.status]}>
          <span className={STATUS_DOT[server.status]} aria-hidden="true" />
          {server.status_text}
        </span>
      </header>

      <div className={styles.meters}>
        <Meter label="CPU" value={server.cpu_percent} />
        <Meter label="内存" value={server.memory_percent} />
        <Meter label="磁盘" value={server.disk_percent} />
      </div>

      {server.metrics_message ? (
        <p className={styles.tileNote}>
          <span className={styles.noteTag}>{server.metrics_status_text}</span>
          {server.metrics_message}
        </p>
      ) : null}

      <footer className={styles.tileFoot}>
        <span title={server.collected_at ? `${formatLocal(server.collected_at)}（本地时间）` : undefined}>
          {server.collected_at ? `采集于 ${formatRelative(server.collected_at)}` : "尚未采集"}
        </span>
        <span>已运行 {formatUptime(server.uptime_seconds)}</span>
        {server.alerts > 0 ? (
          <span className={styles.tileAlerts}>{server.alerts} 条告警</span>
        ) : (
          <span className={styles.tileClear}>无告警</span>
        )}
      </footer>
    </article>
  );
}

function AlertRow({ alert }: { alert: Alert }) {
  return (
    <li className={`${styles.alertRow} ${alert.level === "critical" ? styles.alertCritical : styles.alertWarning}`}>
      <span className={alert.level === "critical" ? "badge badge-danger" : "badge badge-warn"}>
        {alert.level === "critical" ? "严重" : "警告"}
      </span>
      <div className={styles.alertBody}>
        <p className={styles.alertTitle}>
          {alert.title}
          {alert.server ? <span className={styles.alertServer}> · {alert.server}</span> : null}
        </p>
        <p className={styles.alertDetail}>{alert.detail}</p>
      </div>
      <time className={styles.alertTime} title={`${formatLocal(alert.created_at)}（本地时间）`}>
        {formatRelative(alert.created_at)}
      </time>
    </li>
  );
}

function Skeleton() {
  return (
    <div className="grid grid-cards" aria-hidden="true">
      {[0, 1, 2].map((i) => (
        <div key={i} className={`card ${styles.tile} ${styles.skeletonTile}`}>
          <span className={styles.skeletonLine} style={{ width: "55%" }} />
          <span className={styles.skeletonLine} style={{ width: "80%" }} />
          <span className={styles.skeletonLine} style={{ width: "70%" }} />
        </div>
      ))}
    </div>
  );
}

export default function OverviewView() {
  const router = useRouter();
  const [data, setData] = useState<Overview | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(
    async (signal?: { cancelled: boolean }) => {
      setLoading(true);
      setError(null);
      try {
        const body = await apiFetch<Overview>("/overview");
        if (signal?.cancelled) return;
        setData(body);
      } catch (err) {
        if (signal?.cancelled) return;
        if (err instanceof ApiError && err.status === 401) {
          router.replace("/login/");
          return;
        }
        setError(err instanceof Error ? err.message : "加载总览失败");
      } finally {
        if (!signal?.cancelled) setLoading(false);
      }
    },
    [router],
  );

  useEffect(() => {
    const signal = { cancelled: false };
    void load(signal);
    const timer = setInterval(() => void load(signal), REFRESH_MS);
    return () => {
      signal.cancelled = true;
      clearInterval(timer);
    };
  }, [load]);

  const summary = data?.summary;
  const servers = data?.servers ?? [];
  const alerts = data?.alerts ?? [];
  const empty = data?.data_status === "empty";
  const firstLoad = loading && data === null;

  return (
    <main className="page">
      <div className="page-head">
        <div>
          <h1 className="page-title">总览</h1>
          <p className="page-sub">机器都好着，一眼看完。</p>
        </div>
        <div className="page-actions">
          {data?.collector.updated_at ? (
            <span className="badge" title={data.collector.path ?? undefined}>
              指标采集于 {formatRelative(data.collector.updated_at)}
            </span>
          ) : (
            <span className="badge badge-warn">尚未采集指标</span>
          )}
          <button className="btn btn-sm" type="button" onClick={() => void load()} disabled={loading}>
            {loading ? "刷新中…" : "刷新"}
          </button>
        </div>
      </div>

      {error ? (
        <div className={styles.errorBanner} role="alert">
          <div>
            <strong>读取总览失败</strong>
            <p className={styles.errorDetail}>
              {error}
              {error.includes("503") || error.includes("init-db")
                ? "（后端库还没初始化：先执行 ops-agent init-db）"
                : ""}
            </p>
          </div>
          <button className="btn btn-sm" type="button" onClick={() => void load()}>
            重试
          </button>
        </div>
      ) : null}

      <div className="grid grid-stats">
        <div className="card stat">
          <div className="stat-label">服务器</div>
          <div className={`stat-value ${firstLoad ? "is-muted" : ""}`}>
            {firstLoad ? "—" : summary?.servers_total ?? 0}
          </div>
          <div className="stat-hint">
            {summary && summary.degraded > 0 ? `${summary.degraded} 台负载偏高` : "纳管中的机器"}
          </div>
        </div>
        <div className="card stat">
          <div className="stat-label">在线</div>
          <div className={`stat-value ${firstLoad ? "is-muted" : ""}`}>
            {firstLoad ? "—" : summary?.online ?? 0}
          </div>
          <div className="stat-hint">
            {summary && summary.offline > 0 ? `${summary.offline} 台离线` : "最近一次采集结果"}
          </div>
        </div>
        <div className="card stat">
          <div className="stat-label">待处理告警</div>
          <div className={`stat-value ${firstLoad ? "is-muted" : ""} ${summary && summary.alerts > 0 ? styles.statAlert : ""}`}>
            {firstLoad ? "—" : summary?.alerts ?? 0}
          </div>
          <div className="stat-hint">
            {summary && summary.critical > 0
              ? `${summary.critical} 条严重 · ${summary.warning} 条警告`
              : "需要人看一眼的事"}
          </div>
        </div>
        <div className="card stat">
          <div className="stat-label">未采集</div>
          <div className={`stat-value ${firstLoad ? "is-muted" : ""}`}>
            {firstLoad ? "—" : summary?.unknown ?? 0}
          </div>
          <div className="stat-hint">执行 ops-agent collect</div>
        </div>
      </div>

      {data && data.warnings.length > 0 ? (
        <div className={styles.notice} role="status">
          <span className="badge badge-warn">提示</span>
          <ul className={styles.noticeList}>
            {data.warnings.map((warning) => (
              <li key={warning}>{warning}</li>
            ))}
          </ul>
        </div>
      ) : null}

      <section className="section" aria-label="服务器">
        <div className="section-head">
          <h2 className="section-title">服务器</h2>
          <span className="section-note">
            在线状态 · CPU / 内存 / 磁盘
            {data?.generated_at ? ` · 更新于 ${formatRelative(data.generated_at)}` : ""}
          </span>
        </div>

        {firstLoad ? (
          <Skeleton />
        ) : servers.length === 0 ? (
          <div className={`card ${styles.emptyCard}`}>
            <span className="badge">尚未接入服务器</span>
            <p className="empty-title">还没有纳管任何机器</p>
            <p className="empty-desc">
              用 <code>POST /opsapi/servers</code> 登记机器（name / host / port / ssh_user），
              再执行 <code>ops-agent collect</code> 采集一次指标，卡片就会出现在这里。
            </p>
          </div>
        ) : (
          <div className="grid grid-cards">
            {servers.map((server) => (
              <ServerTile key={server.id} server={server} />
            ))}
          </div>
        )}
      </section>

      <section className="section" aria-label="待处理告警">
        <div className="section-head">
          <h2 className="section-title">待处理告警</h2>
          <span className="section-note">
            {summary && summary.alerts > 0
              ? `严重 ${summary.critical} · 警告 ${summary.warning}`
              : "主机失联与命令失败都会出现在这里"}
          </span>
        </div>

        {firstLoad ? (
          <div className={`card ${styles.emptyCard}`} aria-busy="true">
            <p className="empty-title">正在读取告警…</p>
          </div>
        ) : alerts.length === 0 ? (
          <div className={`card ${styles.emptyCard}`}>
            <p className="empty-title">{empty ? "还没有机器，自然没有告警" : "暂无待处理告警"}</p>
            <p className="empty-desc">
              {empty
                ? "登记服务器并采集一次指标后，失联与命令失败会在这里列出来。"
                : "所有机器最近一次采集都正常；命令执行失败也会在这里出现。"}
              {summary && summary.unknown > 0 ? "（部分机器还没有采集数据，状态未知。）" : ""}
            </p>
          </div>
        ) : (
          <ul className={styles.alertList}>
            {alerts.map((alert) => (
              <AlertRow key={alert.id} alert={alert} />
            ))}
          </ul>
        )}

        {alerts.length > 0 ? (
          <p className={styles.footLink}>
            命令类告警来自 <Link href="/audit/">审计日志</Link>（只读，append-only）。
          </p>
        ) : null}
      </section>
    </main>
  );
}
