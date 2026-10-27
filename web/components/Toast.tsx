"use client";

/**
 * 全局 toast 通知（看板卡 t_0b1d548f）。
 *
 * 用户 2026-10-27 给的参照样式：右上角浮层 toast——深色卡片、图标、文案、右上角关闭叉、
 * 可手动关、底部细进度条、数秒自动消失、悬停暂停。三型：error（红叉 + 红条）、
 * success（绿对勾 + 绿条）、warning（黄感叹号 + 黄条）。
 *
 * 这是全站**唯一**的瞬时提示出口：表单 / 操作 / API 错误一律走 `toast.error(err.message)`，
 * 成功类操作走 `toast.success`。错误文案取 `err.message`（即 `detailToMessage` 的结果，
 * t_32ff8d4f 定稿），全站不再出现裸的对象字符串。
 *
 * 设计要点：
 * - 容器固定在右上角（`top:22px; right:22px`），新的在上、向下堆叠，同时最多 5 条，
 *   超出丢弃最旧；
 * - 每条 4.5 秒倒计时，底部 2px 进度条随倒计时收缩，走完自动消失；
 * - 鼠标悬停暂停倒计时（JS 计时 + 进度条同步冻结），移出继续；
 * - 右上角关闭叉可手动关；
 * - 无障碍：容器 `role="status"` + `aria-live="polite"`，错误条 `role="alert"`，
 *   关闭按钮 `aria-label="关闭"`。
 *
 * 纯 React + CSS，不引第三方依赖。`ToastProvider` 挂在根布局（`app/layout.tsx`），
 * 登录页与应用外壳共用同一个出口。
 */

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";

import { Icon, type IconName } from "@/components/Icon";

export type ToastTone = "error" | "success" | "warning";

type ToastItem = {
  id: number;
  tone: ToastTone;
  message: string;
};

type ToastApi = {
  error: (message: string) => void;
  success: (message: string) => void;
  warning: (message: string) => void;
};

const ToastContext = createContext<ToastApi | null>(null);

/** 同时最多可见条数；超出丢弃最旧。 */
const MAX_VISIBLE = 5;
/** 单条自动消失时长（毫秒）。 */
const DURATION_MS = 4500;

const NOOP_API: ToastApi = {
  error: () => undefined,
  success: () => undefined,
  warning: () => undefined,
};

/**
 * 取 toast API。必须在 `ToastProvider` 内调用；Provider 缺失时返回 no-op，
 * 不让页面崩（实际已挂在根布局，登录页与应用页都在内）。
 */
export function useToast(): ToastApi {
  const ctx = useContext(ToastContext);
  return ctx ?? NOOP_API;
}

/** 三型 → 图标 / 强调色 / 底条色的映射（颜色变量来自 globals.css）。 */
const TONE_META: Record<ToastTone, { icon: IconName; className: string }> = {
  error: { icon: "alert", className: "toast-item toast-error" },
  success: { icon: "check", className: "toast-item toast-success" },
  warning: { icon: "info", className: "toast-item toast-warning" },
};

/** 单条 toast：自管倒计时与进度条，悬停暂停。 */
function ToastCard({
  item,
  onClose,
}: {
  item: ToastItem;
  onClose: (id: number) => void;
}) {
  const [paused, setPaused] = useState(false);
  // 剩余时长（毫秒）：暂停时冻结，恢复时接着走，不会因悬停而「白赚」时间。
  const remainingRef = useRef(DURATION_MS);
  // 进度条宽度比例：1 → 0，驱动底部红/绿/黄条收缩。
  const [progress, setProgress] = useState(1);
  const rafRef = useRef<number | null>(null);
  // 后台标签页兜底：rAF 在后台不跑（QA 实测倒计时冻结、toast 永不消失），
  // 用 500ms interval 补走同一个 tick——tick 按真实流逝时间计算，两条驱动叠加是幂等的。
  const intervalRef = useRef<number | null>(null);
  const closedRef = useRef(false);

  // 倒计时驱动：用 rAF 平滑收缩进度条 + 到点自动关。paused 切换时 effect 重跑，
  // 用 remainingRef 接续剩余时长。
  useEffect(() => {
    if (paused) return;

    const start = performance.now();
    const initial = remainingRef.current;

    const tick = () => {
      const elapsed = performance.now() - start;
      const left = Math.max(0, initial - elapsed);
      remainingRef.current = left;
      setProgress(left / DURATION_MS);
      if (left <= 0) {
        if (!closedRef.current) {
          closedRef.current = true;
          onClose(item.id);
        }
        return;
      }
      rafRef.current = requestAnimationFrame(tick);
    };
    rafRef.current = requestAnimationFrame(tick);
    intervalRef.current = window.setInterval(tick, 500);

    return () => {
      if (rafRef.current != null) cancelAnimationFrame(rafRef.current);
      if (intervalRef.current != null) window.clearInterval(intervalRef.current);
    };
  }, [paused, item.id, onClose]);

  const meta = TONE_META[item.tone];
  // error 用 role="alert"（屏幕阅读器立即播报），其余 role="status"
  const role = item.tone === "error" ? "alert" : "status";

  return (
    <div
      className={meta.className}
      role={role}
      onMouseEnter={() => setPaused(true)}
      onMouseLeave={() => setPaused(false)}
    >
      <span className="toast-icon" aria-hidden="true">
        <Icon name={meta.icon} size={16} />
      </span>
      <span className="toast-text">{item.message}</span>
      <button
        aria-label="关闭"
        className="toast-close"
        onClick={() => {
          closedRef.current = true;
          onClose(item.id);
        }}
        type="button"
      >
        <Icon name="close" size={14} />
      </button>
      <span
        className="toast-bar"
        aria-hidden="true"
        style={{ transform: `scaleX(${progress})` }}
      />
    </div>
  );
}

/** 右上角浮层容器：纵向堆叠，aria-live 让新 toast 被读出。 */
function ToastViewport({
  items,
  onClose,
}: {
  items: ToastItem[];
  onClose: (id: number) => void;
}) {
  if (items.length === 0) return null;
  return (
    <div className="toast" role="status" aria-live="polite">
      {items.map((item) => (
        <ToastCard key={item.id} item={item} onClose={onClose} />
      ))}
    </div>
  );
}

export function ToastProvider({ children }: { children: ReactNode }) {
  const [items, setItems] = useState<ToastItem[]>([]);
  const counter = useRef(0);

  const remove = useCallback((id: number) => {
    setItems((prev) => prev.filter((it) => it.id !== id));
  }, []);

  const push = useCallback((tone: ToastTone, message: string) => {
    if (!message) return;
    counter.current += 1;
    const id = counter.current;
    setItems((prev) => {
      const next = [...prev, { id, tone, message }];
      // 同时最多 MAX_VISIBLE 条，超出丢弃最旧（队列头）。
      if (next.length > MAX_VISIBLE) return next.slice(next.length - MAX_VISIBLE);
      return next;
    });
  }, []);

  const api = useMemo<ToastApi>(
    () => ({
      error: (m) => push("error", m),
      success: (m) => push("success", m),
      warning: (m) => push("warning", m),
    }),
    [push],
  );

  return (
    <ToastContext.Provider value={api}>
      {children}
      <ToastViewport items={items} onClose={remove} />
    </ToastContext.Provider>
  );
}
