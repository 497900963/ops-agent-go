import type { Metadata } from "next";

import AuditLogView from "./AuditLogView";

export const metadata: Metadata = { title: "审计日志" };

/**
 * 审计日志（docs/垂直Agent开发方案.md §页面设计 4）：
 * 每条命令：谁、何时、哪台机器、执行了什么、结果——「凭证安全 + 审计」卖点的承载页。
 *
 * 静态导出（output: 'export'）下没有服务端渲染，列表由浏览器直接调
 * `GET /opsapi/audit-logs`（只读）拉取；页面本身没有任何修改/删除入口。
 */
export default function AuditPage() {
  return <AuditLogView />;
}
