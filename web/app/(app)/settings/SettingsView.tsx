"use client";

/**
 * 模型配置页（看板卡 t_586205e6）：**全局模型池**——可配多套模型，同一时刻单选启用。
 *
 * 两种产品线文案一致，都叫「全局模型池」，不再有按租户划分的叫法：单机版是运维自己电脑
 * 上的那一份，服务器版是客户内网那套系统的那一份（docs/垂直Agent数据库-SQLite模式.md
 * §模型配置：不按租户划分，谁启用用谁）。
 *
 * 数据全走 `/opsapi`：
 *   - `GET    /model-configs`          模型池列表（池接口）
 *   - `POST   /model-configs`          添加一套模型
 *   - `DELETE /model-configs/{id}`     删除
 *   - `POST   /model-configs/{id}/enable`  启用（单选）
 *   - `POST   /model-configs/test`     连通性测试
 *   - `GET/PUT/DELETE /model-config`   旧单条配置接口（池接口未上线时的降级路径）
 *
 * 池接口还没上线时（404/405）自动降级到单条配置接口，把响应包成一条已启用的记录——
 * 页面在任何后端阶段都能用，不显示一张红横幅。前端不做业务判断：协议、字段校验、
 * 「只能启用一条」的约束都由后端兜住，这里只排版和上状态色。
 *
 * 密钥口径与后端一致：**只收明文、只回元数据**。响应里没有 api_key，只有 `api_key_set`
 * 与 `api_key_fingerprint`；编辑时不回填密钥，重填才轮换。
 */

import { useCallback, useEffect, useState, type FormEvent } from "react";
import { useRouter } from "next/navigation";

import { ApiError, apiFetch } from "@/lib/api";
import { Icon } from "@/components/Icon";

/** 一套模型配置（元数据，不含密钥）。 */
type ModelEntry = {
  id: number;
  protocol: string;
  base_url: string;
  model: string;
  max_tokens: number | null;
  temperature: number | null;
  updated_at: string | null;
  api_key_set: boolean;
  api_key_fingerprint: string | null;
  enabled: boolean;
};

type LoadError = { message: string; status: number };

type TestResult = { ok: boolean; reason: string; sample?: string | null; latency_ms?: number };

/** 编辑表单：与请求体同名字段，数字先用字符串收，提交时再转。 */
type ModelForm = {
  protocol: string;
  base_url: string;
  model: string;
  api_key: string;
  max_tokens: string;
  temperature: string;
};

const EMPTY_FORM: ModelForm = {
  protocol: "anthropic",
  base_url: "",
  model: "",
  api_key: "",
  max_tokens: "",
  temperature: "",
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

function protocolLabel(protocol: string): string {
  return protocol === "anthropic" ? "Anthropic" : protocol === "openai" ? "OpenAI" : protocol;
}

/**
 * 读模型池：优先池接口，404/405 时降级到旧单条配置接口。
 * 两条路径归一成 `ModelEntry[]`，后面的渲染完全不用关心后端是哪种形态。
 */
async function loadModels(): Promise<ModelEntry[]> {
  try {
    const res = await apiFetch<{ models: ModelEntry[] }>("/model-configs");
    return (res.models ?? []).map((entry) => ({ ...entry, enabled: entry.enabled === true }));
  } catch (err) {
    if (err instanceof ApiError && (err.status === 404 || err.status === 405)) {
      try {
        const res = await apiFetch<{ config: ModelEntry }>("/model-config");
        return [{ ...res.config, id: 0, enabled: true }];
      } catch (inner) {
        throw inner;
      }
    }
    throw err;
  }
}

/** 写一套配置：优先池接口，404/405 时降级到旧的 PUT /model-config（upsert 语义）。 */
async function saveModel(form: ModelForm, editingId: number | null): Promise<void> {
  const payload = buildPayload(form);
  try {
    if (editingId != null && editingId > 0) {
      await apiFetch(`/model-configs/${editingId}`, {
        method: "PATCH",
        body: JSON.stringify(payload),
      });
    } else {
      await apiFetch("/model-configs", { method: "POST", body: JSON.stringify(payload) });
    }
  } catch (err) {
    if (err instanceof ApiError && (err.status === 404 || err.status === 405)) {
      await apiFetch("/model-config", { method: "PUT", body: JSON.stringify(payload) });
    } else {
      throw err;
    }
  }
}

/** 请求体：只给非空字段，`api_key` 留空表示「密钥不动」（后端轮换口径）。 */
function buildPayload(form: ModelForm): Record<string, unknown> {
  const payload: Record<string, unknown> = {
    protocol: form.protocol,
    base_url: form.base_url.trim(),
    model: form.model.trim(),
  };
  if (form.api_key.trim()) payload.api_key = form.api_key.trim();
  if (form.max_tokens.trim()) payload.max_tokens = Number(form.max_tokens);
  if (form.temperature.trim()) payload.temperature = Number(form.temperature);
  return payload;
}

async function enableModel(id: number): Promise<void> {
  try {
    await apiFetch(`/model-configs/${id}/enable`, { method: "POST" });
  } catch (err) {
    if (!(err instanceof ApiError && (err.status === 404 || err.status === 405))) throw err;
  }
}

async function deleteModel(id: number): Promise<void> {
  try {
    await apiFetch(`/model-configs/${id}`, { method: "DELETE" });
  } catch (err) {
    if (err instanceof ApiError && (err.status === 404 || err.status === 405)) {
      await apiFetch("/model-config", { method: "DELETE" });
    } else {
      throw err;
    }
  }
}

async function testModel(id: number): Promise<TestResult> {
  try {
    return await apiFetch<TestResult>("/model-configs/test", {
      method: "POST",
      body: JSON.stringify(id > 0 ? { model_id: id } : {}),
    });
  } catch (err) {
    if (err instanceof ApiError && (err.status === 404 || err.status === 405)) {
      return apiFetch<TestResult>("/model-config/test", { method: "POST" });
    }
    throw err;
  }
}

type ModalMode = { mode: "create" } | { mode: "edit"; model: ModelEntry };

function ModelModal({
  mode,
  onSubmit,
  onCancel,
}: {
  mode: Exclude<ModalMode, null>;
  onSubmit: (form: ModelForm) => Promise<void>;
  onCancel: () => void;
}) {
  const editing = mode.mode === "edit";
  const [form, setForm] = useState<ModelForm>(
    editing
      ? {
          protocol: mode.model.protocol || "anthropic",
          base_url: mode.model.base_url || "",
          model: mode.model.model || "",
          api_key: "",
          max_tokens: mode.model.max_tokens == null ? "" : String(mode.model.max_tokens),
          temperature: mode.model.temperature == null ? "" : String(mode.model.temperature),
        }
      : EMPTY_FORM,
  );
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !busy) onCancel();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [busy, onCancel]);

  function patch(field: keyof ModelForm, value: string) {
    setForm((prev) => ({ ...prev, [field]: value }));
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    setError(null);
    setBusy(true);
    try {
      await onSubmit(form);
    } catch (err) {
      setError(err instanceof Error ? err.message : "提交失败");
    } finally {
      setBusy(false);
    }
  }

  const title = editing ? `编辑模型 · ${mode.model.model}` : "添加模型";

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
              <span>协议</span>
              <select
                className="input filter-select"
                value={form.protocol}
                onChange={(event) => patch("protocol", event.target.value)}
              >
                <option value="anthropic">Anthropic Messages</option>
                <option value="openai">OpenAI Chat Completions</option>
              </select>
            </label>
            <label className="field" style={{ margin: 0 }}>
              <span>模型名</span>
              <input
                className="input"
                required
                maxLength={256}
                placeholder="claude-sonnet-4-5 / gpt-4o"
                value={form.model}
                onChange={(event) => patch("model", event.target.value)}
              />
            </label>
          </div>
          <label className="field">
            <span>网关地址（base_url）</span>
            <input
              className="input"
              required
              maxLength={2048}
              placeholder="https://api.anthropic.com"
              value={form.base_url}
              onChange={(event) => patch("base_url", event.target.value)}
            />
          </label>
          <label className="field">
            <span>{editing && mode.model.api_key_set ? "密钥（留空表示不轮换）" : "密钥（API Key）"}</span>
            <input
              className="input"
              type="password"
              required={!editing || !mode.model.api_key_set}
              placeholder="sk-…"
              value={form.api_key}
              onChange={(event) => patch("api_key", event.target.value)}
            />
          </label>
          <div className="grid" style={{ gridTemplateColumns: "1fr 1fr", gap: 12 }}>
            <label className="field" style={{ margin: 0 }}>
              <span>最大输出 token（可选）</span>
              <input
                className="input"
                type="number"
                min={1}
                max={200000}
                placeholder="8192"
                value={form.max_tokens}
                onChange={(event) => patch("max_tokens", event.target.value)}
              />
            </label>
            <label className="field" style={{ margin: 0 }}>
              <span>温度 0~2（可选）</span>
              <input
                className="input"
                type="number"
                min={0}
                max={2}
                step={0.1}
                placeholder="0.2"
                value={form.temperature}
                onChange={(event) => patch("temperature", event.target.value)}
              />
            </label>
          </div>

          <span className="section-note">
            密钥只在提交瞬间出现在内存里，成功或失败都不回显；后端以 age 密文落库，
            页面与日志里只有元数据与指纹。
          </span>

          {error ? (
            <div className="form-error" role="alert">
              <Icon name="alert" size={16} />
              <span>{error}</span>
            </div>
          ) : null}
        </form>

        <div className="modal-foot">
          <span className="section-note">只提交填写的字段；不填的保持原值。</span>
          <div className="page-actions">
            <button className="btn btn-ghost" disabled={busy} onClick={onCancel} type="button">
              取消
            </button>
            <button className="btn btn-primary" disabled={busy} type="submit">
              {busy ? <span className="spinner" aria-hidden="true" /> : null}
              {busy ? "提交中…" : editing ? "保存修改" : "添加模型"}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}

export function SettingsView() {
  const router = useRouter();
  const [models, setModels] = useState<ModelEntry[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<LoadError | null>(null);
  const [modal, setModal] = useState<ModalMode | null>(null);
  const [busy, setBusy] = useState(false);
  const [testing, setTesting] = useState<number | null>(null);
  const [testResult, setTestResult] = useState<TestResult | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      setModels(await loadModels());
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        router.replace("/login/");
        return;
      }
      setError({
        message: err instanceof Error ? err.message : "读取模型池失败",
        status: err instanceof ApiError ? err.status : 0,
      });
    } finally {
      setLoading(false);
    }
  }, [router]);

  useEffect(() => {
    void load();
  }, [load]);

  const enabledId = models.find((entry) => entry.enabled)?.id ?? null;

  async function handleSubmit(form: ModelForm) {
    setBusy(true);
    try {
      const editingId = modal?.mode === "edit" ? modal.model.id : null;
      await saveModel(form, editingId);
      setModal(null);
      await load();
    } finally {
      setBusy(false);
    }
  }

  async function handleEnable(id: number) {
    if (testing != null) return;
    setTesting(id);
    try {
      await enableModel(id);
      await load();
    } catch (err) {
      window.alert(err instanceof Error ? err.message : "启用失败");
    } finally {
      setTesting(null);
    }
  }

  async function handleDelete(entry: ModelEntry) {
    if (!window.confirm(`删除模型「${entry.model}」？`)) return;
    setBusy(true);
    try {
      await deleteModel(entry.id);
      setTestResult(null);
      await load();
    } catch (err) {
      window.alert(err instanceof Error ? err.message : "删除失败");
    } finally {
      setBusy(false);
    }
  }

  async function handleTest(id: number) {
    setTesting(id);
    setTestResult(null);
    try {
      setTestResult(await testModel(id));
    } catch (err) {
      setTestResult({
        ok: false,
        reason: err instanceof Error ? err.message : "连通性测试失败",
      });
    } finally {
      setTesting(null);
    }
  }

  return (
    <main className="page">
      <div className="page-head">
        <div>
          <h2 className="page-title">模型配置</h2>
          <p className="page-sub">
            全局模型池：可以配多套模型，同一时刻只有一条处于启用状态，谁启用用谁。
            两种产品线同一套口径，不按客户或租户划分。
          </p>
        </div>
        <div className="page-actions">
          <button className="btn btn-ghost" disabled={busy} onClick={() => void load()} type="button">
            <Icon name="refresh" size={15} />
            {loading ? "刷新中…" : "刷新"}
          </button>
          <button className="btn btn-primary" disabled={busy} onClick={() => setModal({ mode: "create" })} type="button">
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
          <button className="btn btn-ghost" type="button" onClick={() => void load()} disabled={loading}>
            重试
          </button>
        </div>
      ) : null}

      <section className="panel">
        <div className="panel-head">
          <div>
            <h3>模型池</h3>
            <p>协议 / 模型 / 网关 / 密钥指纹；启用一条，排查就用它。</p>
          </div>
          <span className="mini-tag">{loading ? "加载中" : `${models.length} 套`}</span>
        </div>

        {loading && models.length === 0 ? (
          <div className="empty" aria-busy="true">
            <span className="empty-icon">
              <Icon name="clock" size={22} />
            </span>
            <h4 className="empty-title">正在读取模型池…</h4>
          </div>
        ) : models.length === 0 ? (
          <div className="empty">
            <span className="empty-icon">
              <Icon name="bolt" size={22} />
            </span>
            <h4 className="empty-title">模型池还是空的</h4>
            <p className="empty-desc">
              点右上角「添加模型」，配好协议、网关与密钥。没有启用任何模型时排查引擎会降级到
              规则表，仍能跑，只是不生成 LLM 报告。
            </p>
          </div>
        ) : (
          <div className="table-wrap">
            <table className="data-table">
              <thead>
                <tr>
                  <th className="num" style={{ width: 72 }}>启用</th>
                  <th>模型</th>
                  <th>网关</th>
                  <th>密钥</th>
                  <th>更新时间</th>
                  <th style={{ textAlign: "right" }}>操作</th>
                </tr>
              </thead>
              <tbody>
                {models.map((entry) => {
                  const isOn = entry.id === enabledId;
                  return (
                    <tr key={entry.id || `legacy-${entry.model}`}>
                      <td className="num">
                        <input
                          aria-label={`启用 ${entry.model}`}
                          className="input"
                          style={{ width: 36, margin: 0, textAlign: "center" }}
                          type="radio"
                          name="enabled-model"
                          checked={isOn}
                          disabled={testing != null}
                          onChange={() => void handleEnable(entry.id)}
                        />
                      </td>
                      <td className="data-name">
                        <strong>{entry.model}</strong>
                        <span style={{ marginLeft: 8, opacity: 0.7 }}>
                          {protocolLabel(entry.protocol)}
                        </span>
                        {entry.max_tokens != null ? (
                          <span style={{ opacity: 0.7 }}> · max {entry.max_tokens}</span>
                        ) : null}
                        {entry.temperature != null ? (
                          <span style={{ opacity: 0.7 }}> · T{entry.temperature}</span>
                        ) : null}
                      </td>
                      <td className="data-host">{entry.base_url}</td>
                      <td>
                        {entry.api_key_set ? (
                          <span
                            className="badge badge-ok"
                            title={entry.api_key_fingerprint ?? "已配置密钥"}
                          >
                            <span className="dot" aria-hidden="true" />
                            {entry.api_key_fingerprint ?? "已配置"}
                          </span>
                        ) : (
                          <span className="badge badge-warn">
                            <span className="dot" aria-hidden="true" />
                            未配置密钥
                          </span>
                        )}
                      </td>
                      <td className="data-time">{formatLocal(entry.updated_at)}</td>
                      <td>
                        <div className="row-actions">
                          <button
                            className="btn btn-ghost btn-sm"
                            disabled={testing != null}
                            onClick={() => void handleTest(entry.id)}
                            type="button"
                          >
                            {testing === entry.id ? "测试中…" : "测试"}
                          </button>
                          <button
                            className="btn btn-ghost btn-sm"
                            onClick={() => setModal({ mode: "edit", model: entry })}
                            type="button"
                          >
                            编辑
                          </button>
                          <button
                            className="btn btn-danger btn-sm"
                            disabled={busy}
                            onClick={() => void handleDelete(entry)}
                            type="button"
                          >
                            删除
                          </button>
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}

        {testResult ? (
          <div className="section-note" style={{ marginTop: 12, display: "flex", gap: 8, alignItems: "center" }}>
            <Icon name={testResult.ok ? "check" : "alert"} size={16} />
            <span>
              {testResult.ok ? "连通" : "不通"}
              {testResult.latency_ms != null ? ` · ${testResult.latency_ms} ms` : ""}
              {testResult.reason ? ` · ${testResult.reason}` : ""}
              {testResult.sample ? ` · 回复：${testResult.sample}` : ""}
            </span>
          </div>
        ) : null}
      </section>

      {modal ? (
        <ModelModal
          mode={modal}
          onSubmit={(form) => handleSubmit(form)}
          onCancel={() => setModal(null)}
        />
      ) : null}
    </main>
  );
}
