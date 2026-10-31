"use client";

/**
 * 应用外壳：桌面左侧固定导航，窄屏（860px 断点）切顶部栏 + 底部标签栏。
 * 页面与接口同源：6 条路由 `/` · `/servers/` · `/users/` · `/tenants/` · `/diagnose/` ·
 * `/audit/`，数据全走 `/opsapi/`。
 *
 * 壳上只放两样轻数据，都不做业务判断：
 * - 顶栏健康药丸：`GET /opsapi/health`（公开接口，未登录也能看到控制面是否可达）；
 * - 侧栏账号卡：`GET /opsapi/auth/me`（用户名 / 租户 / 角色 都由后端下发）。
 * 两者失败都不影响页面主体，只显示「检测中 / 会话同步中」。
 *
 * 管理入口的显示与进入都靠 ``user.role``：非 admin 用户看不到 ``/servers`` ``/users``
 * ``/tenants`` 的导航项，直接 URL 访问这三条路由会被 {@link ForbiddenPage} 拦成 403 页
 * （不是白屏，不是重定向）。前端**不**自己做权限判断——判定逻辑在导航过滤和这一处
 * 显式 403 上，后端 require_admin 是同一口径的库级兜底。
 *
 * 产品线开关（卡 t_c57b1a0a）：`/auth/me` 多返回一个 `mode`，壳上据此做两件事——
 * - `mode === "single"` 时导航不显示服务器版专属条目（`serverOnly`，对应后端没注册的
 *   `/opsapi/users*` / `/opsapi/roles*`），直接改 URL 进来由 {@link ModeUnavailablePage}
 *   给出 404 页；
 * - 口径变更（2026-10-31 拍板）：「租户」两条产品线都叫「租户」，单机版不再沿用旧的
 *   customer 称谓；「环境」是租户内分组（卡 t_f0e519d0），不进顶栏——顶栏加的是
 *   {@link EnvSwitcher} 租户切换器（切换按租户走，整个空间跟着换）。
 */

import { useCallback, useEffect, useState } from "react";
import { usePathname, useRouter } from "next/navigation";

import { Brand, SideNav, TabBar, NAV_ITEMS, visibleNavItems } from "@/components/Nav";
import { EnvSwitcher } from "@/components/EnvSwitcher";
import { Icon } from "@/components/Icon";
import {
  apiFetch,
  authMe,
  getSetupStatus,
  DEFAULT_MODE,
  type AuthMe,
  type OpsMode,
  type SessionUser,
} from "@/lib/api";

type Health = { status: string; service: string; version: string };

type Kicker = { prefix: string; kicker: string; title: string };

/** 各路由的顶栏眉标（与导航定义同源）：租户两条产品线都叫「租户」 */
const KICKERS: Kicker[] = [
  { prefix: "/servers/", kicker: "SERVER FLEET", title: "服务器" },
  { prefix: "/apps/", kicker: "APP ASSETS", title: "业务资产" },
  { prefix: "/users/", kicker: "USERS", title: "用户" },
  { prefix: "/tenants/", kicker: "TENANTS", title: "租户" },
  { prefix: "/diagnose/", kicker: "SMART DIAGNOSE", title: "智能排查" },
  { prefix: "/audit/", kicker: "AUDIT TRAIL", title: "审计日志" },
  { prefix: "/knowledge/", kicker: "KNOWLEDGE BASE", title: "知识库" },
  { prefix: "/settings/", kicker: "MODEL POOL", title: "模型配置" },
];

function initialsOf(username: string): string {
  return username.slice(0, 2).toUpperCase();
}

/** 侧栏「当前空间」：租户 id 来自会话，未登录时不显示具体编号（口径后统一叫租户） */
function TenantCard({ user }: { user: SessionUser | null }) {
  return (
    <div className="tenant-card">
      <span className="tenant-orb" aria-hidden="true" />
      <div>
        <small>当前空间</small>
        <strong>{user ? `租户 #${user.tenant_id ?? "—"}` : "会话同步中"}</strong>
      </div>
      <span className="tenant-status" aria-hidden="true" />
    </div>
  );
}

function Clock() {
  const [now, setNow] = useState<Date | null>(null);

  useEffect(() => {
    setNow(new Date());
    const timer = window.setInterval(() => setNow(new Date()), 30_000);
    return () => window.clearInterval(timer);
  }, []);

  if (!now) return null;

  return (
    <div className="clock-block">
      <span>{now.toLocaleDateString("zh-CN", { month: "short", day: "numeric" })}</span>
      <strong>{now.toLocaleTimeString("zh-CN", { hour12: false })}</strong>
    </div>
  );
}

/** 顶栏右侧：健康药丸 + 时钟 + 账号头像 + 登出 */
function TopBarRight() {
  const router = useRouter();
  const [health, setHealth] = useState<Health | null>(null);
  const [failed, setFailed] = useState(false);
  const [user, setUser] = useState<SessionUser | null>(null);
  const [signingOut, setSigningOut] = useState(false);

  const loadHealth = useCallback(() => {
    apiFetch<Health>("/health")
      .then((body) => {
        setHealth(body);
        setFailed(false);
      })
      .catch(() => setFailed(true));
  }, []);

  useEffect(() => {
    let cancelled = false;
    void loadHealth();
    // 只取用户（头像用）；mode 由外层 AppLayout 持有，这里不重复存
    authMe()
      .then((body) => {
        if (!cancelled && body) setUser(body.user);
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [loadHealth]);

  async function signOut() {
    if (signingOut) return;
    setSigningOut(true);
    try {
      await apiFetch("/auth/logout", { method: "POST" });
    } catch {
      // 会话已过期时后端可能返回 401：同样回登录页
    }
    router.replace("/login/");
  }

  const tone = health ? "is-online" : failed ? "is-offline" : "is-loading";

  return (
    <div className="topbar-right">
      <div
        className={`health-pill ${tone}`}
        title={health ? `控制面正常 · v${health.version}` : failed ? "控制面不可达" : "正在检测"}
      >
        <span className="health-dot" aria-hidden="true" />
        <span>{health ? `API 在线 · v${health.version}` : failed ? "API 离线" : "检测中"}</span>
      </div>
      <button
        aria-label="刷新控制面状态"
        className="icon-button bordered"
        onClick={loadHealth}
        title="刷新控制面状态"
        type="button"
      >
        <Icon name="refresh" size={15} />
      </button>
      <Clock />
      <div className="topbar-avatar" title={user ? user.username : "未登录"}>
        {user ? initialsOf(user.username) : <Icon name="user" size={15} />}
      </div>
      <button
        aria-label="退出登录"
        className="icon-button bordered"
        disabled={signingOut}
        onClick={() => void signOut()}
        title="退出登录"
        type="button"
      >
        <Icon name="logout" size={17} />
      </button>
    </div>
  );
}

/**
 * 403 页：非 admin 直接访问管理入口时显示。文案与后端 FORBIDDEN_DETAIL 同一口径，
 * 不透露具体角色名。
 */
function ForbiddenPage({ title }: { title: string }) {
  return (
    <main className="page">
      <section className="panel">
        <div className="panel-head">
          <div>
            <h3>403 · 没有管理权限</h3>
            <p>「{title}」是管理入口，只有管理员账号能进。</p>
          </div>
          <span className="mini-tag">FORBIDDEN</span>
        </div>
        <div className="empty">
          <span className="empty-icon">
            <Icon name="lock" size={22} />
          </span>
          <h4 className="empty-title">当前账号不是管理员</h4>
          <p className="empty-desc">
            让管理员在 <code>/users/</code> 里把你的角色改成 admin，然后重新登录。
            后端返回的原始原因是：<code>需要管理员权限</code>。
          </p>
        </div>
      </section>
    </main>
  );
}

/**
 * 404 页：单机版访问只属于服务器版的入口（卡 t_c57b1a0a）。
 * 后端这些路由压根没注册（`/opsapi/users*` 返回 404，不是 403），前端也不给导航项，
 * 直接改 URL 进来的用户至少能看见一句人话，而不是接口报 404 的空白。
 */
function ModeUnavailablePage({ title }: { title: string }) {
  return (
    <main className="page">
      <section className="panel">
        <div className="panel-head">
          <div>
            <h3>404 · 本部署没有「{title}」</h3>
            <p>当前是单机版（OPS_AGENT_MODE=single），这个入口只在服务器版提供。</p>
          </div>
          <span className="mini-tag">SINGLE MODE</span>
        </div>
        <div className="empty">
          <span className="empty-icon">
            <Icon name="lock" size={22} />
          </span>
          <h4 className="empty-title">单机版不注册用户与角色管理</h4>
          <p className="empty-desc">
            单机版只有一个内置账号，没有用户列表与角色可管；后端也没有注册
            <code>/opsapi/users*</code>、<code>/opsapi/roles*</code> 这些路由。
            多用户、角色与授权在服务器版（内网部署一套）里提供。
          </p>
        </div>
      </section>
    </main>
  );
}

export default function AppLayout({ children }: { children: React.ReactNode }) {
  const pathname = usePathname() ?? "/";
  const router = useRouter();
  const [navOpen, setNavOpen] = useState(false);
  const [user, setUser] = useState<SessionUser | null>(null);
  const [mode, setMode] = useState<OpsMode>(DEFAULT_MODE);
  const [meLoading, setMeLoading] = useState(true);
  // 卡 t_32b83a4d：向导模式标记。needs_setup=true 时整站只给 /setup，业务页一律弹回。
  // 置位后立即重定向并渲染空壳（不闪一下内容）；失败（后端未上线）不拦正常页面。
  const [setupRequired, setSetupRequired] = useState(false);
  // 守卫状态是否已确认：确认前不渲染业务内容，避免「先闪一下、再弹回」。
  const [setupChecked, setSetupChecked] = useState(false);

  useEffect(() => {
    let cancelled = false;
    authMe()
      .then((body) => {
        if (!cancelled && body) {
          setUser(body.user);
          setMode(body.mode);
        }
      })
      .catch((err) => {
        // 未登录 / 会话过期 → 跳登录（401 是唯一预期分支，其他错误留在当前页不白屏）
        if (err instanceof Error && "status" in err && (err as { status: number }).status === 401) {
          if (!cancelled) router.replace("/login/");
        }
      })
      .finally(() => {
        if (!cancelled) setMeLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [router]);

  // 路由守卫：登录后若后端需要首次配置，任何业务页都重定向 /setup，不闪一下内容。
  useEffect(() => {
    let cancelled = false;
    getSetupStatus()
      .then((body) => {
        if (cancelled) return;
        if (body.needs_setup) {
          setSetupRequired(true);
          router.replace("/setup/");
        }
      })
      .catch(() => {
        // 接口未上线 / 网络失败：不拦正常页面（只拦确认的 needs_setup）。
      })
      .finally(() => {
        if (!cancelled) setSetupChecked(true);
      });
    return () => {
      cancelled = true;
    };
  }, [router]);

  useEffect(() => {
    if (!navOpen) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") setNavOpen(false);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [navOpen]);

  const isAdmin = user?.role === "admin";
  // 向导模式下导航隐藏（只留重定向，不渲染任何业务入口，避免点进去又被弹回）。
  const visibleItems = setupRequired
    ? []
    : visibleNavItems(NAV_ITEMS, { isAdmin, mode });

  const meta =
    KICKERS.find((item) => pathname.startsWith(item.prefix)) ?? {
      prefix: "/",
      kicker: "SYSTEM OVERVIEW",
      title: "总览",
    };

  // 页面标题：租户两条产品线都叫「租户」（口径变更后无 singleTitle）
  const pageTitle = meta.title;

  // 管理入口的显式 403：非 admin 访问 /servers /users /tenants 直接看 403 页（不是白屏）
  const adminRoutePrefixes = NAV_ITEMS.filter((i) => i.adminOnly).map((i) => i.href);
  const currentIsAdminRoute = adminRoutePrefixes.some((href) => pathname.startsWith(href));
  const showForbidden = !meLoading && user !== null && currentIsAdminRoute && !isAdmin;

  // 服务器版专属入口在单机版里的显式 404（后端也没注册这些路由）
  const serverOnlyPrefixes = NAV_ITEMS.filter((i) => i.serverOnly).map((i) => i.href);
  const currentIsServerOnly = serverOnlyPrefixes.some((href) => pathname.startsWith(href));
  const showModeUnavailable = mode === "single" && currentIsServerOnly;

  // 向导模式：不渲染外壳（导航 / 顶栏 / 页面主体都不出现），由重定向接管——不闪内容。
  if (setupRequired) return null;

  // 守卫状态确认前不渲染业务内容：只给一个居中加载态，避免「先闪一下、再弹回」。
  if (!setupChecked) {
    return (
      <div className="boot-screen" aria-busy="true">
        <div className="boot-mark">
          <span className="spinner" aria-hidden="true" />
        </div>
        <div className="boot-bar">
          <span />
        </div>
        <p>正在进入控制台…</p>
      </div>
    );
  }

  return (
    <div className="app-shell">
      <aside className={`sidebar ${navOpen ? "is-open" : ""}`}>
        <div className="sidebar-top">
          <Brand />
          <button
            aria-label="关闭菜单"
            className="icon-button sidebar-close"
            onClick={() => setNavOpen(false)}
            type="button"
          >
            <Icon name="close" size={18} />
          </button>
        </div>

        <TenantCard user={user} />

        <SideNav visibleItems={visibleItems} />

        <div className="sidebar-bottom">
          <div className="sidebar-note">
            <Icon name="shield" size={15} />
            <span>
              所有操作都会留痕
              <br />
              <strong>页面 /opsapi 同一进程</strong>
            </span>
          </div>
          <footer className="app-footer">
            <span>Next.js static export</span>
            <span>运行期无 Node</span>
          </footer>
        </div>
      </aside>

      {navOpen ? (
        <button
          aria-label="关闭菜单"
          className="mobile-backdrop"
          onClick={() => setNavOpen(false)}
          type="button"
        />
      ) : null}

      <div className="main">
        <header className="topbar">
          <button
            aria-label="打开菜单"
            className="icon-button menu-button"
            onClick={() => setNavOpen(true)}
            type="button"
          >
            <Icon name="menu" size={19} />
          </button>
          <div className="topbar-title">
            <span>{meta.kicker}</span>
            <h1>{pageTitle}</h1>
          </div>
          {/* 顶栏租户切换器（口径变更 2026-10-31）：切换按租户走，整个空间跟着换；
              只有一个可见租户时不显示下拉但仍显示名称（卡面验收）。 */}
          <EnvSwitcher />
          <TopBarRight />
        </header>
        <div className="page-content">
          {showForbidden ? (
            <ForbiddenPage title={pageTitle} />
          ) : showModeUnavailable ? (
            <ModeUnavailablePage title={pageTitle} />
          ) : (
            children
          )}
        </div>
        <TabBar visibleItems={visibleItems} />
      </div>
    </div>
  );
}
