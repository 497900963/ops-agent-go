/**
 * /opsapi 调用封装：页面与接口同源，cookie 自动带（session 认证）。
 * 未登录时后端返回 401，调用方据此跳 /login/。
 */

export class ApiError extends Error {
  status: number;
  /** 原始 `detail`（FastAPI 的 detail 可能是字符串 / 数组 / 对象），保留供调试与单测断言。 */
  readonly detail: unknown;
  /**
   * 完整响应体（解析后的 JSON，或 null）。预检失败（422）时后端在顶层再给一份
   * `failed: [{server_id, name, reason}]`（不在 detail 里），诊断页要逐条渲染「服务器名 —
   * 原因」，得从这份 body 取。
   */
  readonly body: unknown;

  constructor(status: number, message: string, detail: unknown = null, body: unknown = null) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
    this.body = body;
  }
}

/**
 * 把 FastAPI / 后端的 `detail` 统一提取成给用户看的单行文案。
 *
 * 后端 `detail` 有三种形状：
 * - 字符串：`HTTPException`（如「服务器不存在：id=…」），直接用；
 * - 数组：FastAPI 422 校验错误 `[{type, loc, msg, input}, ...]`，逐条取 `msg` 并带字段名；
 * - 对象：部分包装，按 `message` → `detail` → `msg` 取第一个非空字符串。
 *
 * 提取不到（缺失 / 非 JSON / 空串）一律走兜底 `请求失败（HTTP <status>）`。
 * 这是仓库里**唯一**把 `detail` 转成 `Error.message` 的入口——别处不得再直接字符串化 detail。
 */
export function detailToMessage(detail: unknown, status: number): string {
  // detail 为字符串：去首尾空白后直接用，空串视为无文案走兜底。
  if (typeof detail === "string") {
    const msg = detail.trim();
    if (msg) return collapseWhitespace(msg);
    return fallback(status);
  }

  // detail 为数组（FastAPI 422）：逐条取 msg，带字段名前缀，多条用「；」拼接、过滤空项并去重。
  if (Array.isArray(detail)) {
    const parts: string[] = [];
    const seen = new Set<string>();
    for (const item of detail) {
      const msg = readStr(item, "msg");
      if (!msg) continue;
      const field = lastStringSegment(readArr(item, "loc"));
      const line = field ? `${field}: ${msg}` : msg;
      const collapsed = collapseWhitespace(line);
      if (collapsed && !seen.has(collapsed)) {
        seen.add(collapsed);
        parts.push(collapsed);
      }
    }
    if (parts.length) return parts.join("；");
    return fallback(status);
  }

  // detail 为对象：按 message → detail → msg 取第一个非空字符串字段。
  if (detail && typeof detail === "object") {
    for (const key of ["message", "detail", "msg"] as const) {
      const msg = readStr(detail, key);
      if (msg) return collapseWhitespace(msg);
    }
    return fallback(status);
  }

  return fallback(status);
}

function fallback(status: number): string {
  return `请求失败（HTTP ${status}）`;
}

/** 取对象上某个字段，是字符串则去空白返回，否则返回空串。 */
function readStr(obj: unknown, key: string): string {
  if (obj && typeof obj === "object" && key in (obj as Record<string, unknown>)) {
    const v = (obj as Record<string, unknown>)[key];
    if (typeof v === "string") return v.trim();
  }
  return "";
}

/** 取对象上某个数组字段；非数组返回空数组。 */
function readArr(obj: unknown, key: string): unknown[] {
  if (obj && typeof obj === "object" && key in (obj as Record<string, unknown>)) {
    const v = (obj as Record<string, unknown>)[key];
    if (Array.isArray(v)) return v;
  }
  return [];
}

/** `loc` 里最后一个字符串段作为字段名（如 `["body","tenant_id"]` → `tenant_id`）。 */
function lastStringSegment(arr: unknown[]): string {
  for (let i = arr.length - 1; i >= 0; i--) {
    const seg = arr[i];
    if (typeof seg === "string" && seg.trim()) return seg.trim();
  }
  return "";
}

/** 换行 / 连续空白压成单个空格，避免撑破错误条（只处理文本，不改样式）。 */
function collapseWhitespace(s: string): string {
  return s.replace(/\s+/g, " ").trim();
}

/**
 * 会话用户。``role`` 是「管理入口显示不显示」的唯一依据（后端 `/opsapi/auth/me` 下发，
 * 前端不自己判断权限等级，避免页面与后端漂移）。
 */
export type SessionUser = {
  id: number;
  username: string;
  tenant_id: number | null;
  role: "admin" | "member";
};

/**
 * 产品线开关（后端 `OPS_AGENT_MODE`，看板卡 t_c57b1a0a）：
 * - `single` 单机版：运维装在自己电脑上，有登录（内置账号）、无用户/角色、模型全局一份；
 *   后端不注册 `/opsapi/users*` / `/opsapi/roles*`，导航里也不显示「用户」。
 * - `server` 服务器版：租户内网部署一套，多用户 + 角色 + 授权 + 每租户模型。
 *
 * 页面是 static export，构建期不知道部署的是哪条线，mode 只能运行时从
 * `/opsapi/auth/me` 拿（静态导出的 HTML 里写不进运行期配置）。
 */
export type OpsMode = "single" | "server";

/**
 * `/auth/me` 还没回来的那一瞬用这个兜底。取 server：先按「功能最全」渲染，
 * 拿到 single 再收缩，比「先什么都没有、后弹出条目」稳。
 */
export const DEFAULT_MODE: OpsMode = "server";

/** `/opsapi/auth/me` 的响应：多出来的 `mode` 是导航过滤与文案的唯一数据源。 */
export type AuthMe = {
  mode: OpsMode;
  user: SessionUser;
};

/** 只认 single，其余一律按 server 处理（旧后端不下发 mode 时不炸）。 */
function asMode(value: unknown): OpsMode {
  return value === "single" ? "single" : "server";
}

export async function apiFetch<T>(path: string, init: RequestInit = {}): Promise<T> {
  const res = await fetch(`/opsapi${path}`, {
    credentials: "same-origin",
    headers: { "Content-Type": "application/json", ...(init.headers ?? {}) },
    ...init,
  });

  if (res.status === 204) return undefined as T;

  const text = await res.text();
  const data = text ? safeJson(text) : null;

  if (!res.ok) {
    const detail =
      data && typeof data === "object" && "detail" in data
        ? (data as { detail: unknown }).detail
        : null;
    // 卡 t_32b83a4d：任何接口返回 409 + code=setup_required → 全局拦截跳 /setup。
    // 只在这里做一次（apiFetch 是页面唯一出口），页面不各自写重定向。
    if (res.status === 409 && hasSetupRequiredCode(detail)) {
      redirectToSetup();
    }
    throw new ApiError(res.status, detailToMessage(detail, res.status), detail ?? null, data);
  }
  return data as T;
}

/** 409 的 `detail`（或包着它的对象）里是否带 `code === "setup_required"`。 */
function hasSetupRequiredCode(detail: unknown): boolean {
  if (!detail || typeof detail !== "object") return false;
  const d = detail as Record<string, unknown>;
  if (d.code === "setup_required") return true;
  // 后端可能把 code 放在 detail 对象里（FastAPI HTTPException 的 detail 是对象）：
  // 取嵌套 detail 再查一次。
  if (d.detail && typeof d.detail === "object") {
    return (d.detail as Record<string, unknown>).code === "setup_required";
  }
  return false;
}

/**
 * 跳到 /setup：整页导航（静态导出下没有 SPA 路由，window.location 最稳）。
 * 已经在 /setup 或 /login 上就不再跳，避免死循环（setup 状态接口本身不会 409）。
 */
function redirectToSetup(): void {
  if (typeof window === "undefined") return;
  const path = window.location.pathname;
  if (path.startsWith("/setup") || path.startsWith("/login")) return;
  window.location.assign("/setup/");
}

function safeJson(text: string): unknown {
  try {
    return JSON.parse(text);
  } catch {
    return null;
  }
}

/** 当前登录用户；未登录返回 null（不抛异常，方便页面做重定向）。 */
export async function currentUser(): Promise<SessionUser | null> {
  const me = await authMe();
  return me?.user ?? null;
}

/**
 * 当前会话（用户 + 产品线）。未登录返回 null（不抛异常，方便页面做重定向）。
 * 导航过滤与「租户 / 租户」文案都从这里拿 mode——后端是唯一权威。
 */
export async function authMe(): Promise<AuthMe | null> {
  try {
    const data = await apiFetch<AuthMe>("/auth/me");
    return { mode: asMode(data.mode), user: data.user };
  } catch (err) {
    if (err instanceof ApiError && err.status === 401) return null;
    throw err;
  }
}

// ------------------------------------------------------------------ 租户上下文
//
// 看板卡 t_586205e6：单机版把「租户」当「租户」用（分组、按租户看机器），运维需要在
// 一套系统里切着看不同租户的服务器。会话的租户上下文由**后端**持有——业务接口
// （/servers /tasks /overview）一律不接受前端传 tenant_id（请求体 extra="forbid"，
// 传了 422）；前端唯一的「切租户」动作是调下面的会话接口，让服务端换作用域。

/** `GET /opsapi/tenants` 的一行。`single` 下页面把它当「租户」展示。 */
export type Customer = {
  id: number;
  name: string;
  created_at: string;
  servers: number;
  users: number;
  /** 该租户最近一次排查的时间（`single` 下由后端附在租户行上；没排查过是 null）。 */
  last_diagnose_at: string | null;
};

export type CustomerListResponse = { customers?: Customer[]; tenants: Customer[]; count: number };

/** 租户列表：两种 mode 都是 `GET /tenants`，只读，不写任何业务判断。 */
export async function listCustomers(): Promise<Customer[]> {
  const res = await apiFetch<CustomerListResponse>("/tenants");
  return res.tenants;
}

const ACTIVE_TENANT_KEY = "ops_agent.active_tenant";

type CustomerListener = (customerId: number | null) => void;
const listeners = new Set<CustomerListener>();

/**
 * 读「当前租户」：来自本地存储（刷新后还在），不在 URL、不在 cookie 里——
 * 会话的租户上下文是服务端状态，本地这份只是 UI 记忆的镜像。
 */
export function activeCustomerId(): number | null {
  if (typeof window === "undefined") return null;
  const raw = window.localStorage.getItem(ACTIVE_TENANT_KEY);
  if (raw == null || raw === "all") return null;
  const parsed = Number(raw);
  return Number.isInteger(parsed) && parsed > 0 ? parsed : null;
}

/** 订阅「当前租户」变化（跨页面的切换器共用这一个状态源）。 */
export function onActiveCustomerChange(listener: CustomerListener): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

function emit(customerId: number | null) {
  for (const listener of listeners) listener(customerId);
}

/**
 * 切换当前租户：`null` = 全部租户（默认）。
 *
 * 两步走，顺序有讲究——先落本地再调后端：
 * 1. 写本地存储并广播，UI 立刻跟着变（不卡在接口往返上）；
 * 2. best-effort 通知后端换会话作用域（`POST /session/tenant`）。后端这套路由属于
 *    同一张卡的另一张工单，未上线时返回 404/405——**不抛错、不回滚 UI**：单机版的
 *    管理账号本来就按会话租户看数据，切租户前先看全量、再看单个，比静默失败好。
 */
export async function setActiveCustomerId(customerId: number | null): Promise<void> {
  const target = customerId == null || customerId <= 0 ? null : customerId;
  if (typeof window !== "undefined") {
    if (target == null) window.localStorage.removeItem(ACTIVE_TENANT_KEY);
    else window.localStorage.setItem(ACTIVE_TENANT_KEY, String(target));
  }
  emit(target);

  try {
    await apiFetch("/session/tenant", {
      method: "POST",
      body: JSON.stringify(target == null ? { tenant_id: null } : { tenant_id: target }),
    });
  } catch {
    // 后端会话切换路由未上线（404/405）或会话过期：UI 保持本地选择，不打断操作。
    // 会话过期（401）由外壳的 authMe() 统一跳登录页，这里不重复处理。
  }
}

// ------------------------------------------------------------------ 角色 → 服务器授权
//
// 看板卡 t_2dec723c：服务器版按「角色 → 机器」授权，不按人。admin 隐含全部机器
// （库里根本没有 role='admin' 的授权行——加机器不用补授权），所以只有
// `configurable: true` 的角色才在页面上给勾选框；对这些角色调配置接口是 403。
//
// 这组路由只有 server 版注册（`SERVER_ONLY_ROUTERS`）：single 版访问是 404，
// 所以调用点必须先确认 mode === "server"，而不是靠 404 兜底。

/** `GET /opsapi/roles` 的一行。本版本只有 admin / member 两个内置角色。 */
export type RoleInfo = {
  name: "admin" | "member";
  /** 这个角色的授权能不能在页面上配：admin 隐含全部服务器，永远是 false。 */
  configurable: boolean;
};

/** `GET|PUT /opsapi/roles/{role}/servers` 的响应：只回机器 id，不回机器详情。 */
export type RoleServersResponse = {
  role: string;
  server_ids: number[];
  count: number;
};

/**
 * 角色列表。成员也能读——返回体只有角色名和 configurable 标记，不含账号信息、
 * 不含机器信息，不是权限结构的探测面。
 */
export async function listRoles(): Promise<RoleInfo[]> {
  const res = await apiFetch<{ roles: RoleInfo[] }>("/roles");
  return res.roles;
}

/** 某角色在**当前会话租户内**被授权的机器 id（升序）。只回 id，渲染勾选框要配 /servers。 */
export async function getRoleServers(role: string): Promise<RoleServersResponse> {
  return apiFetch<RoleServersResponse>(`/roles/${encodeURIComponent(role)}/servers`);
}

/**
 * 整体替换某角色的授权机器（admin only，幂等）。
 *
 * 语义是**整体替换**而不是增量打勾：提交的是完整名单，空名单 = 全部取消授权。
 * 只动当前租户的机器——别的租户同名角色的授权不会被这次保存抹掉。
 */
export async function setRoleServers(
  role: string,
  serverIds: number[],
): Promise<RoleServersResponse> {
  return apiFetch<RoleServersResponse>(`/roles/${encodeURIComponent(role)}/servers`, {
    method: "PUT",
    body: JSON.stringify({ server_ids: serverIds }),
  });
}

// ------------------------------------------------------------------ 环境（租户内分组）
//
// 看板卡 t_f0e519d0（数据层 t_188945d0）：数据模型三层「租户 → 环境 → 服务器」。
// 环境是租户内的分组（生产 / 测试 / CRM …），不进顶栏、不跨租户；切换按租户走，
// 整个空间跟着换。用户 2026-10-31 拍板：
// - 环境必须显式创建，系统**不代建默认环境**——建租户 → 建环境 → 加服务器；
// - 老库升级不造默认环境，`servers.environment_id` 为空的老机器留在「未分组」，
//   等用户自己归位；
// - 添加服务器必须选环境（没环境时接口 422，页面提前禁用按钮）。
//
// 与租户口径一致：业务接口不接受前端传 tenant_id，环境永远挂在**会话租户**下；
// 页面唯一要做的判断是「这个环境 id 是否出现在列表里」，不存在就按未分组处理。

/** `GET /opsapi/environments` 的一行（environments 表：id / tenant_id / name）。 */
export type Environment = {
  id: number;
  tenant_id: number;
  name: string;
  created_at: string;
  /** 该环境下的服务器数（后端列表口径附带；没有就是 0）。 */
  servers?: number;
};

export type EnvironmentListResponse = { environments: Environment[]; count: number };

/**
 * 当前租户的环境列表。后端未上线（404）时返回**空列表**而不是抛错：
 * 页面把它当「还没有环境」处理，走空状态引导，不整页报错。
 */
export async function listEnvironments(): Promise<Environment[]> {
  const res = await apiFetch<EnvironmentListResponse>("/environments").catch((err) => {
    if (err instanceof ApiError && err.status === 404) return null;
    throw err;
  });
  return res?.environments ?? [];
}

/** 新建环境（名称必填，重名由后端 409 裁决）。 */
export async function createEnvironment(name: string): Promise<Environment> {
  const res = await apiFetch<{ environment: Environment }>("/environments", {
    method: "POST",
    body: JSON.stringify({ name }),
  });
  return res.environment;
}

/** 改名（局部更新：只送 name）。 */
export async function renameEnvironment(
  environmentId: number,
  name: string,
): Promise<Environment> {
  const res = await apiFetch<{ environment: Environment }>(
    `/environments/${environmentId}`,
    { method: "PATCH", body: JSON.stringify({ name }) },
  );
  return res.environment;
}

/**
 * 删除环境。该环境下还有服务器时后端 409（先把机器移走或删掉），前端在按钮上
 * 提前给禁用 + 提示，409 仍然兜底走 toast。
 */
export async function deleteEnvironment(environmentId: number): Promise<void> {
  await apiFetch(`/environments/${environmentId}`, { method: "DELETE" });
}

// ------------------------------------------------------------------ 智能排查
//
// 看板卡 t_efd396e8：诊断页「目标机器」从单选改为多选。提交体只发
// `{server_ids: number[], description}`，不再发单个 `server_id`（后端 t_7dd725ef
// 已支持多选：`task_servers` 落清单，引擎在每台上跑同样的检查，时间线按机器分组）。
// `server_id` 保留作向后兼容字段，前端不再使用。

/**
 * 发起一次排查：多选服务器 + 一句话描述现象（卡 t_efd396e8）。
 *
 * 预检失败（422 + `failed[]`）由调用方 catch 后消费 `ApiError.body.failed`，
 * 逐条在表单区渲染「服务器名 — 原因」，不建任务、不跳转。
 *
 * 返回体的 ``task`` 形状由调用方指定（页面要整份任务快照，传 ``Task``）。
 */
export async function createTask<T = { id: number; status: string; status_label: string; title: string }>(
  serverIds: number[],
  description: string,
): Promise<{ task: T }> {
  return apiFetch<{ task: T }>("/tasks", {
    method: "POST",
    body: JSON.stringify({ server_ids: serverIds, description }),
  });
}

// ------------------------------------------------------------------ 模型池
//
// 看板卡 t_8cc14896：管理区 /settings「模型」页的数据源。全局模型池——可配多套、
// 同一时刻只有一条启用（用户 2026-10-26 定：启用哪个用哪个，全局，不按租户），
// 所以这组接口都不带 tenant_id，两条产品线（single / server）都注册。
//
// 密钥口径与后端一致：**只收明文、只回元数据**。响应里没有 api_key，只有
// `api_key_set` 与 `api_key_fingerprint`（sha256: + 密文 sha256 前 8 位 hex，age 每次
// 写新 nonce，所以轮换后指纹会变）；编辑时不回填密钥，请求体里省略该字段 = 保留原密钥。
// 新建必须给密钥（后端 422），新建默认 enabled=0，不自动顶掉当前启用那条。
// 接口契约由 t_65f20486 定，这里只照抄形状，不改。

/** 单条模型配置的元数据——不含密文、不含明文密钥。 */
export type ModelMeta = {
  id: number;
  name: string;
  /** 协议值域由后端兜住：`anthropic` / `openai` */
  protocol: string;
  base_url: string;
  model: string;
  max_tokens: number | null;
  temperature: number | null;
  /** 这条是不是当前生效的那一条（启用是单选，库级部分唯一索引兜住） */
  enabled: boolean;
  created_at: string | null;
  updated_at: string | null;
  updated_by: number | null;
  api_key_set: boolean;
  api_key_fingerprint: string | null;
};

/** 模型池列表：`active` 是当前启用中那条的 id；没有启用任何模型时为 null（合法状态）。 */
export type ModelListResponse = {
  items: ModelMeta[];
  active: number | null;
};

/** 新增 / 修改的请求体。PATCH 里省略的字段保留原值；`api_key` 省略 = 不轮换。 */
export type ModelInput = {
  name: string;
  protocol: string;
  base_url: string;
  model: string;
  api_key?: string;
  /** 传 null 表示清空（回到「不设上限」） */
  max_tokens?: number | null;
  /** 0~2；传 null 表示清空 */
  temperature?: number | null;
};

/** 删除响应：`active` 是删除后当前启用中那条的 id——不自动挑替补。 */
export type ModelDeleteResponse = {
  deleted: boolean;
  id: number;
  active: number | null;
};

/** 连通性测试结果。`sample` 由后端截断到 120 字符；失败时 `error` 是可读文案（不含密钥）。 */
export type ModelTestResult = {
  ok: boolean;
  protocol: string;
  model: string;
  /** 从发出请求到流收口的总耗时（毫秒） */
  latency_ms: number;
  sample: string | null;
  stop_reason: string | null;
  usage: Record<string, number | null> | null;
  error: string | null;
  error_kind: string | null;
};

/** 模型池列表（admin only）：配置很少，不分页。 */
export async function listModels(): Promise<ModelListResponse> {
  return apiFetch<ModelListResponse>("/models");
}

/** 新增一条配置（必须给密钥；默认不启用）。 */
export async function createModel(input: ModelInput): Promise<ModelMeta> {
  const body = await apiFetch<{ model: ModelMeta }>("/models", {
    method: "POST",
    body: JSON.stringify(input),
  });
  return body.model;
}

/** 改参数或轮换密钥（不改启用状态：`enabled` 不在允许字段里，传了后端直接 400）。 */
export async function updateModel(id: number, input: ModelInput): Promise<ModelMeta> {
  const body = await apiFetch<{ model: ModelMeta }>(`/models/${encodeURIComponent(id)}`, {
    method: "PATCH",
    body: JSON.stringify(input),
  });
  return body.model;
}

/** 删除（删掉启用中那条不自动挑替补）。 */
export async function deleteModel(id: number): Promise<ModelDeleteResponse> {
  return apiFetch<ModelDeleteResponse>(`/models/${encodeURIComponent(id)}`, {
    method: "DELETE",
  });
}

/**
 * 启用（单选）：后端同一事务里先把所有行置 0 再置本条为 1。
 * 并发启用两条时后提交的那条 409，文案会提示刷新后重试。
 */
export async function activateModel(id: number): Promise<ModelMeta> {
  const body = await apiFetch<{ model: ModelMeta }>(`/models/${encodeURIComponent(id)}/activate`, {
    method: "POST",
  });
  return body.model;
}

/** 取消启用：允许「没有启用任何模型」，引擎侧降级为规则模式。 */
export async function deactivateModel(id: number): Promise<ModelMeta> {
  const body = await apiFetch<{ model: ModelMeta }>(`/models/${encodeURIComponent(id)}/deactivate`, {
    method: "POST",
  });
  return body.model;
}

/** 连通性测试：真发一条最小请求（流式，不重试）。配置不启用也能测——测的是这条配置本身。 */
export async function testModel(id: number): Promise<ModelTestResult> {
  return apiFetch<ModelTestResult>(`/models/${encodeURIComponent(id)}/test`, {
    method: "POST",
  });
}

// ------------------------------------------------------------------ 业务资产：应用与服务
//
// 卡 t_381ea3d6（前端）：`/apps` 应用与服务页。数据源为 B1（卡 t_809dd1cf）的服务表 +
// 服务列表/详情/新建/编辑/删除 API，全部挂在 `/opsapi/services*` 下；字段口径由
// t_d2700c9e 定，这里只照抄后端下发的形状。
//
// 前端**不做业务判断、不自己造字段**：依赖数、健康状态、错误文案（409 重名 / 422 校验）
// 全部由后端下发。探活按钮依赖 t_10b04ab7 的探测接口——接口未落地时页面隐藏该按钮
// （见 AppsView），这里不声明探活调用，也不留假数据。
//
// 服务依赖的机器在详情里按「所在机器与容器」展示，录入时在选中机器的行内补容器名，
// 所以请求体的 `servers` 是 `{server_id, container_name}` 数组（不是裸 id 数组）。

/** 服务依赖计数（列表「依赖数」一列：机器·服务·中间件）。 */
export type ServiceDepCounts = {
  servers: number;
  services: number;
  middleware: number;
};

/** 服务依赖的机器（详情「所在机器与容器」）。 */
export type ServiceServerDep = {
  server_id: number;
  server_name: string | null;
  host: string;
  port: number;
  container_name: string | null;
};

/** 服务依赖的另一个服务。 */
export type ServiceServiceDep = {
  id: number;
  name: string;
  kind: string;
};

/** 中间件依赖（name / host:port）。 */
export type ServiceMiddlewareDep = {
  id: number | null;
  name: string;
  host: string;
  port: number;
};

/** `GET /opsapi/services` 列表行。 */
export type ServiceRow = {
  id: number;
  name: string;
  kind: string;
  env: string;
  health_url: string | null;
  health_status: string | null;
  dep_counts: ServiceDepCounts;
  updated_at: string;
};

/** `GET /opsapi/services` 响应。 */
export type ServiceListResponse = {
  services: ServiceRow[];
  count: number;
};

/** `GET /opsapi/services/{id}` 详情（列表行 + 依赖明细）。 */
export type ServiceDetail = ServiceRow & {
  created_at: string;
  log_paths: string[];
  servers: ServiceServerDep[];
  services: ServiceServiceDep[];
  middleware: ServiceMiddlewareDep[];
};

/** 新建 / 编辑请求体（与 B1 模型一一对应，见 t_d2700c9e 字段口径）。 */
export type ServiceInput = {
  name: string;
  kind: string;
  env: string;
  health_url: string;
  log_paths: string[];
  /** 依赖的机器（多选）+ 每台机器可带一个容器名（可空串表示裸机）。 */
  servers: Array<{ server_id: number; container_name: string }>;
  /** 依赖的其他服务（多选，服务 id）。 */
  service_ids: number[];
  /** 中间件（手填 name / host / port）。 */
  middleware: Array<{ name: string; host: string; port: number }>;
};

/** 服务列表。 */
export async function listServices(): Promise<ServiceListResponse> {
  return apiFetch<ServiceListResponse>("/services");
}

/** 服务详情（依赖明细）。 */
export async function getService(id: number): Promise<ServiceDetail> {
  const body = await apiFetch<{ service: ServiceDetail }>(`/services/${encodeURIComponent(id)}`);
  return body.service;
}

/** 新建服务。 */
export async function createService(input: ServiceInput): Promise<ServiceDetail> {
  const body = await apiFetch<{ service: ServiceDetail }>("/services", {
    method: "POST",
    body: JSON.stringify(input),
  });
  return body.service;
}

/** 编辑服务（整体替换依赖，后端幂等）。 */
export async function updateService(id: number, input: ServiceInput): Promise<ServiceDetail> {
  const body = await apiFetch<{ service: ServiceDetail }>(
    `/services/${encodeURIComponent(id)}`,
    { method: "PATCH", body: JSON.stringify(input) },
  );
  return body.service;
}

/** 删除服务（软删；同名可再建）。 */
export async function deleteService(id: number): Promise<{ deleted: boolean }> {
  return apiFetch<{ deleted: boolean }>(`/services/${encodeURIComponent(id)}`, {
    method: "DELETE",
  });
}

// ------------------------------------------------------------------ 知识库：SOP / 案例 / 检查
//
// 卡 t_3459f3e5（前端）：`/knowledge` 知识库页——三层一体（业务 / 中间件 / 系统）列表 +
// 检索 + 录入/编辑 + 删除。数据源为 H1（卡 t_48a27a99）的知识元数据接口，全部挂在
// `/opsapi/knowledge*` 下；字段口径由 t_48a27a99 定，这里只照抄后端下发的形状。
//
// 前端**不做业务判断、不自己造字段**：layer / kind 值域、chunk 数、命中高亮、错误文案
// （422 校验 / 403 无权限）全部由后端下发，这里只上色与排版。member 账号进 `/knowledge`
// 是**只读**——不渲染新建 / 编辑 / 删除按钮，写接口由后端 require_admin 兜底（直接调会 403）。
//
// 检索与列表共用 `GET /knowledge/search`（按关键字命中；q 为空即全量列表）；详情单独拉
// `GET /knowledge/{id}`；空状态「从检查模板导入」调 H1 的 import 接口——**未就绪时
// 返回 404/405，页面据此降级为 CLI 命令提示**（见 KnowledgeView）。

/** 知识条目的层级：产品定位「三层一体」——业务层 / 中间件层 / 系统层底座。 */
export type KnowledgeLayer = "business" | "middleware" | "system";

/** 知识条目的类型：SOP 手册（playbook）/ 故障案例（case）/ 检查项（check）。 */
export type KnowledgeKind = "playbook" | "case" | "check";

/**
 * `GET /opsapi/knowledge/search` 的一行。列表行自带元数据（title / kind / layer / tags /
 * chunk_count / updated_at）；搜索命中时后端附 `snippet`（含命中上下文的截断正文）与
 * `highlights`（命中的关键字片段），前端只负责高亮渲染。
 */
export type KnowledgeItem = {
  id: number;
  title: string;
  kind: KnowledgeKind;
  layer: KnowledgeLayer;
  /** 多值标签（故障类型 / 组件 / 环境等），可为空数组。 */
  tags: string[];
  /** 这条知识拆成多少个 chunk（分块数量）。 */
  chunk_count: number;
  updated_at: string | null;
  /** 搜索命中时的正文片段（含上下文）；非搜索命中可能没有。 */
  snippet?: string | null;
  /** 搜索命中时后端标记的命中片段；前端按这些片段高亮。 */
  highlights?: string[] | null;
};

/** `GET /opsapi/knowledge/search` 响应。 */
export type KnowledgeSearchResponse = {
  query?: string;
  items: KnowledgeItem[];
  count: number;
};

/** `GET /opsapi/knowledge/{id}` 详情：列表行 + 正文（markdown）+ 创建信息。 */
export type KnowledgeDetail = KnowledgeItem & {
  /** 正文（markdown 原文，前端按现有方式渲染，不引新库）。 */
  body: string;
  created_at: string | null;
  updated_by: number | null;
};

/** 新建 / 编辑请求体（与 H1 元数据模型一一对应，见 t_48a27a99 字段口径）。 */
export type KnowledgeInput = {
  title: string;
  layer: KnowledgeLayer;
  kind: KnowledgeKind;
  tags: string[];
  body: string;
};

/**
 * 知识库检索 / 列表。q 为空时后端返回全量列表（不带高亮）；`tag` / `layer` / `k` 由
 * 后端过滤——前端只透传，不做本地判断（页面显示层再做 tab / tag 的展示过滤）。
 */
export async function searchKnowledge(params: {
  q?: string;
  tag?: string;
  layer?: string;
  k?: number;
}): Promise<KnowledgeSearchResponse> {
  const query = new URLSearchParams();
  if (params.q && params.q.trim()) query.set("q", params.q.trim());
  if (params.tag) query.set("tag", params.tag);
  if (params.layer) query.set("layer", params.layer);
  if (params.k && params.k > 0) query.set("k", String(params.k));
  const qs = query.toString();
  const body = await apiFetch<KnowledgeSearchResponse & { hits?: KnowledgeItem[] }>(
    `/knowledge/search${qs ? `?${qs}` : ""}`,
  );
  // H1 口径可能用 `items`（列表元数据）或 `hits`（检索命中）——两种都读，前端不猜字段名。
  const items = Array.isArray(body?.items) ? body.items : Array.isArray(body?.hits) ? body.hits : [];
  return { query: body?.query, items, count: body?.count ?? items.length };
}

/** 知识详情（正文 + 元数据）。 */
export async function getKnowledge(id: number): Promise<KnowledgeDetail> {
  const body = await apiFetch<{ item: KnowledgeDetail } | KnowledgeDetail>(
    `/knowledge/${encodeURIComponent(id)}`,
  );
  // 后端可能直接回对象，也可能包一层 `{item}`——两种都读，前端不猜字段口径。
  return body && typeof body === "object" && "item" in body && body.item
    ? (body as { item: KnowledgeDetail }).item
    : (body as KnowledgeDetail);
}

/** 新建知识条目。 */
export async function createKnowledge(input: KnowledgeInput): Promise<KnowledgeDetail> {
  const body = await apiFetch<{ item: KnowledgeDetail } | KnowledgeDetail>("/knowledge", {
    method: "POST",
    body: JSON.stringify(input),
  });
  return body && typeof body === "object" && "item" in body && body.item
    ? (body as { item: KnowledgeDetail }).item
    : (body as KnowledgeDetail);
}

/** 编辑知识条目（整体替换，后端幂等）。 */
export async function updateKnowledge(id: number, input: KnowledgeInput): Promise<KnowledgeDetail> {
  const body = await apiFetch<{ item: KnowledgeDetail } | KnowledgeDetail>(
    `/knowledge/${encodeURIComponent(id)}`,
    { method: "PATCH", body: JSON.stringify(input) },
  );
  return body && typeof body === "object" && "item" in body && body.item
    ? (body as { item: KnowledgeDetail }).item
    : (body as KnowledgeDetail);
}

/** 删除知识条目（软删）。 */
export async function deleteKnowledge(id: number): Promise<{ deleted: boolean }> {
  return apiFetch<{ deleted: boolean }>(`/knowledge/${encodeURIComponent(id)}`, {
    method: "DELETE",
  });
}

/**
 * 从检查模板导入知识（空状态引导，admin 操作）。
 *
 * H1 的 import 接口**可能未就绪**：未注册时后端返回 404/405，调用方（KnowledgeView）
 * 捕获后降级为「CLI 命令提示」——不抛错给用户，也不把接口未就绪当失败。
 */
export async function importKnowledgeFromChecks(): Promise<{ imported: number }> {
  return apiFetch<{ imported: number }>("/knowledge/import", { method: "POST" });
}

// ------------------------------------------------------------------ 首次配置向导
//
// 卡 t_32b83a4d（前端）：登录后若后端需要初始化，整站进入「向导模式」——只能看到
// 创建租户 / 选择租户，完成后才进总览。接口契约由 t_d70a7383 提供（/opsapi/setup/*），
// 这里只照抄后端下发的形状，不做业务判断。
//
// `GET /setup/status` 三种分支：
// - `needs_setup=false` → 正常进总览（向导不渲染）；
// - `needs_setup=true, reason="no_tenant"` → 还没有任何租户，先建一个（表单只有名称）；
// - `needs_setup=true, reason="unbound_user"` → 已有租户，当前账号未绑定，列出来选。
//
// 提交动作两条：
// - `POST /setup/tenant`（body `{name}`）→ 创建租户并绑定当前会话；
// - `POST /setup/bind`（body `{tenant_id}`）→ 把当前账号绑定到已有租户。
// 完成后端已把会话带上 tenant_id，前端直接跳 `/`，不需要重新登录。

/** `GET /opsapi/setup/status` 的响应。 */
export type SetupStatus = {
  /** true = 需要初始化，整站进向导模式。 */
  needs_setup: boolean;
  /** 三态状态机（后端 t_e92d4fb5 下发）：needs_tenant / needs_environment / ready。 */
  status?: "needs_tenant" | "needs_environment" | "ready";
  /** needs_setup=true 时的原因分支。 */
  reason?: "no_tenant" | "unbound_user" | "no_environment";
  /** reason="unbound_user" 时后端下发的可选租户列表（选一个绑定）。 */
  tenants?: Customer[];
  /** 当前会话租户下的环境列表（needs_environment 分支为空，未绑租户时为空）。 */
  environments?: Environment[];
};

/** 查询是否处于首次配置向导状态。 */
export async function getSetupStatus(): Promise<SetupStatus> {
  return apiFetch<SetupStatus>("/setup/status");
}

/** 创建租户（no_tenant 分支）：创建并绑定当前会话，返回新租户。 */
export async function createSetupTenant(name: string): Promise<Customer> {
  const body = await apiFetch<{ tenant: Customer } | Customer>("/setup/tenant", {
    method: "POST",
    body: JSON.stringify({ name }),
  });
  return body && typeof body === "object" && "tenant" in body && body.tenant
    ? (body as { tenant: Customer }).tenant
    : (body as Customer);
}

/**
 * 创建第一个环境（needs_environment 分支）：已绑租户但还没有环境，先建一个。
 * 系统**不代建默认环境**（环境名必须用户提供），所以这里只收 name，不做默认值兜底。
 */
export async function createSetupEnvironment(name: string): Promise<Environment> {
  const body = await apiFetch<{ environment: Environment } | Environment>("/setup/environment", {
    method: "POST",
    body: JSON.stringify({ name }),
  });
  return body && typeof body === "object" && "environment" in body && body.environment
    ? (body as { environment: Environment }).environment
    : (body as Environment);
}

/** 绑定当前账号到已有租户（unbound_user 分支）。 */
export async function bindSetupTenant(tenantId: number): Promise<Customer> {
  const body = await apiFetch<{ tenant: Customer } | Customer>("/setup/bind", {
    method: "POST",
    body: JSON.stringify({ tenant_id: tenantId }),
  });
  return body && typeof body === "object" && "tenant" in body && body.tenant
    ? (body as { tenant: Customer }).tenant
    : (body as Customer);
}
