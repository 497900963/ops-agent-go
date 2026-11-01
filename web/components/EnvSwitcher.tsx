"use client";

/**
 * 顶栏「租户」切换器（看板卡 t_139f5317）。
 *
 * 口径变更（2026-10-31 用户拍板）：**切换按租户走，不是环境**。顶栏下拉列的是租户，
 * 切换后整个空间（环境列表、服务器、审计、总览）都换成那个租户；「环境」是租户内的
 * 分组，用页面级筛选（卡 t_f0e519d0，在 /servers 页内），**不放进顶栏**。
 *
 * 数据源 `GET /opsapi/tenants`（admin only）：admin 能看到全部租户；member 拿 403 时
 * 降级为只读显示「租户 #N」（member 只属于自己那个租户，切换器对它没意义）。
 *
 * 切换动作复用 lib/api 的 `setActiveCustomerId`（本地记忆 + best-effort
 * `POST /session/tenant`，接口缺失由后端卡补，不打断 UI）——**不改 URL、不跳首页**，
 * 当前页面原地换数据（各页订阅 `onActiveCustomerChange` 重拉）。
 *
 * 验收口径：
 * - 顶栏下拉列出租户，当前项有勾选标记（`✓`）；
 * - 只有一个可见租户时不显示下拉（避免多余控件），但仍显示租户名；
 * - 切换后 URL 不变、当前页面不跳回首页；刷新仍是切换后的租户（localStorage 持久）。
 *
 * 视觉沿用现有深色顶栏：`.tenant-switcher` / `.tenant-switcher-trigger` /
 * `.tenant-menu` / `.tenant-menu-item`（见 globals.css），移动端自适应。
 */

import Link from "next/link";
import { useCallback, useEffect, useRef, useState } from "react";

import {
  activeCustomerId,
  apiFetch,
  authMe,
  listCustomers,
  onActiveCustomerChange,
  setActiveCustomerId,
  type Customer,
} from "@/lib/api";
import { Icon } from "./Icon";

export function EnvSwitcher() {
  const [tenants, setTenants] = useState<Customer[]>([]);
  const [activeId, setActiveId] = useState<number | null>(null);
  const [sessionTenantId, setSessionTenantId] = useState<number | null>(null);
  const [open, setOpen] = useState(false);
  const [loading, setLoading] = useState(true);
  const [sessionChecked, setSessionChecked] = useState(false);
  const rootRef = useRef<HTMLDivElement>(null);

  // 初始：读本地记忆 + 订阅跨页面切换 + 拉租户列表 + 取会话租户 id。
  useEffect(() => {
    let cancelled = false;
    setActiveId(activeCustomerId());
    const unsubscribe = onActiveCustomerChange((id) => setActiveId(id));
    authMe()
      .then((body) => {
        if (!cancelled && body) setSessionTenantId(body.user.tenant_id);
      })
      .catch(() => undefined)
      .finally(() => {
        if (!cancelled) setSessionChecked(true);
      });
    // admin 才能读 /tenants；member 拿 403 就按「无列表」处理，降级只读。
    listCustomers()
      .then((list) => {
        if (!cancelled) setTenants(list);
      })
      .catch(() => undefined)
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
      unsubscribe();
    };
  }, []);

  // 点击外部关闭下拉。
  useEffect(() => {
    if (!open) return;
    const onClick = (event: MouseEvent) => {
      if (rootRef.current && !rootRef.current.contains(event.target as Node)) {
        setOpen(false);
      }
    };
    document.addEventListener("mousedown", onClick);
    return () => document.removeEventListener("mousedown", onClick);
  }, [open]);

  async function switchTo(tenantId: number) {
    setOpen(false);
    // best-effort：写本地 + 广播 + 通知后端换会话作用域；不改 URL、不跳页面。
    void setActiveCustomerId(tenantId);
  }

  /** 当前选中项：优先本地记忆 id，否则会话租户 id（未显式选过时高亮它）。 */
  const activeResolved = activeId ?? sessionTenantId;

  /** 按钮上显示的名字：选中租户名，找不到则回退「租户 #N」。 */
  const displayName = useCallback(
    (resolved: number | null): string => {
      if (resolved != null) {
        const found = tenants.find((t) => t.id === resolved);
        if (found) return found.name;
      }
      // 只有一个租户时直接显示它的名字（验收：无下拉仍显示环境名）。
      if (tenants.length === 1) return tenants[0].name;
      if (resolved != null) return `租户 #${resolved}`;
      return "全部租户";
    },
    [tenants],
  );

  // 数据未到：显示会话租户占位，不渲染控件。
  if (loading && tenants.length === 0) {
    return (
      <div className="tenant-switcher" aria-busy="true">
        <span className="tenant-switcher-name">租户 #—</span>
      </div>
    );
  }

  // 首次登录无租户（系统还没初始化）：顶栏显示「未初始化」并引导去 /setup（卡 t_e4cc8ff8）。
  // 前提是会话租户也确认为空（member 拿 403 时 tenants 为空但会话租户非空，不算无租户）。
  if (!loading && sessionChecked && tenants.length === 0 && sessionTenantId == null) {
    return (
      <div className="tenant-switcher">
        <Link
          className="tenant-switcher-uninit"
          href="/setup/"
          title="系统未初始化，去首次配置"
        >
          <Icon name="alert" size={14} />
          <span className="tenant-switcher-name">未初始化</span>
        </Link>
      </div>
    );
  }

  // 只有一个可见租户（或 admin 之外拿不到列表）：不显示下拉，只显示名字。
  const showMenu = tenants.length > 1;

  return (
    <div className="tenant-switcher" ref={rootRef}>
      {showMenu ? (
        <>
          <button
            aria-expanded={open}
            aria-haspopup="listbox"
            className="tenant-switcher-trigger"
            onClick={() => setOpen((v) => !v)}
            title="切换租户（整个空间跟着换）"
            type="button"
          >
            <Icon name="book" size={14} />
            <span className="tenant-switcher-name">{displayName(activeResolved)}</span>
            <Icon name="chevron" size={14} />
          </button>
          {open ? (
            <ul className="tenant-menu" role="listbox" aria-label="切换租户">
              {tenants.map((tenant) => {
                const isActive = tenant.id === activeResolved;
                return (
                  <li key={tenant.id} role="option" aria-selected={isActive}>
                    <button
                      className={`tenant-menu-item${isActive ? " is-active" : ""}`}
                      onClick={() => void switchTo(tenant.id)}
                      type="button"
                    >
                      <span className="tenant-menu-mark" aria-hidden="true">
                        {isActive ? <Icon name="check" size={14} /> : null}
                      </span>
                      <span className="tenant-menu-copy">
                        <strong>{tenant.name}</strong>
                        <small>
                          租户 #{tenant.id} · {tenant.servers} 台机器
                        </small>
                      </span>
                    </button>
                  </li>
                );
              })}
            </ul>
          ) : null}
        </>
      ) : (
        <span className="tenant-switcher-name" title="当前租户">
          {displayName(activeResolved)}
        </span>
      )}
    </div>
  );
}
