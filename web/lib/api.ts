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
