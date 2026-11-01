"use client";

/**
 * 总览页（docs/垂直Agent开发方案.md §页面设计 1）：服务器卡片 + 待处理告警。
 *
 * 数据源只有一个：`GET /opsapi/overview`（后端组装：servers 表 + 指标采集快照 +
 * audit_logs 里的失败记录）。页面**不做业务判断**——状态文案（在线/负载偏高/离线/
 * 未采集）、告警标题与级别、空状态提示全部来自接口，前端只负责上色和排版。
 *
 * 「不是白屏」的四种状态（看板卡验收标准第 3 条）：
 * 1. 加载中 → 骨架卡片；
 * 2. 接口失败 → 红色横幅 + 重试按钮 + 原因文案，各区块给占位说明
 *   （不显示「还没有纳管任何机器」这种与错误矛盾的文案；401 则跳登录页）；
 * 3. 没有机器 → 空状态 + 下一步操作（登记服务器 / 采集指标）；
 * 4. 采集失败 → 顶部提示 + 每台机器卡片上的失败原因。
 *
 * 自动刷新 60 秒一次：用户开着页面就能看到机器状态变化，不用手点。
 *
 * 构成按 7442c5a 原版单页控制台（2026-10-27 监工恢复）：hero 卡（轨道视觉 +
 * 浮动 chip + 状态行）→ stat-grid 四卡 → 服务器面板 → overview-grid 双列
 * （待处理告警 + 系统状态 status-list）→ quick-grid 快速入口。
 * 类名全部是 7442c5a 的原始类（globals.css 里现成），数据与状态逻辑沿用本页既有实现。
 */

import { useCallback, useEffect, useRef, useState } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";

import { ApiError, apiFetch, onActiveCustomerChange } from "@/lib/api";
import { Icon } from "@/components/Icon";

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

type LoadError = { message: string; status: number };

const REFRESH_MS = 60_000;

/**
 * 状态 → 徽标配色 + 卡片左侧色条。
 * 徽标类（.badge-ok / .badge-warn / .badge-danger）来自 globals.css；
 * 色条只用于「扫一眼」区分状态，状态本身的文案仍来自接口的 status_text。
 */
const STATUS_STYLE: Record<ServerStatus, { badge: string; tile: string }> = {
  online: { badge: "badge badge-ok", tile: "" },
  degraded: { badge: "badge badge-warn", tile: styles.tileDegraded },
  offline: { badge: "badge badge-danger", tile: styles.tileOffline },
  unknown: { badge: "badge", tile: styles.tileUnknown },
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

function StatCard({
  icon,
  tone,
  label,
  value,
  muted,
  note,
  hint,
}: {
  icon: "server" | "check" | "alert" | "clock";
  tone: "cyan" | "green" | "amber" | "violet";
  label: string;
  value: string;
  muted: boolean;
  note: string;
  hint: string;
}) {
  return (
    <article className={`stat-card tone-${tone}`}>
      <div className="stat-top">
        <span className="stat-icon">
          <Icon name={icon} size={18} />
        </span>
        <span className="stat-note">{note}</span>
      </div>
      <strong className={`stat-value ${muted ? "is-muted" : ""}`}>{value}</strong>
      <span className="stat-label">{label}</span>
      <span className="stat-note stat-hint">{hint}</span>
    </article>
  );
}

/** 7442c5a 原版状态行：左标签右值，值按 tone 上色 */
function StatusRow({
  label,
  value,
  tone = "neutral",
}: {
  label: string;
  value: string;
  tone?: "neutral" | "good" | "warn";
}) {
  return (
    <div className="status-row">
      <span>{label}</span>
      <strong className={`status-value is-${tone}`}>{value}</strong>
    </div>
  );
}

function ServerTile({ server }: { server: ServerCard }) {
  const tone = STATUS_STYLE[server.status] ?? { badge: "badge", tile: "" };
  return (
    <article
      className={`card ${styles.tile} ${tone.tile}`}
      aria-label={`服务器 ${server.name}，状态 ${server.status_text}`}
    >
      <header className={styles.tileHead}>
        <div className={styles.tileTitleWrap}>
          <h3 className={styles.tileName}>{server.name}</h3>
          <span className={styles.tileHost}>
            {server.ssh_user ? `${server.ssh_user}@` : ""}
            {server.host ?? "—"}:{server.port}
          </span>
        </div>
        <span className={tone.badge}>
          <span className="dot" aria-hidden="true" />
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
  const critical = alert.level === "critical";
  return (
    <li className={`${styles.alertRow} ${critical ? styles.alertCritical : styles.alertWarning}`}>
      <span className={critical ? "badge badge-danger" : "badge badge-warn"}>
        {critical ? "严重" : "警告"}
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

function ReadFailed({ section }: { section: string }) {
  return (
    <div className="empty">
      <span className="empty-icon">
        <Icon name="alert" size={22} />
      </span>
      <h4 className="empty-title">「{section}」暂时读不到</h4>
      <p className="empty-desc">原因见上方提示；点「重试」再拉一次，不会白屏。</p>
    </div>
  );
}

export default function OverviewView() {
  const router = useRouter();
  const [data, setData] = useState<Overview | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<LoadError | null>(null);
  const [health, setHealth] = useState<{ version: string } | null>(null);
  const [healthFailed, setHealthFailed] = useState(false);
  const flight = useRef<AbortController | null>(null);

  const loadHealth = useCallback(async () => {
    try {
      const body = await apiFetch<{ version: string }>("/health");
      setHealth(body);
      setHealthFailed(false);
    } catch {
      setHealthFailed(true);
    }
  }, []);

  const load = useCallback(async () => {
    // 上一次还没回来的请求先掐掉：手动刷新和定时刷新撞车时，旧的响应不能覆盖新的
    flight.current?.abort();
    const controller = new AbortController();
    flight.current = controller;

    setLoading(true);
    setError(null);
    try {
      const body = await apiFetch<Overview>("/overview", { signal: controller.signal });
      setData(body);
    } catch (err) {
      if (controller.signal.aborted) return;
      if (err instanceof ApiError && err.status === 401) {
        router.replace("/login/");
        return;
      }
      setError({
        message: err instanceof Error ? err.message : "读取总览失败",
        status: err instanceof ApiError ? err.status : 0,
      });
    } finally {
      if (flight.current === controller) setLoading(false);
    }
  }, [router]);

  useEffect(() => {
    void load();
    void loadHealth();
    const timer = setInterval(() => void load(), REFRESH_MS);
    return () => {
      flight.current?.abort();
      clearInterval(timer);
    };
  }, [load, loadHealth]);

  // 切换租户（顶栏 EnvSwitcher，卡 t_139f5317）：整个空间换租户，总览立即重拉。
  useEffect(() => {
    return onActiveCustomerChange(() => void load());
  }, [load]);

  const summary = data?.summary;
  const servers = data?.servers ?? [];
  const alerts = data?.alerts ?? [];
  const hasData = data !== null;
  const failed = !hasData && error !== null;
  const empty = data?.data_status === "empty";
  const firstLoad = loading && !hasData;

  // ── hero 区文案（7442c5a 构成，数值全部来自 /overview 的真实数据）──
  const heroCopy = failed
    ? "总览数据暂时读不到。恢复之后，服务器状态、待处理告警和排查任务会在这里汇总。"
    : empty
      ? "还没有纳管的机器。登记第一台服务器、采集一次指标，这里就会亮起来。"
      : summary
        ? `当前纳管 ${summary.servers_total} 台服务器，${summary.online} 台在线` +
          (summary.alerts > 0 ? `，${summary.alerts} 条告警等你处理。` : "，暂无待处理告警。")
        : "服务器状态、待处理告警和排查任务会在这里汇总。";
  const heroChipA = hasData ? "API 200" : failed ? "API 离线" : "检测中";
  const heroChipC = summary ? `${summary.servers_total} 台纳管` : "SQLite";
  const heroStatus = !data
    ? failed
      ? "控制面数据读取失败"
      : "正在读取控制面数据"
    : data.collector.status === "corrupt"
      ? "指标快照读取失败，见下方提示"
      : data.collector.updated_at
        ? `指标采集于 ${formatRelative(data.collector.updated_at)}`
        : "尚未采集指标";

  return (
    <main className="page">
      <div className="page-stack">
        <div className="page-intro">
          <p>先看到机器都好着，再处理真正需要你的事。</p>
          <div className="intro-actions">
            <span className="connection-tag">
              <span className={`mini-dot ${health ? "is-good" : "is-bad"}`} />
              {health ? `已连接 · v${health.version}` : healthFailed ? "连接失败" : "连接中"}
            </span>
            <button
              className="icon-button bordered"
              onClick={() => {
                void load();
                void loadHealth();
              }}
              title="刷新健康状态"
              type="button"
            >
              <Icon name="refresh" size={16} />
            </button>
          </div>
        </div>

        <section className="hero-card">
          <div className="hero-copy">
            <span className="eyebrow">ALL SYSTEMS, ONE GLANCE</span>
            <h2>
              先看总览，
              <br />
              再处理真正需要你的事。
            </h2>
            <p>{heroCopy}</p>
            <div className="hero-actions">
              <Link className="primary-button small" href="/servers/">
                <Icon name="plus" size={16} />
                添加服务器
              </Link>
              <Link className="ghost-button" href="/diagnose/">
                发起排查
                <Icon name="arrow" size={16} />
              </Link>
            </div>
          </div>
          <div className="hero-visual" aria-hidden="true">
            <div className="orbit orbit-one" />
            <div className="orbit orbit-two" />
            <div className="orbit orbit-three" />
            <div className="hero-core">
              <span className="core-pulse" />
              <Icon name="server" size={28} />
            </div>
            <span className="hero-chip chip-a">{heroChipA}</span>
            <span className="hero-chip chip-b">AUDIT ON</span>
            <span className="hero-chip chip-c">{heroChipC}</span>
          </div>
          <div className="hero-status">
            <span className="live-dot" />
            <span>{heroStatus}</span>
          </div>
        </section>

        {error ? (
          <div className={styles.errorBanner} role="alert">
            <div>
              <strong>读取总览失败{error.status > 0 ? `（HTTP ${error.status}）` : ""}</strong>
              <p className={styles.errorDetail}>{error.message}</p>
            </div>
            <button className="ghost-button compact" type="button" onClick={() => void load()} disabled={loading}>
              重试
            </button>
          </div>
        ) : null}

        <section className="stat-grid" aria-label="关键指标">
          <StatCard
            icon="server"
            tone="cyan"
            label="服务器"
            value={hasData ? String(summary?.servers_total ?? 0) : "—"}
            muted={!hasData}
            note="纳管中"
            hint={
              failed
                ? "读取失败"
                : summary && summary.degraded > 0
                  ? `${summary.degraded} 台负载偏高`
                  : "纳管中的机器"
            }
          />
          <StatCard
            icon="check"
            tone="green"
            label="在线"
            value={hasData ? String(summary?.online ?? 0) : "—"}
            muted={!hasData}
            note="最近采集"
            hint={
              failed
                ? "读取失败"
                : summary && summary.offline > 0
                  ? `${summary.offline} 台离线`
                  : "最近一次采集结果"
            }
          />
          <StatCard
            icon="alert"
            tone="amber"
            label="待处理告警"
            value={hasData ? String(summary?.alerts ?? 0) : "—"}
            muted={!hasData}
            note="需要处理"
            hint={
              failed
                ? "读取失败"
                : summary && summary.critical > 0
                  ? `${summary.critical} 条严重 · ${summary.warning} 条警告`
                  : "主机失联与命令失败"
            }
          />
          <StatCard
            icon="clock"
            tone="violet"
            label="未采集"
            value={hasData ? String(summary?.unknown ?? 0) : "—"}
            muted={!hasData}
            note="待采集"
            hint={failed ? "读取失败" : "执行 ops-agent collect"}
          />
        </section>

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

        <section className="panel" aria-label="服务器">
          <div className="panel-head">
            <div>
              <h3>服务器</h3>
              <p>
                在线状态 · CPU / 内存 / 磁盘
                {data?.generated_at ? ` · 更新于 ${formatRelative(data.generated_at)}` : ""}
              </p>
            </div>
            <span className="mini-tag">{servers.length} 台</span>
          </div>

          {firstLoad ? (
            <Skeleton />
          ) : failed ? (
            <ReadFailed section="服务器" />
          ) : servers.length === 0 ? (
            <div className="empty">
              <span className="empty-icon">
                <Icon name="server" size={22} />
              </span>
              <h4 className="empty-title">还没有纳管任何机器</h4>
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

        <div className="overview-grid">
          <section className="panel" aria-label="待处理告警">
            <div className="panel-head">
              <div>
                <h3>待处理告警</h3>
                <p>
                  {summary && summary.alerts > 0
                    ? `严重 ${summary.critical} · 警告 ${summary.warning}`
                    : "主机失联与命令失败都会出现在这里"}
                </p>
              </div>
              <span className="mini-tag">
                {empty ? "尚无机器" : failed ? "读取失败" : `${alerts.length} 条`}
              </span>
            </div>

            {firstLoad ? (
              <div className="empty" aria-busy="true">
                <span className="empty-icon">
                  <Icon name="clock" size={22} />
                </span>
                <h4 className="empty-title">正在读取告警…</h4>
              </div>
            ) : failed ? (
              <ReadFailed section="待处理告警" />
            ) : alerts.length === 0 ? (
              <div className="empty">
                <span className="empty-icon">
                  <Icon name="check" size={22} />
                </span>
                <h4 className="empty-title">{empty ? "还没有机器，自然没有告警" : "暂无待处理告警"}</h4>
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

          <section className="panel" aria-label="系统状态">
            <div className="panel-head">
              <div>
                <h3>系统状态</h3>
                <p>数据与采集链路的真实情况。</p>
              </div>
              <button className="ghost-button compact" onClick={() => void load()} type="button" disabled={loading}>
                <Icon name="refresh" size={15} />
                {loading ? "刷新中…" : "刷新"}
              </button>
            </div>
            <div className="status-list">
              <StatusRow
                label="数据更新"
                tone={hasData ? "good" : "neutral"}
                value={data?.generated_at ? formatRelative(data.generated_at) : "—"}
              />
              <StatusRow
                label="指标采集"
                tone={
                  !data ? "neutral" : data.collector.status === "corrupt" ? "warn" : data.collector.updated_at ? "good" : "neutral"
                }
                value={
                  !data
                    ? "—"
                    : data.collector.status === "corrupt"
                      ? "快照读取失败"
                      : data.collector.updated_at
                        ? formatRelative(data.collector.updated_at)
                        : "尚未采集"
                }
              />
              <StatusRow
                label="在线机器"
                tone={summary && summary.offline > 0 ? "warn" : "good"}
                value={summary ? `${summary.online} / ${summary.servers_total} 在线` : "—"}
              />
              <StatusRow
                label="告警分布"
                tone={summary && summary.critical > 0 ? "warn" : "neutral"}
                value={summary ? `严重 ${summary.critical} · 警告 ${summary.warning}` : "—"}
              />
              <StatusRow
                label="当前租户"
                value={data?.tenant_id != null ? `#${data.tenant_id}` : "—"}
              />
              <StatusRow label="自动刷新" tone="good" value="每 60 秒" />
            </div>
          </section>
        </div>

        <section className="panel">
          <div className="panel-head">
            <div>
              <h3>快速开始</h3>
              <p>三个最常用的入口。</p>
            </div>
            <span className="mini-tag">快捷入口</span>
          </div>
          <div className="quick-grid">
            <Link className="quick-card" href="/servers/">
              <span className="quick-icon tone-cyan">
                <Icon name="server" size={19} />
              </span>
              <span>
                <strong>管理服务器</strong>
                <small>登记、凭证与在线状态</small>
              </span>
              <Icon name="chevron" size={16} />
            </Link>
            <Link className="quick-card" href="/diagnose/">
              <span className="quick-icon tone-violet">
                <Icon name="spark" size={19} />
              </span>
              <span>
                <strong>发起一次智能排查</strong>
                <small>对话、计划、审批、报告</small>
              </span>
              <Icon name="chevron" size={16} />
            </Link>
            <Link className="quick-card" href="/audit/">
              <span className="quick-icon tone-green">
                <Icon name="shield" size={19} />
              </span>
              <span>
                <strong>查看审计日志</strong>
                <small>谁在什么时候做了什么</small>
              </span>
              <Icon name="chevron" size={16} />
            </Link>
          </div>
        </section>
      </div>
    </main>
  );
}
