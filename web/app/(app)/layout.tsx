"use client";

import { useCallback, useEffect, useState } from "react";
import { usePathname, useRouter } from "next/navigation";

import { Brand, SideNav, TabBar } from "@/components/Nav";
import { Icon } from "@/components/Icon";
import { apiFetch, type SessionUser } from "@/lib/api";

/**
 * 应用外壳：桌面左侧固定导航，窄屏（860px 断点）切顶部栏 + 底部标签栏。
 * 页面与接口同源：页面在 `/`、`/diagnose/`、`/audit/`，数据全走 `/opsapi/`。
 *
 * 壳上只放两样轻数据，都不做业务判断：
 * - 顶栏健康药丸：`GET /opsapi/health`（公开接口，未登录也能看到控制面是否可达）；
 * - 侧栏账号卡：`GET /opsapi/auth/me`（用户名 / 租户来自会话，租户不接受前端传入）。
 * 两者失败都不影响页面主体，只显示「检测中 / 会话同步中」。
 */

type Health = { status: string; service: string; version: string };

/** 各路由的顶栏眉标（与导航定义同源） */
const KICKERS: Array<{ prefix: string; kicker: string; title: string }> = [
  { prefix: "/diagnose/", kicker: "SMART DIAGNOSE", title: "智能排查" },
  { prefix: "/audit/", kicker: "AUDIT TRAIL", title: "审计日志" },
];

function initialsOf(username: string): string {
  return username.slice(0, 2).toUpperCase();
}

/** 侧栏「当前空间」：租户 id 来自会话，未登录时不显示具体编号 */
function TenantCard() {
  const [user, setUser] = useState<SessionUser | null>(null);

  useEffect(() => {
    let cancelled = false;
    apiFetch<{ user: SessionUser }>("/auth/me")
      .then((body) => {
        if (!cancelled) setUser(body.user);
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, []);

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
    apiFetch<{ user: SessionUser }>("/auth/me")
      .then((body) => {
        if (!cancelled) setUser(body.user);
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

export default function AppLayout({ children }: { children: React.ReactNode }) {
  const pathname = usePathname() ?? "/";
  const [navOpen, setNavOpen] = useState(false);

  useEffect(() => {
    if (!navOpen) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") setNavOpen(false);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [navOpen]);

  const meta =
    KICKERS.find((item) => pathname.startsWith(item.prefix)) ??
    KICKERS.find((item) => item.prefix === "/diagnose/") ?? {
      prefix: "/",
      kicker: "SYSTEM OVERVIEW",
      title: "总览",
    };

  return (
    <div className="shell">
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

        <TenantCard />

        <SideNav />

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
            <h1>{meta.title}</h1>
          </div>
          <TopBarRight />
        </header>
        <div className="page-content">{children}</div>
        <TabBar />
      </div>
    </div>
  );
}
