"use client";

/**
 * 业务资产页（看板卡 t_381ea3d6）：`/apps` 应用与服务——列表 / 详情 / 依赖录入。
 *
 * 数据全走 `/opsapi`（B1 卡 t_809dd1cf 的服务表 + 服务列表/详情/新建/编辑/删除 API）：
 *   - `GET  /services`             服务列表（含依赖数与健康状态）
 *   - `GET  /services/{id}`        服务详情（依赖明细）
 *   - `POST /services`             新建（一次录完 name / kind / env / health_url +
 *                                  依赖机器·服务·中间件 + 日志路径）
 *   - `PATCH /services/{id}`       编辑（整体替换依赖，后端幂等）
 *   - `DELETE /services/{id}`      删除（软删，同名可再建）
 *   - `GET  /servers`              机器下拉数据源（依赖选择器从这里选）
 *
 * 前端**不做**业务判断：健康状态、依赖数、错误文案（409 重名 / 422 校验）全部由后端下发，
 * 这里只上色和排版。member 账号进 /apps 是**只读**——不渲染新建 / 编辑 / 删除按钮，
 * 写接口由后端 require_admin 兜底（直接调会 403）。
 *
 * 探活按钮依赖 t_10b04ab7 的探测接口：**接口未落地时隐藏按钮，不展示假数据**。当前后端
 * 未注册探活路由，所以详情里只展示后端下发的健康地址与状态，不渲染「探活」按钮。
 *
 * 视觉沿用上游 7442c5a 控制台：`.panel` + `.panel-head` + `.data-table` + `.badge` +
 * `.btn` + `.modal-overlay` / `.modal-card`，页面级差量样式见 `apps.module.css`。
 */

import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import { useRouter } from "next/navigation";

import {
  ApiError,
  apiFetch,
  authMe,
  createService,
  deleteService,
  getService,
  listServices,
  updateService,
  type ServiceDetail,
  type ServiceInput,
  type ServiceRow,
} from "@/lib/api";
import { Icon } from "@/components/Icon";
import { useToast } from "@/components/Toast";

import styles from "./apps.module.css";

/** `GET /opsapi/servers` 的一行（依赖选择器用；只需 id / name / host / port）。 */
type ServerOption = { id: number; name: string; host: string; port: number; ssh_user?: string };

type LoadError = { message: string; status: number };

/** 弹窗状态：null = 关闭；"create" = 新增；"edit" = 编辑（带列表行）。 */
type ModalState = null | { mode: "create" } | { mode: "edit"; service: ServiceRow };

/** 中间件手填行（表单态，port 是字符串，提交时转数字）。 */
type MiddlewareRow = { name: string; host: string; port: string };

/** 表单态：与 B1 模型一一对应，中间件 / 日志路径是可增删多行。 */
type FormState = {
  name: string;
  kind: string;
  env: string;
  health_url: string;
  log_paths: string[];
  /** 依赖的机器（多选，来自 GET /opsapi/servers）。 */
  serverIds: number[];
  /** 每台选中机器的容器名（可空串 = 裸机）。 */
  containerByServer: Record<number, string>;
  /** 依赖的其他服务（多选）。 */
  serviceIds: number[];
  middleware: MiddlewareRow[];
};

const EMPTY_FORM: FormState = {
  name: "",
  kind: "",
  env: "",
  health_url: "",
  log_paths: [""],
  serverIds: [],
  containerByServer: {},
  serviceIds: [],
  middleware: [{ name: "", host: "", port: "" }],
};

type FormErrors = Partial<Record<"name" | "kind" | "env" | "middleware", string>>;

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

/** 健康状态 → 徽标语义（色 / 文案）。后端下发，前端只上色。 */
function healthTone(status: string | null | undefined): { cls: string; text: string } {
  switch (status) {
    case "ok":
      return { cls: "badge-ok", text: "健康" };
    case "down":
      return { cls: "badge-danger", text: "异常" };
    case "unknown":
      return { cls: "badge-warn", text: "未知" };
    default:
      return { cls: "badge-warn", text: "未配置" };
  }
}

/** 健康状态徽标（列表与详情共用）。 */
function HealthBadge({ status, url }: { status: string | null | undefined; url?: string | null }) {
  const tone = healthTone(status);
  return (
    <span className={`badge ${tone.cls}`}>
      <span className={styles.healthDot} aria-hidden="true" />
      {tone.text}
      {url ? (
        <span style={{ opacity: 0.72, maxWidth: 220, overflow: "hidden", textOverflow: "ellipsis" }}>
          {url}
        </span>
      ) : null}
    </span>
  );
}

/** 依赖数徽标：「N 机 · M 服务 · K 中间件」。 */
function DepCounts({ row }: { row: ServiceRow }) {
  const c = row.dep_counts ?? { servers: 0, services: 0, middleware: 0 };
  return (
    <span className="mini-tag" title="依赖数（机器 · 服务 · 中间件）">
      {c.servers ?? 0} 机 · {c.services ?? 0} 服务 · {c.middleware ?? 0} 中间件
    </span>
  );
}

/**
 * 字段级中文校验（卡 t_c9024f8e 口径）：替代 HTML5 原生必填的英文气泡。
 * 后端仍是最终裁决；这里只做「不发请求就能发现」的必填与格式检查。
 */
function validateForm(form: FormState): FormErrors {
  const errors: FormErrors = {};
  if (form.name.trim() === "") errors.name = "请填写服务名称";
  if (form.kind.trim() === "") errors.kind = "请填写服务类型";
  if (form.env.trim() === "") errors.env = "请填写环境";
  // 中间件行：只要有一格填了，整行三格都要填，且端口是数字。
  const badMw = form.middleware.some(
    (m) =>
      (m.name.trim() || m.host.trim() || m.port.trim()) &&
      (!m.name.trim() || !m.host.trim() || !m.port.trim() || !/^\d+$/.test(m.port.trim())),
  );
  if (badMw) errors.middleware = "中间件行需要填 name / host / port，且端口为数字（1–65535）";
  return errors;
}

/** 中间件 / 日志路径的「可增删多行」编辑行。 */
function AddRemoveRows({
  rows,
  onChange,
  placeholder,
}: {
  rows: string[];
  onChange: (rows: string[]) => void;
  placeholder?: string;
}) {
  function update(index: number, value: string) {
    const next = rows.slice();
    next[index] = value;
    onChange(next);
  }
  function remove(index: number) {
    onChange(rows.filter((_, i) => i !== index));
  }
  function add() {
    onChange([...rows, ""]);
  }
  return (
    <div style={{ display: "grid", gap: 7 }}>
      {rows.map((value, index) => (
        <div className={styles.depInputRow} key={index}>
          <input
            className="input"
            placeholder={placeholder ?? "/var/log/app/"}
            value={value}
            onChange={(event) => update(index, event.target.value)}
          />
          <button
            aria-label="删除这一行"
            className={styles.removeBtn}
            disabled={rows.length <= 1}
            onClick={() => remove(index)}
            type="button"
          >
            <Icon name="close" size={13} />
          </button>
        </div>
      ))}
      <button className={`ghost-button compact ${styles.addRowBtn}`} onClick={add} type="button">
        <Icon name="plus" size={13} />
        加一行
      </button>
    </div>
  );
}

/**
 * 新建 / 编辑弹窗：字段与 B1 模型一一对应。
 * 编辑时先拉详情填充（依赖明细不在列表行里）；member 不会打开（按钮不渲染），
 * 直接调写接口由后端 403 兜底。
 */
function AppsFormModal({
  mode,
  servers,
  allServices,
  onSubmit,
  onCancel,
}: {
  mode: Exclude<ModalState, null>;
  /** GET /opsapi/servers 的机器（依赖选择器数据源）。 */
  servers: ServerOption[];
  /** 服务列表（依赖选择器数据源；编辑时排除自己）。 */
  allServices: ServiceRow[];
  onSubmit: (input: ServiceInput) => Promise<void>;
  onCancel: () => void;
}) {
  const toast = useToast();
  const editing = mode.mode === "edit";
  const editingId = editing ? mode.service.id : null;

  const [form, setForm] = useState<FormState>(EMPTY_FORM);
  const [loadingDetail, setLoadingDetail] = useState(editing);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [errors, setErrors] = useState<FormErrors>({});
  const nameRef = useRef<HTMLInputElement | null>(null);

  // 编辑：先拉详情，再把依赖明细写进表单（机器容器名 / 依赖服务 / 中间件 / 日志路径）。
  useEffect(() => {
    if (!editing || editingId === null) return;
    let cancelled = false;
    setLoadingDetail(true);
    setDetailError(null);
    getService(editingId)
      .then((detail) => {
        if (cancelled) return;
        const containerByServer: Record<number, string> = {};
        for (const dep of detail.servers ?? []) {
          containerByServer[dep.server_id] = dep.container_name ?? "";
        }
        setForm({
          name: detail.name ?? "",
          kind: detail.kind ?? "",
          env: detail.env ?? "",
          health_url: detail.health_url ?? "",
          log_paths: (detail.log_paths && detail.log_paths.length ? [...detail.log_paths] : [""]),
          serverIds: (detail.servers ?? []).map((dep) => dep.server_id),
          containerByServer,
          serviceIds: (detail.services ?? []).map((dep) => dep.id),
          middleware:
            detail.middleware && detail.middleware.length
              ? detail.middleware.map((m) => ({
                  name: m.name ?? "",
                  host: m.host ?? "",
                  port: m.port != null ? String(m.port) : "",
                }))
              : [{ name: "", host: "", port: "" }],
        });
      })
      .catch((err) => {
        if (!cancelled) setDetailError(err instanceof Error ? err.message : "读取服务详情失败");
      })
      .finally(() => {
        if (!cancelled) setLoadingDetail(false);
      });
    return () => {
      cancelled = true;
    };
  }, [editing, editingId]);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !busy) onCancel();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [busy, onCancel]);

  function patch(field: keyof FormState, value: FormState[keyof FormState]) {
    setForm((prev) => ({ ...prev, [field]: value }));
    // 用户开始修正就撤掉该字段的旧错误（只对可校验字段生效）。
    if (field === "name" || field === "kind" || field === "env" || field === "middleware") {
      const errorField = field as keyof FormErrors;
      setErrors((prev) => {
        if (!prev[errorField]) return prev;
        const next = { ...prev };
        delete next[errorField];
        return next;
      });
    }
  }

  function toggleServer(serverId: number, checked: boolean) {
    setForm((prev) => {
      const serverIds = checked
        ? [...prev.serverIds, serverId]
        : prev.serverIds.filter((id) => id !== serverId);
      const containerByServer = { ...prev.containerByServer };
      if (!checked) delete containerByServer[serverId];
      return { ...prev, serverIds, containerByServer };
    });
  }

  function setContainer(serverId: number, value: string) {
    setForm((prev) => ({
      ...prev,
      containerByServer: { ...prev.containerByServer, [serverId]: value },
    }));
  }

  function toggleService(serviceId: number, checked: boolean) {
    setForm((prev) => ({
      ...prev,
      serviceIds: checked
        ? [...prev.serviceIds, serviceId]
        : prev.serviceIds.filter((id) => id !== serviceId),
    }));
  }

  function setMiddlewareRow(index: number, field: keyof MiddlewareRow, value: string) {
    setForm((prev) => {
      const middleware = prev.middleware.slice();
      middleware[index] = { ...middleware[index], [field]: value };
      return { ...prev, middleware };
    });
  }

  function addMiddlewareRow() {
    setForm((prev) => ({ ...prev, middleware: [...prev.middleware, { name: "", host: "", port: "" }] }));
  }

  function removeMiddlewareRow(index: number) {
    setForm((prev) => ({ ...prev, middleware: prev.middleware.filter((_, i) => i !== index) }));
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy || loadingDetail) return;
    const nextErrors = validateForm(form);
    setErrors(nextErrors);
    if (Object.keys(nextErrors).length > 0) {
      nameRef.current?.focus();
      return;
    }
    setBusy(true);
    try {
      const input: ServiceInput = {
        name: form.name.trim(),
        kind: form.kind.trim(),
        env: form.env.trim(),
        health_url: form.health_url.trim(),
        log_paths: form.log_paths.map((p) => p.trim()).filter((p) => p !== ""),
        servers: form.serverIds.map((id) => ({
          server_id: id,
          container_name: (form.containerByServer[id] ?? "").trim(),
        })),
        service_ids: form.serviceIds,
        middleware: form.middleware
          .filter((m) => m.name.trim() || m.host.trim() || m.port.trim())
          .map((m) => ({ name: m.name.trim(), host: m.host.trim(), port: Number(m.port.trim() || 0) })),
      };
      await onSubmit(input);
    } catch (err) {
      // 错误统一走右上角 toast（卡 t_0b1d548f），显示后端 detail 原文，不做 `[object Object]`。
      toast.error(err instanceof Error ? err.message : "提交失败");
    } finally {
      setBusy(false);
    }
  }

  const title = editing ? `编辑服务 · ${mode.service.name}` : "新建服务";
  const dependencyServices = editingId === null
    ? allServices
    : allServices.filter((s) => s.id !== editingId);
  const selectedServers = servers.filter((s) => form.serverIds.includes(s.id));

  return (
    <div className="modal-overlay" role="dialog" aria-modal="true" aria-label={title}>
      <div className={`modal-card ${styles.modalWide}`}>
        <div className="modal-head">
          <h3>{title}</h3>
          <button aria-label="关闭" className="icon-button" onClick={onCancel} type="button">
            <Icon name="close" size={18} />
          </button>
        </div>

        {loadingDetail ? (
          <div className="empty" aria-busy="true">
            <span className="empty-icon">
              <Icon name="clock" size={22} />
            </span>
            <h4 className="empty-title">正在读取服务详情…</h4>
          </div>
        ) : detailError ? (
          <div className="error-banner" role="alert">
            <div>
              <strong>读取服务详情失败</strong>
              <p className="alert-detail">{detailError}</p>
            </div>
          </div>
        ) : (
          <>
            <form id="apps-form" className="modal-body" noValidate onSubmit={(event) => void handleSubmit(event)}>
              <div className="grid" style={{ gridTemplateColumns: "1fr 1fr", gap: 12 }}>
                <label className="field" style={{ margin: 0 }}>
                  <span>名称</span>
                  <input
                    aria-invalid={errors.name ? true : undefined}
                    className="input"
                    maxLength={128}
                    placeholder="订单服务"
                    ref={nameRef}
                    value={form.name}
                    onChange={(event) => patch("name", event.target.value)}
                  />
                  {errors.name ? (
                    <span className="field-error" role="alert">{errors.name}</span>
                  ) : null}
                </label>
                <label className="field" style={{ margin: 0 }}>
                  <span>类型（kind）</span>
                  <input
                    aria-invalid={errors.kind ? true : undefined}
                    className="input"
                    list="apps-kind-options"
                    maxLength={64}
                    placeholder="api / web / worker"
                    value={form.kind}
                    onChange={(event) => patch("kind", event.target.value)}
                  />
                  <datalist id="apps-kind-options">
                    <option value="api" />
                    <option value="web" />
                    <option value="worker" />
                    <option value="gateway" />
                    <option value="cron" />
                  </datalist>
                  {errors.kind ? (
                    <span className="field-error" role="alert">{errors.kind}</span>
                  ) : null}
                </label>
              </div>
              <div className="grid" style={{ gridTemplateColumns: "1fr 1fr", gap: 12 }}>
                <label className="field" style={{ margin: 0 }}>
                  <span>环境（env）</span>
                  <input
                    aria-invalid={errors.env ? true : undefined}
                    className="input"
                    list="apps-env-options"
                    maxLength={32}
                    placeholder="prod / staging / dev"
                    value={form.env}
                    onChange={(event) => patch("env", event.target.value)}
                  />
                  <datalist id="apps-env-options">
                    <option value="dev" />
                    <option value="staging" />
                    <option value="prod" />
                  </datalist>
                  {errors.env ? (
                    <span className="field-error" role="alert">{errors.env}</span>
                  ) : null}
                </label>
                <label className="field" style={{ margin: 0 }}>
                  <span>健康地址</span>
                  <input
                    className="input"
                    maxLength={255}
                    placeholder="/actuator/health（可选）"
                    value={form.health_url}
                    onChange={(event) => patch("health_url", event.target.value)}
                  />
                </label>
              </div>

              {/* 依赖：所在机器（多选）+ 每台可补容器名 */}
              <div className={styles.formSection}>
                <div className={styles.formSectionHead}>
                  <h4 className={styles.formSectionTitle}>依赖机器</h4>
                  <span className={styles.formSectionNote}>
                    从 <code>GET /opsapi/servers</code> 多选；选中后可填容器名（裸机留空）。
                  </span>
                </div>
                {servers.length === 0 ? (
                  <span className="section-note">
                    还没有纳管机器：先到「服务器」页登记，再回来挂依赖。
                  </span>
                ) : (
                  <div style={{ display: "grid", gap: 6 }}>
                    {servers.map((server) => {
                      const selected = form.serverIds.includes(server.id);
                      return (
                        <div className={styles.serverDepRow} key={server.id}>
                          <label className={styles.serverLabel}>
                            <input
                              checked={selected}
                              type="checkbox"
                              onChange={(event) => toggleServer(server.id, event.target.checked)}
                            />
                            <span style={{ overflow: "hidden", textOverflow: "ellipsis" }}>
                              {server.name}
                              <code> {server.host}:{server.port}</code>
                            </span>
                          </label>
                          <input
                            aria-label={`${server.name} 的容器名`}
                            className={styles.containerInput}
                            disabled={!selected}
                            placeholder="容器名（可选）"
                            value={form.containerByServer[server.id] ?? ""}
                            onChange={(event) => setContainer(server.id, event.target.value)}
                          />
                        </div>
                      );
                    })}
                  </div>
                )}
              </div>

              {/* 依赖：其他服务（多选） */}
              <div className={styles.formSection}>
                <div className={styles.formSectionHead}>
                  <h4 className={styles.formSectionTitle}>依赖服务</h4>
                  <span className={styles.formSectionNote}>多选；编辑时排除自己，避免自依赖。</span>
                </div>
                {dependencyServices.length === 0 ? (
                  <span className="section-note">还没有其他业务服务可依赖。</span>
                ) : (
                  <div className={styles.servicePickGrid}>
                    {dependencyServices.map((service) => (
                      <label className={styles.servicePick} key={service.id}>
                        <input
                          checked={form.serviceIds.includes(service.id)}
                          type="checkbox"
                          onChange={(event) => toggleService(service.id, event.target.checked)}
                        />
                        <span style={{ overflow: "hidden", textOverflow: "ellipsis" }}>{service.name}</span>
                        <small>{service.kind}</small>
                      </label>
                    ))}
                  </div>
                )}
              </div>

              {/* 依赖：中间件（手填 name / host / port） */}
              <div className={styles.formSection}>
                <div className={styles.formSectionHead}>
                  <h4 className={styles.formSectionTitle}>中间件</h4>
                  <span className={styles.formSectionNote}>手填 name / host / port，可增删多行。</span>
                </div>
                <div style={{ display: "grid", gap: 7 }}>
                  {form.middleware.map((row, index) => (
                    <div className={styles.depInputRow} key={index}>
                      <input
                        className="input"
                        placeholder="mysql"
                        value={row.name}
                        onChange={(event) => setMiddlewareRow(index, "name", event.target.value)}
                      />
                      <input
                        className="input"
                        placeholder="10.0.0.5"
                        value={row.host}
                        onChange={(event) => setMiddlewareRow(index, "host", event.target.value)}
                      />
                      <input
                        className="input"
                        inputMode="numeric"
                        placeholder="3306"
                        value={row.port}
                        onChange={(event) => setMiddlewareRow(index, "port", event.target.value)}
                      />
                      <button
                        aria-label="删除这一行"
                        className={styles.removeBtn}
                        disabled={form.middleware.length <= 1}
                        onClick={() => removeMiddlewareRow(index)}
                        type="button"
                      >
                        <Icon name="close" size={13} />
                      </button>
                    </div>
                  ))}
                  <button className={`ghost-button compact ${styles.addRowBtn}`} onClick={addMiddlewareRow} type="button">
                    <Icon name="plus" size={13} />
                    加中间件
                  </button>
                  {errors.middleware ? (
                    <span className="field-error" role="alert">{errors.middleware}</span>
                  ) : null}
                </div>
              </div>

              {/* 日志路径（可增删多行） */}
              <div className={styles.formSection}>
                <div className={styles.formSectionHead}>
                  <h4 className={styles.formSectionTitle}>日志路径</h4>
                  <span className={styles.formSectionNote}>可增删多行；空行提交时自动忽略。</span>
                </div>
                <AddRemoveRows rows={form.log_paths} onChange={(rows) => patch("log_paths", rows)} />
              </div>
            </form>

            <div className="modal-foot">
              <span className="section-note">
                依赖是整体替换语义：提交的名单就是保存后的完整名单。
              </span>
              <div className="page-actions">
                <button className="ghost-button" disabled={busy} onClick={onCancel} type="button">
                  取消
                </button>
                <button className="primary-button" disabled={busy} type="submit" form="apps-form">
                  {busy ? <span className="spinner" aria-hidden="true" /> : null}
                  {busy ? "提交中…" : editing ? "保存修改" : "新建服务"}
                </button>
              </div>
            </div>
          </>
        )}
      </div>
    </div>
  );
}

/**
 * 详情抽屉：依赖分三组展示（所在机器与容器 / 依赖的服务 / 中间件 host:port）、
 * 日志路径列表、健康地址。
 *
 * 探活按钮依赖 t_10b04ab7 的探测接口——**接口未落地时隐藏**，不展示假数据。
 * 当前只展示后端下发的健康地址与状态，不渲染「探活」按钮。
 */
function DetailDrawer({
  detail,
  isAdmin,
  onClose,
  onEdit,
  onDelete,
}: {
  detail: ServiceDetail;
  isAdmin: boolean;
  onClose: () => void;
  onEdit: (service: ServiceRow) => void;
  onDelete: (service: ServiceRow) => void;
}) {
  const row: ServiceRow = {
    id: detail.id,
    name: detail.name,
    kind: detail.kind,
    env: detail.env,
    health_url: detail.health_url,
    health_status: detail.health_status,
    dep_counts: detail.dep_counts,
    updated_at: detail.updated_at,
  };
  const servers = detail.servers ?? [];
  const services = detail.services ?? [];
  const middleware = detail.middleware ?? [];
  const logPaths = detail.log_paths ?? [];

  return (
    <div>
      <div className={styles.drawerBackdrop} onClick={onClose} aria-hidden="true" />
      <aside className={styles.drawer} role="dialog" aria-modal="true" aria-label={`${detail.name} 详情`}>
        <div className={styles.drawerHead}>
          <div>
            <h3 className={styles.drawerTitle}>{detail.name}</h3>
            <p className={styles.drawerSub}>
              <span className="badge badge-accent">{detail.kind || "—"}</span>{" "}
              <span className="badge">{detail.env || "—"}</span>
            </p>
          </div>
          <button aria-label="关闭" className="icon-button" onClick={onClose} type="button">
            <Icon name="close" size={18} />
          </button>
        </div>

        <div className={styles.drawerBody}>
          {/* 健康地址 + 状态（探活按钮：t_10b04ab7 未落地，隐藏） */}
          <div className={styles.detailRow}>
            <span className={styles.detailLabel}>健康地址</span>
            <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
              <HealthBadge status={detail.health_status} />
              {detail.health_url ? (
                <code className={styles.mono ?? ""}>{detail.health_url}</code>
              ) : (
                <span className={styles.detailValue}>—</span>
              )}
            </div>
          </div>

          {/* 依赖分组一：所在机器与容器 */}
          <div className={styles.depGroup}>
            <div className={styles.depGroupHead}>
              <h4 className={styles.depGroupTitle}>所在机器与容器</h4>
              <span className="mini-tag">{servers.length} 台</span>
            </div>
            {servers.length === 0 ? (
              <span className="section-note">未挂机器。</span>
            ) : (
              servers.map((dep) => (
                <div className={styles.depItem} key={dep.server_id}>
                  <span style={{ overflow: "hidden", textOverflow: "ellipsis" }}>
                    {dep.server_name ?? `服务器 #${dep.server_id}`}
                  </span>
                  <span className={styles.mono} style={{ color: "var(--muted)" }}>
                    {dep.host}:{dep.port}
                  </span>
                  <span className={styles.depItemTag}>
                    {dep.container_name ? `容器 ${dep.container_name}` : "裸机"}
                  </span>
                </div>
              ))
            )}
          </div>

          {/* 依赖分组二：依赖的服务 */}
          <div className={styles.depGroup}>
            <div className={styles.depGroupHead}>
              <h4 className={styles.depGroupTitle}>依赖的服务</h4>
              <span className="mini-tag">{services.length} 个</span>
            </div>
            {services.length === 0 ? (
              <span className="section-note">无服务依赖。</span>
            ) : (
              services.map((dep) => (
                <div className={styles.depItem} key={dep.id}>
                  <span style={{ overflow: "hidden", textOverflow: "ellipsis" }}>{dep.name}</span>
                  <span className={styles.depItemTag}>{dep.kind || "—"}</span>
                </div>
              ))
            )}
          </div>

          {/* 依赖分组三：中间件 host:port */}
          <div className={styles.depGroup}>
            <div className={styles.depGroupHead}>
              <h4 className={styles.depGroupTitle}>中间件</h4>
              <span className="mini-tag">{middleware.length} 个</span>
            </div>
            {middleware.length === 0 ? (
              <span className="section-note">无中间件依赖。</span>
            ) : (
              middleware.map((dep, index) => (
                <div className={styles.depItem} key={dep.id ?? index}>
                  <span>{dep.name || "—"}</span>
                  <span className={styles.mono} style={{ color: "var(--muted)" }}>
                    {dep.host}:{dep.port}
                  </span>
                </div>
              ))
            )}
          </div>

          {/* 日志路径列表 */}
          <div className={styles.depGroup}>
            <div className={styles.depGroupHead}>
              <h4 className={styles.depGroupTitle}>日志路径</h4>
              <span className="mini-tag">{logPaths.length} 条</span>
            </div>
            {logPaths.length === 0 ? (
              <span className="section-note">未配置日志路径。</span>
            ) : (
              logPaths.map((path, index) => (
                <pre className={styles.logPath} key={index}>{path}</pre>
              ))
            )}
          </div>

          <div className={styles.detailRow}>
            <span className={styles.detailLabel}>更新时间</span>
            <span className={styles.detailValue}>{formatLocal(detail.updated_at)}</span>
          </div>
        </div>

        {isAdmin ? (
          <div className="modal-foot" style={{ padding: "14px 22px", borderTop: "1px solid var(--border)" }}>
            <div className="page-actions" style={{ width: "100%", justifyContent: "flex-end" }}>
              <button className="ghost-button compact danger" onClick={() => onDelete(row)} type="button">
                删除
              </button>
              <button className="ghost-button compact" onClick={() => onEdit(row)} type="button">
                编辑
              </button>
            </div>
          </div>
        ) : null}
      </aside>
    </div>
  );
}

export function AppsView() {
  const router = useRouter();
  const toast = useToast();

  const [rows, setRows] = useState<ServiceRow[]>([]);
  const [servers, setServers] = useState<ServerOption[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<LoadError | null>(null);
  const [modal, setModal] = useState<ModalState>(null);
  const [detail, setDetail] = useState<ServiceDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState<LoadError | null>(null);
  const [busy, setBusy] = useState(false);
  const [isAdmin, setIsAdmin] = useState(false);
  const [kindFilter, setKindFilter] = useState("all");
  const [envFilter, setEnvFilter] = useState("all");
  const [search, setSearch] = useState("");

  // 角色只从后端 /auth/me 拿：member 只读（不渲染写按钮），admin 才有新建/编辑/删除。
  useEffect(() => {
    let cancelled = false;
    authMe()
      .then((body) => {
        if (!cancelled && body) setIsAdmin(body.user.role === "admin");
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, []);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      // 服务列表 + 机器（依赖选择器数据源）并行拉；机器失败不影响服务主体。
      const [serviceRes, serverRes] = await Promise.all([
        listServices(),
        apiFetch<{ servers: ServerOption[] }>("/servers").catch(() => ({
          servers: [] as ServerOption[],
        })),
      ]);
      setRows(serviceRes.services ?? []);
      setServers(serverRes.servers ?? []);
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        router.replace("/login/");
        return;
      }
      setError({
        message: err instanceof Error ? err.message : "读取服务列表失败",
        status: err instanceof ApiError ? err.status : 0,
      });
    } finally {
      setLoading(false);
    }
  }, [router]);

  useEffect(() => {
    void load();
  }, [load]);

  /** 打开详情抽屉：列表行没有依赖明细，单独拉一次。 */
  const openDetail = useCallback(
    async (row: ServiceRow) => {
      setDetailLoading(true);
      setDetailError(null);
      setDetail(null);
      try {
        const detailData = await getService(row.id);
        setDetail(detailData);
      } catch (err) {
        if (err instanceof ApiError && err.status === 401) {
          router.replace("/login/");
          return;
        }
        setDetailError({
          message: err instanceof Error ? err.message : "读取服务详情失败",
          status: err instanceof ApiError ? err.status : 0,
        });
      } finally {
        setDetailLoading(false);
      }
    },
    [router],
  );

  const closeDetail = useCallback(() => {
    setDetail(null);
    setDetailError(null);
  }, []);

  /** 过滤后的列表（kind / env / 名称搜索，均只影响显示，不改后端作用域）。 */
  const filteredRows = useMemo(() => {
    const keyword = search.trim().toLowerCase();
    return rows.filter((row) => {
      if (kindFilter !== "all" && row.kind !== kindFilter) return false;
      if (envFilter !== "all" && row.env !== envFilter) return false;
      if (keyword && !row.name.toLowerCase().includes(keyword)) return false;
      return true;
    });
  }, [rows, kindFilter, envFilter, search]);

  const kindOptions = useMemo(
    () => [...new Set(rows.map((row) => row.kind).filter(Boolean))].sort(),
    [rows],
  );
  const envOptions = useMemo(
    () => [...new Set(rows.map((row) => row.env).filter(Boolean))].sort(),
    [rows],
  );

  async function handleSubmit(input: ServiceInput) {
    setBusy(true);
    try {
      if (modal?.mode === "edit") {
        await updateService(modal.service.id, input);
        toast.success(`已保存服务「${input.name}」`);
      } else {
        await createService(input);
        toast.success(`已新建服务「${input.name}」`);
      }
      setModal(null);
      closeDetail();
      await load();
    } finally {
      setBusy(false);
    }
  }

  async function handleDelete(row: ServiceRow) {
    if (!window.confirm(`删除服务「${row.name}」？软删后同名可再建。`)) return;
    setBusy(true);
    try {
      await deleteService(row.id);
      toast.success(`已删除服务「${row.name}」`);
      closeDetail();
      await load();
    } catch (err) {
      // 409 / 422：显示后端 detail 原文（toast.error），不做 [object Object]。
      toast.error(err instanceof Error ? err.message : "删除失败");
    } finally {
      setBusy(false);
    }
  }

  function renderRowActions(row: ServiceRow) {
    return (
      <div className="row-actions">
        <button className="ghost-button compact" onClick={() => void openDetail(row)} type="button">
          详情
        </button>
        {isAdmin ? (
          <>
            <button
              className="ghost-button compact"
              onClick={() => setModal({ mode: "edit", service: row })}
              type="button"
            >
              编辑
            </button>
            <button className="ghost-button compact danger" onClick={() => void handleDelete(row)} type="button">
              删除
            </button>
          </>
        ) : null}
      </div>
    );
  }

  /** 移动端卡片（窄屏）：名称 + 徽标 + 依赖数 + 健康 + 时间 + 操作。 */
  function renderCard(row: ServiceRow) {
    return (
      <div className="card" key={row.id}>
        <div className="panel-head" style={{ marginBottom: 8 }}>
          <div style={{ minWidth: 0 }}>
            <h3 style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
              {row.name}
            </h3>
            <p style={{ display: "flex", gap: 6, alignItems: "center", flexWrap: "wrap", marginTop: 4 }}>
              <span className="badge badge-accent">{row.kind || "—"}</span>
              <span className="badge">{row.env || "—"}</span>
            </p>
          </div>
          <HealthBadge status={row.health_status} />
        </div>
        <div style={{ display: "flex", gap: 8, flexWrap: "wrap", alignItems: "center" }}>
          <DepCounts row={row} />
          <span className="data-time">{formatLocal(row.updated_at)}</span>
        </div>
        <div className="panel-foot" style={{ justifyContent: "flex-end" }}>
          {renderRowActions(row)}
        </div>
      </div>
    );
  }

  return (
    <main className="page">
      <div className="page-head">
        <div>
          <h2 className="page-title">业务资产</h2>
          <p className="page-sub">
            应用与服务：列表 / 详情 / 依赖录入。数据来自 <code>GET /opsapi/services</code>、
            <code> GET /opsapi/services/{"{id}"}</code> 与 <code>GET /opsapi/servers</code>。
          </p>
        </div>
        <div className="page-actions">
          <button className="ghost-button" disabled={busy} onClick={() => void load()} type="button">
            <Icon name="refresh" size={15} />
            {loading ? "刷新中…" : "刷新"}
          </button>
          {isAdmin ? (
            <button
              className="primary-button"
              disabled={busy}
              onClick={() => setModal({ mode: "create" })}
              type="button"
            >
              <Icon name="plus" size={16} />
              新建服务
            </button>
          ) : null}
        </div>
      </div>

      {!isAdmin ? (
        <div className="notice">
          <Icon name="info" size={15} />
          <span>当前是只读视图：只有管理员能新建 / 编辑 / 删除业务服务。</span>
        </div>
      ) : null}

      {error ? (
        <div className="error-banner" role="alert">
          <div>
            <strong>读取服务列表失败{error.status > 0 ? `（HTTP ${error.status}）` : ""}</strong>
            <p className="alert-detail">{error.message}</p>
          </div>
          <button className="ghost-button" disabled={loading} onClick={() => void load()} type="button">
            重试
          </button>
        </div>
      ) : null}

      <section className="panel">
        <div className="panel-head">
          <div>
            <h3>业务服务</h3>
            <p>名称 / kind / env / 依赖数 / 健康地址状态 / 更新时间。</p>
          </div>
          <div className="page-actions">
            <input
              aria-label="按名称搜索"
              className="input filter-input"
              placeholder="搜索名称…"
              style={{ minHeight: 34, width: 160 }}
              value={search}
              onChange={(event) => setSearch(event.target.value)}
            />
            <label className="field" style={{ margin: 0, minWidth: 120 }}>
              <span>类型</span>
              <select
                className="input filter-select"
                value={kindFilter}
                onChange={(event) => setKindFilter(event.target.value)}
              >
                <option value="all">全部类型</option>
                {kindOptions.map((kind) => (
                  <option key={kind} value={kind}>{kind}</option>
                ))}
              </select>
            </label>
            <label className="field" style={{ margin: 0, minWidth: 120 }}>
              <span>环境</span>
              <select
                className="input filter-select"
                value={envFilter}
                onChange={(event) => setEnvFilter(event.target.value)}
              >
                <option value="all">全部环境</option>
                {envOptions.map((env) => (
                  <option key={env} value={env}>{env}</option>
                ))}
              </select>
            </label>
            <span className="mini-tag">{loading ? "加载中" : `${filteredRows.length} 个`}</span>
          </div>
        </div>

        {loading && rows.length === 0 ? (
          <div className="empty" aria-busy="true">
            <span className="empty-icon">
              <Icon name="clock" size={22} />
            </span>
            <h4 className="empty-title">正在读取服务列表…</h4>
          </div>
        ) : rows.length === 0 ? (
          <div className="empty">
            <span className="empty-icon">
              <Icon name="task" size={22} />
            </span>
            <h4 className="empty-title">还没有业务服务</h4>
            <p className="empty-desc">
              {isAdmin
                ? "点右上角「新建服务」，一次录完 name / kind / env、依赖机器·服务·中间件、日志路径与健康地址。"
                : "管理员还没有录入业务服务；录完后你就能在排查里按服务下钻。"}
            </p>
          </div>
        ) : filteredRows.length === 0 ? (
          <div className="empty">
            <span className="empty-icon">
              <Icon name="task" size={22} />
            </span>
            <h4 className="empty-title">没有匹配的服务</h4>
            <p className="empty-desc">换一个类型 / 环境 / 名称关键字再试。</p>
          </div>
        ) : (
          <>
            {/* 宽屏表格 */}
            <div className={styles.desktopTable}>
              <div className="table-wrap">
                <table className="data-table">
                  <thead>
                    <tr>
                      <th>名称</th>
                      <th>类型</th>
                      <th>环境</th>
                      <th>依赖数</th>
                      <th>健康地址状态</th>
                      <th>更新时间</th>
                      <th style={{ textAlign: "right" }}>操作</th>
                    </tr>
                  </thead>
                  <tbody>
                    {filteredRows.map((row) => (
                      <tr key={row.id}>
                        <td className="data-name">{row.name}</td>
                        <td><span className="badge badge-accent">{row.kind || "—"}</span></td>
                        <td><span className="badge">{row.env || "—"}</span></td>
                        <td><DepCounts row={row} /></td>
                        <td><HealthBadge status={row.health_status} /></td>
                        <td className="data-time">{formatLocal(row.updated_at)}</td>
                        <td>{renderRowActions(row)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
            {/* 窄屏卡片 */}
            <div className={styles.mobileCards}>{filteredRows.map(renderCard)}</div>
          </>
        )}
      </section>

      {/* 详情抽屉 */}
      {detailLoading ? (
        <div>
          <div className={styles.drawerBackdrop} onClick={closeDetail} aria-hidden="true" />
          <aside className={styles.drawer} role="dialog" aria-modal="true" aria-label="加载详情">
            <div className={styles.drawerHead}>
              <h3 className={styles.drawerTitle}>详情</h3>
              <button aria-label="关闭" className="icon-button" onClick={closeDetail} type="button">
                <Icon name="close" size={18} />
              </button>
            </div>
            <div className={styles.drawerBody}>
              <div className="empty" aria-busy="true">
                <span className="empty-icon">
                  <Icon name="clock" size={22} />
                </span>
                <h4 className="empty-title">正在读取服务详情…</h4>
              </div>
            </div>
          </aside>
        </div>
      ) : detailError ? (
        <div>
          <div className={styles.drawerBackdrop} onClick={closeDetail} aria-hidden="true" />
          <aside className={styles.drawer} role="dialog" aria-modal="true" aria-label="详情出错">
            <div className={styles.drawerHead}>
              <h3 className={styles.drawerTitle}>详情</h3>
              <button aria-label="关闭" className="icon-button" onClick={closeDetail} type="button">
                <Icon name="close" size={18} />
              </button>
            </div>
            <div className={styles.drawerBody}>
              <div className="error-banner" role="alert">
                <div>
                  <strong>读取服务详情失败{detailError.status > 0 ? `（HTTP ${detailError.status}）` : ""}</strong>
                  <p className="alert-detail">{detailError.message}</p>
                </div>
              </div>
            </div>
          </aside>
        </div>
      ) : detail ? (
        <DetailDrawer
          detail={detail}
          isAdmin={isAdmin}
          onClose={closeDetail}
          onEdit={(row) => setModal({ mode: "edit", service: row })}
          onDelete={(row) => void handleDelete(row)}
        />
      ) : null}

      {/* 新建 / 编辑弹窗 */}
      {modal ? (
        <AppsFormModal
          mode={modal}
          servers={servers}
          allServices={rows}
          onSubmit={(input) => handleSubmit(input)}
          onCancel={() => setModal(null)}
        />
      ) : null}
    </main>
  );
}
