import type { Metadata } from "next";

import KnowledgeView from "./KnowledgeView";

export const metadata: Metadata = { title: "知识库" };

/**
 * 知识库（上游 7442c5a 原有页，2026-10-27 恢复）：SOP / 脚本库 / 故障案例
 * 三类沉淀的入口。后端暂无 `/opsapi/knowledge`，页面先挂信息架构。
 */
export default function KnowledgePage() {
  return <KnowledgeView />;
}
