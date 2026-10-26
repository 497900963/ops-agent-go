"use client";

import { useEffect, useState, type FormEvent, type ReactNode } from "react";

type User = {
  id: number;
  username: string;
  tenant_id: number | null;
};

type Health = {
  status: string;
  service: string;
  version: string;
};

type View = "overview" | "diagnose" | "tasks" | "audit" | "knowledge";

type IconName =
  | "grid"
  | "spark"
  | "history"
  | "shield"
  | "book"
  | "logout"
  | "server"
  | "alert"
  | "task"
  | "audit"
  | "plus"
  | "arrow"
  | "check"
  | "eye"
  | "eyeOff"
  | "refresh"
  | "menu"
  | "close"
  | "clock"
  | "user"
  | "lock"
  | "bolt"
  | "chevron";

const API = "/opsapi";

const NAV_ITEMS: Array<{
  id: View;
  label: string;
  icon: IconName;
  hint: string;
}> = [
  { id: "overview", label: "总览", icon: "grid", hint: "机器与告警" },
  { id: "diagnose", label: "智能排查", icon: "spark", hint: "对话与执行" },
  { id: "tasks", label: "任务历史", icon: "history", hint: "回放与报告" },
  { id: "audit", label: "审计日志", icon: "shield", hint: "谁做了什么" },
  { id: "knowledge", label: "知识库", icon: "book", hint: "SOP 与案例" },
];

const VIEW_META: Record<
  View,
  { kicker: string; title: string; description: string }
> = {
  overview: {
    kicker: "SYSTEM OVERVIEW",
    title: "总览",
    description: "先看到机器都好着，再处理真正需要你的事。",
  },
  diagnose: {
    kicker: "SMART DIAGNOSE",
    title: "智能排查",
    description: "描述现象，Agent 给出计划；危险操作先审批，再执行。",
  },
  tasks: {
    kicker: "TASK HISTORY",
    title: "任务历史",
    description: "每次排查完整留痕，可回放、可导出报告。",
  },
  audit: {
    kicker: "AUDIT TRAIL",
    title: "审计日志",
    description: "谁、何时、在哪台机器、执行了什么、结果如何。",
  },
  knowledge: {
    kicker: "KNOWLEDGE BASE",
    title: "知识库",
    description: "把 SOP、脚本和故障案例沉淀成下一次的答案。",
  },
};

function Icon({ name, size = 18 }: { name: IconName; size?: number }) {
  const common = {
    width: size,
    height: size,
    viewBox: "0 0 24 24",
    fill: "none",
    stroke: "currentColor",
    strokeWidth: 1.8,
    strokeLinecap: "round" as const,
    strokeLinejoin: "round" as const,
    "aria-hidden": true,
  };

  switch (name) {
    case "grid":
      return (
        <svg {...common}>
          <rect x="3" y="3" width="7" height="7" rx="1.5" />
          <rect x="14" y="3" width="7" height="7" rx="1.5" />
          <rect x="3" y="14" width="7" height="7" rx="1.5" />
          <rect x="14" y="14" width="7" height="7" rx="1.5" />
        </svg>
      );
    case "spark":
      return (
        <svg {...common}>
          <path d="M12 3l1.8 5.2L19 10l-5.2 1.8L12 17l-1.8-5.2L5 10l5.2-1.8L12 3Z" />
          <path d="M19 16l.8 2.2L22 19l-2.2.8L19 22l-.8-2.2L16 19l2.2-.8L19 16Z" />
        </svg>
      );
    case "history":
      return (
        <svg {...common}>
          <path d="M3 12a9 9 0 1 0 3-6.7L3 8" />
          <path d="M3 3v5h5" />
          <path d="M12 7v5l3 2" />
        </svg>
      );
    case "shield":
      return (
        <svg {...common}>
          <path d="M12 3l7 3v5.5c0 4.2-2.8 7.8-7 9.5-4.2-1.7-7-5.3-7-9.5V6l7-3Z" />
          <path d="m9.5 12 1.7 1.7 3.5-3.5" />
        </svg>
      );
    case "book":
      return (
        <svg {...common}>
          <path d="M4 5.5A2.5 2.5 0 0 1 6.5 3H20v16H6.5A2.5 2.5 0 0 0 4 21.5v-16Z" />
          <path d="M4 5.5v16" />
          <path d="M8 7h8M8 11h6" />
        </svg>
      );
    case "logout":
      return (
        <svg {...common}>
          <path d="M10 4H6a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h4" />
          <path d="m15 8 4 4-4 4" />
          <path d="M19 12H9" />
        </svg>
      );
    case "server":
      return (
        <svg {...common}>
          <rect x="3" y="4" width="18" height="6" rx="2" />
          <rect x="3" y="14" width="18" height="6" rx="2" />
          <path d="M7 7h.01M7 17h.01M11 7h5M11 17h5" />
        </svg>
      );
    case "alert":
      return (
        <svg {...common}>
          <path d="M10.3 4.3 2.8 17a2 2 0 0 0 1.7 3h15a2 2 0 0 0 1.7-3L13.7 4.3a2 2 0 0 0-3.4 0Z" />
          <path d="M12 9v4M12 17h.01" />
        </svg>
      );
    case "task":
      return (
        <svg {...common}>
          <rect x="4" y="3" width="16" height="18" rx="2" />
          <path d="M8 8h8M8 12h8M8 16h5" />
        </svg>
      );
    case "audit":
      return (
        <svg {...common}>
          <path d="M4 4h16v16H4z" />
          <path d="M8 8h8M8 12h8M8 16h5" />
        </svg>
      );
    case "plus":
      return (
        <svg {...common}>
          <path d="M12 5v14M5 12h14" />
        </svg>
      );
    case "arrow":
      return (
        <svg {...common}>
          <path d="M5 12h14M13 6l6 6-6 6" />
        </svg>
      );
    case "check":
      return (
        <svg {...common}>
          <path d="m5 12 4 4L19 6" />
        </svg>
      );
    case "eye":
      return (
        <svg {...common}>
          <path d="M2 12s3.5-6 10-6 10 6 10 6-3.5 6-10 6S2 12 2 12Z" />
          <circle cx="12" cy="12" r="2.5" />
        </svg>
      );
    case "eyeOff":
      return (
        <svg {...common}>
          <path d="m3 3 18 18" />
          <path d="M10.6 6.2A10.9 10.9 0 0 1 12 6c6.5 0 10 6 10 6a17.6 17.6 0 0 1-3.1 3.6" />
          <path d="M6.6 6.6A17.5 17.5 0 0 0 2 12s3.5 6 10 6c1.2 0 2.3-.2 3.3-.6" />
          <path d="M9.9 9.9a3 3 0 0 0 4.2 4.2" />
        </svg>
      );
    case "refresh":
      return (
        <svg {...common}>
          <path d="M20 11a8 8 0 0 0-14.8-3L3 11" />
          <path d="M3 4v7h7" />
          <path d="M4 13a8 8 0 0 0 14.8 3L21 13" />
          <path d="M21 20v-7h-7" />
        </svg>
      );
    case "menu":
      return (
        <svg {...common}>
          <path d="M4 7h16M4 12h16M4 17h16" />
        </svg>
      );
    case "close":
      return (
        <svg {...common}>
          <path d="m6 6 12 12M18 6 6 18" />
        </svg>
      );
    case "clock":
      return (
        <svg {...common}>
          <circle cx="12" cy="12" r="9" />
          <path d="M12 7v5l3 2" />
        </svg>
      );
    case "user":
      return (
        <svg {...common}>
          <circle cx="12" cy="8" r="4" />
          <path d="M4 21a8 8 0 0 1 16 0" />
        </svg>
      );
    case "lock":
      return (
        <svg {...common}>
          <rect x="5" y="10" width="14" height="11" rx="2" />
          <path d="M8 10V7a4 4 0 0 1 8 0v3" />
        </svg>
      );
    case "bolt":
      return (
        <svg {...common}>
          <path d="m13 2-9 12h7l-1 8 9-12h-7l1-8Z" />
        </svg>
      );
    case "chevron":
      return (
        <svg {...common}>
          <path d="m9 18 6-6-6-6" />
        </svg>
      );
  }
}

function Logo() {
  return (
    <div className="logo" aria-label="ops-agent">
      <span className="logo-mark">
        <span />
        <span />
        <span />
      </span>
      <span className="logo-word">
        ops<span>-agent</span>
      </span>
    </div>
  );
}

function readError(response: Response): Promise<string> {
  return response
    .json()
    .then((data) => {
      if (typeof data?.detail === "string") return data.detail;
      return `请求失败（${response.status}）`;
    })
    .catch(() => `请求失败（${response.status}）`);
}

function BootScreen() {
  return (
    <div className="boot-screen">
      <div className="boot-mark">
        <Logo />
      </div>
      <div className="boot-bar">
        <span />
      </div>
      <p>正在连接 ops-agent…</p>
    </div>
  );
}

function StatusPill({
  online,
  loading,
  version,
}: {
  online: boolean;
  loading: boolean;
  version?: string;
}) {
  return (
    <span
      className={`status-pill ${online ? "is-online" : loading ? "is-loading" : "is-offline"}`}
    >
      <span className="status-dot" />
      {online ? `API 在线${version ? ` · v${version}` : ""}` : loading ? "检测中" : "API 离线"}
    </span>
  );
}

function LoginScreen({
  health,
  healthError,
  loading,
  error,
  username,
  password,
  showPassword,
  onUsername,
  onPassword,
  onTogglePassword,
  onSubmit,
}: {
  health: Health | null;
  healthError: boolean;
  loading: boolean;
  error: string;
  username: string;
  password: string;
  showPassword: boolean;
  onUsername: (value: string) => void;
  onPassword: (value: string) => void;
  onTogglePassword: () => void;
  onSubmit: (event: FormEvent<HTMLFormElement>) => void;
}) {
  return (
    <main className="login-page">
      <section className="login-brand">
        <div className="login-brand-top">
          <Logo />
          <span className="edition-tag">SQLite MVP</span>
        </div>

        <div className="login-copy">
          <span className="eyebrow">OPERATIONS, WITHOUT THE NOISE</span>
          <h1>
            机器都好着，
            <br />
            <span>你才睡得着。</span>
          </h1>
          <p>
            一个安静、可审计的运维控制台。先看总览，再让 Agent
            把排查过程变成一条可回放的时间线。
          </p>
        </div>

        <div className="login-features">
          <div className="feature-line">
            <span className="feature-icon">
              <Icon name="shield" size={17} />
            </span>
            <div>
              <strong>每一步都留痕</strong>
              <span>命令、审批、结果，完整审计</span>
            </div>
          </div>
          <div className="feature-line">
            <span className="feature-icon">
              <Icon name="bolt" size={17} />
            </span>
            <div>
              <strong>危险操作先审批</strong>
              <span>没经同意，不动手</span>
            </div>
          </div>
          <div className="feature-line">
            <span className="feature-icon">
              <Icon name="lock" size={17} />
            </span>
            <div>
              <strong>单进程、单文件</strong>
              <span>SQLite MVP，装完即用</span>
            </div>
          </div>
        </div>

        <div className="login-brand-foot">
          <span>ops-agent / control plane</span>
          <span className="brand-foot-line" />
          <span>v{health?.version ?? "0.1.0"}</span>
        </div>
      </section>

      <section className="login-panel">
        <div className="login-panel-inner">
          <div className="login-panel-top">
            <StatusPill
              online={Boolean(health)}
              loading={!health && !healthError}
              version={health?.version}
            />
            <span className="secure-note">
              <Icon name="lock" size={13} /> 安全会话
            </span>
          </div>

          <div className="login-heading">
            <span className="eyebrow">WELCOME BACK</span>
            <h2>登录控制台</h2>
            <p>使用管理员创建的账号进入。没有注册入口。</p>
          </div>

          <form className="login-form" onSubmit={onSubmit}>
            <label className="field">
              <span>用户名</span>
              <div className="input-shell">
                <Icon name="user" size={17} />
                <input
                  autoComplete="username"
                  autoFocus
                  name="username"
                  onChange={(event) => onUsername(event.target.value)}
                  placeholder="admin"
                  spellCheck={false}
                  type="text"
                  value={username}
                />
              </div>
            </label>

            <label className="field">
              <span>密码</span>
              <div className="input-shell">
                <Icon name="lock" size={17} />
                <input
                  autoComplete="current-password"
                  name="password"
                  onChange={(event) => onPassword(event.target.value)}
                  placeholder="输入管理员密码"
                  type={showPassword ? "text" : "password"}
                  value={password}
                />
                <button
                  aria-label={showPassword ? "隐藏密码" : "显示密码"}
                  className="input-action"
                  onClick={onTogglePassword}
                  type="button"
                >
                  <Icon name={showPassword ? "eyeOff" : "eye"} size={17} />
                </button>
              </div>
            </label>

            {error ? (
              <div className="form-error" role="alert">
                <Icon name="alert" size={16} />
                <span>{error}</span>
              </div>
            ) : null}

            <button className="primary-button" disabled={loading} type="submit">
              {loading ? <span className="spinner" /> : null}
              <span>{loading ? "正在验证…" : "进入控制台"}</span>
              {!loading ? <Icon name="arrow" size={17} /> : null}
            </button>
          </form>

          <div className="login-footnote">
            <Icon name="lock" size={14} />
            <span>账号由管理员创建 · 登录凭据只以哈希形式存储</span>
          </div>
        </div>
      </section>
    </main>
  );
}

function StatCard({
  icon,
  label,
  value,
  note,
  tone,
}: {
  icon: IconName;
  label: string;
  value: string;
  note: string;
  tone: "cyan" | "violet" | "amber" | "green";
}) {
  return (
    <article className={`stat-card tone-${tone}`}>
      <div className="stat-top">
        <span className="stat-icon">
          <Icon name={icon} size={18} />
        </span>
        <span className="stat-note">{note}</span>
      </div>
      <strong className="stat-value">{value}</strong>
      <span className="stat-label">{label}</span>
    </article>
  );
}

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

function EmptyState({
  icon,
  title,
  description,
  compact = false,
}: {
  icon: IconName;
  title: string;
  description: string;
  compact?: boolean;
}) {
  return (
    <div className={`empty-state ${compact ? "is-compact" : ""}`}>
      <span className="empty-icon">
        <Icon name={icon} size={22} />
      </span>
      <h4>{title}</h4>
      <p>{description}</p>
    </div>
  );
}

function Overview({
  user,
  health,
  healthError,
  onRefresh,
  notify,
}: {
  user: User;
  health: Health | null;
  healthError: boolean;
  onRefresh: () => void;
  notify: (message: string) => void;
}) {
  const tenant = user.tenant_id ? `租户 #${user.tenant_id}` : "未绑定租户";
  return (
    <div className="page-stack">
      <section className="hero-card">
        <div className="hero-copy">
          <span className="eyebrow">ALL SYSTEMS, ONE GLANCE</span>
          <h2>先看总览，<br />再处理真正需要你的事。</h2>
          <p>
            服务器状态、待处理告警和排查任务会在这里汇总。当前是 SQLite
            MVP，先把控制台的骨架和登录链路跑通。
          </p>
          <div className="hero-actions">
            <button
              className="primary-button small"
              onClick={() => notify("添加服务器接口尚未接入，先在 servers 表建记录")}
              type="button"
            >
              <Icon name="plus" size={16} />
              添加服务器
            </button>
            <button
              className="ghost-button"
              onClick={() => notify("智能排查接口尚未接入，当前只有登录与健康检查")}
              type="button"
            >
              发起排查
              <Icon name="arrow" size={16} />
            </button>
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
          <span className="hero-chip chip-a">API 200</span>
          <span className="hero-chip chip-b">AUDIT ON</span>
          <span className="hero-chip chip-c">SQLite</span>
        </div>
        <div className="hero-status">
          <span className="live-dot" />
          <span>{health ? "控制面运行正常" : healthError ? "控制面不可达" : "正在检测控制面"}</span>
        </div>
      </section>

      <section className="stat-grid" aria-label="关键指标">
        <StatCard
          icon="server"
          label="服务器"
          note="接口待接入"
          tone="cyan"
          value="—"
        />
        <StatCard
          icon="alert"
          label="待处理告警"
          note="接口待接入"
          tone="amber"
          value="—"
        />
        <StatCard
          icon="task"
          label="进行中任务"
          note="接口待接入"
          tone="violet"
          value="—"
        />
        <StatCard
          icon="audit"
          label="今日审计"
          note="接口待接入"
          tone="green"
          value="—"
        />
      </section>

      <div className="overview-grid">
        <section className="panel">
          <div className="panel-head">
            <div>
              <h3>系统状态</h3>
              <p>当前控制面的真实连接信息。</p>
            </div>
            <button className="ghost-button compact" onClick={onRefresh} type="button">
              <Icon name="refresh" size={15} />
              刷新
            </button>
          </div>
          <div className="status-list">
            <StatusRow
              label="API 健康检查"
              tone={health ? "good" : healthError ? "warn" : "neutral"}
              value={health ? "200 OK" : healthError ? "不可达" : "检测中"}
            />
            <StatusRow label="服务版本" value={health?.version ? `v${health.version}` : "—"} />
            <StatusRow label="当前账号" value={user.username} />
            <StatusRow label="租户" value={tenant} />
            <StatusRow
              label="会话"
              tone="good"
              value="Secure cookie · 已登录"
            />
          </div>
        </section>

        <section className="panel">
          <div className="panel-head">
            <div>
              <h3>最近活动</h3>
              <p>审计日志接入后，这里会变成时间线。</p>
            </div>
            <span className="mini-tag">待接入</span>
          </div>
          <EmptyState
            compact
            description="还没有可展示的审计记录。接入 /opsapi/audit 后，每条命令会在这里留下完整上下文。"
            icon="shield"
            title="暂无审计记录"
          />
        </section>
      </div>

      <section className="panel">
        <div className="panel-head">
          <div>
            <h3>快速开始</h3>
            <p>三个入口对应接下来的三块能力。</p>
          </div>
          <span className="mini-tag">MVP 路线</span>
        </div>
        <div className="quick-grid">
          <button
            className="quick-card"
            onClick={() => notify("服务器管理接口尚未接入")}
            type="button"
          >
            <span className="quick-icon tone-cyan"><Icon name="server" size={19} /></span>
            <span><strong>接入第一台服务器</strong><small>凭证、标签与在线状态</small></span>
            <Icon name="chevron" size={16} />
          </button>
          <button
            className="quick-card"
            onClick={() => notify("智能排查接口尚未接入")}
            type="button"
          >
            <span className="quick-icon tone-violet"><Icon name="spark" size={19} /></span>
            <span><strong>发起一次智能排查</strong><small>对话、计划、审批、报告</small></span>
            <Icon name="chevron" size={16} />
          </button>
          <button
            className="quick-card"
            onClick={() => notify("审计接口尚未接入")}
            type="button"
          >
            <span className="quick-icon tone-green"><Icon name="shield" size={19} /></span>
            <span><strong>查看审计日志</strong><small>谁在什么时候做了什么</small></span>
            <Icon name="chevron" size={16} />
          </button>
        </div>
      </section>
    </div>
  );
}

function DiagnosePage({ notify }: { notify: (message: string) => void }) {
  return (
    <div className="page-stack">
      <section className="panel page-hero-panel">
        <div>
          <span className="eyebrow">HUMAN IN THE LOOP</span>
          <h2>让排查过程<br /><span>变成一条时间线。</span></h2>
          <p>
            描述现象，Agent 生成执行计划；危险命令先给你审批卡，确认后才动手。
            当前排查执行接口尚未接入，下面是计划中的交互形态。
          </p>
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
              <div><strong>{title}</strong><small>{text}</small></div>
            </div>
          ))}
        </div>
      </section>

      <section className="panel composer-panel">
        <div className="panel-head">
          <div>
            <h3>排查对话</h3>
            <p>接口接入后，这里会变成真正的执行入口。</p>
          </div>
          <span className="mini-tag">待接入</span>
        </div>
        <div className="composer">
          <div className="composer-placeholder">
            <Icon name="spark" size={20} />
            <span>描述你遇到的问题，例如「web-01 的 502 从 10 分钟前开始」</span>
          </div>
          <button
            className="primary-button small"
            onClick={() => notify("智能排查接口尚未接入")}
            type="button"
          >
            发送
            <Icon name="arrow" size={16} />
          </button>
        </div>
        <div className="composer-note">
          <Icon name="shield" size={14} />
          危险操作不会直接执行：审批卡会先出现。
        </div>
      </section>
    </div>
  );
}

function TasksPage() {
  return (
    <div className="page-stack">
      <section className="panel">
        <div className="panel-head">
          <div>
            <h3>任务历史</h3>
            <p>每次排查的完整记录会在这里回放。</p>
          </div>
          <span className="mini-tag">待接入</span>
        </div>
        <div className="filter-row" aria-disabled="true">
          <span className="filter-chip is-active">全部</span>
          <span className="filter-chip">进行中</span>
          <span className="filter-chip">已完成</span>
          <span className="filter-chip">需要审批</span>
        </div>
        <EmptyState
          description="任务接口接入后，这里会显示任务状态、耗时、执行机器和报告入口。"
          icon="history"
          title="还没有任务记录"
        />
      </section>
    </div>
  );
}

function AuditPage() {
  return (
    <div className="page-stack">
      <section className="panel">
        <div className="panel-head">
          <div>
            <h3>审计日志</h3>
            <p>append-only：只追加，不修改，不删除。</p>
          </div>
          <span className="mini-tag">待接入</span>
        </div>
        <div className="table-wrap">
          <table className="audit-table">
            <thead>
              <tr>
                <th>时间</th>
                <th>操作人</th>
                <th>服务器</th>
                <th>命令 / 操作</th>
                <th>结果</th>
              </tr>
            </thead>
            <tbody>
              <tr className="empty-row">
                <td colSpan={5}>
                  <EmptyState
                    compact
                    description="接入 /opsapi/audit 后，每条命令会带上谁、何时、哪台机器、执行了什么、结果如何。"
                    icon="shield"
                    title="暂无审计记录"
                  />
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>
    </div>
  );
}

function KnowledgePage() {
  return (
    <div className="page-stack">
      <section className="panel">
        <div className="panel-head">
          <div>
            <h3>知识库</h3>
            <p>把重复排查沉淀成下一次的答案。</p>
          </div>
          <span className="mini-tag">待接入</span>
        </div>
        <div className="knowledge-grid">
          {[
            ["SOP", "标准操作流程", "把常见故障处理写成可执行步骤。"],
            ["脚本库", "可复用命令", "按机器和风险等级归档。"],
            ["故障案例", "脱敏复盘", "从真实事件里长出排查路径。"],
          ].map(([tag, title, text]) => (
            <article className="knowledge-card" key={tag}>
              <span className="knowledge-tag">{tag}</span>
              <h4>{title}</h4>
              <p>{text}</p>
            </article>
          ))}
        </div>
        <EmptyState
          description="知识库接口尚未接入；当前页面先把信息架构留出来。"
          icon="book"
          title="还没有知识条目"
        />
      </section>
    </div>
  );
}

function Dashboard({
  user,
  health,
  healthError,
  view,
  now,
  mobileNav,
  toast,
  onView,
  onMobileNav,
  onLogout,
  onRefreshHealth,
  notify,
}: {
  user: User;
  health: Health | null;
  healthError: boolean;
  view: View;
  now: Date | null;
  mobileNav: boolean;
  toast: string | null;
  onView: (view: View) => void;
  onMobileNav: (open: boolean) => void;
  onLogout: () => void;
  onRefreshHealth: () => void;
  notify: (message: string) => void;
}) {
  const meta = VIEW_META[view];
  const initials = user.username.slice(0, 2).toUpperCase();
  const tenant = user.tenant_id ? `租户 #${user.tenant_id}` : "未绑定租户";
  const dateText = now
    ? now.toLocaleDateString("zh-CN", { month: "long", day: "numeric", weekday: "long" })
    : "—";
  const timeText = now
    ? now.toLocaleTimeString("zh-CN", { hour12: false })
    : "--:--:--";

  return (
    <div className="app-shell">
      <aside className={`sidebar ${mobileNav ? "is-open" : ""}`}>
        <div className="sidebar-top">
          <Logo />
          <button
            aria-label="关闭菜单"
            className="icon-button sidebar-close"
            onClick={() => onMobileNav(false)}
            type="button"
          >
            <Icon name="close" size={18} />
          </button>
        </div>

        <div className="tenant-card">
          <span className="tenant-orb" />
          <div>
            <small>当前空间</small>
            <strong>{tenant}</strong>
          </div>
          <span className="tenant-status" />
        </div>

        <nav className="sidebar-nav" aria-label="主导航">
          <span className="nav-label">工作台</span>
          {NAV_ITEMS.map((item) => (
            <button
              className={`nav-item ${view === item.id ? "is-active" : ""}`}
              key={item.id}
              onClick={() => {
                onView(item.id);
                onMobileNav(false);
              }}
              type="button"
            >
              <span className="nav-icon"><Icon name={item.icon} size={18} /></span>
              <span className="nav-copy">
                <strong>{item.label}</strong>
                <small>{item.hint}</small>
              </span>
              {view === item.id ? <span className="nav-active-mark" /> : null}
            </button>
          ))}
        </nav>

        <div className="sidebar-bottom">
          <div className="sidebar-note">
            <Icon name="shield" size={15} />
            <span>所有操作<br /><strong>都会留痕</strong></span>
          </div>
          <div className="user-card">
            <span className="avatar">{initials}</span>
            <div className="user-copy">
              <strong>{user.username}</strong>
              <small>{tenant}</small>
            </div>
            <button
              aria-label="退出登录"
              className="icon-button"
              onClick={onLogout}
              title="退出登录"
              type="button"
            >
              <Icon name="logout" size={17} />
            </button>
          </div>
        </div>
      </aside>

      {mobileNav ? (
        <button
          aria-label="关闭菜单"
          className="mobile-backdrop"
          onClick={() => onMobileNav(false)}
          type="button"
        />
      ) : null}

      <main className="main">
        <header className="topbar">
          <button
            aria-label="打开菜单"
            className="icon-button menu-button"
            onClick={() => onMobileNav(true)}
            type="button"
          >
            <Icon name="menu" size={19} />
          </button>
          <div className="topbar-title">
            <span>{meta.kicker}</span>
            <h1>{meta.title}</h1>
          </div>
          <div className="topbar-right">
            <div
              className={`health-pill ${health ? "is-online" : healthError ? "is-offline" : "is-loading"}`}
              title={health ? "API 健康检查通过" : healthError ? "API 不可达" : "正在检测"}
            >
              <span className="health-dot" />
              <span>{health ? "API 在线" : healthError ? "API 离线" : "检测中"}</span>
            </div>
            <div className="clock-block">
              <span>{dateText}</span>
              <strong>{timeText}</strong>
            </div>
            <div className="topbar-avatar" title={user.username}>{initials}</div>
          </div>
        </header>

        <div className="page-content">
          <div className="page-intro">
            <div>
              <p>{meta.description}</p>
            </div>
            <div className="intro-actions">
              <span className="connection-tag">
                <span className={`mini-dot ${health ? "is-good" : "is-bad"}`} />
                {health ? `已连接 · v${health.version}` : healthError ? "连接失败" : "连接中"}
              </span>
              <button
                className="icon-button bordered"
                onClick={onRefreshHealth}
                title="刷新健康状态"
                type="button"
              >
                <Icon name="refresh" size={16} />
              </button>
            </div>
          </div>

          {view === "overview" ? (
            <Overview
              health={health}
              healthError={healthError}
              notify={notify}
              onRefresh={onRefreshHealth}
              user={user}
            />
          ) : null}
          {view === "diagnose" ? <DiagnosePage notify={notify} /> : null}
          {view === "tasks" ? <TasksPage /> : null}
          {view === "audit" ? <AuditPage /> : null}
          {view === "knowledge" ? <KnowledgePage /> : null}

          <footer className="app-footer">
            <span>ops-agent · SQLite MVP</span>
            <span>页面与接口同源 · 运行期无 Node</span>
          </footer>
        </div>
      </main>

      {toast ? (
        <div className="toast" role="status">
          <span className="toast-dot" />
          {toast}
        </div>
      ) : null}
    </div>
  );
}

export default function Page() {
  const [user, setUser] = useState<User | null>(null);
  const [authLoading, setAuthLoading] = useState(true);
  const [health, setHealth] = useState<Health | null>(null);
  const [healthError, setHealthError] = useState(false);
  const [view, setView] = useState<View>("overview");
  const [now, setNow] = useState<Date | null>(null);
  const [mobileNav, setMobileNav] = useState(false);
  const [toast, setToast] = useState<string | null>(null);

  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const [loginError, setLoginError] = useState("");
  const [loginLoading, setLoginLoading] = useState(false);

  const notify = (message: string) => {
    setToast(message);
    window.setTimeout(() => setToast(null), 3200);
  };

  const refreshHealth = async () => {
    setHealthError(false);
    try {
      const response = await fetch(`${API}/health`, { cache: "no-store" });
      if (!response.ok) throw new Error("health failed");
      const data = (await response.json()) as Health;
      setHealth(data);
    } catch {
      setHealth(null);
      setHealthError(true);
    }
  };

  useEffect(() => {
    let cancelled = false;

    const boot = async () => {
      try {
        const response = await fetch(`${API}/health`, { cache: "no-store" });
        if (response.ok) {
          const data = (await response.json()) as Health;
          if (!cancelled) setHealth(data);
        } else if (!cancelled) {
          setHealthError(true);
        }
      } catch {
        if (!cancelled) setHealthError(true);
      }

      try {
        const response = await fetch(`${API}/auth/me`, {
          cache: "no-store",
          credentials: "same-origin",
        });
        if (response.ok) {
          const data = (await response.json()) as { user: User };
          if (!cancelled) setUser(data.user);
        }
      } catch {
        // 未登录或网络不可达：保持登录页，不额外打扰。
      }

      if (!cancelled) setAuthLoading(false);
    };

    void boot();
    setNow(new Date());
    const timer = window.setInterval(() => setNow(new Date()), 1000);

    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, []);

  const handleLogin = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!username.trim() || !password) {
      setLoginError("请输入用户名和密码");
      return;
    }

    setLoginLoading(true);
    setLoginError("");
    try {
      const response = await fetch(`${API}/auth/login`, {
        body: JSON.stringify({ username: username.trim(), password }),
        cache: "no-store",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        method: "POST",
      });
      if (!response.ok) {
        throw new Error(await readError(response));
      }
      const data = (await response.json()) as { user: User };
      setUser(data.user);
      setPassword("");
      setView("overview");
    } catch (error) {
      setLoginError(error instanceof Error ? error.message : "登录失败，请稍后重试");
    } finally {
      setLoginLoading(false);
    }
  };

  const handleLogout = async () => {
    try {
      await fetch(`${API}/auth/logout`, {
        credentials: "same-origin",
        method: "POST",
      });
    } catch {
      // 本地状态仍然退出；下次访问会由 /me 重新判定。
    }
    setUser(null);
    setView("overview");
    setMobileNav(false);
  };

  if (authLoading) {
    return <BootScreen />;
  }

  if (!user) {
    return (
      <LoginScreen
        error={loginError}
        health={health}
        healthError={healthError}
        loading={loginLoading}
        onPassword={setPassword}
        onSubmit={handleLogin}
        onTogglePassword={() => setShowPassword((value) => !value)}
        onUsername={setUsername}
        password={password}
        showPassword={showPassword}
        username={username}
      />
    );
  }

  return (
    <Dashboard
      health={health}
      healthError={healthError}
      mobileNav={mobileNav}
      notify={notify}
      now={now}
      onLogout={handleLogout}
      onMobileNav={setMobileNav}
      onRefreshHealth={() => void refreshHealth()}
      onView={setView}
      toast={toast}
      user={user}
      view={view}
    />
  );
}
