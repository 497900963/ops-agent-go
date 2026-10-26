import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "ops-agent · 运维控制台",
  description: "运维垂直 Agent：总览、智能排查、任务历史与审计日志。",
  icons: {
    icon: "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect width='32' height='32' rx='8' fill='%230b1420'/%3E%3Cpath d='M9 21V13M16 21V9M23 21V16' stroke='%2338bdf8' stroke-width='3' stroke-linecap='round'/%3E%3C/svg%3E",
  },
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
