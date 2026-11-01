import type { Metadata } from "next";

import OverviewView from "./OverviewView";

export const metadata: Metadata = { title: "总览" };

/**
 * 总览（docs/垂直Agent开发方案.md §页面设计 1）：
 * 服务器卡片（在线状态、CPU/内存/磁盘）+ 待处理告警——用户打开先看到「机器都好着」。
 *
 * 静态导出（output: 'export'）下没有服务端渲染，数据由浏览器直接调
 * `GET /opsapi/overview` 拉取；页面不做业务判断，状态文案与告警全部来自后端。
 */
export default function OverviewPage() {
  return <OverviewView />;
}
