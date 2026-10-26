/**
 * /opsapi 调用封装：页面与接口同源，cookie 自动带（session 认证）。
 * 未登录时后端返回 401，调用方据此跳 /login/。
 */

export class ApiError extends Error {
  status: number;

  constructor(status: number, message: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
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
 * - `server` 服务器版：客户内网部署一套，多用户 + 角色 + 授权 + 每租户模型。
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
      (data && typeof data === "object" && "detail" in data
        ? String((data as { detail: unknown }).detail)
        : "") || `请求失败（HTTP ${res.status}）`;
    throw new ApiError(res.status, detail);
  }
  return data as T;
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
 * 导航过滤与「租户 / 客户」文案都从这里拿 mode——后端是唯一权威。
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

// ------------------------------------------------------------------ 客户上下文
//
// 看板卡 t_586205e6：单机版把「租户」当「客户」用（分组、按客户看机器），运维需要在
// 一套系统里切着看不同客户的服务器。会话的租户上下文由**后端**持有——业务接口
// （/servers /tasks /overview）一律不接受前端传 tenant_id（请求体 extra="forbid"，
// 传了 422）；前端唯一的「切客户」动作是调下面的会话接口，让服务端换作用域。

/** `GET /opsapi/tenants` 的一行。`single` 下页面把它当「客户」展示。 */
export type Customer = {
  id: number;
  name: string;
  created_at: string;
  servers: number;
  users: number;
  /** 该客户最近一次排查的时间（`single` 下由后端附在租户行上；没排查过是 null）。 */
  last_diagnose_at: string | null;
};

export type CustomerListResponse = { customers?: Customer[]; tenants: Customer[]; count: number };

/** 客户列表：两种 mode 都是 `GET /tenants`，只读，不写任何业务判断。 */
export async function listCustomers(): Promise<Customer[]> {
  const res = await apiFetch<CustomerListResponse>("/tenants");
  return res.tenants;
}

const ACTIVE_TENANT_KEY = "ops_agent.active_tenant";

type CustomerListener = (customerId: number | null) => void;
const listeners = new Set<CustomerListener>();

/**
 * 读「当前客户」：来自本地存储（刷新后还在），不在 URL、不在 cookie 里——
 * 会话的租户上下文是服务端状态，本地这份只是 UI 记忆的镜像。
 */
export function activeCustomerId(): number | null {
  if (typeof window === "undefined") return null;
  const raw = window.localStorage.getItem(ACTIVE_TENANT_KEY);
  if (raw == null || raw === "all") return null;
  const parsed = Number(raw);
  return Number.isInteger(parsed) && parsed > 0 ? parsed : null;
}

/** 订阅「当前客户」变化（跨页面的切换器共用这一个状态源）。 */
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
 * 切换当前客户：`null` = 全部客户（默认）。
 *
 * 两步走，顺序有讲究——先落本地再调后端：
 * 1. 写本地存储并广播，UI 立刻跟着变（不卡在接口往返上）；
 * 2. best-effort 通知后端换会话作用域（`POST /session/tenant`）。后端这套路由属于
 *    同一张卡的另一张工单，未上线时返回 404/405——**不抛错、不回滚 UI**：单机版的
 *    管理账号本来就按会话租户看数据，切客户前先看全量、再看单个，比静默失败好。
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
