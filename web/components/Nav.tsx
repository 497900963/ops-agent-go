"use client";

/**
 * 应用外壳的导航：桌面左侧栏 / 窄屏底部标签栏共用同一份定义（7 条路由，不合并成单页）。
 *
 * 页面对照：总览 / · 服务器 /servers · 用户 /users · 租户 /tenants · 智能排查 /diagnose ·
 * 审计日志 /audit · 知识库 /knowledge。
 *
 * 显隐由两个维度决定，两个值都由后端下发（前端不自己判定）：
 * - `SessionUser.role`：只对 admin 显示的条目（`adminOnly`），member 直接访问 → 403 页；
 * - `/auth/me` 的 `mode`（卡 t_c57b1a0a）：`serverOnly` 的条目只在服务器版显示。
 *   单机版后端根本不注册 `/opsapi/users*` / `/opsapi/roles*`，访问是 404——导航里
 *   连入口都不该给；「租户」在单机版叫「客户」（`singleLabel`）。
 *
 * 视觉沿用上游 7442c5a 控制台：`.nav-item` = icon 方块 + 双行文案 + 激活态渐变底 +
 * 右侧小圆点（`.nav-active-mark`）。
 */

import Link from "next/link";
import { usePathname } from "next/navigation";

import { type OpsMode } from "@/lib/api";

import { LogoMark } from "./Logo";
import { Icon, type IconName } from "./Icon";

export type NavItem = {
  href: string;
  label: string;
  hint: string;
  icon: IconName;
  /** 只有管理员能看到（后端同一口径的 `require_admin` 兜底，直接访问是 403 页） */
  adminOnly?: boolean;
  /** 只有服务器版（`mode === "server"`）显示：单机版没有用户/角色，后端也不注册路由 */
  serverOnly?: boolean;
  /** 单机版下的文案：同一张表在两条产品线里叫法不同（租户 → 客户） */
  singleLabel?: string;
};

export const NAV_ITEMS: NavItem[] = [
  { href: "/", label: "总览", hint: "机器与告警", icon: "grid" },
  { href: "/servers/", label: "服务器", hint: "纳管与凭证", icon: "server" },
  // 业务资产（卡 t_381ea3d6）：应用与服务页——列表 / 详情 / 依赖录入。
  // 放在「服务器」之后、「智能排查」之前：排查要从资产里选目标，属于业务入口这一层。
  // member 也能进（只读），所以不加 adminOnly。
  { href: "/apps/", label: "业务资产", hint: "应用与服务", icon: "task" },
  {
    href: "/users/",
    label: "用户",
    hint: "角色与租户",
    icon: "user",
    adminOnly: true,
    serverOnly: true,
  },
  {
    href: "/tenants/",
    label: "租户",
    singleLabel: "客户",
    hint: "空间与计数",
    icon: "book",
    adminOnly: true,
  },
  { href: "/diagnose/", label: "智能排查", hint: "对话与执行", icon: "spark" },
  { href: "/audit/", label: "审计日志", hint: "谁做了什么", icon: "shield", adminOnly: true },
  { href: "/knowledge/", label: "知识库", hint: "SOP 与案例", icon: "library" },
  {
    // 模型池（卡 t_586205e6 / t_8cc14896）：全局多套模型、同一时刻单选启用，
    // 不按租户也不按产品线划分（docs/垂直Agent数据库-SQLite模式.md §模型配置），
    // 所以不加任何 mode 条件字段——两条产品线都注册 /opsapi/models。
    href: "/settings/",
    label: "模型",
    hint: "全局模型池",
    icon: "bolt",
    adminOnly: true,
  },
];

/** 导航过滤的上下文：两个值都来自 `/opsapi/auth/me`，前端不自己推断。 */
export type NavContext = {
  isAdmin: boolean;
  mode: OpsMode;
};

/**
 * 按 mode + 角色过滤导航，并把单机版文案换过来。
 * `serverOnly` 与 `adminOnly` 是两道独立的门，顺序无关（都是 AND）。
 */
export function visibleNavItems(items: NavItem[], ctx: NavContext): NavItem[] {
  return items
    .filter((item) => !item.adminOnly || ctx.isAdmin)
    .filter((item) => !item.serverOnly || ctx.mode === "server")
    .map((item) =>
      item.singleLabel && ctx.mode === "single"
        ? { ...item, label: item.singleLabel }
        : item
    );
}

function isActive(pathname: string | null, href: string): boolean {
  const path = pathname ?? "/";
  if (href === "/") return path === "/";
  const base = href.replace(/\/$/, "");
  return path === base || path === href || path.startsWith(href);
}

/** 品牌锁：全站点唯一画法（侧栏 / 顶栏 / 登录页 / 启动屏共用 LogoMark） */
export function Brand() {
  return (
    <div className="brand">
      <LogoMark />
      <span className="brand-copy">
        <span className="brand-name">ops-agent</span>
        <span className="brand-sub">运维垂直 Agent</span>
      </span>
    </div>
  );
}

/**
 * 侧栏导航项：图标方块 + 双行文案，激活时带渐变底与右侧圆点。
 * 用 `.nav-item` / `.nav-icon` / `.nav-copy` / `.nav-active-mark` 一整套上游类名。
 */
function NavEntry({ item, active }: { item: NavItem; active: boolean }) {
  return (
    <Link
      href={item.href}
      className={`nav-item${active ? " is-active" : ""}`}
      aria-current={active ? "page" : undefined}
    >
      <span className="nav-icon" aria-hidden="true">
        <Icon name={item.icon} size={18} />
      </span>
      <span className="nav-copy">
        <strong>{item.label}</strong>
        <small>{item.hint}</small>
      </span>
      {active ? <span className="nav-active-mark" aria-hidden="true" /> : null}
    </Link>
  );
}

export function SideNav({
  visibleItems,
  sectionLabel = "工作台",
}: {
  visibleItems: NavItem[];
  sectionLabel?: string;
}) {
  const pathname = usePathname();
  return (
    <nav className="sidebar-nav" aria-label="主导航">
      <span className="nav-label">{sectionLabel}</span>
      {visibleItems.map((item) => (
        <NavEntry
          key={item.href}
          item={item}
          active={isActive(pathname, item.href)}
        />
      ))}
    </nav>
  );
}

/** 底部标签栏：860px 以下把侧栏收进这个（设计三原则之二）。 */
export function TabBar({ visibleItems }: { visibleItems: NavItem[] }) {
  const pathname = usePathname();
  return (
    <nav
      className="tabbar"
      aria-label="主导航"
      style={{ "--tab-count": visibleItems.length } as React.CSSProperties}
    >
      {visibleItems.map((item) => (
        <Link
          key={item.href}
          href={item.href}
          className="tab"
          aria-current={isActive(pathname, item.href) ? "page" : undefined}
        >
          <span className="tab-icon" aria-hidden="true">
            <Icon name={item.icon} size={19} />
          </span>
          {item.label}
        </Link>
      ))}
    </nav>
  );
}
