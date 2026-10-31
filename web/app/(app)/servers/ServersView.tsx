"use client";

/**
 * 服务器管理页（看板卡 t_5e63d763 + t_586205e6 + t_f0e519d0）：
 * 表格 = 名称 / host:port / ssh_user / 凭证状态 / 建机时间 / 操作。
 *
 * 数据全走 `/opsapi`：
 *   - `GET  /servers`             服务器列表
 *   - `POST /servers`             新增（一次录完 name / host / port / ssh_user + 凭证）
 *   - `PATCH /servers/{id}`       局部更新（含 environment_id：未分组机器「移到环境」）
 *   - `DELETE /servers/{id}`      删除（有凭证默认 409，cascade 才连凭证一起删）
 *   - `POST /servers/{id}/credential`  轮换凭证
 *   - `GET|POST|PATCH|DELETE /environments`  环境增删改查（数据层 t_188945d0）
 *   - `GET  /tenants`             客户列表（单机版「当前客户」筛选 + 新增时选客户）
 *
 * 前端**不做**业务判断：凭证状态、在线状态、错误文案（"还有 N 台关联凭证"）全部由
 * 后端下发，这里只上色和排版。环境也一样——「删除环境时该环境下还有机器」的最终
 * 裁决在后端（409），页面只是提前把按钮禁用 + 提示，别让用户点了才知道。
 *
 * 三层组织（卡 t_f0e519d0，用户 2026-10-31 拍板：租户 → 环境 → 服务器）：
 * - 顶部环境切换条：`全部 / 生产 / 测试 / …`，默认「全部」；环境是**租户内的分组**，
 *   页面级筛选，不进顶栏。切换租户后环境条与服务器列表整体换成新租户的
 *   （环境接口挂在会话租户下，跟着 load() 一起重拉）。
 * - 列表按环境分区渲染：每个环境一个分区（标题 + 机器数 + 分区表格）；
 *   `environment_id` 为空的老机器单独归入「未分组」分区，行内提供「移到环境」。
 * - **不出现「默认环境」概念**：系统不代建。租户下没有环境 → 空状态
 *   「还没有环境，先建一个」+ 一键新建，「新增服务器」按钮禁用（后端也是 422）。
 * - 「添加服务器」弹窗新增**必选**环境下拉：为空时提交按钮禁用并提示「先选环境」。
 *
 * 表单校验（卡 t_c9024f8e）：不用 HTML5 原生必填和浏览器英文气泡，
 * 提交前统一走 `validateForm` 的中文字段级提示；后端仍是最终裁决。
 *
 * 客户维度（卡 t_586205e6，只影响 `single`）：
 * - 表头可选「当前客户」，默认**全部客户**；选择写进会话上下文（跨页面共享，见 lib/api）；
 * - 新增服务器**必须选客户**（下拉，不是手填 id）；`server` 版没有这个字段——机器挂在
 *   会话租户下，由后端决定，页面不给选（多租户隔离的边界在库，不在表单）。
 *
 * 新增弹窗一次录完表单 + 凭证：提交成功后凭证输入框立刻清空、不回显（凭证只在
 * 提交瞬间出现在内存里，成功/失败都不留）。
 *
 * 视觉沿用现有 servers 页卡片/表格样式：`.panel` + `.panel-head` + `.table-wrap` +
 * `.data-table` + `.primary-button` / `.ghost-button` + `.modal-overlay`；
 * 环境切换条 / 分区标题的页面级差量见 `servers.module.css`（不新造组件库）。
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
  createEnvironment,
  DEFAULT_MODE,
  deleteEnvironment,
  getRoleServers,
  listCustomers,
  listEnvironments,
  listRoles,
  onActiveCustomerChange,
  renameEnvironment,
  setActiveCustomerId,
  setRoleServers,
  type Customer,
  type Environment,
  type OpsMode,
  type RoleInfo,
} from "@/lib/api";
import { Icon } from "@/components/Icon";
import { useToast } from "@/components/Toast";
import styles from "./servers.module.css";

/**
 * GET /opsapi/servers 的一行。
 * `environment_id` 由卡 t_188945d0 加入 servers 表：null = 老数据 / 未分组。
 */
type ServerRow = {
  id: number;
  tenant_id: number;
  name: string;
  host: string;
  port: number;
  ssh_user: string;
  created_at: string;
  environment_id: number | null;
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

/** 环境管理弹窗：null = 关闭；create = 新建；rename = 改名。 */
type EnvModalState = null | { mode: "create" } | { mode: "rename"; env: Environment };

/** 弹窗表单的字段。凭证四字段只在内存里，提交前是本地状态，提交后立即清空。 */
type ServerForm = {
  name: string;
  host: string;
  port: string;
  ssh_user: string;
  /** 客户 id（只 `single` 用）：从下拉选，不是手填；编辑服务器时不改客户归属。 */
  tenant_id: string;
  /** 环境 id（两种 mode 都是必选）：从下拉选；未选时提交按钮禁用并提示「先选环境」。 */
  environment_id: string;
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
  environment_id: "",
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
  "environment_id",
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
 * `pickEnvironment`：有可选环境时（新增 & 租户下已有环境）才校验必选；
 * 没建环境时「新增服务器」按钮本身就是禁用的，到不了这里。
 */
function validateForm(
  form: ServerForm,
  pickCustomer: boolean,
  pickEnvironment: boolean,
): FormErrors {
  const errors: FormErrors = {};

  if (pickCustomer && form.tenant_id.trim() === "") {
    errors.tenant_id = "请选择客户";
  }
  if (pickEnvironment && form.environment_id.trim() === "") {
    errors.environment_id = "先选环境";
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
    `${d.getHours()}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
  );
}

/** 弹窗主体：新增 / 编辑共用。提交后凭证字段立刻清空。 */
function ServerFormModal({
  mode,
  customers,
  environments,
  pickCustomer,
  onSubmit,
  onCancel,
}: {
  mode: Exclude<ModalState, null>;
  /** `single` 下的客户下拉数据；`server` 下为空（机器挂在会话租户下，不选）。 */
  customers: Customer[];
  /** 当前租户的环境列表（新增时选归属环境；编辑时展示当前环境可改）。 */
  environments: Environment[];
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
          environment_id:
            mode.server.environment_id == null
              ? ""
              : String(mode.server.environment_id),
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
    const nextErrors = validateForm(form, pickCustomer, environments.length > 0);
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
  // 环境必选（卡 t_f0e519d0）：下拉为空 = 没选 → 提交按钮禁用，下方提示「先选环境」。
  const environmentMissing = environments.length > 0 && form.environment_id.trim() === "";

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

          <label className="field">
            <span>环境（必选：同一环境的机器才是一次排查的目标）</span>
            <select
              aria-invalid={errors.environment_id ? true : undefined}
              aria-required="true"
              className="input filter-select"
              ref={(node) => {
                fieldRefs.current.environment_id = node;
              }}
              value={form.environment_id}
              onChange={(event) => patch("environment_id", event.target.value)}
            >
              <option value="" disabled>
                选择环境…
              </option>
              {environments.map((env) => (
                <option key={env.id} value={env.id}>
                  {env.name}
                  {env.servers && env.servers > 0 ? `（${env.servers} 台机器）` : ""}
                </option>
              ))}
            </select>
            {fieldError("environment_id")}
            {environmentMissing ? (
              <span className="section-note">先选环境，再提交。</span>
            ) : null}
          </label>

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
            {environmentMissing
              ? "先选环境，才能提交。"
              : "只提交填写的字段；不填的保持原值。"}
          </span>
          <div className="page-actions">
            <button className="ghost-button" disabled={busy} onClick={onCancel} type="button">
              取消
            </button>
            <button
              className="primary-button"
              disabled={busy || environmentMissing}
              type="submit"
              form="server-form"
            >
              {busy ? <span className="spinner" aria-hidden="true" /> : null}
              {busy ? "提交中…" : editing ? "保存修改" : "登记并录入凭证"}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}

/** 环境管理弹窗：新建 / 改名共用（一个输入框 + 提交）。删除走分区标题行的按钮。 */
function EnvironmentFormModal({
  state,
  onSubmit,
  onCancel,
}: {
  state: Exclude<EnvModalState, null>;
  onSubmit: (name: string) => Promise<void>;
  onCancel: () => void;
}) {
  const [name, setName] = useState(state.mode === "rename" ? state.env.name : "");
  const [busy, setBusy] = useState(false);
  const toast = useToast();
  const creating = state.mode === "create";
  const title = creating ? "新建环境" : `环境改名 · ${state.env.name}`;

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
    if (name.trim() === "") {
      toast.error("环境名称不能为空");
      return;
    }
    setBusy(true);
    try {
      await onSubmit(name.trim());
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "提交失败");
    } finally {
      setBusy(false);
    }
  }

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
          id="environment-form"
          className={`modal-body ${styles.envForm}`}
          noValidate
          onSubmit={(event) => void handleSubmit(event)}
        >
          <label className="field">
            <span>环境名称（如：生产 / 测试 / CRM）</span>
            <input
              className="input"
              maxLength={128}
              placeholder="生产"
              value={name}
              onChange={(event) => setName(event.target.value)}
            />
          </label>
        </form>
        <div className="modal-foot">
          <span className="section-note">
            {creating
              ? "环境是租户内的分组：同一应用的几台机器放同一环境。"
              : "改名只改显示名，环境下的机器不动。"}
          </span>
          <div className="page-actions">
            <button className="ghost-button" disabled={busy} onClick={onCancel} type="button">
              取消
            </button>
            <button
              className="primary-button"
              disabled={busy || name.trim() === ""}
              type="submit"
              form="environment-form"
            >
              {busy ? "提交中…" : creating ? "创建环境" : "保存改名"}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}

/** 未分组机器「移到环境」的小弹窗：一个环境下拉 + 提交（PATCH environment_id）。 */
function MoveToEnvironmentModal({
  server,
  environments,
  onSubmit,
  onCancel,
}: {
  server: ServerRow;
  environments: Environment[];
  onSubmit: (environmentId: number) => Promise<void>;
  onCancel: () => void;
}) {
  const [envId, setEnvId] = useState("");
  const [busy, setBusy] = useState(false);
  const toast = useToast();
  const title = `移到环境 · ${server.name}`;

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !busy) onCancel();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [busy, onCancel]);

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy || envId === "") return;
    setBusy(true);
    try {
      await onSubmit(Number(envId));
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "移动失败");
    } finally {
      setBusy(false);
    }
  }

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
          id="move-form"
          className={`modal-body ${styles.envForm}`}
          noValidate
          onSubmit={(event) => void handleSubmit(event)}
        >
          <label className="field">
            <span>目标环境</span>
            <select
              aria-required="true"
              className="input filter-select"
              value={envId}
              onChange={(event) => setEnvId(event.target.value)}
            >
              <option value="" disabled>
                选择环境…
              </option>
              {environments.map((env) => (
                <option key={env.id} value={env.id}>
                  {env.name}
                </option>
              ))}
            </select>
          </label>
          <span className="section-note">
            老数据没有归属环境，先归位；归位后它会出现在对应环境的分区里。
          </span>
        </form>
        <div className="modal-foot">
          <span className="section-note">先选环境，才能提交。</span>
          <div className="page-actions">
            <button className="ghost-button" disabled={busy} onClick={onCancel} type="button">
              取消
            </button>
            <button
              className="primary-button"
              disabled={busy || envId === ""}
              type="submit"
              form="move-form"
            >
              {busy ? "移动中…" : "移到该环境"}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}

/** 表格行右侧的操作按钮列；未分组的机器多一个「移到环境」。 */
function RowActions({
  row,
  hasCredential,
  ungrouped,
  onEdit,
  onDelete,
  onDeleteCredential,
  onMove,
}: {
  row: ServerRow;
  hasCredential: boolean;
  /** 是否未分组（environment_id 为空的老数据）：给「移到环境」入口。 */
  ungrouped: boolean;
  onEdit: (row: ServerRow) => void;
  onDelete: (row: ServerRow) => void;
  onDeleteCredential: (row: ServerRow) => void;
  onMove: (row: ServerRow) => void;
}) {
  return (
    <div className="row-actions">
      {ungrouped ? (
        <button
          className="ghost-button compact"
          onClick={() => onMove(row)}
          title="把这台机器归到某个环境"
          type="button"
        >
          移到环境
        </button>
      ) : null}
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

/** 一个环境分区：环境本身 + 该环境下的机器（环境 id 为 null 表示「未分组」）。 */
type EnvSection = { environment: Environment | null; rows: ServerRow[] };

export function ServersView() {
  const router = useRouter();
  const toast = useToast();
  const [rows, setRows] = useState<ServerRow[]>([]);
  const [credentials, setCredentials] = useState<CredentialMeta[]>([]);
  const [environments, setEnvironments] = useState<Environment[]>([]);
  const [envFilter, setEnvFilter] = useState<"all" | number>("all");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<LoadError | null>(null);
  const [modal, setModal] = useState<ModalState>(null);
  const [envModal, setEnvModal] = useState<EnvModalState>(null);
  const [moveTarget, setMoveTarget] = useState<ServerRow | null>(null);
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

  /**
   * 拉数据：servers + credentials + environments 一起。环境列表也挂会话租户，
   * 切换租户后调一次 load()，环境条与服务器列表**整体**换成新租户的（卡面验收 5）。
   */
  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [serverRes, credRes, envRes] = await Promise.all([
        apiFetch<ServerListResponse>("/servers"),
        apiFetch<CredentialListResponse>("/credentials").catch(() => ({
          credentials: [] as CredentialMeta[],
          count: 0,
        })),
        // 环境接口由后端卡 t_188945d0 提供；未上线时 lib/api 已把 404 折成空列表，
        // 页面按「还没有环境」处理（空状态引导），不整页报错。
        listEnvironments(),
      ]);
      setRows(serverRes.servers);
      setCredentials(credRes.credentials);
      setEnvironments(envRes);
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

  // 切换租户（会话上下文变了）：环境筛选回到「全部」并整体重拉——
  // 旧租户的环境 id 在新租户里没有意义，不能沿用。
  useEffect(() => {
    setEnvFilter("all");
    void load();
  }, [activeCustomer, load]);

  const credByServer = new Map(credentials.map((c) => [c.server_id, c]));

  /** 当前客户筛选：只影响显示，不改后端作用域（会话上下文由 lib/api 的切换器持有）。 */
  const visibleRows = useMemo(() => {
    if (activeCustomer == null) return rows;
    return rows.filter((row) => row.tenant_id === activeCustomer);
  }, [rows, activeCustomer]);

  const envById = useMemo(
    () => new Map(environments.map((env) => [env.id, env])),
    [environments],
  );

  /**
   * 按环境分区（卡面验收 2）：每个环境一个分区，顺序跟环境列表一致；
   * `environment_id` 为空（或指向已不存在的环境）的老机器单独归入「未分组」分区，
   * 排在最后。「未分组」不是环境——没有 id、不能改名删除，只是老数据的落脚点。
   */
  const sections = useMemo<EnvSection[]>(() => {
    const byEnv = new Map<number, ServerRow[]>();
    const ungrouped: ServerRow[] = [];
    for (const row of visibleRows) {
      if (row.environment_id != null && envById.has(row.environment_id)) {
        const list = byEnv.get(row.environment_id) ?? [];
        list.push(row);
        byEnv.set(row.environment_id, list);
      } else {
        ungrouped.push(row);
      }
    }
    const result: EnvSection[] = environments.map((environment) => ({
      environment,
      rows: byEnv.get(environment.id) ?? [],
    }));
    if (ungrouped.length > 0) result.push({ environment: null, rows: ungrouped });
    return result;
  }, [environments, envById, visibleRows]);

  /** 环境切换条选中某环境时只保留那个分区。 */
  const visibleSections =
    envFilter === "all" ? sections : sections.filter((s) => s.environment?.id === envFilter);

  /** 环境下机器数：优先用后端下发的 servers 计数，列表行里数出来的更准（实时）。 */
  const countFor = useCallback(
    (environment: Environment): number =>
      sections.find((s) => s.environment?.id === environment.id)?.rows.length ??
      environment.servers ??
      0,
    [sections],
  );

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
      // 环境必选（卡 t_f0e519d0）：新增必带 environment_id（弹窗已禁用未选的提交，
      // 这里防御性再判一次）；编辑时跟随表单当前值，改动才送。
      if (form.environment_id.trim() !== "") {
        payload.environment_id = Number(form.environment_id);
      }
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

  /** 未分组机器归位：PATCH environment_id（只送这一个字段，其余不动）。 */
  async function handleMove(row: ServerRow, environmentId: number) {
    setBusy(true);
    try {
      await apiFetch(`/servers/${row.id}`, {
        method: "PATCH",
        body: JSON.stringify({ environment_id: environmentId }),
      });
      setMoveTarget(null);
      toast.success(`已把「${row.name}」移到「${envById.get(environmentId)?.name ?? "环境"}」`);
      await load();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "移动失败");
    } finally {
      setBusy(false);
    }
  }

  /** 新建 / 改名环境：成功后重拉（列表 + 分区计数一起刷新）。 */
  async function handleEnvSubmit(name: string) {
    if (envModal == null) return;
    setBusy(true);
    try {
      if (envModal.mode === "create") {
        const env = await createEnvironment(name);
        toast.success(`已创建环境「${env.name}」`);
      } else {
        const env = await renameEnvironment(envModal.env.id, name);
        toast.success(`已改为「${env.name}」`);
      }
      setEnvModal(null);
      await load();
    } finally {
      setBusy(false);
    }
  }

  /**
   * 删除环境。该环境下有机器时按钮已禁用并提示「先移走服务器」；这里仍处理后端 409
   * （例如两台浏览器同时操作），文案直接用后端下发的。
   */
  async function handleEnvDelete(environment: Environment) {
    const count = countFor(environment);
    if (count > 0) {
      toast.error(`环境「${environment.name}」下还有 ${count} 台服务器，先移走服务器`);
      return;
    }
    if (!window.confirm(`删除环境「${environment.name}」？该环境下没有服务器。`)) return;
    setBusy(true);
    try {
      await deleteEnvironment(environment.id);
      toast.success(`已删除环境「${environment.name}」`);
      if (envFilter === environment.id) setEnvFilter("all");
      await load();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "删除环境失败");
    } finally {
      setBusy(false);
    }
  }

  /** 一台机器的表格行；各环境分区共用这一份，避免多套列定义。 */
  function renderServerRow(row: ServerRow) {
    const cred = credByServer.get(row.id);
    const ungrouped = row.environment_id == null || !envById.has(row.environment_id);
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
            ungrouped={ungrouped}
            onEdit={(r) => setModal({ mode: "edit", server: r })}
            onDelete={(r) => void handleDelete(r)}
            onDeleteCredential={(r) => void handleDeleteCredential(r)}
            onMove={(r) => setMoveTarget(r)}
          />
        </td>
      </tr>
    );
  }

  /** 分区内的机器表格（含表头）：每个环境分区一份，列定义全页唯一。 */
  function renderSectionTable(list: ServerRow[]) {
    return (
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
          <tbody>{list.map(renderServerRow)}</tbody>
        </table>
      </div>
    );
  }

  /**
   * 环境分区标题行：环境名 + 机器数 + 该环境的改名/删除入口。
   * 「未分组」分区（environment === null）不给管理按钮——它不是一个环境。
   */
  function renderSection(section: EnvSection) {
    const { environment, rows: list } = section;
    const key = environment == null ? "ungrouped" : `env-${environment.id}`;
    const count = list.length;
    const busyDelete = environment != null && countFor(environment) > 0;
    return (
      <section className={styles.envSection} key={key} aria-label={environment?.name ?? "未分组"}>
        <div className={styles.envSectionHead}>
          <h4 className={styles.envSectionTitle}>{environment?.name ?? "未分组"}</h4>
          <span className="mini-tag">{count} 台</span>
          {environment == null ? (
            <span className="section-note">
              老数据没有归属环境；用「移到环境」归位，归位后这里就空了。
            </span>
          ) : (
            <>
              <button
                className="ghost-button compact"
                disabled={busy}
                onClick={() => setEnvModal({ mode: "rename", env: environment })}
                type="button"
              >
                改名
              </button>
              <button
                className="ghost-button compact danger"
                disabled={busy || busyDelete}
                onClick={() => void handleEnvDelete(environment)}
                title={busyDelete ? "先移走服务器，再删除环境" : "删除这个环境"}
                type="button"
              >
                删除
              </button>
              {busyDelete ? (
                <span className="section-note">先移走服务器，才能删除这个环境。</span>
              ) : null}
            </>
          )}
        </div>
        {count === 0 ? (
          <div className="empty">
            <span className="empty-icon">
              <Icon name="server" size={22} />
            </span>
            <h4 className="empty-title">
              {environment == null ? "没有未分组的机器" : `「${environment.name}」下还没有机器`}
            </h4>
            <p className="empty-desc">
              {environment == null
                ? "老机器都归位后，这个分组自动消失。"
                : "点右上角「新增服务器」时选这个环境，机器就会挂在这里。"}
            </p>
          </div>
        ) : (
          renderSectionTable(list)
        )}
      </section>
    );
  }

  /** 环境切换条：全部 / 各环境。单机版多客户时按客户分过一层，条仍按环境走。 */
  const envBar = (
    <div className={styles.envBar} role="tablist" aria-label="环境筛选">
      <button
        aria-selected={envFilter === "all"}
        className={`${styles.envTab} ${envFilter === "all" ? styles.envTabActive : ""}`}
        onClick={() => setEnvFilter("all")}
        role="tab"
        type="button"
      >
        全部
      </button>
      {environments.map((environment) => (
        <button
          aria-selected={envFilter === environment.id}
          className={`${styles.envTab} ${envFilter === environment.id ? styles.envTabActive : ""}`}
          key={environment.id}
          onClick={() => setEnvFilter(environment.id)}
          role="tab"
          type="button"
        >
          {environment.name}
          <span style={{ opacity: 0.65 }}> · {countFor(environment)}</span>
        </button>
      ))}
      <div className={styles.envBarActions}>
        <button
          className="ghost-button compact"
          disabled={busy}
          onClick={() => setEnvModal({ mode: "create" })}
          type="button"
        >
          <Icon name="plus" size={14} />
          新建环境
        </button>
      </div>
    </div>
  );

  const noEnvironmentYet = !loading && environments.length === 0;

  return (
    <main className="page">
      <div className="page-head">
        <div>
          <h2 className="page-title">服务器</h2>
          <p className="page-sub">
            按环境纳管机器、录入凭证。表格数据来自 <code>GET /opsapi/servers</code> 与{" "}
            <code>GET /opsapi/credentials</code>；环境走 <code>/opsapi/environments</code>；
            凭证字段永不回显。
          </p>
        </div>
        <div className="page-actions">
          <button className="ghost-button" disabled={busy} onClick={() => void load()} type="button">
            <Icon name="refresh" size={15} />
            {loading ? "刷新中…" : "刷新"}
          </button>
          {/* 没建环境时禁用：后端对无 environment_id 的新增也是 422，
              页面把「先建环境」提前到按钮上（卡面验收 6）。 */}
          <button
            className="primary-button"
            disabled={busy || noEnvironmentYet}
            onClick={() => setModal({ mode: "create" })}
            title={noEnvironmentYet ? "还没有环境，先建一个" : undefined}
            type="button"
          >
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
            <p>按环境分区：名称 / host:port / ssh_user / 凭证状态 / 建机时间。</p>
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

        {loading && rows.length === 0 && environments.length === 0 ? (
          <div className="empty" aria-busy="true">
            <span className="empty-icon">
              <Icon name="clock" size={22} />
            </span>
            <h4 className="empty-title">正在读取服务器列表…</h4>
          </div>
        ) : noEnvironmentYet ? (
          /* 空状态（卡面验收 6）：系统不代建默认环境，先引导建环境。
              「新增服务器」按钮已在上方禁用；这里再给一键新建。 */
          <div className="empty">
            <span className="empty-icon">
              <Icon name="server" size={22} />
            </span>
            <h4 className="empty-title">还没有环境，先建一个</h4>
            <p className="empty-desc">
              机器挂在环境之下（生产 / 测试 / CRM …），系统不代建默认环境。
              建好环境就能添加服务器。
            </p>
            <div className="page-actions" style={{ justifyContent: "center", marginTop: 10 }}>
              <button
                className="primary-button"
                disabled={busy}
                onClick={() => setEnvModal({ mode: "create" })}
                type="button"
              >
                <Icon name="plus" size={15} />
                新建环境
              </button>
            </div>
          </div>
        ) : (
          <>
            {envBar}
            {visibleSections.length === 0 ? (
              <div className="empty">
                <span className="empty-icon">
                  <Icon name="server" size={22} />
                </span>
                <h4 className="empty-title">这个筛选下没有机器</h4>
                <p className="empty-desc">
                  换一个环境，或点右上角「新增服务器」把机器挂到这个环境下面。
                </p>
              </div>
            ) : (
              visibleSections.map(renderSection)
            )}
          </>
        )}
      </section>

      {/* 角色授权：server 版 + admin 才有（member 看不到这个入口；single 版后端不注册
          /opsapi/roles*，访问是 404，所以也不渲染）。 */}
      {mode === "server" && isAdmin ? <RoleGrantPanel servers={rows} /> : null}

      {modal ? (
        <ServerFormModal
          mode={modal}
          customers={customers}
          environments={environments}
          pickCustomer={isCustomerScope && modal.mode === "create"}
          onSubmit={(form) => handleSubmit(form)}
          onCancel={() => setModal(null)}
        />
      ) : null}

      {envModal ? (
        <EnvironmentFormModal
          state={envModal}
          onSubmit={(name) => handleEnvSubmit(name)}
          onCancel={() => setEnvModal(null)}
        />
      ) : null}

      {moveTarget ? (
        <MoveToEnvironmentModal
          environments={environments}
          server={moveTarget}
          onSubmit={(environmentId) => handleMove(moveTarget, environmentId)}
          onCancel={() => setMoveTarget(null)}
        />
      ) : null}
    </main>
  );
}
