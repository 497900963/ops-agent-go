"use client";

/**
 * 应用外壳的导航：桌面左侧栏 / 窄屏底部标签栏共用同一份定义（4 条路由，不合并成单页）。
 *
 * MVP 页面范围依据 docs/垂直Agent开发方案.md §页面设计：总览 / 智能排查 / 审计日志
 * （任务历史从排查记录里长出来，暂不单列入口）。
 * 视觉沿用上游 7442c5a 控制台：icon 方块 + 双行文案 + 激活态渐变底 + 右侧小圆点。
 */

import Link from "next/link";
import { usePathname } from "next/navigation";

import { LogoMark } from "./Logo";
import { Icon, type IconName } from "./Icon";

export type NavItem = { href: string; label: string; hint: string; icon: IconName };

export const NAV_ITEMS: NavItem[] = [
  { href: "/", label: "总览", hint: "机器与告警", icon: "grid" },
  { href: "/diagnose/", label: "智能排查", hint: "对话与执行", icon: "spark" },
  { href: "/audit/", label: "审计日志", hint: "谁做了什么", icon: "shield" },
];

function isActive(pathname: string | null, href: string): boolean {
  const path = pathname ?? "/";
  if (href === "/") return path === "/";
  return path === href || path === href.replace(/\/$/, "") || path.startsWith(href);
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

/** 侧栏导航项：图标方块 + 双行文案，激活时带渐变底与右侧圆点 */
function NavEntry({ item, active }: { item: NavItem; active: boolean }) {
  return (
    <Link
      href={item.href}
      className="nav-item"
      aria-current={active ? "page" : undefined}
    >
      <span className="nav-icon" aria-hidden="true">
        <Icon name={item.icon} size={16} />
      </span>
      <span className="nav-copy">
        <strong>{item.label}</strong>
        <small>{item.hint}</small>
      </span>
      {active ? <span className="nav-active-mark" aria-hidden="true" /> : null}
    </Link>
  );
}

export function SideNav() {
  const pathname = usePathname();
  return (
    <nav className="sidebar-nav" aria-label="主导航">
      <span className="nav-label">工作台</span>
      {NAV_ITEMS.map((item) => (
        <NavEntry key={item.href} item={item} active={isActive(pathname, item.href)} />
      ))}
    </nav>
  );
}

export function TabBar() {
  const pathname = usePathname();
  return (
    <nav className="tabbar" aria-label="主导航">
      {NAV_ITEMS.map((item) => (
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
