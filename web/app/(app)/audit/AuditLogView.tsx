"use client";

/**
 * 审计日志页（docs/垂直Agent开发方案.md §页面设计 4）：
 * 每条命令 **谁、何时、哪台机器、执行了什么、结果** —— 「凭证安全 + 审计」卖点的承载页。
 *
 * 数据源只有一个：`GET /opsapi/audit-logs`（只读接口，底层 audit_logs append-only）。
 * 页面**不提供任何修改 / 删除入口**——这是验收标准第三条，也是产品承诺。
 *
 * 筛选：服务器下拉（后端随列表返回本租户的服务器）+ 起止日期（按浏览器本地时区
 * 换算成 UTC 传给后端，因为 audit_logs.created_at 存的是 UTC）。
 * 视觉沿用上游 7442c5a 控制台：panel + panel-head 包住 audit-table，筛选走 field 网格。
 */

import { useCallback, useEffect, useMemo, useState } from "react";
import { useRouter } from "next/navigation";

import { ApiError, apiFetch, onActiveCustomerChange } from "@/lib/api";
import { Icon } from "@/components/Icon";

import styles from "./audit.module.css";

/** audit_logs 的一行 + join 出来的操作人 / 服务器名字（字段见 GET /opsapi/audit-logs）。 */
type AuditRow = {
  id: number;
  created_at: string;
  user_id: number | null;
  username: string | null;
  server_id: number | null;
  server_name: string | null;
  server_host: string | null;
  command: string;
  result: string | null;
};

type ServerOption = { id: number; name: string | null; host: string | null };

type AuditResponse = {
  source: string;
  readonly: boolean;
  timezone: string;
  items: AuditRow[];
  total: number;
  limit: number;
  offset: number;
  servers: ServerOption[];
};

/** 每页条数（与后端默认值一致；后端上限 500） */
const PAGE_SIZE = 100;

function pad(value: number): string {
  return String(value).padStart(2, "0");
}

/** 本地时区的日期串（date input 的值）→ 当天 00:00:00 的 UTC ISO。 */
function localDayStart(day: string): string | null {
  if (!day) return null;
  const d = new Date(`${day}T00:00:00`);
  return Number.isNaN(d.getTime()) ? null : d.toISOString();
}

/** 本地时区的日期串 → 当天 23:59:59.999 的 UTC ISO（含边界）。 */
function localDayEnd(day: string): string | null {
  if (!day) return null;
  const d = new Date(`${day}T23:59:59.999`);
  return Number.isNaN(d.getTime()) ? null : d.toISOString();
}

/** UTC ISO → 浏览器本地时间（表格里给人看的那一列）。 */
function formatLocal(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return (
    `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ` +
    `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
  );
}

/** 操作人：join 到 users 就显示用户名；账号已删就显示 id；没有 user_id（系统触发）显示 — */
function operatorLabel(row: AuditRow): string {
  if (row.username) return row.username;
  if (row.user_id != null) return `用户#${row.user_id}`;
  return "—";
}

function serverLabel(row: AuditRow): string {
  if (row.server_name) return row.server_name;
  if (row.server_id != null) return `服务器#${row.server_id}`;
  return "—";
}

function serverOptionLabel(option: ServerOption): string {
  const name = option.name ?? `服务器#${option.id}`;
  return option.host ? `${name}（${option.host}）` : name;
}

export default function AuditLogView() {
  const router = useRouter();

  const [serverId, setServerId] = useState("");
  const [sinceDay, setSinceDay] = useState("");
  const [untilDay, setUntilDay] = useState("");
  const [offset, setOffset] = useState(0);

  const [data, setData] = useState<AuditResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const query = useMemo(() => {
    const params = new URLSearchParams();
    if (serverId) params.set("server_id", serverId);
    const since = localDayStart(sinceDay);
    const until = localDayEnd(untilDay);
    if (since) params.set("since", since);
    if (until) params.set("until", until);
    params.set("limit", String(PAGE_SIZE));
    params.set("offset", String(offset));
    return params.toString();
  }, [serverId, sinceDay, untilDay, offset]);

  const load = useCallback(
    async (signal?: { cancelled: boolean }) => {
      setLoading(true);
      setError(null);
      try {
        const body = await apiFetch<AuditResponse>(`/audit-logs?${query}`);
        if (signal?.cancelled) return;
        setData(body);
      } catch (err) {
        if (signal?.cancelled) return;
        if (err instanceof ApiError && err.status === 401) {
          // 会话过期：审计数据不公开，回登录页
          router.replace("/login/");
          return;
        }
        setError(err instanceof Error ? err.message : "加载审计日志失败");
      } finally {
        if (!signal?.cancelled) setLoading(false);
      }
    },
    [query, router],
  );

  useEffect(() => {
    const signal = { cancelled: false };
    void load(signal);
    return () => {
      signal.cancelled = true;
    };
  }, [load]);

  // 切换租户（顶栏 EnvSwitcher，卡 t_139f5317）：审计按会话租户作用域，切换后回到第 1 页重拉。
  useEffect(() => {
    return onActiveCustomerChange(() => {
      setOffset(0);
      void load();
    });
  }, [load]);

  function resetFilters() {
    setServerId("");
    setSinceDay("");
    setUntilDay("");
    setOffset(0);
  }

  const rows = data?.items ?? [];
  const total = data?.total ?? 0;
  const filtersActive = Boolean(serverId || sinceDay || untilDay);
  const hasPrev = offset > 0;
  const hasNext = offset + rows.length < total;
  const rangeText = rows.length
    ? `第 ${offset + 1}–${offset + rows.length} 条 / 共 ${total} 条`
    : `共 ${total} 条`;

  return (
    <main className="page">
      <div className="page-intro">
        <p>每条命令谁、何时、哪台机器、执行了什么、结果。只增不改，数据来自 <code>audit_logs</code>。</p>
        <div className="intro-actions">
          <span className="badge badge-accent">
            <span className="mini-dot is-good" aria-hidden="true" />
            只读 · append-only
          </span>
          <button className="ghost-button compact" type="button" onClick={() => void load()} disabled={loading}>
            <Icon name="refresh" size={14} />
            {loading ? "刷新中…" : "刷新"}
          </button>
        </div>
      </div>

      <section className="panel" aria-label="筛选条件">
        <div className="panel-head">
          <div>
            <h3>筛选条件</h3>
            <p>时间按浏览器本地时区筛选与显示，库里的 created_at 存的是 UTC。</p>
          </div>
          {filtersActive ? <span className="mini-tag">筛选生效</span> : null}
        </div>
        <div className={styles.filters}>
          <label className="field">
            <span className="field-label">服务器</span>
            <select
              id="audit-server"
              className="input"
              value={serverId}
              onChange={(event) => {
                setServerId(event.target.value);
                setOffset(0);
              }}
            >
              <option value="">全部服务器</option>
              {(data?.servers ?? []).map((option) => (
                <option key={option.id} value={String(option.id)}>
                  {serverOptionLabel(option)}
                </option>
              ))}
            </select>
          </label>

          <label className="field">
            <span className="field-label">起始日期</span>
            <input
              id="audit-since"
              className="input"
              type="date"
              value={sinceDay}
              max={untilDay || undefined}
              onChange={(event) => {
                setSinceDay(event.target.value);
                setOffset(0);
              }}
            />
          </label>

          <label className="field">
            <span className="field-label">结束日期</span>
            <input
              id="audit-until"
              className="input"
              type="date"
              value={untilDay}
              min={sinceDay || undefined}
              onChange={(event) => {
                setUntilDay(event.target.value);
                setOffset(0);
              }}
            />
          </label>

          <div className={styles.filterActions}>
            <button className="ghost-button compact" type="button" onClick={resetFilters} disabled={!filtersActive}>
              重置
            </button>
          </div>
        </div>
      </section>

      {error ? (
        <div className={styles.alert} role="alert">
          <span>
            <Icon name="alert" size={15} />
            <span className={styles.alertText}>{error}</span>
          </span>
          <button className="ghost-button compact" type="button" onClick={() => void load()}>
            重试
          </button>
        </div>
      ) : null}

      <section className="panel" aria-label="命令记录">
        <div className="panel-head">
          <div>
            <h3>命令记录</h3>
            <p>每条记录对应一次命令执行，不可修改、不可删除。</p>
          </div>
          <span className="mini-tag">
            {loading && !data ? "加载中" : rangeText}
          </span>
        </div>

        <div className="table-wrap">
          <table className="audit-table">
            <thead>
              <tr>
                <th className="num">时间</th>
                <th>操作人</th>
                <th>服务器</th>
                <th>命令 / 操作</th>
                <th>结果</th>
              </tr>
            </thead>
            <tbody>
              {rows.length === 0 ? (
                <tr>
                  <td colSpan={5}>
                    <div className="empty">
                      <span className="empty-icon">
                        <Icon name="shield" size={22} />
                      </span>
                      <h4 className="empty-title">
                        {loading ? "加载中…" : filtersActive ? "该筛选条件下没有记录" : "暂无审计记录"}
                      </h4>
                      <p className="empty-desc">
                        {filtersActive
                          ? "换一个服务器或时间范围试试。"
                          : "每次执行都会写一条不可修改的记录（audit_logs，append-only）。"}
                      </p>
                    </div>
                  </td>
                </tr>
              ) : (
                rows.map((row) => (
                  <tr key={row.id}>
                    <td className="num" title={`${row.created_at}（UTC）`}>
                      {formatLocal(row.created_at)}
                    </td>
                    <td>{operatorLabel(row)}</td>
                    <td>
                      <span className={styles.serverName}>{serverLabel(row)}</span>
                      {row.server_host ? <span className={styles.host}>{row.server_host}</span> : null}
                    </td>
                    <td>
                      <code className={styles.command}>{row.command}</code>
                    </td>
                    <td>
                      <span className={styles.result} title={row.result ?? undefined}>
                        {row.result ?? "—"}
                      </span>
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>

        <div className={styles.pager}>
          <span className="mini-tag">{rangeText}</span>
          <div className={styles.pagerButtons}>
            <button
              className="ghost-button compact"
              type="button"
              onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}
              disabled={!hasPrev || loading}
            >
              <Icon name="chevron" size={14} className={styles.prevIcon} />
              上一页
            </button>
            <button
              className="ghost-button compact"
              type="button"
              onClick={() => setOffset(offset + PAGE_SIZE)}
              disabled={!hasNext || loading}
            >
              下一页
              <Icon name="arrow" size={14} />
            </button>
          </div>
        </div>
      </section>
    </main>
  );
}
