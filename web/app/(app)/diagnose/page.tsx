import type { Metadata } from "next";

import DiagnoseView from "./DiagnoseView";

export const metadata: Metadata = { title: "智能排查" };

/**
 * 智能排查（docs/垂直Agent开发方案.md §页面设计 2，核心页）：
 * 对话框 + 执行时间线；危险操作弹审批卡（用户确认才执行）→ 生成排查报告。
 *
 * 静态导出（output: 'export'）下没有服务端渲染，页面由浏览器直接调 `/opsapi/tasks`
 * 系列接口：时间线用 SSE 直推（文档 §选型：无 Redis，SSE 直推），
 * 审批走 `POST /opsapi/tasks/{id}/approval`，报告走 `GET /opsapi/tasks/{id}/report`。
 * 页面不做业务判断：步骤状态、危险标记、报告文本全部由后端算好，前端只渲染。
 */
export default function DiagnosePage() {
  return <DiagnoseView />;
}
