"use client";

/**
 * 知识库页（看板卡 t_3459f3e5）：`/knowledge` 三层一体（业务 / 中间件 / 系统）——
 * 列表 / 检索 / 详情 / 录入·编辑 / 删除。
 *
 * 数据全走 `/opsapi`（H1 卡 t_48a27a99 的知识元数据接口）：
 *   - `GET  /knowledge/search`       列表与检索共用（q 为空即全量列表，命中带高亮）
 *   - `GET  /knowledge/{id}`         详情（正文 markdown + 元数据）
 *   - `POST /knowledge`              新建（title / layer / kind / tags / body）
 *   - `PATCH /knowledge/{id}`        编辑（整体替换，后端幂等）
 *   - `DELETE /knowledge/{id}`       删除（软删）
 *   - `POST /knowledge/import`       空状态「从检查模板导入」（H1 未就绪时 404/405 → CLI 提示）
 *
 * 前端**不做**业务判断：layer / kind 值域、chunk 数、命中高亮、错误文案（422 校验 /
 * 403 无权限）全部由后端下发，这里只上色和排版。member 账号进 `/knowledge` 是**只读**——
 * 不渲染新建 / 编辑 / 删除按钮，写接口由后端 require_admin 兜底（直接调会 403）。
 *
 * 正文 markdown **沿用现有渲染方式**（`<pre>` 等宽块，与排查报告 / 日志路径同一画法），
 * 不引 markdown 库；录入/编辑正文用等宽 textarea，支持粘贴 markdown。
 *
 * 视觉沿用上游 7442c5a 控制台：`.panel` + `.panel-head` + `.data-table` + `.badge` +
 * `.btn` + `.modal-overlay` / `.modal-card`，页面级差量样式见 `knowledge.module.css`。
 */

import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent, type ReactNode } from "react";
import { useRouter } from "next/navigation";

import {
  ApiError,
  authMe,
  createKnowledge,
  deleteKnowledge,
  getKnowledge,
  importKnowledgeFromChecks,
  searchKnowledge,
  updateKnowledge,
  type KnowledgeDetail,
  type KnowledgeInput,
  type KnowledgeItem,
  type KnowledgeKind,
  type KnowledgeLayer,
} from "@/lib/api";
import { Icon } from "@/components/Icon";
import { useToast } from "@/components/Toast";

import styles from "./knowledge.module.css";

/** 三层 tab（业务 / 中间件 / 系统）+ 全部。 */
const LAYER_TABS: Array<{ value: "all" | KnowledgeLayer; label: string }> = [
  { value: "all", label: "全部" },
  { value: "business", label: "业务" },
  { value: "middleware", label: "中间件" },
  { value: "system", label: "系统" },
];

/** kind → 徽标语义（色 / 文案）。后端下发值域，前端只上色。 */
const KIND_META: Record<KnowledgeKind, { label: string; cls: string }> = {
  playbook: { label: "SOP 手册", cls: "badge-accent" },
  case: { label: "故障案例", cls: "badge-warn" },
  check: { label: "检查项", cls: "badge-ok" },
};

/** layer → 中文标签。 */
const LAYER_META: Record<KnowledgeLayer, string> = {
  business: "业务层",
  middleware: "中间件层",
  system: "系统层",
};

const KIND_OPTIONS: Array<{ value: KnowledgeKind; label: string }> = [
  { value: "playbook", label: "SOP 手册（playbook）" },
  { value: "case", label: "故障案例（case）" },
  { value: "check", label: "检查项（check）" },
];

const LAYER_OPTIONS: Array<{ value: KnowledgeLayer; label: string }> = [
  { value: "business", label: "业务层" },
  { value: "middleware", label: "中间件层" },
  { value: "system", label: "系统层" },
];

type LoadError = { message: string; status: number };

/** 弹窗状态：null = 关闭；"create" = 新增；"edit" = 编辑（带列表行，正文从详情拉）。 */
type ModalState = null | { mode: "create" } | { mode: "edit"; item: KnowledgeItem };

/** 表单态：与 H1 元数据模型一一对应。 */
type FormState = {
  title: string;
  layer: KnowledgeLayer;
  kind: KnowledgeKind;
  tags: string[];
  body: string;
};

const EMPTY_FORM: FormState = {
  title: "",
  layer: "business",
  kind: "playbook",
  tags: [],
  body: "",
};

type FormErrors = Partial<Record<"title" | "body", string>>;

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

/** 在文本里把命中的关键字包成高亮 `<mark>`（纯展示，不做业务判断）。 */
function highlight(text: string | null | undefined, query: string): ReactNode {
  if (!text) return null;
  const q = query.trim().toLowerCase();
  if (!q) return text;
  const lower = text.toLowerCase();
  const parts: ReactNode[] = [];
  let i = 0;
  let idx = lower.indexOf(q);
  let key = 0;
  while (idx >= 0) {
    if (idx > i) parts.push(text.slice(i, idx));
    parts.push(
      <mark key={key++} className={styles.hl}>
        {text.slice(idx, idx + q.length)}
      </mark>,
    );
    i = idx + q.length;
    idx = lower.indexOf(q, i);
  }
  if (i < text.length) parts.push(text.slice(i));
  return parts.length ? parts : text;
}

/** kind 徽标（列表 / 详情共用）。 */
function KindBadge({ kind }: { kind: KnowledgeKind }) {
  const meta = KIND_META[kind] ?? { label: kind || "—", cls: "" };
  return <span className={`badge ${meta.cls}`}>{meta.label}</span>;
}

/** layer 徽标（列表 / 详情共用）。 */
function LayerBadge({ layer }: { layer: KnowledgeLayer }) {
  return <span className="badge">{LAYER_META[layer] ?? (layer || "—")}</span>;
}

/** tags 列表（只读展示，空则显示「—」）。 */
function TagList({ tags }: { tags: string[] }) {
  const list = tags ?? [];
  if (list.length === 0) return <span className="section-note">—</span>;
  return (
    <span className={styles.tagList}>
      {list.map((tag) => (
        <span className={styles.tagChip} key={tag}>
          {tag}
        </span>
      ))}
    </span>
  );
}

/**
 * 录入 / 编辑弹窗：字段与 H1 元数据模型一一对应（title / layer / kind / tags / body）。
 * 编辑时先拉详情填充正文（正文不在列表行里）；member 不会打开（按钮不渲染），
 * 直接调写接口由后端 403 兜底。
 */
function KnowledgeFormModal({
  mode,
  onSubmit,
  onCancel,
}: {
  mode: Exclude<ModalState, null>;
  onSubmit: (input: KnowledgeInput) => Promise<void>;
  onCancel: () => void;
}) {
  const toast = useToast();
  const editing = mode.mode === "edit";
  const editingId = editing ? mode.item.id : null;

  const [form, setForm] = useState<FormState>(EMPTY_FORM);
  const [tagInput, setTagInput] = useState("");
  const [loadingDetail, setLoadingDetail] = useState(editing);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [errors, setErrors] = useState<FormErrors>({});
  const titleRef = useRef<HTMLInputElement | null>(null);

  // 编辑：先拉详情，再把正文与元数据写进表单。
  useEffect(() => {
    if (!editing || editingId === null) return;
    let cancelled = false;
    setLoadingDetail(true);
    setDetailError(null);
    getKnowledge(editingId)
      .then((detail) => {
        if (cancelled) return;
        setForm({
          title: detail.title ?? "",
          layer: detail.layer ?? "business",
          kind: detail.kind ?? "playbook",
          tags: Array.isArray(detail.tags) ? [...detail.tags] : [],
          body: detail.body ?? "",
        });
      })
      .catch((err) => {
        if (!cancelled) setDetailError(err instanceof Error ? err.message : "读取知识详情失败");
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

  function patch<K extends keyof FormState>(field: K, value: FormState[K]) {
    setForm((prev) => ({ ...prev, [field]: value }));
    if (field === "title" || field === "body") {
      const errorField = field as "title" | "body";
      setErrors((prev) => {
        if (!prev[errorField]) return prev;
        const next = { ...prev };
        delete next[errorField];
        return next;
      });
    }
  }

  function addTag(value: string) {
    const v = value.trim();
    if (!v) return;
    if (!form.tags.includes(v)) patch("tags", [...form.tags, v]);
    setTagInput("");
  }

  function removeTag(tag: string) {
    patch("tags", form.tags.filter((t) => t !== tag));
  }

  function handleTagKeyDown(event: React.KeyboardEvent<HTMLInputElement>) {
    if (event.key === "Enter" || event.key === ",") {
      event.preventDefault();
      addTag(tagInput);
    } else if (event.key === "Backspace" && !tagInput && form.tags.length > 0) {
      removeTag(form.tags[form.tags.length - 1]);
    }
  }

  function validate(): FormErrors {
    const errors: FormErrors = {};
    if (form.title.trim() === "") errors.title = "请填写标题";
    if (form.body.trim() === "") errors.body = "请填写正文";
    return errors;
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy || loadingDetail) return;
    const nextErrors = validate();
    setErrors(nextErrors);
    if (Object.keys(nextErrors).length > 0) {
      titleRef.current?.focus();
      return;
    }
    setBusy(true);
    try {
      const input: KnowledgeInput = {
        title: form.title.trim(),
        layer: form.layer,
        kind: form.kind,
        tags: form.tags,
        body: form.body,
      };
      await onSubmit(input);
    } catch (err) {
      // 错误统一走右上角 toast（卡 t_0b1d548f），显示后端 detail 原文，不做 `[object Object]`。
      toast.error(err instanceof Error ? err.message : "提交失败");
    } finally {
      setBusy(false);
    }
  }

  const title = editing ? `编辑知识 · ${mode.item.title}` : "新建知识条目";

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
            <h4 className="empty-title">正在读取知识详情…</h4>
          </div>
        ) : detailError ? (
          <div className="error-banner" role="alert">
            <div>
              <strong>读取知识详情失败</strong>
              <p className="alert-detail">{detailError}</p>
            </div>
          </div>
        ) : (
          <>
            <form
              id="knowledge-form"
              className="modal-body"
              noValidate
              onSubmit={(event) => void handleSubmit(event)}
            >
              <div className="grid" style={{ gridTemplateColumns: "1fr 1fr", gap: 12 }}>
                <label className="field" style={{ margin: 0 }}>
                  <span>标题</span>
                  <input
                    aria-invalid={errors.title ? true : undefined}
                    className="input"
                    maxLength={200}
                    placeholder="磁盘 inode 打满排查"
                    ref={titleRef}
                    value={form.title}
                    onChange={(event) => patch("title", event.target.value)}
                  />
                  {errors.title ? (
                    <span className="field-error" role="alert">{errors.title}</span>
                  ) : null}
                </label>
                <label className="field" style={{ margin: 0 }}>
                  <span>层级（layer）</span>
                  <select
                    className="input filter-select"
                    value={form.layer}
                    onChange={(event) => patch("layer", event.target.value as KnowledgeLayer)}
                  >
                    {LAYER_OPTIONS.map((opt) => (
                      <option key={opt.value} value={opt.value}>{opt.label}</option>
                    ))}
                  </select>
                </label>
              </div>
              <div className="grid" style={{ gridTemplateColumns: "1fr 1fr", gap: 12 }}>
                <label className="field" style={{ margin: 0 }}>
                  <span>类型（kind）</span>
                  <select
                    className="input filter-select"
                    value={form.kind}
                    onChange={(event) => patch("kind", event.target.value as KnowledgeKind)}
                  >
                    {KIND_OPTIONS.map((opt) => (
                      <option key={opt.value} value={opt.value}>{opt.label}</option>
                    ))}
                  </select>
                </label>
                <label className="field" style={{ margin: 0 }}>
                  <span>标签（tags，多值）</span>
                  <div className={styles.tagInputWrap}>
                    {form.tags.map((tag) => (
                      <span className={styles.tagChip} key={tag}>
                        {tag}
                        <button
                          aria-label={`移除标签 ${tag}`}
                          className={styles.tagRemove}
                          onClick={() => removeTag(tag)}
                          type="button"
                        >
                          ×
                        </button>
                      </span>
                    ))}
                    <input
                      aria-label="添加标签"
                      className={styles.tagInputField}
                      placeholder={form.tags.length ? "" : "输入后回车/逗号添加"}
                      value={tagInput}
                      onBlur={() => addTag(tagInput)}
                      onChange={(event) => setTagInput(event.target.value)}
                      onKeyDown={handleTagKeyDown}
                    />
                  </div>
                </label>
              </div>
              <label className="field" style={{ margin: 0 }}>
                <span>正文（markdown，可直接粘贴）</span>
                <textarea
                  aria-invalid={errors.body ? true : undefined}
                  className={styles.bodyTextarea}
                  placeholder={"# 标题\n\n## 现象\n粘贴或书写 markdown 正文…"}
                  value={form.body}
                  onChange={(event) => patch("body", event.target.value)}
                />
                {errors.body ? (
                  <span className="field-error" role="alert">{errors.body}</span>
                ) : null}
              </label>
            </form>

            <div className="modal-foot">
              <span className="section-note">
                tags 支持多值；正文按 markdown 原文保存，详情用现有渲染方式展示。
              </span>
              <div className="page-actions">
                <button className="ghost-button" disabled={busy} onClick={onCancel} type="button">
                  取消
                </button>
                <button className="primary-button" disabled={busy} type="submit" form="knowledge-form">
                  {busy ? <span className="spinner" aria-hidden="true" /> : null}
                  {busy ? "提交中…" : editing ? "保存修改" : "新建条目"}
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
 * 详情抽屉：正文（markdown 现有渲染方式）+ 元数据（层级 / 类型 / tags / chunk 数 /
 * 创建与更新时间）。admin 才显示编辑 / 删除入口。
 */
function DetailDrawer({
  detail,
  isAdmin,
  onClose,
  onEdit,
  onDelete,
}: {
  detail: KnowledgeDetail;
  isAdmin: boolean;
  onClose: () => void;
  onEdit: (item: KnowledgeItem) => void;
  onDelete: (item: KnowledgeItem) => void;
}) {
  const row: KnowledgeItem = {
    id: detail.id,
    title: detail.title,
    kind: detail.kind,
    layer: detail.layer,
    tags: detail.tags ?? [],
    chunk_count: detail.chunk_count,
    updated_at: detail.updated_at,
  };

  return (
    <div>
      <div className={styles.drawerBackdrop} onClick={onClose} aria-hidden="true" />
      <aside className={styles.drawer} role="dialog" aria-modal="true" aria-label={`${detail.title} 详情`}>
        <div className={styles.drawerHead}>
          <div>
            <h3 className={styles.drawerTitle}>{detail.title}</h3>
            <p className={styles.drawerSub}>
              <LayerBadge layer={detail.layer} /> <KindBadge kind={detail.kind} />
            </p>
          </div>
          <button aria-label="关闭" className="icon-button" onClick={onClose} type="button">
            <Icon name="close" size={18} />
          </button>
        </div>

        <div className={styles.drawerBody}>
          <div className={styles.detailRow}>
            <span className={styles.detailLabel}>正文（markdown）</span>
            <pre className={styles.bodyBlock}>{detail.body || "（空正文）"}</pre>
          </div>

          <div className={styles.detailRow}>
            <span className={styles.detailLabel}>标签</span>
            <TagList tags={detail.tags ?? []} />
          </div>

          <div className={styles.detailRow}>
            <span className={styles.detailLabel}>分块数</span>
            <span className={styles.detailValue}>{detail.chunk_count ?? 0} 个 chunk</span>
          </div>

          <div className={styles.detailRow}>
            <span className={styles.detailLabel}>创建时间</span>
            <span className={styles.detailValue}>{formatLocal(detail.created_at)}</span>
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

export function KnowledgeView() {
  const router = useRouter();
  const toast = useToast();

  const [allItems, setAllItems] = useState<KnowledgeItem[]>([]);
  const [searchItems, setSearchItems] = useState<KnowledgeItem[] | null>(null);
  const [loading, setLoading] = useState(true);
  const [searching, setSearching] = useState(false);
  const [error, setError] = useState<LoadError | null>(null);
  const [modal, setModal] = useState<ModalState>(null);
  const [detail, setDetail] = useState<KnowledgeDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState<LoadError | null>(null);
  const [busy, setBusy] = useState(false);
  const [isAdmin, setIsAdmin] = useState(false);
  const [layerFilter, setLayerFilter] = useState<"all" | KnowledgeLayer>("all");
  const [tagFilter, setTagFilter] = useState("all");
  const [searchInput, setSearchInput] = useState("");
  const [appliedQuery, setAppliedQuery] = useState("");
  const [importHint, setImportHint] = useState<string | null>(null);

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
      const res = await searchKnowledge({});
      setAllItems(res.items ?? []);
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        router.replace("/login/");
        return;
      }
      setError({
        message: err instanceof Error ? err.message : "读取知识列表失败",
        status: err instanceof ApiError ? err.status : 0,
      });
    } finally {
      setLoading(false);
    }
  }, [router]);

  useEffect(() => {
    void load();
  }, [load]);

  /** 关键词搜索：走 `GET /knowledge/search`（命中高亮由后端下发，前端再包一层高亮渲染）。 */
  const handleSearch = useCallback(
    async (event: FormEvent<HTMLFormElement>) => {
      event.preventDefault();
      const q = searchInput.trim();
      setAppliedQuery(q);
      setImportHint(null);
      if (!q) {
        setSearchItems(null);
        setSearching(false);
        return;
      }
      setSearching(true);
      try {
        const res = await searchKnowledge({ q });
        setSearchItems(res.items ?? []);
      } catch (err) {
        if (err instanceof ApiError && err.status === 401) {
          router.replace("/login/");
          return;
        }
        toast.error(err instanceof Error ? err.message : "搜索失败");
        setSearchItems([]);
      } finally {
        setSearching(false);
      }
    },
    [router, searchInput, toast],
  );

  /** 打开详情抽屉：列表行没有正文，单独拉一次。 */
  const openDetail = useCallback(
    async (row: KnowledgeItem) => {
      setDetailLoading(true);
      setDetailError(null);
      setDetail(null);
      try {
        const detailData = await getKnowledge(row.id);
        setDetail(detailData);
      } catch (err) {
        if (err instanceof ApiError && err.status === 401) {
          router.replace("/login/");
          return;
        }
        setDetailError({
          message: err instanceof Error ? err.message : "读取知识详情失败",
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

  /** 显示的列表：搜索激活时用后端命中结果，否则用全量列表；tab / tag 在展示层过滤。 */
  const filteredRows = useMemo(() => {
    const source = appliedQuery ? (searchItems ?? []) : allItems;
    return source.filter((item) => {
      if (layerFilter !== "all" && item.layer !== layerFilter) return false;
      if (tagFilter !== "all" && !(item.tags ?? []).includes(tagFilter)) return false;
      return true;
    });
  }, [allItems, searchItems, appliedQuery, layerFilter, tagFilter]);

  const tagOptions = useMemo(() => {
    const set = new Set<string>();
    for (const item of allItems) {
      for (const tag of item.tags ?? []) {
        if (tag) set.add(tag);
      }
    }
    return [...set].sort();
  }, [allItems]);

  async function handleSubmit(input: KnowledgeInput) {
    setBusy(true);
    try {
      if (modal?.mode === "edit") {
        await updateKnowledge(modal.item.id, input);
        toast.success(`已保存知识「${input.title}」`);
      } else {
        await createKnowledge(input);
        toast.success(`已新建知识「${input.title}」`);
      }
      setModal(null);
      closeDetail();
      await load();
    } finally {
      setBusy(false);
    }
  }

  async function handleDelete(row: KnowledgeItem) {
    if (!window.confirm(`删除知识「${row.title}」？软删后列表移除。`)) return;
    setBusy(true);
    try {
      await deleteKnowledge(row.id);
      toast.success(`已删除知识「${row.title}」`);
      closeDetail();
      await load();
    } catch (err) {
      // 409 / 422 / 403：显示后端 detail 原文（toast.error），不做 [object Object]。
      toast.error(err instanceof Error ? err.message : "删除失败");
    } finally {
      setBusy(false);
    }
  }

  /** 空状态「从检查模板导入」：调 H1 import 接口；未就绪（404/405）降级为 CLI 命令提示。 */
  async function handleImportChecks() {
    setBusy(true);
    try {
      const res = await importKnowledgeFromChecks();
      toast.success(`已从检查模板导入 ${res?.imported ?? 0} 条知识`);
      await load();
    } catch (err) {
      if (err instanceof ApiError && (err.status === 404 || err.status === 405)) {
        setImportHint("ops-agent kb-ingest <检查模板目录>");
      } else {
        toast.error(err instanceof Error ? err.message : "导入失败");
      }
    } finally {
      setBusy(false);
    }
  }

  function renderRowActions(row: KnowledgeItem) {
    return (
      <div className="row-actions">
        <button className="ghost-button compact" onClick={() => void openDetail(row)} type="button">
          详情
        </button>
        {isAdmin ? (
          <>
            <button
              className="ghost-button compact"
              onClick={() => setModal({ mode: "edit", item: row })}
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

  function renderRowMeta(row: KnowledgeItem) {
    return (
      <span style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
        <LayerBadge layer={row.layer} />
        <KindBadge kind={row.kind} />
        <span className="mini-tag" title="chunk 数">{row.chunk_count ?? 0} chunk</span>
        <span className="data-time">{formatLocal(row.updated_at)}</span>
      </span>
    );
  }

  /** 移动端卡片（窄屏）：标题 + 徽标 + tags + 时间 + 操作。 */
  function renderCard(row: KnowledgeItem) {
    return (
      <div className="card" key={row.id}>
        <div className="panel-head" style={{ marginBottom: 8 }}>
          <div style={{ minWidth: 0 }}>
            <h3 style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
              {highlight(row.title, appliedQuery)}
            </h3>
          </div>
          <KindBadge kind={row.kind} />
        </div>
        <div style={{ display: "flex", gap: 6, alignItems: "center", flexWrap: "wrap" }}>
          <LayerBadge layer={row.layer} />
          <TagList tags={row.tags ?? []} />
        </div>
        <div style={{ display: "flex", gap: 8, flexWrap: "wrap", alignItems: "center", marginTop: 8 }}>
          <span className="mini-tag">{row.chunk_count ?? 0} chunk</span>
          <span className="data-time">{formatLocal(row.updated_at)}</span>
        </div>
        {appliedQuery && row.snippet ? (
          <p className={styles.snippet}>{highlight(row.snippet, appliedQuery)}</p>
        ) : null}
        <div className="panel-foot" style={{ justifyContent: "flex-end" }}>
          {renderRowActions(row)}
        </div>
      </div>
    );
  }

  const showImportEmpty = allItems.length === 0 && !appliedQuery;

  return (
    <main className="page">
      <div className="page-head">
        <div>
          <h2 className="page-title">知识库</h2>
          <p className="page-sub">
            SOP / 故障案例 / 检查项——三层一体（业务 / 中间件 / 系统）。数据来自{" "}
            <code>GET /opsapi/knowledge/search</code>、<code>GET /opsapi/knowledge/{"{id}"}</code>。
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
              新建条目
            </button>
          ) : null}
        </div>
      </div>

      {!isAdmin ? (
        <div className="notice">
          <Icon name="info" size={15} />
          <span>当前是只读视图：只有管理员能新建 / 编辑 / 删除知识条目。</span>
        </div>
      ) : null}

      {error ? (
        <div className="error-banner" role="alert">
          <div>
            <strong>读取知识列表失败{error.status > 0 ? `（HTTP ${error.status}）` : ""}</strong>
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
            <h3>知识条目</h3>
            <p>三层 tab + tag 过滤 + 关键词搜索（命中高亮）。</p>
          </div>
          <div className="page-actions">
            <form onSubmit={(event) => void handleSearch(event)} style={{ display: "flex", gap: 6 }}>
              <input
                aria-label="按关键词搜索"
                className="input filter-input"
                placeholder="搜索标题 / 正文…"
                style={{ minHeight: 34, width: 180 }}
                value={searchInput}
                onChange={(event) => setSearchInput(event.target.value)}
              />
              <button className="ghost-button compact" disabled={searching} type="submit">
                {searching ? <span className="spinner" aria-hidden="true" /> : null}
                {searching ? "搜索中…" : "搜索"}
              </button>
            </form>
            <label className="field" style={{ margin: 0, minWidth: 120 }}>
              <span>标签</span>
              <select
                className="input filter-select"
                value={tagFilter}
                onChange={(event) => setTagFilter(event.target.value)}
              >
                <option value="all">全部标签</option>
                {tagOptions.map((tag) => (
                  <option key={tag} value={tag}>{tag}</option>
                ))}
              </select>
            </label>
            <span className="mini-tag">
              {searching ? "搜索中" : loading ? "加载中" : `${filteredRows.length} 条`}
            </span>
          </div>
        </div>

        <div className={styles.layerTabs} role="tablist" aria-label="层级过滤">
          {LAYER_TABS.map((tab) => (
            <button
              key={tab.value}
              aria-selected={layerFilter === tab.value}
              className={`${styles.layerTab} ${layerFilter === tab.value ? styles.layerTabActive : ""}`}
              onClick={() => setLayerFilter(tab.value)}
              role="tab"
              type="button"
            >
              {tab.label}
            </button>
          ))}
        </div>

        {loading && allItems.length === 0 ? (
          <div className="empty" aria-busy="true">
            <span className="empty-icon">
              <Icon name="clock" size={22} />
            </span>
            <h4 className="empty-title">正在读取知识列表…</h4>
          </div>
        ) : showImportEmpty ? (
          <div className="empty">
            <span className="empty-icon">
              <Icon name="library" size={22} />
            </span>
            <h4 className="empty-title">还没有知识条目</h4>
            <p className="empty-desc">
              {isAdmin
                ? "点右上角「新建条目」录入，或从检查模板导入。"
                : "管理员还没有录入知识条目；录完后你就能在排查里按知识下钻。"}
            </p>
            {isAdmin ? (
              <div className="page-actions" style={{ justifyContent: "center", marginTop: 10 }}>
                <button className="primary-button" disabled={busy} onClick={() => void handleImportChecks()} type="button">
                  <Icon name="plus" size={15} />
                  从检查模板导入
                </button>
              </div>
            ) : null}
            {importHint ? (
              <p className={styles.snippet} style={{ marginTop: 10 }}>
                import 接口未就绪，可先用 CLI：<code className={styles.mono}>{importHint}</code>
              </p>
            ) : null}
          </div>
        ) : filteredRows.length === 0 ? (
          <div className="empty">
            <span className="empty-icon">
              <Icon name="library" size={22} />
            </span>
            <h4 className="empty-title">没有匹配的知识条目</h4>
            <p className="empty-desc">换一个层级 / 标签 / 关键词再试。</p>
          </div>
        ) : (
          <>
            {/* 宽屏表格 */}
            <div className={styles.desktopTable}>
              <div className="table-wrap">
                <table className="data-table">
                  <thead>
                    <tr>
                      <th>标题</th>
                      <th>层级</th>
                      <th>类型</th>
                      <th>标签</th>
                      <th>chunk</th>
                      <th>更新时间</th>
                      <th style={{ textAlign: "right" }}>操作</th>
                    </tr>
                  </thead>
                  <tbody>
                    {filteredRows.map((row) => (
                      <tr key={row.id}>
                        <td>
                          <div className="data-name">{highlight(row.title, appliedQuery)}</div>
                          {appliedQuery && row.snippet ? (
                            <p className={styles.snippet}>{highlight(row.snippet, appliedQuery)}</p>
                          ) : null}
                        </td>
                        <td><LayerBadge layer={row.layer} /></td>
                        <td><KindBadge kind={row.kind} /></td>
                        <td><TagList tags={row.tags ?? []} /></td>
                        <td className="data-time">{row.chunk_count ?? 0}</td>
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
                <h4 className="empty-title">正在读取知识详情…</h4>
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
                  <strong>读取知识详情失败{detailError.status > 0 ? `（HTTP ${detailError.status}）` : ""}</strong>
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
          onEdit={(item) => setModal({ mode: "edit", item })}
          onDelete={(item) => void handleDelete(item)}
        />
      ) : null}

      {/* 录入 / 编辑弹窗 */}
      {modal ? (
        <KnowledgeFormModal
          mode={modal}
          onSubmit={(input) => handleSubmit(input)}
          onCancel={() => setModal(null)}
        />
      ) : null}
    </main>
  );
}

// page.tsx 用默认导入（不在本卡文件域，不改），这里补一个默认导出。
export default KnowledgeView;
