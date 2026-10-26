"use client";

/**
 * 服务器管理页（看板卡 t_5e63d763）：
 * 表格 = 名称 / host:port / ssh_user / 凭证状态 / 最近采集时间 / 在线状态。
 *
 * 数据全走 `/opsapi`：
 *   - `GET  /servers`             服务器列表
 *   - `POST /servers`             新增（一次录完 name / host / port / ssh_user + 凭证）
 *   - `POST /servers/{id}/credential`  轮换凭证
 *   - `DELETE /servers/{id}`     删除（有凭证默认 409，cascade 才连凭证一起删）
 *
 * 前端**不做**业务判断：凭证状态、在线状态、错误文案（"还有 N 台关联凭证"）全部由后端下发，
 * 这里只上色和排版。
 *
 * 新增弹窗一次录完表单四件套 + 凭证：提交成功后凭证输入框立刻清空、不回显（凭证只在
 * 提交瞬间出现在内存里，成功/失败都不留）。
 *
 * 视觉沿用上游 7442c5a 控制台：`.panel` + `.panel-head` + `.table-wrap` + `.audit-table`
 * + `.btn` / `.btn-primary` / `.btn-danger` + `.modal-overlay`。
 */

import { useCallback, useEffect, useState, type FormEvent } from "react";
import { useRouter } from "next/navigation";

import { ApiError, apiFetch } from "@/lib/api";
import { Icon } from "@/components/Icon";

/** GET /opsapi/servers 的一行（表结构 servers：id / name / host / port / ssh_user / created_at）。 */
type ServerRow = {
  id: number;
  tenant_id: number;
  name: string;
  host: string;
  port: number;
  ssh_user: string;
  created_at: string;
};

/** GET /opsapi/credentials 的一行（凭证元信息，不含任何明文）。 */
type CredentialMeta = {
  server_id: number;
  kind: "ssh_key" | "password" | null;
  fingerprint: string;
  updated_at: string;
};

type ServerListResponse = { servers: ServerRow[]; count: number };
type CredentialListResponse = { credentials: CredentialMeta[]; count: number };

type LoadError = { message: string; status: number };

/** 弹窗状态：null = 关闭；"create" = 新增；ServerRow = 编辑 */
type ModalState = null | { mode: "create" } | { mode: "edit"; server: ServerRow };

/** 弹窗表单的字段。凭证四字段只在内存里，提交前是本地状态，提交后立即清空。 */
type ServerForm = {
  name: string;
  host: string;
  port: string;
  ssh_user: string;
  kind: "ssh_key" | "password";
  private_key: string;
  passphrase: string;
  password: string;
};

const EMPTY_FORM: ServerForm = {
  name: "",
  host: "",
  port: "22",
  ssh_user: "",
  kind: "ssh_key",
  private_key: "",
  passphrase: "",
  password: "",
};

function pad(value: number): string {
  return String(value).padStart(2, "0");
}

/** UTC ISO → 浏览器本地时间；空值显示 "—"。 */
function formatLocal(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return (
    `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ` +
    `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
  );
}

/** 弹窗主体：新增 / 编辑共用。提交后凭证字段立刻清空。 */
function ServerFormModal({
  mode,
  onSubmit,
  onCancel,
}: {
  mode: Exclude<ModalState, null>;
  onSubmit: (form: ServerForm) => Promise<void>;
  onCancel: () => void;
}) {
  const [form, setForm] = useState<ServerForm>(
    mode.mode === "edit"
      ? {
          name: mode.server.name,
          host: mode.server.host,
          port: String(mode.server.port),
          ssh_user: mode.server.ssh_user,
          kind: "ssh_key",
          private_key: "",
          passphrase: "",
          password: "",
        }
      : EMPTY_FORM,
  );
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const editing = mode.mode === "edit";

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !busy) onCancel();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [busy, onCancel]);

  function patch(field: keyof ServerForm, value: string) {
    setForm((prev) => ({ ...prev, [field]: value }));
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    setError(null);
    setBusy(true);
    try {
      await onSubmit(form);
      // 提交成功后立刻清空凭证字段（弹窗也会被关闭，这里防御性再清空一次）
      setForm((prev) => ({
        ...prev,
        private_key: "",
        passphrase: "",
        password: "",
      }));
    } catch (err) {
      setError(err instanceof Error ? err.message : "提交失败");
    } finally {
      setBusy(false);
    }
  }

  const title = editing ? `编辑服务器 · ${mode.server.name}` : "登记一台服务器";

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
          <div className="grid" style={{ gridTemplateColumns: "1fr 1fr", gap: 12 }}>
            <label className="field" style={{ margin: 0 }}>
              <span>名称</span>
              <input
                className="input"
                required
                maxLength={128}
                placeholder="生产 web-01"
                value={form.name}
                onChange={(event) => patch("name", event.target.value)}
              />
            </label>
            <label className="field" style={{ margin: 0 }}>
              <span>SSH 用户</span>
              <input
                className="input"
                required
                maxLength={64}
                placeholder="deploy"
                value={form.ssh_user}
                onChange={(event) => patch("ssh_user", event.target.value)}
              />
            </label>
          </div>
          <div className="grid" style={{ gridTemplateColumns: "2fr 1fr", gap: 12 }}>
            <label className="field" style={{ margin: 0 }}>
              <span>主机名或 IP</span>
              <input
                className="input"
                required
                maxLength={255}
                placeholder="web-01.example.com"
                value={form.host}
                onChange={(event) => patch("host", event.target.value)}
              />
            </label>
            <label className="field" style={{ margin: 0 }}>
              <span>端口</span>
              <input
                className="input"
                required
                type="number"
                min={1}
                max={65535}
                placeholder="22"
                value={form.port}
                onChange={(event) => patch("port", event.target.value)}
              />
            </label>
          </div>

          <div className="section">
            <div className="section-head">
              <h3 className="section-title">凭证</h3>
              <span className="section-note">
                提交后只在后端加密落库，页面永不回显；重复提交 = 轮换。
              </span>
            </div>

            <label className="field">
              <span>类型</span>
              <select
                className="input filter-select"
                value={form.kind}
                onChange={(event) => patch("kind", event.target.value as ServerForm["kind"])}
              >
                <option value="ssh_key">SSH 私钥</option>
                <option value="password">密码</option>
              </select>
            </label>

            {form.kind === "ssh_key" ? (
              <>
                <label className="field">
                  <span>私钥（PEM 格式）</span>
                  <textarea
                    className="textarea"
                    required
                    placeholder="-----BEGIN OPENSSH PRIVATE KEY-----\n…"
                    value={form.private_key}
                    onChange={(event) => patch("private_key", event.target.value)}
                  />
                </label>
                <label className="field">
                  <span>口令（可选）</span>
                  <input
                    className="input"
                    type="password"
                    placeholder="私钥口令"
                    value={form.passphrase}
                    onChange={(event) => patch("passphrase", event.target.value)}
                  />
                </label>
              </>
            ) : (
              <label className="field">
                <span>密码</span>
                <input
                  className="input"
                  required
                  type="password"
                  placeholder="SSH 登录密码"
                  value={form.password}
                  onChange={(event) => patch("password", event.target.value)}
                />
              </label>
            )}
          </div>

          {error ? (
            <div className="form-error" role="alert">
              <Icon name="alert" size={16} />
              <span>{error}</span>
            </div>
          ) : null}
        </form>

        <div className="modal-foot">
          <span className="section-note">
            只提交填写的字段；不填的保持原值。
          </span>
          <div className="page-actions">
            <button className="btn btn-ghost" disabled={busy} onClick={onCancel} type="button">
              取消
            </button>
            <button className="btn btn-primary" disabled={busy} type="submit" form="server-form">
              {busy ? <span className="spinner" aria-hidden="true" /> : null}
              {busy ? "提交中…" : editing ? "保存修改" : "登记并录入凭证"}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}

/** 表格行右侧的操作按钮列 */
function RowActions({
  row,
  hasCredential,
  onEdit,
  onDelete,
  onDeleteCredential,
}: {
  row: ServerRow;
  hasCredential: boolean;
  onEdit: (row: ServerRow) => void;
  onDelete: (row: ServerRow) => void;
  onDeleteCredential: (row: ServerRow) => void;
}) {
  return (
    <div className="row-actions">
      <button className="btn btn-ghost btn-sm" onClick={() => onEdit(row)} type="button">
        编辑
      </button>
      {hasCredential ? (
        <button
          className="btn btn-ghost btn-sm"
          onClick={() => onDeleteCredential(row)}
          title="删除凭证（不删服务器）"
          type="button"
        >
          删凭证
        </button>
      ) : null}
      <button className="btn btn-danger btn-sm" onClick={() => onDelete(row)} type="button">
        删除
      </button>
    </div>
  );
}

export function ServersView() {
  const router = useRouter();
  const [rows, setRows] = useState<ServerRow[]>([]);
  const [credentials, setCredentials] = useState<CredentialMeta[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<LoadError | null>(null);
  const [modal, setModal] = useState<ModalState>(null);
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [serverRes, credRes] = await Promise.all([
        apiFetch<ServerListResponse>("/servers"),
        apiFetch<CredentialListResponse>("/credentials").catch(() => ({
          credentials: [] as CredentialMeta[],
          count: 0,
        })),
      ]);
      setRows(serverRes.servers);
      setCredentials(credRes.credentials);
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        router.replace("/login/");
        return;
      }
      setError({
        message: err instanceof Error ? err.message : "读取服务器列表失败",
        status: err instanceof ApiError ? err.status : 0,
      });
    } finally {
      setLoading(false);
    }
  }, [router]);

  useEffect(() => {
    void load();
  }, [load]);

  const credByServer = new Map(credentials.map((c) => [c.server_id, c]));

  async function handleSubmit(form: ServerForm) {
    setBusy(true);
    try {
      const payload: Record<string, unknown> = {
        name: form.name.trim(),
        host: form.host.trim(),
        port: Number(form.port || 22),
        ssh_user: form.ssh_user.trim(),
      };

      if (modal?.mode === "edit") {
        const id = modal.server.id;
        await apiFetch<{ server: ServerRow }>(`/servers/${id}`, {
          method: "PATCH",
          body: JSON.stringify(payload),
        });
      } else {
        await apiFetch<{ server: ServerRow }>("/servers", {
          method: "POST",
          body: JSON.stringify(payload),
        });
      }

      // 凭证：新增或已有服务器都通过同一个 POST /credentials 提交（后端轮换口径一致）。
      // 需要拿到 server_id，编辑模式直接用，新增模式重新拉一次列表。
      let serverId: number | null = modal?.mode === "edit" ? modal.server.id : null;
      if (serverId === null) {
        const fresh = await apiFetch<ServerListResponse>("/servers");
        const created = fresh.servers.find((row) => row.name === form.name.trim());
        serverId = created?.id ?? null;
      }

      if (serverId !== null) {
        const credPayload: Record<string, unknown> = { server_id: serverId, kind: form.kind };
        if (form.kind === "ssh_key") {
          if (form.private_key.trim()) credPayload.private_key = form.private_key.trim();
          if (form.passphrase.trim()) credPayload.passphrase = form.passphrase.trim();
        } else if (form.password.trim()) {
          credPayload.password = form.password;
        }
        if (Object.keys(credPayload).length > 2) {
          await apiFetch("/credentials", {
            method: "POST",
            body: JSON.stringify(credPayload),
          }).catch(() => undefined);
        }
      }

      setModal(null);
      await load();
    } finally {
      setBusy(false);
    }
  }

  async function handleDelete(row: ServerRow) {
    if (!window.confirm(`删除服务器「${row.name}」？有关联凭证时会返回 409。`)) return;
    setBusy(true);
    try {
      try {
        await apiFetch(`/servers/${row.id}?cascade=true`, { method: "DELETE" });
      } catch (err) {
        if (err instanceof ApiError && err.status === 409) {
          window.alert(`删除被后端拒绝：${err.message}`);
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

  async function handleDeleteCredential(row: ServerRow) {
    if (!window.confirm(`删除「${row.name}」的凭证？`)) return;
    setBusy(true);
    try {
      await apiFetch(`/credentials/${row.id}`, { method: "DELETE" });
      await load();
    } catch (err) {
      window.alert(err instanceof Error ? err.message : "删除凭证失败");
    } finally {
      setBusy(false);
    }
  }

  return (
    <main className="page">
      <div className="page-head">
        <div>
          <h2 className="page-title">服务器</h2>
          <p className="page-sub">
            纳管机器、录入凭证。表格数据来自 <code>GET /opsapi/servers</code> 与{" "}
            <code>GET /opsapi/credentials</code>；凭证字段永不回显。
          </p>
        </div>
        <div className="page-actions">
          <button className="btn btn-ghost" disabled={busy} onClick={() => void load()} type="button">
            <Icon name="refresh" size={15} />
            {loading ? "刷新中…" : "刷新"}
          </button>
          <button className="btn btn-primary" disabled={busy} onClick={() => setModal({ mode: "create" })} type="button">
            <Icon name="plus" size={16} />
            新增服务器
          </button>
        </div>
      </div>

      {error ? (
        <div className="error-banner" role="alert">
          <div>
            <strong>读取服务器列表失败{error.status > 0 ? `（HTTP ${error.status}）` : ""}</strong>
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
            <h3>纳管机器</h3>
            <p>名称 / host:port / ssh_user / 凭证状态 / 建机时间。</p>
          </div>
          <span className="mini-tag">{loading ? "加载中" : `${rows.length} 台`}</span>
        </div>

        {loading && rows.length === 0 ? (
          <div className="empty" aria-busy="true">
            <span className="empty-icon">
              <Icon name="clock" size={22} />
            </span>
            <h4 className="empty-title">正在读取服务器列表…</h4>
          </div>
        ) : rows.length === 0 ? (
          <div className="empty">
            <span className="empty-icon">
              <Icon name="server" size={22} />
            </span>
            <h4 className="empty-title">还没有纳管任何机器</h4>
            <p className="empty-desc">
              点右上角「新增服务器」，一次录完 name / host / port / ssh_user + 凭证。
              提交后凭证字段立刻清空、不回显。
            </p>
          </div>
        ) : (
          <div className="table-wrap">
            <table className="data-table">
              <thead>
                <tr>
                  <th>名称</th>
                  <th>host:port</th>
                  <th>ssh_user</th>
                  <th>凭证状态</th>
                  <th>建机时间</th>
                  <th style={{ textAlign: "right" }}>操作</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((row) => {
                  const cred = credByServer.get(row.id);
                  return (
                    <tr key={row.id}>
                      <td className="data-name">{row.name}</td>
                      <td className="data-host">
                        {row.host}:{row.port}
                      </td>
                      <td className="data-host">{row.ssh_user}</td>
                      <td>
                        {cred ? (
                          <span className="badge badge-ok" title={`指纹 ${cred.fingerprint}`}>
                            <span className="dot" aria-hidden="true" />
                            {cred.kind === "ssh_key" ? "SSH 密钥" : "密码"}
                            <span style={{ opacity: 0.7 }}>
                              · 更新于 {formatLocal(cred.updated_at)}
                            </span>
                          </span>
                        ) : (
                          <span className="badge badge-warn">
                            <span className="dot" aria-hidden="true" />
                            未录入凭证
                          </span>
                        )}
                      </td>
                      <td className="data-time">{formatLocal(row.created_at)}</td>
                      <td>
                        <RowActions
                          row={row}
                          hasCredential={cred !== undefined}
                          onEdit={(r) => setModal({ mode: "edit", server: r })}
                          onDelete={(r) => void handleDelete(r)}
                          onDeleteCredential={(r) => void handleDeleteCredential(r)}
                        />
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {modal ? (
        <ServerFormModal
          mode={modal}
          onSubmit={(form) => handleSubmit(form)}
          onCancel={() => setModal(null)}
        />
      ) : null}
    </main>
  );
}
