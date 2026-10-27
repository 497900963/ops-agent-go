"use client";

/**
 * 模型池页（看板卡 t_8cc14896）：管理区 `/settings`「模型」——
 * 列表 + 新建/编辑 + 启用切换 + 测试连接。
 *
 * 全局模型池（用户 2026-10-26 定）：可配多套，启用哪个用哪个；**全局，不按租户**，
 * 两条产品线（单机版 / 服务器版）共用这一套口径，所以页面上没有任何客户/租户维度的选择器。
 *
 * 数据全走 `/opsapi/models`（接口契约由 t_65f20486 提供，这里只照抄形状）：
 *   - `GET    /models`                列表（只回元数据）+ active（当前启用中那条的 id）
 *   - `POST   /models`                新增（必须给密钥；新建默认不启用）
 *   - `PATCH  /models/{id}`           改参数 / 轮换密钥（不传 enabled）
 *   - `DELETE /models/{id}`          删除（不自动挑替补）
 *   - `POST   /models/{id}/activate`     启用（单选，后端同事务让位其它行）
 *   - `POST   /models/{id}/deactivate`   取消启用（允许「没有启用任何模型」）
 *   - `POST   /models/{id}/test`         测试连接（真发一条最小请求）
 *
 * 启用是**单选**：点「启用」走 activate、再点「取消启用」走 deactivate，成功后都重新拉列表，
 * 徽标只由后端返回的 `enabled` 决定，前端不自己记一份「当前启用的是谁」。
 *
 * 密钥口径与后端一致：**只收明文、只回元数据**。响应里没有 api_key，只有 `api_key_set` 与
 * `api_key_fingerprint`（sha256: + 密文 sha256 前 8 位 hex）；编辑时不回填密钥，密码框留空
 * = 不轮换。密钥不进 DOM（`type="password"` + `autoComplete="new-password"`）、不进
 * localStorage、不进 URL，成功或失败都不回显。
 *
 * 前端不做业务判断：协议值域、字段长度、`temperature`/`max_tokens` 范围、
 * 「同一时刻只有一条启用」（库级部分唯一索引）全由后端兜住，这里只排版、上状态色、回传动作。
 *
 * 视觉沿用上游 7442c5a 控制台：`.page-head` + `.notice` + `.panel` + `.table-wrap` +
 * `.data-table` + `.status-pill` / `.badge` 徽标 + `.modal-overlay`；860px 以下表格
 * 靠 `.table-wrap` 的 overflow-x 横滚（设计三原则之二）。
 */

import { useCallback, useEffect, useState, type FormEvent } from "react";
import { useRouter } from "next/navigation";

import {
  ApiError,
  activateModel,
  createModel,
  deactivateModel,
  deleteModel,
  listModels,
  testModel,
  updateModel,
  type ModelInput,
  type ModelMeta,
  type ModelTestResult,
} from "@/lib/api";
import { Icon } from "@/components/Icon";
import { useToast } from "@/components/Toast";

/** 协议取值与后端同一口径（`ops_agent.model_config.PROTOCOLS`）。 */
type Protocol = "anthropic" | "openai";

const PROTOCOL_OPTIONS: Array<{ value: Protocol; label: string }> = [
  { value: "anthropic", label: "Anthropic Messages" },
  { value: "openai", label: "OpenAI 兼容" },
];

/** 切协议时给出的默认网关；客户可手改成自建 / 代理网关。 */
const DEFAULT_BASE_URLS: Record<Protocol, string> = {
  anthropic: "https://api.anthropic.com",
  openai: "https://api.openai.com/v1",
};

function protocolLabel(protocol: string): string {
  return PROTOCOL_OPTIONS.find((option) => option.value === protocol)?.label ?? protocol;
}

function isDefaultBaseUrl(value: string): boolean {
  return Object.values(DEFAULT_BASE_URLS).includes(value.trim());
}

/** 表单：与请求体同名字段，数字先用字符串收，提交时再转。 */
type ModelForm = {
  name: string;
  protocol: Protocol;
  base_url: string;
  model: string;
  api_key: string;
  max_tokens: string;
  temperature: string;
};

const EMPTY_FORM: ModelForm = {
  name: "",
  protocol: "anthropic",
  base_url: DEFAULT_BASE_URLS.anthropic,
  model: "",
  api_key: "",
  max_tokens: "",
  temperature: "",
};

/** 弹窗状态：null = 关闭；create = 新建；edit = 编辑某一条 */
type ModalState = { mode: "create" } | { mode: "edit"; entry: ModelMeta };

/** 测试连接的结果挂在「哪一条 + 结果」上，切换行后仍能对上号 */
type TestOutcome =
  | { id: number; name: string; result: ModelTestResult }
  | { id: number; name: string; error: string };

type LoadError = { message: string; status: number };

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

/** 数字字段的提交值：留空 = null（后端口径是「清空 / 不设上限」），非数字按 null 交后端判。 */
function numberOrNull(text: string): number | null {
  const trimmed = text.trim();
  if (trimmed === "") return null;
  const value = Number(trimmed);
  return Number.isFinite(value) ? value : null;
}

/** 错误文案：ApiError 直接给后端下发的可读原因，拿不到就按兜底文案走。 */
function describeError(err: unknown, fallback = "操作失败"): string {
  return err instanceof Error && err.message ? err.message : fallback;
}

/** 测试连接的结果行：成功给「延迟 + 返回片段」，失败给后端下发的可读原因。 */
function TestOutcomeRow({ outcome }: { outcome: TestOutcome }) {
  const shell: React.CSSProperties = {
    display: "flex",
    flexWrap: "wrap",
    gap: 10,
    alignItems: "flex-start",
  };

  if (!("result" in outcome)) {
    // 连后端都没连上（网络 / 会话过期 / 5xx）：没有 latency 可报
    return (
      <span style={shell}>
        <span className="badge badge-danger">
          <span className="dot" aria-hidden="true" />
          请求没回来
        </span>
        <span className="section-note" style={{ flex: "1 1 320px", maxWidth: "none" }}>
          「{outcome.name}」{outcome.error}
        </span>
      </span>
    );
  }

  const { ok, latency_ms, sample, error } = outcome.result;
  return (
    <span style={shell}>
      <span className={`badge ${ok ? "badge-ok" : "badge-danger"}`}>
        <span className="dot" aria-hidden="true" />
        {ok ? "连通" : "不通"}
      </span>
      <span className="section-note" style={{ flex: "1 1 320px", maxWidth: "none" }}>
        「{outcome.name}」 · 延迟 {latency_ms} ms
        {sample ? <> · 返回：{sample}</> : null}
        {ok && !sample ? <> · 请求往返正常，但这轮没收到可见正文</> : null}
        {!ok ? <> · {error ?? "连通性测试失败"}</> : null}
      </span>
    </span>
  );
}

/** 密钥列的徽标：只有「有没有配 + 指纹」，没有任何密钥内容。 */
function KeyBadge({ entry }: { entry: ModelMeta }) {
  if (!entry.api_key_set) {
    return (
      <span className="badge badge-warn">
        <span className="dot" aria-hidden="true" />
        未配置
      </span>
    );
  }
  return (
    <span className="badge badge-ok" title="密钥只回指纹，明文永不进响应">
      <span className="dot" aria-hidden="true" />
      已配置 · 指纹 {entry.api_key_fingerprint ?? "—"}
    </span>
  );
}

/** 新建 / 编辑弹窗。提交后密钥字段立刻清空——明文只在提交瞬间存在于内存里。 */
function ModelModal({
  modal,
  onSubmit,
  onCancel,
}: {
  modal: ModalState;
  onSubmit: (form: ModelForm) => Promise<void>;
  onCancel: () => void;
}) {
  const editing = modal.mode === "edit";
  const [form, setForm] = useState<ModelForm>(
    editing
      ? {
          name: modal.entry.name,
          protocol: modal.entry.protocol === "openai" ? "openai" : "anthropic",
          base_url: modal.entry.base_url,
          model: modal.entry.model,
          api_key: "",
          max_tokens: modal.entry.max_tokens == null ? "" : String(modal.entry.max_tokens),
          temperature: modal.entry.temperature == null ? "" : String(modal.entry.temperature),
        }
      : EMPTY_FORM,
  );
  const [submitting, setSubmitting] = useState(false);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !submitting) onCancel();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onCancel, submitting]);

  function patch(field: keyof ModelForm, value: string) {
    setForm((prev) => ({ ...prev, [field]: value }));
  }

  /** 切协议时给默认 base_url；只有空值或还停在默认值上才覆盖，手改过的不动。 */
  function handleProtocolChange(protocol: Protocol) {
    setForm((prev) => ({
      ...prev,
      protocol,
      base_url:
        prev.base_url.trim() === "" || isDefaultBaseUrl(prev.base_url)
          ? DEFAULT_BASE_URLS[protocol]
          : prev.base_url,
    }));
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (submitting) return;
    setSubmitting(true);
    try {
      await onSubmit(form);
      // 成功即清空密钥：明文不留存在弹窗里（弹窗随后也会被关闭）
      setForm((prev) => ({ ...prev, api_key: "" }));
    } finally {
      setSubmitting(false);
    }
  }

  const closing = submitting;
  const title = editing ? `编辑模型 · ${modal.entry.name}` : "添加模型";

  return (
    <div className="modal-overlay" role="dialog" aria-modal="true" aria-label={title}>
      <div className="modal-card">
        <div className="modal-head">
          <h3>{title}</h3>
          <button
            aria-label="关闭"
            className="icon-button"
            disabled={closing}
            onClick={onCancel}
            type="button"
          >
            <Icon name="close" size={18} />
          </button>
        </div>

        <form id="model-form" className="modal-body" onSubmit={(event) => void handleSubmit(event)}>
          <label className="field">
            <span>名称</span>
            <input
              className="input"
              maxLength={128}
              placeholder="生产主力 / 客户自建网关"
              required
              value={form.name}
              onChange={(event) => patch("name", event.target.value)}
            />
          </label>

          <div className="grid" style={{ gridTemplateColumns: "1fr 1fr", gap: 12 }}>
            <label className="field" style={{ margin: 0 }}>
              <span>协议</span>
              <select
                className="input filter-select"
                value={form.protocol}
                onChange={(event) => handleProtocolChange(event.target.value as Protocol)}
              >
                {PROTOCOL_OPTIONS.map((option) => (
                  <option key={option.value} value={option.value}>
                    {option.label}
                  </option>
                ))}
              </select>
            </label>
            <label className="field" style={{ margin: 0 }}>
              <span>模型名</span>
              <input
                className="input"
                maxLength={256}
                placeholder="claude-sonnet-4-5 / gpt-4o"
                required
                value={form.model}
                onChange={(event) => patch("model", event.target.value)}
              />
            </label>
          </div>

          <label className="field">
            <span>网关地址（base_url）</span>
            <input
              className="input"
              maxLength={2048}
              required
              value={form.base_url}
              onChange={(event) => patch("base_url", event.target.value)}
            />
            <span className="section-note">
              默认 {DEFAULT_BASE_URLS[form.protocol]}，可手改为自建网关。
            </span>
          </label>

          <label className="field">
            <span>{editing ? "密钥（留空 = 不修改）" : "密钥（新建必填）"}</span>
            <input
              autoComplete="new-password"
              className="input"
              maxLength={4096}
              name="api_key"
              placeholder="sk-…"
              required={modal.mode === "create"}
              type="password"
              value={form.api_key}
              onChange={(event) => patch("api_key", event.target.value)}
            />
            {editing && modal.entry.api_key_set ? (
              <span className="section-note">
                已配置 · 指纹 {modal.entry.api_key_fingerprint ?? "—"}；
                留空保留原密钥，填新值即轮换（指纹会跟着变）。
              </span>
            ) : editing ? (
              <span className="section-note">这条还没有密钥，填一个才能测通。</span>
            ) : (
              <span className="section-note">
                密钥只在提交瞬间经过页面：成功或失败都不回显，后端加密落库。
              </span>
            )}
          </label>

          <div className="grid" style={{ gridTemplateColumns: "1fr 1fr", gap: 12 }}>
            <label className="field" style={{ margin: 0 }}>
              <span>最大输出 token（留空 = 不设上限）</span>
              <input
                className="input"
                max={200000}
                min={1}
                placeholder="8192"
                type="number"
                value={form.max_tokens}
                onChange={(event) => patch("max_tokens", event.target.value)}
              />
            </label>
            <label className="field" style={{ margin: 0 }}>
              <span>温度 0~2（留空 = 不设）</span>
              <input
                className="input"
                max={2}
                min={0}
                placeholder="0.2"
                step={0.1}
                type="number"
                value={form.temperature}
                onChange={(event) => patch("temperature", event.target.value)}
              />
            </label>
          </div>

        </form>

        <div className="modal-foot">
          <span className="section-note">新建的模型默认不启用，需要到列表里点「启用」。</span>
          <div className="page-actions">
            <button className="ghost-button" disabled={closing} onClick={onCancel} type="button">
              取消
            </button>
            <button className="primary-button" disabled={closing} type="submit" form="model-form">
              {submitting ? <span className="spinner" aria-hidden="true" /> : null}
              {submitting ? "提交中…" : editing ? "保存修改" : "添加模型"}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}

export function SettingsView() {
  const router = useRouter();
  const toast = useToast();
  const [items, setItems] = useState<ModelMeta[]>([]);
  const [active, setActive] = useState<number | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<LoadError | null>(null);
  const [modal, setModal] = useState<ModalState | null>(null);
  /** 启用 / 取消启用 / 删除共用的互斥锁：一次只放一条写操作出去 */
  const [busyId, setBusyId] = useState<number | null>(null);
  const [testingId, setTestingId] = useState<number | null>(null);
  const [outcome, setOutcome] = useState<TestOutcome | null>(null);
  const [confirm, setConfirm] = useState<ModelMeta | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const body = await listModels();
      setItems(body.items);
      setActive(body.active);
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        router.replace("/login/");
        return;
      }
      setError({
        message: describeError(err, "读取模型池失败"),
        status: err instanceof ApiError ? err.status : 0,
      });
    } finally {
      setLoading(false);
    }
  }, [router]);

  useEffect(() => {
    void load();
  }, [load]);

  // 删除确认框也走 Escape 取消（和新建/编辑弹窗同一手感），写操作进行中不响应
  useEffect(() => {
    if (!confirm) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape" && busyId === null) setConfirm(null);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [busyId, confirm]);

  function openCreate() {
    setModal({ mode: "create" });
  }

  function openEdit(entry: ModelMeta) {
    setModal({ mode: "edit", entry });
  }

  async function handleSubmit(form: ModelForm) {
    const editing = modal?.mode === "edit" ? modal.entry : null;

    const payload: ModelInput = {
      name: form.name.trim(),
      protocol: form.protocol,
      base_url: form.base_url.trim(),
      model: form.model.trim(),
      max_tokens: numberOrNull(form.max_tokens),
      temperature: numberOrNull(form.temperature),
    };
    // 新建必须给密钥（后端 422）；编辑时留空 = 不动原密钥
    if (form.api_key.trim()) payload.api_key = form.api_key.trim();

    try {
      if (editing) {
        await updateModel(editing.id, payload);
        toast.success(`已保存模型「${form.name.trim()}」`);
      } else {
        await createModel(payload);
        toast.success(`已添加模型「${form.name.trim()}」`);
      }
      setModal(null);
      await load();
    } catch (err) {
      // 表单错误统一走右上角 toast（卡 t_0b1d548f），后端 422 等可读原因原样透传。
      toast.error(describeError(err, "保存失败"));
    }
  }

  async function handleToggle(entry: ModelMeta) {
    setBusyId(entry.id);
    try {
      if (entry.enabled) await deactivateModel(entry.id);
      else await activateModel(entry.id);
      setOutcome(null);
      toast.success(entry.enabled ? `已取消启用「${entry.name}」` : `已启用模型「${entry.name}」`);
      await load();
    } catch (err) {
      toast.error(describeError(err, "启用状态切换失败"));
    } finally {
      setBusyId(null);
    }
  }

  async function handleTest(entry: ModelMeta) {
    setTestingId(entry.id);
    setOutcome(null);
    try {
      setOutcome({ id: entry.id, name: entry.name, result: await testModel(entry.id) });
    } catch (err) {
      setOutcome({ id: entry.id, name: entry.name, error: describeError(err) });
    } finally {
      setTestingId(null);
    }
  }

  async function handleDelete(entry: ModelMeta) {
    setConfirm(null);
    setBusyId(entry.id);
    try {
      await deleteModel(entry.id);
      setOutcome((prev) => (prev && prev.id === entry.id ? null : prev));
      toast.success(`已删除模型「${entry.name}」`);
      await load();
    } catch (err) {
      toast.error(describeError(err, "删除失败"));
    } finally {
      setBusyId(null);
    }
  }

  function renderRow(entry: ModelMeta) {
    const isOn = entry.enabled;
    const busy = busyId !== null;
    return (
      <tr key={entry.id}>
        <td className="data-name">
          <strong>{entry.name}</strong>
          <span className="mini-tag" style={{ marginLeft: 8 }}>
            #{entry.id}
          </span>
        </td>
        <td>{protocolLabel(entry.protocol)}</td>
        <td className="data-host">
          {entry.model}
          {entry.max_tokens != null || entry.temperature != null ? (
            <span style={{ opacity: 0.7 }}>
              {entry.max_tokens != null ? ` · max ${entry.max_tokens}` : ""}
              {entry.temperature != null ? ` · T ${entry.temperature}` : ""}
            </span>
          ) : null}
        </td>
        <td className="data-host">{entry.base_url}</td>
        <td>
          <KeyBadge entry={entry} />
        </td>
        <td className="data-time">{formatLocal(entry.updated_at)}</td>
        <td>
          {isOn ? (
            <span className="status-pill is-online">
              <span className="status-dot" aria-hidden="true" />
              使用中
            </span>
          ) : (
            <span className="badge">
              <span className="dot" aria-hidden="true" />
              未启用
            </span>
          )}
        </td>
        <td>
          <div className="row-actions">
            <button className="ghost-button compact" onClick={() => openEdit(entry)} type="button">
              编辑
            </button>
            <button
              className="ghost-button compact"
              disabled={testingId !== null}
              onClick={() => void handleTest(entry)}
              type="button"
            >
              {testingId === entry.id ? "测试中…" : "测试"}
            </button>
            <button
              className={isOn ? "ghost-button compact" : "primary-button small"}
              disabled={busy}
              onClick={() => void handleToggle(entry)}
              type="button"
            >
              {isOn ? "取消启用" : "启用"}
            </button>
            <button
              className="ghost-button compact danger"
              disabled={busy}
              onClick={() => setConfirm(entry)}
              type="button"
            >
              删除
            </button>
          </div>
        </td>
      </tr>
    );
  }

  return (
    <main className="page">
      <div className="page-head">
        <div>
          <h2 className="page-title">模型配置</h2>
          <p className="page-sub">
            全局模型池：可以配多套模型，同一时刻只有一条启用，启用哪个用哪个——不按客户或租户划分。
            数据来自 <code>GET /opsapi/models</code>。
          </p>
        </div>
        <div className="page-actions">
          <button className="ghost-button" disabled={busyId !== null} onClick={() => void load()} type="button">
            <Icon name="refresh" size={15} />
            {loading ? "刷新中…" : "刷新"}
          </button>
          <button className="primary-button" disabled={busyId !== null} onClick={openCreate} type="button">
            <Icon name="plus" size={16} />
            添加模型
          </button>
        </div>
      </div>

      {error ? (
        <div className="error-banner" role="alert">
          <div>
            <strong>读取模型池失败{error.status > 0 ? `（HTTP ${error.status}）` : ""}</strong>
            <p className="alert-detail">{error.message}</p>
          </div>
          <button className="ghost-button" disabled={loading} onClick={() => void load()} type="button">
            重试
          </button>
        </div>
      ) : null}

      {!error && !loading && active == null ? (
        <div className="notice" role="status">
          <Icon name="alert" size={16} />
          <div>
            <strong>当前未启用任何模型，智能排查会降级为规则模式</strong>
            <p className="alert-detail">
              排查引擎默认走规则模式（<code>OPS_AGENT_ENGINE=rules</code>）；要真正调用模型出
              LLM 报告，需设 <code>OPS_AGENT_ENGINE=llm</code> 并在这里「启用」一套模型，
              两者缺一不可。
            </p>
          </div>
        </div>
      ) : null}

      <section className="panel">
        <div className="panel-head">
          <div>
            <h3>模型池</h3>
            <p>名称 / 协议 / 模型名 / base_url / 密钥指纹 / 更新时间 / 状态；启用一条，llm 模式（OPS_AGENT_ENGINE=llm）的排查就用它。</p>
          </div>
          <span className="mini-tag">{loading ? "加载中" : `${items.length} 套`}</span>
        </div>

        {loading && items.length === 0 ? (
          <div className="empty" aria-busy="true">
            <span className="empty-icon">
              <Icon name="clock" size={22} />
            </span>
            <h4 className="empty-title">正在读取模型池…</h4>
          </div>
        ) : items.length === 0 ? (
          <div className="empty">
            <span className="empty-icon">
              <Icon name="bolt" size={22} />
            </span>
            <h4 className="empty-title">模型池还是空的</h4>
            <p className="empty-desc">
              点右上角「添加模型」，配好名称、协议、网关与密钥；新建的默认不启用，
              配好之后到表格里点「启用」。
            </p>
          </div>
        ) : (
          <div className="table-wrap">
            <table className="data-table">
              <thead>
                <tr>
                  <th>名称</th>
                  <th>协议</th>
                  <th>模型名</th>
                  <th>base_url</th>
                  <th>密钥指纹</th>
                  <th>更新时间</th>
                  <th>状态</th>
                  <th style={{ textAlign: "right" }}>操作</th>
                </tr>
              </thead>
              <tbody>{items.map(renderRow)}</tbody>
            </table>
          </div>
        )}

        <div className="panel-foot">
          {outcome ? <TestOutcomeRow outcome={outcome} /> : null}
          <span className="section-note">
            启用是单选：点「启用」切到这条，再点一次就是「取消启用」；
            密钥只回指纹，明文永不进响应。
          </span>
        </div>
      </section>

      {modal ? (
        <ModelModal
          modal={modal}
          onCancel={() => setModal(null)}
          onSubmit={(form) => handleSubmit(form)}
        />
      ) : null}

      {confirm ? (
        <div
          className="modal-overlay"
          aria-label={`删除「${confirm.name}」`}
          aria-modal="true"
          role="dialog"
        >
          <div className="modal-card" style={{ width: "min(100%, 480px)" }}>
            <div className="modal-head">
              <h3>删除「{confirm.name}」？</h3>
              <button
                aria-label="关闭"
                className="icon-button"
                disabled={busyId !== null}
                onClick={() => setConfirm(null)}
                type="button"
              >
                <Icon name="close" size={18} />
              </button>
            </div>

            <div className="modal-body">
              {confirm.enabled ? (
                <span className="badge badge-warn">
                  <span className="dot" aria-hidden="true" />
                  这条当前正在使用中
                </span>
              ) : (
                <span className="badge">
                  <span className="dot" aria-hidden="true" />
                  这条未启用
                </span>
              )}
              <p className="section-note" style={{ maxWidth: "none" }}>
                {confirm.enabled
                  ? "启用中的模型删掉后没有替代：删掉之后就没有启用中的模型了，智能排查会降级为规则模式。"
                  : "删掉不影响当前启用中的模型。"}
                删除不可撤销，审计日志会留一条 <code>model.delete</code>。
              </p>
            </div>

            <div className="modal-foot">
              <span className="section-note">
                模型：{confirm.model} · {protocolLabel(confirm.protocol)}
              </span>
              <div className="page-actions">
                <button
                  className="ghost-button"
                  disabled={busyId !== null}
                  onClick={() => setConfirm(null)}
                  type="button"
                >
                  取消
                </button>
                <button
                  className="ghost-button danger"
                  disabled={busyId !== null}
                  onClick={() => void handleDelete(confirm)}
                  type="button"
                >
                  {busyId === confirm.id ? "删除中…" : "确认删除"}
                </button>
              </div>
            </div>
          </div>
        </div>
      ) : null}
    </main>
  );
}
