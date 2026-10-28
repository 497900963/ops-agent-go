"use client";

/**
 * 服务器管理页（看板卡 t_5e63d763 + t_586205e6）：
 * 表格 = 名称 / host:port / ssh_user / 凭证状态 / 最近采集时间 / 在线状态。
 *
 * 数据全走 `/opsapi`：
 *   - `GET  /servers`             服务器列表
 *   - `POST /servers`             新增（一次录完 name / host / port / ssh_user + 凭证）
 *   - `POST /servers/{id}/credential`  轮换凭证
 *   - `DELETE /servers/{id}`     删除（有凭证默认 409，cascade 才连凭证一起删）
 *   - `GET  /tenants`             客户列表（单机版「当前客户」筛选 + 新增时选客户）
 *
 * 前端**不做**业务判断：凭证状态、在线状态、错误文案（"还有 N 台关联凭证"）全部由后端下发，
 * 这里只上色和排版。
 *
 * 表单校验（卡 t_c9024f8e）：不用 HTML5 原生必填和浏览器英文气泡，
 * 提交前统一走 `validateForm` 的中文字段级提示；后端仍是最终裁决。
 *
 * 客户维度（卡 t_586205e6，只影响 `single`）：
 * - 表头可选「当前客户」，默认**全部客户**；选择写进会话上下文（跨页面共享，见 lib/api）；
 * - 有多个客户时按客户分组显示，只有一个客户就平铺，不做多余的一层壳；
 * - 新增服务器**必须选客户**（下拉，不是手填 id）；`server` 版没有这个字段——机器挂在
 *   会话租户下，由后端决定，页面不给选（多租户隔离的边界在库，不在表单）。
 *
 * 新增弹窗一次录完表单四件套 + 凭证：提交成功后凭证输入框立刻清空、不回显（凭证只在
 * 提交瞬间出现在内存里，成功/失败都不留）。
 *
 * 视觉沿用上游 7442c5a 控制台：`.panel` + `.panel-head` + `.table-wrap` + `.audit-table`
 * + `.primary-button` / `.ghost-button` + `.modal-overlay`。
 */

import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type FormEvent,
} from "react";
import { useRouter } from "next/navigation";

import {
  ApiError,
  activeCustomerId,
  apiFetch,
  authMe,
  DEFAULT_MODE,
  getRoleServers,
  listCustomers,
  listRoles,
  onActiveCustomerChange,
  setActiveCustomerId,
  setRoleServers,
  type Customer,
  type OpsMode,
  type RoleInfo,
} from "@/lib/api";
import { Icon } from "@/components/Icon";
import { useToast } from "@/components/Toast";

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
  /** 客户 id（只 `single` 用）：从下拉选，不是手填；编辑服务器时不改客户归属。 */
  tenant_id: string;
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
  tenant_id: "",
  kind: "ssh_key",
  private_key: "",
  passphrase: "",
  password: "",
};

/** 字段级校验错误：键是表单字段名，值是中文提示（卡 t_c9024f8e）。 */
type FormErrors = Partial<Record<keyof ServerForm, string>>;

/**
 * 校验顺序 = 视线顺序：焦点跳到第一个出错字段时不会乱跳。
 * 凭证字段按当前 kind 动态出现，未渲染的字段不会命中。
 */
const FIELD_ORDER: (keyof ServerForm)[] = [
  "tenant_id",
  "name",
  "ssh_user",
  "host",
  "port",
  "private_key",
  "password",
];

/**
 * 提交前统一中文校验（卡 t_c9024f8e）：替代 HTML5 原生必填的英文气泡。
 * 后端仍是最终裁决；这里只做「不发请求就能发现」的必填与格式检查。
 */
function validateForm(form: ServerForm, pickCustomer: boolean): FormErrors {
  const errors: FormErrors = {};

  if (pickCustomer && form.tenant_id.trim() === "") {
    errors.tenant_id = "请选择客户";
  }
  if (form.name.trim() === "") {
    errors.name = "请填写名称";
  }
  if (form.ssh_user.trim() === "") {
    errors.ssh_user = "请填写 SSH 用户";
  }
  const host = form.host.trim();
  if (host === "") {
    errors.host = "请填写主机名或 IP";
  } else if (/\s/.test(host)) {
    errors.host = "主机名或 IP 不能包含空格";
  }
  const port = form.port.trim();
  if (port === "") {
    errors.port = "请填写端口（1–65535）";
  } else if (!/^\d+$/.test(port)) {
    errors.port = "端口只能是数字（1–65535）";
  } else if (Number(port) < 1 || Number(port) > 65535) {
    errors.port = "端口必须在 1–65535 之间";
  }
  // 条件必填：密码方式要密码；私钥方式要私钥，口令可选。
  if (form.kind === "ssh_key" && form.private_key.trim() === "") {
    errors.private_key = "请填写私钥（PEM 格式），或把认证方式改为密码";
  }
  if (form.kind === "password" && form.password.trim() === "") {
    errors.password = "请填写密码，或把认证方式改为 SSH 私钥";
  }
  return errors;
}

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
  customers,
  pickCustomer,
  onSubmit,
  onCancel,
}: {
  mode: Exclude<ModalState, null>;
  /** `single` 下的客户下拉数据；`server` 下为空（机器挂在会话租户下，不选）。 */
  customers: Customer[];
  /** 是否需要选客户（`single` 新增 = true；编辑与 `server` 版 = false）。 */
  pickCustomer: boolean;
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
          tenant_id: "",
          kind: "ssh_key",
          private_key: "",
          passphrase: "",
          password: "",
        }
      : EMPTY_FORM,
  );
  const [busy, setBusy] = useState(false);
  const [errors, setErrors] = useState<FormErrors>({});
  const fieldRefs = useRef<Partial<Record<keyof ServerForm, HTMLElement | null>>>({});
  const toast = useToast();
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
    // 用户开始修正就撤掉该字段的旧错误；切换凭证类型时两条凭证提示一起撤。
    setErrors((prev) => {
      const fields: (keyof ServerForm)[] =
        field === "kind" ? ["kind", "private_key", "password"] : [field];
      if (!fields.some((key) => prev[key])) return prev;
      const next = { ...prev };
      for (const key of fields) delete next[key];
      return next;
    });
  }

  /** 字段级错误渲染在输入框下方，同时给控件打 aria-invalid（不发原生气泡）。 */
  function fieldError(field: keyof ServerForm) {
    const message = errors[field];
    if (!message) return null;
    return (
      <span className="field-error" role="alert">
        {message}
      </span>
    );
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    // 先跑统一中文校验：有错就聚焦第一个出错字段，不发请求、不弹 toast。
    const nextErrors = validateForm(form, pickCustomer);
    setErrors(nextErrors);
    const firstInvalid = FIELD_ORDER.find((field) => nextErrors[field]);
    if (firstInvalid) {
      fieldRefs.current[firstInvalid]?.focus();
      return;
    }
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
      // 错误统一走右上角 toast（卡 t_0b1d548f），不再用弹窗内嵌错误条。
      toast.error(err instanceof Error ? err.message : "提交失败");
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

        <form
          id="server-form"
          className="modal-body"
          noValidate
          onSubmit={(event) => void handleSubmit(event)}
        >
          {pickCustomer ? (
            <label className="field">
              <span>客户（机器挂在这个客户下面）</span>
              <select
                aria-invalid={errors.tenant_id ? true : undefined}
                aria-required="true"
                className="input filter-select"
                ref={(node) => {
                  fieldRefs.current.tenant_id = node;
                }}
                value={form.tenant_id}
                onChange={(event) => patch("tenant_id", event.target.value)}
              >
                <option value="" disabled>
                  选择客户…
                </option>
                {customers.map((customer) => (
                  <option key={customer.id} value={customer.id}>
                    {customer.name}
                    {customer.servers > 0 ? `（${customer.servers} 台机器）` : ""}
                  </option>
                ))}
              </select>
              {fieldError("tenant_id")}
              {customers.length === 0 ? (
                <span className="section-note">
                  还没有客户：先到「客户」页建一个，再回来登记机器。
                </span>
              ) : null}
            </label>
          ) : null}
          <div className="grid" style={{ gridTemplateColumns: "1fr 1fr", gap: 12 }}>
            <label className="field" style={{ margin: 0 }}>
              <span>名称</span>
              <input
                aria-invalid={errors.name ? true : undefined}
                className="input"
                maxLength={128}
                placeholder="生产 web-01"
                ref={(node) => {
                  fieldRefs.current.name = node;
                }}
                value={form.name}
                onChange={(event) => patch("name", event.target.value)}
              />
              {fieldError("name")}
            </label>
            <label className="field" style={{ margin: 0 }}>
              <span>SSH 用户</span>
              <input
                aria-invalid={errors.ssh_user ? true : undefined}
                className="input"
                maxLength={64}
                placeholder="deploy"
                ref={(node) => {
                  fieldRefs.current.ssh_user = node;
                }}
                value={form.ssh_user}
                onChange={(event) => patch("ssh_user", event.target.value)}
              />
              {fieldError("ssh_user")}
            </label>
          </div>
          <div className="grid" style={{ gridTemplateColumns: "2fr 1fr", gap: 12 }}>
            <label className="field" style={{ margin: 0 }}>
              <span>主机名或 IP</span>
              <input
                aria-invalid={errors.host ? true : undefined}
                className="input"
                maxLength={255}
                placeholder="web-01.example.com"
                ref={(node) => {
                  fieldRefs.current.host = node;
                }}
                value={form.host}
                onChange={(event) => patch("host", event.target.value)}
              />
              {fieldError("host")}
            </label>
            <label className="field" style={{ margin: 0 }}>
              <span>端口</span>
              <input
                aria-invalid={errors.port ? true : undefined}
                className="input"
                inputMode="numeric"
                placeholder="22"
                ref={(node) => {
                  fieldRefs.current.port = node;
                }}
                value={form.port}
                onChange={(event) => patch("port", event.target.value)}
              />
              {fieldError("port")}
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
                    aria-invalid={errors.private_key ? true : undefined}
                    className="textarea"
                    placeholder="-----BEGIN OPENSSH PRIVATE KEY-----\n…"
                    ref={(node) => {
                      fieldRefs.current.private_key = node;
                    }}
                    value={form.private_key}
                    onChange={(event) => patch("private_key", event.target.value)}
                  />
                  {fieldError("private_key")}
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
                  aria-invalid={errors.password ? true : undefined}
                  className="input"
                  type="password"
                  placeholder="SSH 登录密码"
                  ref={(node) => {
                    fieldRefs.current.password = node;
                  }}
                  value={form.password}
                  onChange={(event) => patch("password", event.target.value)}
                />
                {fieldError("password")}
              </label>
            )}
          </div>

        </form>

        <div className="modal-foot">
          <span className="section-note">
            只提交填写的字段；不填的保持原值。
          </span>
          <div className="page-actions">
            <button className="ghost-button" disabled={busy} onClick={onCancel} type="button">
              取消
            </button>
            <button className="primary-button" disabled={busy} type="submit" form="server-form">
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
      <button className="ghost-button compact" onClick={() => onEdit(row)} type="button">
        编辑
      </button>
      {hasCredential ? (
        <button
          className="ghost-button compact"
          onClick={() => onDeleteCredential(row)}
          title="删除凭证（不删服务器）"
          type="button"
        >
          删凭证
        </button>
      ) : null}
      <button className="ghost-button compact danger" onClick={() => onDelete(row)} type="button">
        删除
      </button>
    </div>
  );
}

/**
 * 角色 → 服务器授权面板（看板卡 t_2dec723c）：客服团队按岗定权，勾选「这个角色能看
 * 哪几台机器」。
 *
 * 只在 `server` 版 + admin 下渲染（见 {@link ServersView} 的渲染条件）：member 看不到
 * 这个入口，single 版后端压根不注册 `/opsapi/roles*`（访问是 404），也不该给按钮。
 *
 * 勾选框是**整体替换**语义——保存的是完整名单，空名单 = 把这台机器的授权全撤掉。
 * 后端 PUT 是幂等的：同一份名单连提两次，库里的行逐条不变（created_at 不刷新）。
 */
function RoleGrantPanel({ servers }: { servers: ServerRow[] }) {
  const [configurableRoles, setConfigurableRoles] = useState<RoleInfo[]>([]);
  const [role, setRole] = useState<string | null>(null);
  const [granted, setGranted] = useState<Set<number>>(() => new Set());
  const [baseline, setBaseline] = useState<number[]>([]);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [savedCount, setSavedCount] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);
  const toast = useToast();

  /** 角色下拉只收 configurable 的角色：admin 隐含全部机器，不给勾选入口。 */
  useEffect(() => {
    let cancelled = false;
    listRoles()
      .then((roles) => {
        if (cancelled) return;
        const configurable = roles.filter((item) => item.configurable);
        setConfigurableRoles(configurable);
        if (configurable.length > 0) setRole(configurable[0].name);
      })
      .catch((err) => {
        if (!cancelled) setError(err instanceof Error ? err.message : "读取角色列表失败");
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  /** 切角色就重拉它的授权名单。baseline 用来判断「有没有改动」，没改动不给保存按钮。 */
  useEffect(() => {
    if (role === null) return;
    let cancelled = false;
    setSavedCount(null);
    getRoleServers(role)
      .then((body) => {
        if (cancelled) return;
        setGranted(new Set(body.server_ids));
        setBaseline(body.server_ids);
      })
      .catch((err) => {
        if (!cancelled) setError(err instanceof Error ? err.message : "读取授权名单失败");
      });
    return () => {
      cancelled = true;
    };
  }, [role]);

  const dirty = useMemo(() => {
    if (role === null) return false;
    if (granted.size !== baseline.length) return true;
    const previous = new Set(baseline);
    for (const id of granted) {
      if (!previous.has(id)) return true;
    }
    return false;
  }, [granted, baseline, role]);

  function toggle(serverId: number, checked: boolean) {
    setSavedCount(null);
    setGranted((previous) => {
      const next = new Set(previous);
      if (checked) next.add(serverId);
      else next.delete(serverId);
      return next;
    });
  }

  async function handleSave() {
    if (role === null || saving) return;
    setSaving(true);
    setError(null);
    try {
      const ids = servers
        .map((server) => server.id)
        .filter((id) => granted.has(id))
        .sort((a, b) => a - b);
      const body = await setRoleServers(role, ids);
      setBaseline(body.server_ids);
      setSavedCount(body.server_ids.length);
      toast.success(`已保存「${role}」角色授权：${body.server_ids.length} 台`);
    } catch (err) {
      // 保存是动作类错误，走 toast（读取失败仍留在下方横幅，带重试）。
      toast.error(err instanceof Error ? err.message : "保存失败");
    } finally {
      setSaving(false);
    }
  }

  if (loading) {
    return (
      <section className="panel">
        <div className="empty" aria-busy="true">
          <span className="empty-icon">
            <Icon name="clock" size={22} />
          </span>
          <h4 className="empty-title">正在读取角色授权…</h4>
        </div>
      </section>
    );
  }

  return (
    <section className="panel">
      <div className="panel-head">
        <div>
          <h3>角色授权</h3>
          <p>
            勾选这个角色能看到的机器。<code>member</code> 一台都没授权就一台都看不到；
            <code>admin</code> 隐含全部机器，无需配置。
          </p>
        </div>
        <div className="page-actions">
          {configurableRoles.length > 1 ? (
            <label className="field" style={{ margin: 0, minWidth: 140 }}>
              <span>角色</span>
              <select
                className="input filter-select"
                value={role ?? ""}
                onChange={(event) => setRole(event.target.value)}
              >
                {configurableRoles.map((item) => (
                  <option key={item.name} value={item.name}>
                    {item.name}
                  </option>
                ))}
              </select>
            </label>
          ) : null}
          <span className="mini-tag">
            {role === null ? "无可配置角色" : `${granted.size} 台已授权`}
          </span>
        </div>
      </div>

      {error ? (
        <div className="error-banner" role="alert">
          <div>
            <strong>读取角色授权失败</strong>
            <p className="alert-detail">{error}</p>
          </div>
        </div>
      ) : null}

      {role === null ? (
        <div className="empty">
          <span className="empty-icon">
            <Icon name="shield" size={22} />
          </span>
          <h4 className="empty-title">没有可配置的角色</h4>
          <p className="empty-desc">
            本版本只有 admin / member 两个内置角色，admin 隐含全部机器。
          </p>
        </div>
      ) : servers.length === 0 ? (
        <div className="empty">
          <span className="empty-icon">
            <Icon name="server" size={22} />
          </span>
          <h4 className="empty-title">还没有纳管任何机器</h4>
          <p className="empty-desc">先登记机器，再回来授权。</p>
        </div>
      ) : (
        <div className="table-wrap">
          <table className="data-table">
            <thead>
              <tr>
                <th style={{ width: 44 }}>授权</th>
                <th>名称</th>
                <th>host:port</th>
                <th>ssh_user</th>
              </tr>
            </thead>
            <tbody>
              {servers.map((server) => (
                <tr key={server.id}>
                  <td>
                    <input
                      aria-label={`授权 ${server.name}`}
                      checked={granted.has(server.id)}
                      onChange={(event) => toggle(server.id, event.target.checked)}
                      type="checkbox"
                    />
                  </td>
                  <td className="data-name">{server.name}</td>
                  <td className="data-host">
                    {server.host}:{server.port}
                  </td>
                  <td className="data-host">{server.ssh_user}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {role !== null && servers.length > 0 ? (
        <div className="panel-foot" style={{ display: "flex", gap: 10, alignItems: "center" }}>
          <button
            className="primary-button"
            disabled={!dirty || saving}
            onClick={() => void handleSave()}
            type="button"
          >
            {saving ? "保存中…" : "保存授权"}
          </button>
          {savedCount !== null ? (
            <span className="mini-tag">已保存：{savedCount} 台</span>
          ) : null}
          <span className="section-note">
            保存的是完整名单：不勾选 = 该角色看不到这台机器。改动立即对已登录的成员生效。
          </span>
        </div>
      ) : null}
    </section>
  );
}

export function ServersView() {
  const router = useRouter();
  const toast = useToast();
  const [rows, setRows] = useState<ServerRow[]>([]);
  const [credentials, setCredentials] = useState<CredentialMeta[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<LoadError | null>(null);
  const [modal, setModal] = useState<ModalState>(null);
  const [busy, setBusy] = useState(false);
  const [mode, setMode] = useState<OpsMode>(DEFAULT_MODE);
  const [isAdmin, setIsAdmin] = useState(false);
  const [customers, setCustomers] = useState<Customer[]>([]);
  const [activeCustomer, setActiveCustomer] = useState<number | null>(null);

  // mode / 角色 /「当前客户」都只从后端 / 会话上下文拿：静态导出不写运行期配置
  useEffect(() => {
    let cancelled = false;
    setActiveCustomer(activeCustomerId());
    const unsubscribe = onActiveCustomerChange((customerId) => setActiveCustomer(customerId));
    authMe()
      .then(async (body) => {
        if (cancelled || !body) return;
        setMode(body.mode);
        setIsAdmin(body.user.role === "admin");
        // 客户下拉的数据源（/tenants）只有 admin 能读；member 拿 403 就按「没有客户」处理，
        // 页面照旧只显示本租户的机器，不因为下拉取不到而报错。
        const list = await listCustomers().catch(() => [] as Customer[]);
        if (!cancelled) setCustomers(list);
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
      unsubscribe();
    };
  }, []);

  const isCustomerScope = mode === "single";
  const customerById = useMemo(
    () => new Map(customers.map((customer) => [customer.id, customer.name])),
    [customers],
  );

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

  /** 当前客户筛选：只影响显示，不改后端作用域（会话上下文由 lib/api 的切换器持有）。 */
  const visibleRows = useMemo(() => {
    if (activeCustomer == null) return rows;
    return rows.filter((row) => row.tenant_id === activeCustomer);
  }, [rows, activeCustomer]);

  /** 按客户分组（只有多个客户才分：单组分组是纯噪音）。 */
  const grouped = useMemo(() => {
    if (!isCustomerScope || customers.length < 2) return null;
    const map = new Map<number, ServerRow[]>();
    for (const row of visibleRows) {
      const list = map.get(row.tenant_id) ?? [];
      list.push(row);
      map.set(row.tenant_id, list);
    }
    return [...map.entries()].sort((a, b) => a[0] - b[0]);
  }, [isCustomerScope, customers, visibleRows]);

  async function handleCustomerChange(value: string) {
    const next = value === "all" ? null : Number(value);
    void setActiveCustomerId(next);
  }

  async function handleSubmit(form: ServerForm) {
    setBusy(true);
    try {
      const payload: Record<string, unknown> = {
        name: form.name.trim(),
        host: form.host.trim(),
        port: Number(form.port || 22),
        ssh_user: form.ssh_user.trim(),
      };
      let serverId: number;

      if (modal?.mode === "edit") {
        const id = modal.server.id;
        const saved = await apiFetch<{ server: ServerRow }>(`/servers/${id}`, {
          method: "PATCH",
          body: JSON.stringify(payload),
        });
        serverId = saved.server.id;
      } else {
        // 单机版新增必须选客户：客户 id 从下拉来（不是手填），跟着请求体一起送。
        // 服务器版不带这个字段——机器挂会话租户，后端不接受前端传 tenant_id。
        if (isCustomerScope && form.tenant_id !== "") {
          payload.tenant_id = Number(form.tenant_id);
        }
        // 直接取响应里的 server.id：按 name 回查列表在重名时会拿错机器，也没必要多一次 GET
        const created = await apiFetch<{ server: ServerRow }>("/servers", {
          method: "POST",
          body: JSON.stringify(payload),
        });
        serverId = created.server.id;
      }

      // 凭证：新增或已有服务器都通过同一个 POST /credentials 提交（后端轮换口径一致）。
      // 服务器本体已保存，凭证失败**不能静默吞掉**——用户会以为凭证存好了，
      // 真要连机器时才发现没有（GUI 验收发现的 P1）。失败走 warning，指明机器已建、凭证没存上。
      const credPayload: Record<string, unknown> = { server_id: serverId, kind: form.kind };
      if (form.kind === "ssh_key") {
        if (form.private_key.trim()) credPayload.private_key = form.private_key.trim();
        if (form.passphrase.trim()) credPayload.passphrase = form.passphrase.trim();
      } else if (form.password.trim()) {
        credPayload.password = form.password;
      }

      let credentialError: string | null = null;
      if (Object.keys(credPayload).length > 2) {
        try {
          await apiFetch("/credentials", {
            method: "POST",
            body: JSON.stringify(credPayload),
          });
        } catch (err) {
          credentialError = err instanceof Error ? err.message : "凭证保存失败";
        }
      }

      setModal(null);
      if (credentialError !== null) {
        toast.warning(
          `服务器「${form.name.trim()}」已保存，但凭证没有存上：${credentialError}。点「编辑」重新录入`,
        );
      } else {
        toast.success(
          modal?.mode === "edit"
            ? `已保存服务器「${form.name.trim()}」`
            : `已登记服务器「${form.name.trim()}」`,
        );
      }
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
          toast.error(err.message);
          return;
        }
        throw err;
      }
      toast.success(`已删除服务器「${row.name}」`);
      await load();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "删除失败");
    } finally {
      setBusy(false);
    }
  }

  async function handleDeleteCredential(row: ServerRow) {
    if (!window.confirm(`删除「${row.name}」的凭证？`)) return;
    setBusy(true);
    try {
      await apiFetch(`/credentials/${row.id}`, { method: "DELETE" });
      toast.success(`已删除「${row.name}」的凭证`);
      await load();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "删除凭证失败");
    } finally {
      setBusy(false);
    }
  }

  /** 一台机器的表格行；分组渲染和平铺渲染共用这一份，避免两套列定义。 */
  function renderServerRow(row: ServerRow) {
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
              <span style={{ opacity: 0.7 }}>· 更新于 {formatLocal(cred.updated_at)}</span>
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
  }

  /** 分组头：只有按客户分组（single 且 ≥2 个客户）时才插这一行。 */
  function renderCustomerHeader(customerId: number, name: string, count: number) {
    return (
      <tr key={`group-${customerId}`}>
        <td
          colSpan={6}
          style={{
            padding: "14px 16px 6px",
            borderBottom: "none",
            background: "transparent",
          }}
        >
          <strong style={{ fontSize: 13, letterSpacing: "0.02em" }}>{name}</strong>
          <span className="mini-tag" style={{ marginLeft: 10 }}>
            {count} 台
          </span>
        </td>
      </tr>
    );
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
          <button className="ghost-button" disabled={busy} onClick={() => void load()} type="button">
            <Icon name="refresh" size={15} />
            {loading ? "刷新中…" : "刷新"}
          </button>
          <button className="primary-button" disabled={busy} onClick={() => setModal({ mode: "create" })} type="button">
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
          <button className="ghost-button" type="button" onClick={() => void load()} disabled={loading}>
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
          <div className="page-actions">
            {isCustomerScope && customers.length > 0 ? (
              <label className="field" style={{ margin: 0, minWidth: 180 }}>
                <span>当前客户</span>
                <select
                  className="input filter-select"
                  value={activeCustomer == null ? "all" : String(activeCustomer)}
                  onChange={(event) => void handleCustomerChange(event.target.value)}
                >
                  <option value="all">全部客户</option>
                  {customers.map((customer) => (
                    <option key={customer.id} value={customer.id}>
                      {customer.name}
                    </option>
                  ))}
                </select>
              </label>
            ) : null}
            <span className="mini-tag">{loading ? "加载中" : `${visibleRows.length} 台`}</span>
          </div>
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
        ) : visibleRows.length === 0 ? (
          <div className="empty">
            <span className="empty-icon">
              <Icon name="server" size={22} />
            </span>
            <h4 className="empty-title">这个客户下还没有机器</h4>
            <p className="empty-desc">
              换一个客户，或点右上角「新增服务器」把机器挂到这个客户下面。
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
                {grouped
                  ? grouped.map(([customerId, list]) => [
                      renderCustomerHeader(
                        customerId,
                        customerById.get(customerId) ?? `客户 #${customerId}`,
                        list.length,
                      ),
                      ...list.map(renderServerRow),
                    ])
                  : visibleRows.map(renderServerRow)}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {/* 角色授权：server 版 + admin 才有（member 看不到这个入口；single 版后端不注册
          /opsapi/roles*，访问是 404，所以也不渲染）。 */}
      {mode === "server" && isAdmin ? <RoleGrantPanel servers={rows} /> : null}

      {modal ? (
        <ServerFormModal
          mode={modal}
          customers={customers}
          pickCustomer={isCustomerScope && modal.mode === "create"}
          onSubmit={(form) => handleSubmit(form)}
          onCancel={() => setModal(null)}
        />
      ) : null}
    </main>
  );
}
