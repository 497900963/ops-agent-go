"use client";

/**
 * 租户管理页（看板卡 t_5e63d763）：
 * 表格 = 名称 / 服务器数 / 用户数 / 建租户时间 + 新增 / 改名 / 删除。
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

import { ApiError, apiFetch } from "@/lib/api";
import { Icon } from "@/components/Icon";

type TenantRow = {
  id: number;
  name: string;
  created_at: string;
  servers: number;
  users: number;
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

function TenantModal({
  mode,
  onSubmit,
  onCancel,
}: {
  mode: Exclude<ModalMode, null>;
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

  const title = isEdit ? `改名 · ${mode.tenant.name}` : "新建租户";

  return (
    <div className="modal-overlay" role="dialog" aria-modal="true" aria-label={title}>
      <div className="modal-card">
        <div className="modal-head">
          <h3>{title}</h3>
          <button aria-label="关闭" className="icon-button" onClick={onCancel} type="button">
            <Icon name="close" size={18} />
          </button>
        </div>

        <form className="modal-body" onSubmit={(event) => void handleSubmit(event)}>
          <label className="field">
            <span>租户名称（唯一，去空白）</span>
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
            租户是账号与机器的隔离单元；改名后立即生效，重名会被后端 409 拦下。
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
            删除租户前，先把账号与机器迁移走；否则后端会带计数 409。
          </span>
          <div className="page-actions">
            <button className="btn btn-ghost" disabled={busy} onClick={onCancel} type="button">
              取消
            </button>
            <button className="btn btn-primary" disabled={busy} type="submit">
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
        message: err instanceof Error ? err.message : "读取租户列表失败",
        status: err instanceof ApiError ? err.status : 0,
      });
    } finally {
      setLoading(false);
    }
  }, [router]);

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
    if (!window.confirm(`删除租户「${row.name}」？`)) return;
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
          <h2 className="page-title">租户</h2>
          <p className="page-sub">
            租户是账号与机器的隔离单元。删除失败会显示后端给的计数（还有 N 台机器 /
            M 个账号 / K 条审计记录）。
          </p>
        </div>
        <div className="page-actions">
          <button className="btn btn-ghost" disabled={busy} onClick={() => void load()} type="button">
            <Icon name="refresh" size={15} />
            {loading ? "刷新中…" : "刷新"}
          </button>
          <button className="btn btn-primary" disabled={busy} onClick={() => setModal({ mode: "create" })} type="button">
            <Icon name="plus" size={16} />
            新建租户
          </button>
        </div>
      </div>

      {error ? (
        <div className="error-banner" role="alert">
          <div>
            <strong>读取租户列表失败{error.status > 0 ? `（HTTP ${error.status}）` : ""}</strong>
            <p className="alert-detail">{error.message}</p>
          </div>
          <button className="btn btn-ghost" type="button" onClick={() => void load()} disabled={loading}>
            重试
          </button>
        </div>
      ) : null}

      <section className="panel">
        <div className="panel-head">
          <div>
            <h3>租户列表</h3>
            <p>名称 / 服务器数 / 用户数 / 建租户时间。</p>
          </div>
          <span className="mini-tag">{loading ? "加载中" : `${rows.length} 个`}</span>
        </div>

        {loading && rows.length === 0 ? (
          <div className="empty" aria-busy="true">
            <span className="empty-icon">
              <Icon name="clock" size={22} />
            </span>
            <h4 className="empty-title">正在读取租户列表…</h4>
          </div>
        ) : rows.length === 0 ? (
          <div className="empty">
            <span className="empty-icon">
              <Icon name="book" size={22} />
            </span>
            <h4 className="empty-title">还没有任何租户</h4>
            <p className="empty-desc">
              点右上角「新建租户」；账号与机器都需要绑定到一个租户。
            </p>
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
                          className="btn btn-ghost btn-sm"
                          onClick={() => setModal({ mode: "edit", tenant: row })}
                          type="button"
                        >
                          改名
                        </button>
                        <button
                          className="btn btn-danger btn-sm"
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
          onSubmit={(name) => handleSubmit(name)}
          onCancel={() => setModal(null)}
        />
      ) : null}
    </main>
  );
}
