import type { Metadata, Viewport } from "next";

import { BootScreen } from "@/components/BootScreen";
import { ToastProvider } from "@/components/Toast";

import "./globals.css";

/**
 * 根布局：只放 html/body 与全局样式。
 * 带导航外壳的页面在 app/(app)/layout.tsx；登录页不套外壳（app/login）。
 */
export const metadata: Metadata = {
  title: {
    default: "ops-agent · 运维垂直 Agent",
    template: "%s · ops-agent",
  },
  description: "运维垂直 Agent：总览、智能排查、审计日志。",
  applicationName: "ops-agent",
};

export const viewport: Viewport = {
  width: "device-width",
  initialScale: 1,
  themeColor: "#060a11",
  colorScheme: "dark",
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="zh-CN">
      <body>
        <BootScreen />
        {/* 全局 toast 出口（卡 t_0b1d548f）：挂在根布局，登录页与应用外壳共用同一份。 */}
        <ToastProvider>{children}</ToastProvider>
      </body>
    </html>
  );
}
