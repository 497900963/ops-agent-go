"use client";

/**
 * 用户管理页（看板卡 t_5e63d763）：
 * 表格 = 用户名 / 角色 / 租户 / 建号时间 + 新增 / 改角色 / 重置密码 / 删号。
 *
 * 数据全走 `/opsapi`：
 *   - `GET    /users`           列表（admin only，含 tenant_name）
 *   - `POST   /users`           建号（username / password / tenant_id / role）
 *   - `PATCH  /users/{id}`      改角色 / 改租户（username 不可改）
 *   - `POST   /users/{id}/password`  重置密码
 *   - `DELETE /users/{id}`      删号（删自己 409，删最后一个 admin 409）
 *
 * 前端**不做**业务判断：删除失败（"不能删自己" / "降级最后一个 admin" / "名下还有任务"）
 * 全部由后端下发可读文案，页面直接展示。
 *
 * 视觉沿用上游 7442c5a 控制台：`.panel` + `.table-wrap` + `.data-table` + `.modal-card`。
 */

import { useCallback, useEffect, useState, type FormEvent } from "react";
import { useRouter } from "next/navigation";

import { ApiError, apiFetch, type SessionUser } from "@/lib/api";
import { Icon } from "@/components/Icon";
import { useToast } from "@/components/Toast";

type UserRow = {
  id: number;
  username: string;
  role: "admin" | "member";
  tenant_id: number | null;
  tenant_name: string | null;
  created_at: string;
};

type TenantOption = { id: number; name: string };

type UserListResponse = { users: UserRow[]; count: number };
type TenantListResponse = { tenants: TenantOption[]; count: number };

type LoadError = { message: string; status: number };

type ModalMode =
  | { mode: "create" }
  | { mode: "edit"; user: UserRow }
  | { mode: "password"; user: UserRow };

type UserForm = {
  username: string;
  password: string;
  tenant_id: string;
  role: "admin" | "member";
};

const EMPTY_FORM: UserForm = {
  username: "",
  password: "",
  tenant_id: "",
  role: "member",
};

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

type SubmitPayload =
  | { kind: "create"; form: UserForm }
  | { kind: "edit"; id: number; form: UserForm }
  | { kind: "password"; id: number; password: string };

function UserFormModal({
  mode,
  tenants,
  selfId,
  onSubmit,
  onCancel,
}: {
  mode: Exclude<ModalMode, null>;
  tenants: TenantOption[];
  selfId: number;
  onSubmit: (payload: SubmitPayload) => Promise<void>;
  onCancel: () => void;
}) {
  const isPassword = mode.mode === "password";
  const isEdit = mode.mode === "edit";
  const isCreate = mode.mode === "create";

  const [form, setForm] = useState<UserForm>(
    isEdit
      ? {
          username: mode.user.username,
          password: "",
          tenant_id: mode.user.tenant_id ? String(mode.user.tenant_id) : "",
          role: mode.user.role,
        }
      : EMPTY_FORM,
  );
  const [newPassword, setNewPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const toast = useToast();

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !busy) onCancel();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [busy, onCancel]);

  function patch(field: keyof UserForm, value: string) {
    setForm((prev) => ({ ...prev, [field]: value }));
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    setBusy(true);
    try {
      if (isPassword && mode.mode === "password") {
        await onSubmit({ kind: "password", id: mode.user.id, password: newPassword });
        setNewPassword("");
      } else if (isCreate && mode.mode === "create") {
        await onSubmit({ kind: "create", form });
        setForm((prev) => ({ ...prev, password: "" }));
      } else if (isEdit && mode.mode === "edit") {
        await onSubmit({ kind: "edit", id: mode.user.id, form });
        setForm((prev) => ({ ...prev, password: "" }));
      }
    } catch (err) {
      // 错误统一走右上角 toast（卡 t_0b1d548f），后端下发的可读原因原样透传。
      toast.error(err instanceof Error ? err.message : "提交失败");
    } finally {
      setBusy(false);
    }
  }

  const title = isPassword
    ? `重置密码 · ${mode.user.username}`
    : isCreate
      ? "新建用户"
      : `编辑用户 · ${mode.user.username}`;

  return (
    <div className="modal-overlay" role="dialog" aria-modal="true" aria-label={title}>
      <div className="modal-card">
        <div className="modal-head">
          <h3>{title}</h3>
          <button aria-label="关闭" className="icon-button" onClick={onCancel} type="button">
            <Icon name="close" size={18} />
          </button>
        </div>

        <form className="modal-body" id="user-form" onSubmit={(event) => void handleSubmit(event)}>
          {isPassword && mode.mode === "password" ? (
            <label className="field">
              <span>新密码</span>
              <input
                className="input"
                required
                type="password"
                placeholder="输入新密码（提交后立即生效）"
                value={newPassword}
                onChange={(event) => setNewPassword(event.target.value)}
              />
            </label>
          ) : (
            <>
              <label className="field">
                <span>用户名</span>
                <input
                  className="input"
                  required
                  maxLength={64}
                  placeholder="alice"
                  value={form.username}
                  disabled={isEdit}
                  onChange={(event) => patch("username", event.target.value)}
                />
                {isEdit ? (
                  <span className="section-note" style={{ margin: 0 }}>
                    用户名不可改（会话与审计都按它索引）。
                  </span>
                ) : null}
              </label>

              <div className="grid" style={{ gridTemplateColumns: "1fr 1fr", gap: 12 }}>
                <label className="field" style={{ margin: 0 }}>
                  <span>{isCreate ? "初始密码" : "新密码（留空 = 不变）"}</span>
                  <input
                    className="input"
                    required={isCreate}
                    type="password"
                    placeholder="仅本会话可见"
                    value={form.password}
                    onChange={(event) => patch("password", event.target.value)}
                  />
                </label>
                <label className="field" style={{ margin: 0 }}>
                  <span>角色</span>
                  <select
                    className="input filter-select"
                    value={form.role}
                    onChange={(event) =>
                      patch("role", event.target.value as UserForm["role"])
                    }
                  >
                    <option value="member">member</option>
                    <option value="admin">admin</option>
                  </select>
                </label>
              </div>

              <label className="field">
                <span>所属租户</span>
                <select
                  className="input filter-select"
                  required
                  value={form.tenant_id}
                  onChange={(event) => patch("tenant_id", event.target.value)}
                >
                  <option value="">选择租户…</option>
                  {tenants.map((tenant) => (
                    <option key={tenant.id} value={String(tenant.id)}>
                      #{tenant.id} · {tenant.name}
                    </option>
                  ))}
                </select>
              </label>
            </>
          )}

        </form>

        <div className="modal-foot">
          <span className="section-note">
            {mode.mode === "edit" && mode.user.id === selfId
              ? "这是你自己的账号；删自己 / 降级最后一个 admin 由后端拦下。"
              : "提交成功后密码字段立刻清空、不回显。"}
          </span>
          <div className="page-actions">
            <button className="ghost-button" disabled={busy} onClick={onCancel} type="button">
              取消
            </button>
            <button className="primary-button" disabled={busy} type="submit" form="user-form">
              {busy ? <span className="spinner" aria-hidden="true" /> : null}
              {busy ? "提交中…" : isPassword ? "重置密码" : isCreate ? "建号" : "保存修改"}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}

function RoleBadge({ role }: { role: "admin" | "member" }) {
  return (
    <span className={`badge ${role === "admin" ? "badge-accent" : ""}`}>
      <span className="dot" aria-hidden="true" />
      {role === "admin" ? "管理员" : "成员"}
    </span>
  );
}

export function UsersView() {
  const router = useRouter();
  const toast = useToast();
  const [rows, setRows] = useState<UserRow[]>([]);
  const [tenants, setTenants] = useState<TenantOption[]>([]);
  const [self, setSelf] = useState<SessionUser | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<LoadError | null>(null);
  const [modal, setModal] = useState<ModalMode | null>(null);
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [userRes, tenantRes, meRes] = await Promise.all([
        apiFetch<UserListResponse>("/users"),
        apiFetch<TenantListResponse>("/tenants").catch(() => ({
          tenants: [] as TenantOption[],
          count: 0,
        })),
        apiFetch<{ user: SessionUser }>("/auth/me"),
      ]);
      setRows(userRes.users);
      setTenants(tenantRes.tenants);
      setSelf(meRes.user);
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        router.replace("/login/");
        return;
      }
      setError({
        message: err instanceof Error ? err.message : "读取用户列表失败",
        status: err instanceof ApiError ? err.status : 0,
      });
    } finally {
      setLoading(false);
    }
  }, [router]);

  useEffect(() => {
    void load();
  }, [load]);

  async function handleSubmit(payload: SubmitPayload): Promise<void> {
    setBusy(true);
    try {
      if (payload.kind === "password") {
        await apiFetch(`/users/${payload.id}/password`, {
          method: "POST",
          body: JSON.stringify({ password: payload.password }),
        });
        setModal(null);
        toast.success("已重置密码");
        await load();
        return;
      }

      if (payload.kind === "create") {
        await apiFetch("/users", {
          method: "POST",
          body: JSON.stringify({
            username: payload.form.username.trim(),
            password: payload.form.password,
            tenant_id: Number(payload.form.tenant_id),
            role: payload.form.role,
          }),
        });
        toast.success(`已创建用户「${payload.form.username.trim()}」`);
      } else if (payload.kind === "edit") {
        const body: Record<string, unknown> = {};
        if (payload.form.tenant_id) body.tenant_id = Number(payload.form.tenant_id);
        if (payload.form.role) body.role = payload.form.role;
        if (payload.form.password) {
          await apiFetch(`/users/${payload.id}/password`, {
            method: "POST",
            body: JSON.stringify({ password: payload.form.password }),
          });
        }
        await apiFetch(`/users/${payload.id}`, {
          method: "PATCH",
          body: JSON.stringify(body),
        });
        toast.success(`已保存用户「${payload.form.username}」的修改`);
      }
      setModal(null);
      await load();
    } finally {
      setBusy(false);
    }
  }

  async function handleDelete(row: UserRow) {
    if (!window.confirm(`删除用户「${row.username}」？`)) return;
    setBusy(true);
    try {
      try {
        await apiFetch(`/users/${row.id}`, { method: "DELETE" });
      } catch (err) {
        if (err instanceof ApiError && err.status === 409) {
          toast.error(err.message);
          return;
        }
        throw err;
      }
      toast.success(`已删除用户「${row.username}」`);
      await load();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "删除失败");
    } finally {
      setBusy(false);
    }
  }

  return (
    <main className="page">
      <div className="page-head">
        <div>
          <h2 className="page-title">用户</h2>
          <p className="page-sub">
            建号 / 改角色 / 重置密码 / 删号。删自己、删最后一个 admin 由后端拦下，
            这里显示后端给的可读原因。
          </p>
        </div>
        <div className="page-actions">
          <button className="ghost-button" disabled={busy} onClick={() => void load()} type="button">
            <Icon name="refresh" size={15} />
            {loading ? "刷新中…" : "刷新"}
          </button>
          <button className="primary-button" disabled={busy} onClick={() => setModal({ mode: "create" })} type="button">
            <Icon name="plus" size={16} />
            新建用户
          </button>
        </div>
      </div>

      {error ? (
        <div className="error-banner" role="alert">
          <div>
            <strong>读取用户列表失败{error.status > 0 ? `（HTTP ${error.status}）` : ""}</strong>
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
            <h3>账号列表</h3>
            <p>用户名 / 角色 / 租户 / 建号时间。</p>
          </div>
          <span className="mini-tag">{loading ? "加载中" : `${rows.length} 人`}</span>
        </div>

        {loading && rows.length === 0 ? (
          <div className="empty" aria-busy="true">
            <span className="empty-icon">
              <Icon name="clock" size={22} />
            </span>
            <h4 className="empty-title">正在读取用户列表…</h4>
          </div>
        ) : rows.length === 0 ? (
          <div className="empty">
            <span className="empty-icon">
              <Icon name="user" size={22} />
            </span>
            <h4 className="empty-title">还没有任何账号</h4>
            <p className="empty-desc">
              点右上角「新建用户」；至少需要一个 admin 才能登录。
            </p>
          </div>
        ) : (
          <div className="table-wrap">
            <table className="data-table">
              <thead>
                <tr>
                  <th>用户名</th>
                  <th>角色</th>
                  <th>所属租户</th>
                  <th>建号时间</th>
                  <th style={{ textAlign: "right" }}>操作</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((row) => (
                  <tr key={row.id}>
                    <td className="data-name">
                      <span>{row.username}</span>
                      {self?.id === row.id ? (
                        <span className="badge badge-accent" style={{ marginLeft: 6 }}>
                          自己
                        </span>
                      ) : null}
                    </td>
                    <td>
                      <RoleBadge role={row.role} />
                    </td>
                    <td>
                      {row.tenant_id === null ? (
                        <span className="badge">未绑定</span>
                      ) : (
                        <span>
                          #{row.tenant_id}
                          {row.tenant_name ? ` · ${row.tenant_name}` : ""}
                        </span>
                      )}
                    </td>
                    <td className="data-time">{formatLocal(row.created_at)}</td>
                    <td>
                      <div className="row-actions">
                        <button
                          className="ghost-button compact"
                          onClick={() => setModal({ mode: "edit", user: row })}
                          type="button"
                        >
                          编辑
                        </button>
                        <button
                          className="ghost-button compact"
                          onClick={() => setModal({ mode: "password", user: row })}
                          type="button"
                        >
                          重置密码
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
        <UserFormModal
          mode={modal}
          tenants={tenants}
          selfId={self?.id ?? -1}
          onSubmit={handleSubmit}
          onCancel={() => setModal(null)}
        />
      ) : null}
    </main>
  );
}
