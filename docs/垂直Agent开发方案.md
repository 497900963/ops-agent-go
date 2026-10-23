# 垂直 Agent 开发方案（v3 · 2026-10-23）

> 定位：运维类垂直 agent 的**产品开发**文档。
> 流水线搭建（Hermes 协调 + Claude Code 执行）是另一份文档：
> `workspace/goals/claude-code/files/长线开发流水线方案.md` ——
> 本产品的开发过程就跑在那条流水线上。
>
> v3 修订：数据库拆成 SQLite / Postgres 两种模式各一份独立文档；
> SQLite 模式前后端合一（Next.js static export + FastAPI 单进程 serve，`uv pip install` 即装）；
> 部署节改为索引，不再 inline。

## 产品形态

运维类垂直 agent：**界面 + 知识库 + 排查执行能力**。
目标客群（2026-10-23 用户确认）：**大小客户都有**——小客户（散户 1–3 台 VPS）走中央模式；大客户走 B 模式（agent 部署在客户服务器，合规要求）。

## 技术选型

| 项 | 决策 | 依据 |
|---|---|---|
| 语言 | **Python** | 后端 pipeline 型 agent，Python 生态最深；用户全栈 Python；与现有服务一致 |
| Agent SDK | **分阶段**：①自用/验证期**不需要**——Hermes 本体就是 agent runtime（工具调用、SSH 后端、cron、记忆），"垂直"体现在 skill（Markdown 写排查流程）+ 知识库上；②现在开发独立 agent 服务：**Claude Agent SDK（Python 版）首选**——不绑 Anthropic 官方模型，经 `ANTHROPIC_BASE_URL` 可接任何实现 Anthropic Messages 协议的网关（官方网关协议文档确认；WorkBuddy 中转已在 tools 机验证跑通，SenseNova 协议兼容性待实测）；备选 LangGraph（需更细审批卡点/断点续跑时） | SDK 是"起新服务"时用的，不是"给 Hermes 加能力"时用的 |
| Hermes 侧能力 | **skill（Markdown）**，零代码 | 给自有工作流加能力时用 |
| 备选 | Pi（极简 harness，省 token）；DSH 插件（TS，仅当目标生态是 DSH 时） | 暂不启用 |

**分界线**（2026 年框架格局）：后端 pipeline/复杂推理链 → Python；带聊天界面的 Web 应用 → TS。
切换成本低（工具写成纯函数、prompt 不绑框架类型），现在定 Python 不亏。

## 知识库（RAG）

- **向量库（分两种模式，详见两份数据库文档）**：MVP 用 **sqlite-vec**（`pip install` 即装）；规模化迁 **pgvector**（Postgres 扩展）。FAISS 出局（库非数据库，无元数据过滤）；Qdrant 为 pgvector 之后的备选。
- Embedding：sentence-transformers 多语言模型（沿用会员助手标准）；**分块质量比选哪个向量库更重要**。
- 内容：运维 SOP、脚本库、故障排查案例（脱敏）。

## 界面（双轨，用户亲定）

- **自用**：手机飞书（方便）+ `/board/` 看板。Hermes 在飞书里本来就能排查（SSH/terminal 后端），零新增部署。
- **产品化**：独立 Web 页面（2026-10-23 用户亲定：页面要渲染好看，用 Next.js 写）。**SQLite 模式前后端合一**——Next.js static export 打成静态文件，FastAPI 单进程同时 serve 页面 + API，`uv pip install` 即装；**需要 SSR 或规模化时再拆**为双进程（Node 跑前端 + Python 跑后端），前端代码不用改。

### 页面设计（2026-10-23，用户视角：客户买的是"省心"）

1. **总览**：服务器卡片（在线状态、CPU/内存/磁盘）+ 待处理告警——客户打开先看到"机器都好着"。
2. **智能排查**（核心页）：对话框 + 执行时间线；危险操作弹**审批卡**（客户确认才执行）→ 生成排查报告。审批卡 = "没经我同意不动手"的卖点可视化。
3. **任务历史**：每次排查完整记录，可回放、可导出报告——续费/涨价的证据。
4. **审计日志**：每条命令谁、何时、哪台机器、执行了什么、结果——"凭证安全+审计"卖点的承载页。

设计三原则：深色主题（运维惯例）、移动端自适应、执行过程用**时间线**而非纯聊天。
**MVP 先做 1、2、4**；任务历史从排查记录里长出来。

## 架构要求

- **API-first**：agent 能力走 API 暴露，前端只是壳——今天飞书，明天 Web 页面，后端不用重写。
- **部署模式：双模式**（2026-10-23 用户确认大小客户都有）：小客户走**中央通用工具**（agent 在己方 Oracle，SSH 连各客户服务器排查）；大客户走 **B 模式**（agent 部署在客户内网服务器，满足合规/数据不出内网要求）。
- **差异化卖点**（用户让记下）：凭证加密保管、专用运维账号（sudo 指定命令，不拿 root）、全部操作留审计日志——这是涨价资本。

## 部署

部署形态跟着数据库模式走，详见两份数据库文档：
- **SQLite 模式**（MVP）：单文件、零安装，`pip install` 即跑。见《垂直Agent数据库-SQLite模式.md》。
- **Postgres 模式**（规模化）：PostgreSQL + pgvector + Redis；中央模式 apt 装，B 模式 docker-compose 交付。见《垂直Agent数据库-Postgres模式.md》。

## 与流水线文档的关系

- 本文档回答"**做什么、用什么做**"（产品定义与技术选型）。
- 《长线开发流水线方案》回答"**怎么做出来**"（Hermes 拆卡派单验收 → Claude Code 在 Oracle 上执行）。
- 本产品的开发任务，将来以卡的形式建在流水线的看板上跑。
- （2026-10-23 用户确认：数据库按两种模式各写一份独立文档（SQLite 模式 / Postgres 模式）；项目启动后，两份数据库文档一起纳入项目仓库，子员工开工前先读。）

## 待确认

（2026-10-23 已全部闭环：①客户画像=大小客户都有→双模式部署；②Web 页面长期启动运行，不是一次性演示。）

## 资料依据

- Claude Agent SDK（包名/双语言/`query()` API）：https://fast.io/resources/claude-agent-sdk/
- Claude 网关协议（`ANTHROPIC_BASE_URL` 可接任意 Anthropic Messages 网关，"不绑模型"依据）：https://code.claude.com/docs/en/llm-gateway-protocol
- Pi（极简 harness，`pi-ai` 被 DSH 复用）：https://realpython.com/ref/ai-coding-tools/pi/
- 2026 agent 框架格局（Mastra/LangGraph/Vercel AI SDK）：https://www.agentmail.to/blog/best-ai-agent-frameworks-2026
- 向量库评估（pgvector vs FAISS/Qdrant/Chroma 对比）：https://www.bestfreewebresources.com/best-vector-database-local-rag-2026 、https://qdrant.tech/blog/pgvector-tradeoffs/
- Hermes 官方文档（self-improving、20+ 网关平台、6 种 terminal 后端）：https://hermes-agent.nousresearch.com/docs
