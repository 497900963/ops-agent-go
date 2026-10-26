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
  try {
    const data = await apiFetch<{ user: SessionUser }>("/auth/me");
    return data.user;
  } catch (err) {
    if (err instanceof ApiError && err.status === 401) return null;
    throw err;
  }
}
