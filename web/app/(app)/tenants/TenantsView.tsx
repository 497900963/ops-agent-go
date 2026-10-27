"use client";

/**
 * 租户 / 客户管理页（看板卡 t_5e63d763 + t_586205e6）。
 *
 * 同一张表、两种叫法——数据源都是 `GET /opsapi/tenants`，只有 `mode` 决定它叫「租户」还是
 * 「客户」，以及列表显示哪几列：
 * - `server` 租户是账号与机器的隔离单元：名称 / 服务器数 / 用户数 / 建租户时间；
 * - `single` 客户是运维自己给客户分组的标签：表单**只有 `name` 一个字段**，列表显示
 *   服务器数 / 最近排查时间（`last_diagnose_at`，只在 single 由后端附在租户行上）。
 *
 * 数据全走 `/opsapi`：
 *   - `GET    /tenants`    列表（admin only，含 servers / users 计数）
 *   - `POST   /tenants`    新建（重名 409）
 *   - `PATCH  /tenants/{id}`  改名（唯一可改字段）
 *   - `DELETE /tenants/{id}`  删除（有引用 409 并给出计数）
 *
 * 前端**不做**业务判断：删除失败（"还有 N 台机器 / M 个账号 / K 条审计记录"）
 * 全部由后端下发的可读文案 + 计数，这里直接展示。
 *
 * 视觉沿用上游 7442c5a 控制台：`.panel` + `.table-wrap` + `.data-table` + `.modal-card`。
 */

import { useCallback, useEffect, useState, type FormEvent } from "react";
import { useRouter } from "next/navigation";

import { ApiError, apiFetch, authMe, DEFAULT_MODE, type OpsMode } from "@/lib/api";
import { Icon } from "@/components/Icon";

type TenantRow = {
  id: number;
  name: string;
  created_at: string;
  servers: number;
  users: number;
  /** 客户视图字段（卡 t_586205e6）：该客户最近一次排查的时间；`server` 下没有这个键。 */
  last_diagnose_at?: string | null;
};

type TenantListResponse = { tenants: TenantRow[]; count: number };

type LoadError = { message: string; status: number };

type ModalMode = { mode: "create" } | { mode: "edit"; tenant: TenantRow };

function pad(value: number): string {
  return String(value).padStart(2, "0");
}

function formatLocal(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return (
    `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ` +
    `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
  );
}

/** 页面上的名词：单机版叫「客户」，服务器版叫「租户」（与导航、顶栏同一口径）。 */
function scopeWord(mode: OpsMode): string {
  return mode === "single" ? "客户" : "租户";
}

function TenantModal({
  mode,
  noun,
  onSubmit,
  onCancel,
}: {
  mode: Exclude<ModalMode, null>;
  noun: string;
  onSubmit: (name: string) => Promise<void>;
  onCancel: () => void;
}) {
  const [name, setName] = useState(mode.mode === "edit" ? mode.tenant.name : "");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const isEdit = mode.mode === "edit";

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !busy) onCancel();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [busy, onCancel]);

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    setError(null);
    setBusy(true);
    try {
      await onSubmit(name);
    } catch (err) {
      setError(err instanceof Error ? err.message : "提交失败");
    } finally {
      setBusy(false);
    }
  }

  const title = isEdit ? `改名 · ${mode.tenant.name}` : `新建${noun}`;

  return (
    <div className="modal-overlay" role="dialog" aria-modal="true" aria-label={title}>
      <div className="modal-card">
        <div className="modal-head">
          <h3>{title}</h3>
          <button aria-label="关闭" className="icon-button" onClick={onCancel} type="button">
            <Icon name="close" size={18} />
          </button>
        </div>

        <form id="tenant-form" className="modal-body" onSubmit={(event) => void handleSubmit(event)}>
          <label className="field">
            <span>{noun}名称（唯一，去空白）</span>
            <input
              className="input"
              required
              maxLength={64}
              placeholder="生产 / 测试 / 客户 A"
              value={name}
              onChange={(event) => setName(event.target.value)}
            />
          </label>
          <span className="section-note">
            名称是本页唯一的可编辑字段：改名后立即生效，重名会被后端 409 拦下。
          </span>
          {error ? (
            <div className="form-error" role="alert">
              <Icon name="alert" size={16} />
              <span>{error}</span>
            </div>
          ) : null}
        </form>

        <div className="modal-foot">
          <span className="section-note">
            删除{noun}前，先把账号与机器迁移走；否则后端会带计数 409。
          </span>
          <div className="page-actions">
            <button className="ghost-button" disabled={busy} onClick={onCancel} type="button">
              取消
            </button>
            <button className="primary-button" disabled={busy} type="submit" form="tenant-form">
              {busy ? <span className="spinner" aria-hidden="true" /> : null}
              {busy ? "提交中…" : isEdit ? "保存" : "创建"}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}

export function TenantsView() {
  const router = useRouter();
  const [rows, setRows] = useState<TenantRow[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<LoadError | null>(null);
  const [modal, setModal] = useState<ModalMode | null>(null);
  const [busy, setBusy] = useState(false);
  const [mode, setMode] = useState<OpsMode>(DEFAULT_MODE);

  // mode 只从 /auth/me 拿（静态导出拿不到运行期配置）：它决定页面叫「客户」还是「租户」
  useEffect(() => {
    let cancelled = false;
    authMe()
      .then((body) => {
        if (!cancelled && body) setMode(body.mode);
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, []);

  const noun = scopeWord(mode);
  const isCustomer = mode === "single";

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await apiFetch<TenantListResponse>("/tenants");
      setRows(res.tenants);
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        router.replace("/login/");
        return;
      }
      setError({
        message: err instanceof Error ? err.message : `读取${noun}列表失败`,
        status: err instanceof ApiError ? err.status : 0,
      });
    } finally {
      setLoading(false);
    }
  }, [noun, router]);

  useEffect(() => {
    void load();
  }, [load]);

  async function handleSubmit(name: string): Promise<void> {
    setBusy(true);
    try {
      if (modal?.mode === "create") {
        await apiFetch("/tenants", {
          method: "POST",
          body: JSON.stringify({ name: name.trim() }),
        });
      } else if (modal?.mode === "edit") {
        await apiFetch(`/tenants/${modal.tenant.id}`, {
          method: "PATCH",
          body: JSON.stringify({ name: name.trim() }),
        });
      }
      setModal(null);
      await load();
    } finally {
      setBusy(false);
    }
  }

  async function handleDelete(row: TenantRow) {
    if (!window.confirm(`删除${noun}「${row.name}」？`)) return;
    setBusy(true);
    try {
      try {
        await apiFetch(`/tenants/${row.id}`, { method: "DELETE" });
      } catch (err) {
        if (err instanceof ApiError && err.status === 409) {
          // 后端 detail 是 { message, servers, users, ... }，直接展示 message
          const text = typeof err.message === "string" ? err.message : "删除被后端拒绝";
          window.alert(`删除被后端拒绝：${text}`);
          return;
        }
        throw err;
      }
      await load();
    } catch (err) {
      window.alert(err instanceof Error ? err.message : "删除失败");
    } finally {
      setBusy(false);
    }
  }

  return (
    <main className="page">
      <div className="page-head">
        <div>
          <h2 className="page-title">{noun}</h2>
          <p className="page-sub">
            {isCustomer
              ? "单机版把租户当客户用：给客户分组，机器挂到客户下面。表单只有名称一个字段，列表显示每个客户的服务器数与最近排查时间。"
              : "租户是账号与机器的隔离单元。删除失败会显示后端给的计数（还有 N 台机器 / M 个账号 / K 条审计记录）。"}
          </p>
        </div>
        <div className="page-actions">
          <button className="ghost-button" disabled={busy} onClick={() => void load()} type="button">
            <Icon name="refresh" size={15} />
            {loading ? "刷新中…" : "刷新"}
          </button>
          <button className="primary-button" disabled={busy} onClick={() => setModal({ mode: "create" })} type="button">
            <Icon name="plus" size={16} />
            新建{noun}
          </button>
        </div>
      </div>

      {error ? (
        <div className="error-banner" role="alert">
          <div>
            <strong>读取{noun}列表失败{error.status > 0 ? `（HTTP ${error.status}）` : ""}</strong>
            <p className="alert-detail">{error.message}</p>
          </div>
          <button className="ghost-button" type="button" onClick={() => void load()} disabled={loading}>
            重试
          </button>
        </div>
      ) : null}

      <section className="panel">
        <div className="panel-head">
          <div>
            <h3>{noun}列表</h3>
            <p>{isCustomer ? "名称 / 服务器数 / 最近排查时间。" : "名称 / 服务器数 / 用户数 / 建租户时间。"}</p>
          </div>
          <span className="mini-tag">{loading ? "加载中" : `${rows.length} 个`}</span>
        </div>

        {loading && rows.length === 0 ? (
          <div className="empty" aria-busy="true">
            <span className="empty-icon">
              <Icon name="clock" size={22} />
            </span>
            <h4 className="empty-title">正在读取{noun}列表…</h4>
          </div>
        ) : rows.length === 0 ? (
          <div className="empty">
            <span className="empty-icon">
              <Icon name="book" size={22} />
            </span>
            <h4 className="empty-title">还没有任何{noun}</h4>
            <p className="empty-desc">
              {isCustomer
                ? "点右上角「新建客户」；新增服务器时要选一个客户，机器的租户归属就跟着它走。"
                : "点右上角「新建租户」；账号与机器都需要绑定到一个租户。"}
            </p>
          </div>
        ) : isCustomer ? (
          <div className="table-wrap">
            <table className="data-table">
              <thead>
                <tr>
                  <th>名称</th>
                  <th className="num">服务器数</th>
                  <th>最近排查时间</th>
                  <th style={{ textAlign: "right" }}>操作</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((row) => (
                  <tr key={row.id}>
                    <td className="data-name">
                      <span>#{row.id}</span>
                      <span style={{ marginLeft: 8 }}>{row.name}</span>
                    </td>
                    <td className="num">{row.servers}</td>
                    <td className="data-time">{formatLocal(row.last_diagnose_at)}</td>
                    <td>
                      <div className="row-actions">
                        <button
                          className="ghost-button compact"
                          onClick={() => setModal({ mode: "edit", tenant: row })}
                          type="button"
                        >
                          改名
                        </button>
                        <button
                          className="ghost-button compact danger"
                          onClick={() => void handleDelete(row)}
                          type="button"
                        >
                          删除
                        </button>
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <div className="table-wrap">
            <table className="data-table">
              <thead>
                <tr>
                  <th>名称</th>
                  <th className="num">服务器数</th>
                  <th className="num">用户数</th>
                  <th>建租户时间</th>
                  <th style={{ textAlign: "right" }}>操作</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((row) => (
                  <tr key={row.id}>
                    <td className="data-name">
                      <span>#{row.id}</span>
                      <span style={{ marginLeft: 8 }}>{row.name}</span>
                    </td>
                    <td className="num">{row.servers}</td>
                    <td className="num">{row.users}</td>
                    <td className="data-time">{formatLocal(row.created_at)}</td>
                    <td>
                      <div className="row-actions">
                        <button
                          className="ghost-button compact"
                          onClick={() => setModal({ mode: "edit", tenant: row })}
                          type="button"
                        >
                          改名
                        </button>
                        <button
                          className="ghost-button compact danger"
                          onClick={() => void handleDelete(row)}
                          type="button"
                        >
                          删除
                        </button>
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {modal ? (
        <TenantModal
          mode={modal}
          noun={noun}
          onSubmit={(name) => handleSubmit(name)}
          onCancel={() => setModal(null)}
        />
      ) : null}
    </main>
  );
}
