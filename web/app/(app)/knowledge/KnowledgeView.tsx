"use client";

/**
 * 知识库（上游 7442c5a 控制台原有页，2026-10-27 按原版构成恢复）：
 * 把 SOP、脚本和故障案例沉淀成下一次的答案。
 *
 * 后端暂无 `/opsapi/knowledge` 接口——本页先挂信息架构（分类卡 + 空状态），
 * 与原版占位形态一致；接口落地后在此处接列表与检索，构成不用再变。
 */

import { Icon } from "@/components/Icon";

const CATEGORIES: Array<{ tag: string; title: string; text: string }> = [
  { tag: "SOP", title: "标准操作流程", text: "把常见故障处理写成可执行步骤。" },
  { tag: "脚本库", title: "可复用命令", text: "按机器和风险等级归档。" },
  { tag: "故障案例", title: "脱敏复盘", text: "从真实事件里长出排查路径。" },
];

export default function KnowledgeView() {
  return (
    <main className="page">
      <div className="page-intro">
        <p>把 SOP、脚本和故障案例沉淀成下一次的答案。</p>
        <div className="intro-actions">
          <span className="badge">
            <span className="mini-dot" aria-hidden="true" />
            信息架构 · 接口待接入
          </span>
        </div>
      </div>

      <section className="panel" aria-label="知识库">
        <div className="panel-head">
          <div>
            <h3>知识库</h3>
            <p>把重复排查沉淀成下一次的答案。</p>
          </div>
          <span className="mini-tag">待接入</span>
        </div>

        <div className="knowledge-grid">
          {CATEGORIES.map((item) => (
            <article className="knowledge-card" key={item.tag}>
              <span className="knowledge-tag">{item.tag}</span>
              <h4>{item.title}</h4>
              <p>{item.text}</p>
            </article>
          ))}
        </div>

        <div className="empty">
          <span className="empty-icon">
            <Icon name="library" size={22} />
          </span>
          <h4 className="empty-title">还没有知识条目</h4>
          <p className="empty-desc">知识库接口尚未接入；当前页面先把信息架构留出来。</p>
        </div>
      </section>
    </main>
  );
}
