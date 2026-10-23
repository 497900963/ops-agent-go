"use client";

/**
 * 应用外壳的导航：桌面左侧栏 / 移动端底部标签栏共用同一份定义。
 * MVP 页面范围依据 docs/垂直Agent开发方案.md §页面设计：总览 / 智能排查 / 审计日志
 * （任务历史从排查记录里长出来，暂不单列入口）。
 */

import Link from "next/link";
import { usePathname } from "next/navigation";

export type NavItem = { href: string; label: string; icon: string };

export const NAV_ITEMS: NavItem[] = [
  { href: "/", label: "总览", icon: "▦" },
  { href: "/diagnose/", label: "智能排查", icon: "◎" },
  { href: "/audit/", label: "审计日志", icon: "≡" },
];

function isActive(pathname: string | null, href: string): boolean {
  const path = pathname ?? "/";
  if (href === "/") return path === "/";
  return path === href || path === href.replace(/\/$/, "") || path.startsWith(href);
}

export function Brand() {
  return (
    <div className="brand">
      <span className="brand-mark" aria-hidden="true">
        OA
      </span>
      <span>
        <span className="brand-name">ops-agent</span>
        <br />
        <span className="brand-sub">运维垂直 Agent</span>
      </span>
    </div>
  );
}

export function SideNav() {
  const pathname = usePathname();
  return (
    <nav className="nav" aria-label="主导航">
      {NAV_ITEMS.map((item) => (
        <Link
          key={item.href}
          href={item.href}
          className="nav-item"
          aria-current={isActive(pathname, item.href) ? "page" : undefined}
        >
          <span className="nav-icon" aria-hidden="true">
            {item.icon}
          </span>
          {item.label}
        </Link>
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
            {item.icon}
          </span>
          {item.label}
        </Link>
      ))}
    </nav>
  );
}
