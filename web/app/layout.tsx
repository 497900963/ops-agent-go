import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "ops-agent · 运维控制台",
  description: "运维垂直 Agent：总览、智能排查、任务历史与审计日志。",
};

export default function RootLayout({
  children,
}: Readonly<{ children: React.ReactNode }>) {
  return (
    <html lang="zh-CN">
      <body>{children}</body>
    </html>
  );
}
