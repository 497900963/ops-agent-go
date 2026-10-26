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

### 两个交付形态（2026-10-26 定稿）

**一套代码，用 `OPS_AGENT_MODE` 区分，不拆 git 分支。**

| | **单机版 `single`** | **服务器版 `server`** |
|---|---|---|
| 谁用 | 运维工程师自己，装在自己电脑上 | 客户内网部署一套，客服/运维团队多人用 |
| 部署 | `install.sh` 一条命令（uv tool install → init-db → 建 admin → serve），无任何中间件 | `docker compose up -d`（app + postgres/pgvector） |
| 数据库 | SQLite 单文件（`~/.ops-agent/ops-agent.db`） | PostgreSQL + pgvector，RLS 数据库层强制隔离 |
| 登录 | 有，一个内置账号（防别人访问） | 有，多用户 |
| 用户 / 角色 | 无（单用户，不暴露用户管理） | `admin` / `member`；只有 admin 能加服务器；**角色 → 服务器授权** |
| 租户含义 | **客户**：一个运维管多个客户，每个客户一组服务器；切换客户即切换可见范围 | **业务分组**：同一客户内网按业务系统分（如 CRM / ERP / OA），每组挂对应服务器 |
| 隔离强度 | 客户 id 过滤（应用层 `WHERE`） | 租户 id + **RLS**（数据库层） |
| 模型 | 全局模型池（多套、单选启用） | 同左（全局，不按租户） |
| 知识库 | **共享**：所有客户/分组共用一套 SOP 与案例 | 同左 |
| 并发 | 可同时开多个会话，每个会话只访问当前选中客户的机器 | 多人多会话，按角色授权范围 |
| 运维责任 | 用户自己（我们只交付安装器） | **我们自己运维**（远程升级、排障） |

**共用（约 90%）**：服务器管理（含凭证 age 加密）、排查引擎、安全闸门、知识库、审计日志、总览采集、报告与证据。

**注意**：早期文档把两种模式叫「中央模式 / B 模式」，那是**部署位置**的划分；上面这两个是**产品形态**的划分，两者正交——
单机版可以连客户公网机器（中央），服务器版就是 B 模式内网部署。

## 技术选型

| 项 | 决策 | 依据 |
|---|---|---|
| 语言 | **Python** | 后端 pipeline 型 agent，Python 生态最深；用户全栈 Python；与现有服务一致 |
| Agent SDK | **分阶段**：①自用/验证期**不需要**——Hermes 本体就是 agent runtime（工具调用、SSH 后端、cron、记忆），"垂直"体现在 skill（Markdown 写排查流程）+ 知识库上；②现在开发独立 agent 服务：**LangGraph 首选**——2026-10-26 用户确认「定位问题必须由模型自己排查」，即 planner 由 LLM 驱动、按工具结果决定下一步，不是固定 DAG。选它的判据正是原文档给它的括号：「需更细审批卡点/断点续跑时」——我们的核心卖点就是这两条：危险命令挂审批卡等人（可能跨小时、跨进程重启），每一步要落 task_steps 可回放。`interrupt()` + SQLite checkpointer（`thread_id` = tasks.id）直接对上，不需要 Redis。**Claude Agent SDK 降为「无人工中断的一次性任务」场景**：它的 session 在进程内，人工审批跨小时与重启续跑是弱项。模型客户端（Messages / Chat Completions）单独一层，用 httpx + 自写 SSE 适配，不引 anthropic/openai 官方 SDK | SDK/框架是"起新服务"时用的，不是"给 Hermes 加能力"时用的 |
| Hermes 侧能力 | **skill（Markdown）**，零代码 | 给自有工作流加能力时用 |
| 备选 | Pi（极简 harness，省 token）；DSH 插件（TS，仅当目标生态是 DSH 时） | 暂不启用 |

**分界线**（2026 年框架格局）：后端 pipeline/复杂推理链 → Python；带聊天界面的 Web 应用 → TS。
切换成本低（工具写成纯函数、prompt 不绑框架类型），现在定 Python 不亏。

## 知识库（RAG）

- **向量库（分两种模式，详见两份数据库文档）**：MVP 用 **sqlite-vec**（`pip install` 即装）；规模化迁 **pgvector**（Postgres 扩展）。FAISS 出局（库非数据库，无元数据过滤）；Qdrant 为 pgvector 之后的备选。
- Embedding：sentence-transformers 多语言模型（沿用会员助手标准）；**分块质量比选哪个向量库更重要**。
- 内容：运维 SOP、脚本库、故障排查案例（脱敏）。
- **共享，不按租户隔离**（2026-10-26 用户定）：所有客户/业务分组共用同一套知识库——
  运维的经验本来就该复用；单机版里就是「这个运维的 SOP 库」，服务器版里就是「这个客户的 SOP 库」。
  实现上 `kb_chunks.tenant_id` 列保留但不再参与过滤（统一写共享池），以后要拆租户再说。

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

## 排查引擎（2026-10-26 定：模型自己定位）

用户明确：**运维定位问题必须由模型自己排查**，不是关键词规则表。所以 planner 由 LLM 驱动：
看现场 → 判断 → 决定下一个命令 → 看结果 → 再判断，直到能下结论或需要动手。

**工具集**（就这几个，别膨胀）

| 工具 | 作用 | 闸门 |
|---|---|---|
| `run_readonly(cmd)` | 跑只读命令（复用 SshExecutor / LocalExecutor） | **只读白名单放行**，白名单外一律转 `propose_fix` + 审批卡 |
| `read_file(path, n)` | 看日志尾巴（等价 `tail -n`） | 同上 |
| `kb_search(q)` | 查 SOP / 历史案例（sqlite-vec） | — |
| `propose_fix(cmd)` | 提议动手 | **必挂审批卡**，未批准不执行 |
| `finish(report)` | 收尾出报告 | — |

**编排**：LangGraph `StateGraph`；`thread_id` = `tasks.id`；危险操作走 `interrupt()`，人批准后从检查点续跑；
checkpointer 用 SQLite（不引 Redis）。服务重启、盒子挂起后仍能续。

**四条硬约束**

1. **证据绑定**：报告里每条结论必须能点回「哪条命令、哪段输出」。模型输出结构化
   `{结论, 证据:[step_id, 输出片段]}`，校验片段真在该步输出里，否则该结论判无效。
2. **上下文成本**：工具层截断输出（头 50 行 + 尾 200 行 + 总行数），需要细节再定向取。
3. **可测性**：录制回放——真实会话逐步落盘，回放时喂录制好的模型输出，断言工具调用序列与审批行为。
4. **降级**：没配模型 / 模型不可用 → 退回规则表（`diagnose.py` 现有实现），保证「至少还能查」。

**边界**（2026-10-26 用户定：上生产服务器越安全越好）：闸门是**白名单**，不是黑名单。
只读白名单内的命令免审批直接执行；**白名单外的一切必须走 `propose_fix` + 审批卡**，未批准不执行
（黑名单命中也在内）。判定按 shell 语法分段逐段进行——任一段不在白名单即整条需审批，
管道与重定向不能绕过（`df -h | bash`、`cat x > /etc/y`、`df -h; rm -rf /var/log`）。
`DANGEROUS_RULES` 黑名单保留，但只用来给审批卡写更具体的风险文案（「这是删除，不可恢复」），
**不再作为放行依据**：想给某个命令免审批，必须把命令位加进白名单并补一条测试，而不是改黑名单。
LLM 只能「建议」，无权跳过审批；这条不随模型能力提升而放宽。

**报告口径**（2026-10-26 用户定）：排查结束的**报告正文用模板生成**（确定性、可测、省 token），
结论必须绑证据；想要更自然的叙述，由用户在对话框里**按需让 LLM 生成**，那份文本单独标注为「AI 生成」，
不替换模板报告、不参与证据校验。

## 服务器接入（怎么连客户的机器）

**登记字段**（`servers` 表）：`name`（别名，如「生产-web-01」）、`host`（IP 或域名）、
`port`（默认 22）、`ssh_user`（专用运维账号）。**不存明文密码/私钥**——凭证单独进 `credentials` 表，
age 加密后只存密文。

**凭证二选一**（`credentials.kind`）：

| kind | 用法 | 建议 |
|---|---|---|
| `ssh_key` | SSH 私钥（可带 passphrase） | **推荐**。私钥解密后落 0600 临时文件，`ssh -i` 用完立即删 |
| `password` | 登录密码 | 兼容客户只给密码的场景。走 `sshpass -e`（环境变量），不进 argv、不进 ps |

**连接方式**：直接调系统 `ssh` 客户端（不引 paramiko，少一个重依赖），参数固定
`BatchMode=yes`（无人值守，不弹提示）、`ConnectTimeout`、`IdentitiesOnly=yes`（不误用 agent 主机自己的密钥）。

**主机指纹**：当前是 TOFU（`StrictHostKeyChecking=accept-new`）——首次自动信任，之后指纹变了会拒绝。
登记服务器时可选录入指纹，或在页面展示「首次连接的指纹」供人工确认；这条是后续可加固项。

**前提**：目标机开放 SSH；建议客户提供**专用运维账号 + sudo 白名单**（只允许指定命令），不拿 root——
这正是文档里的卖点之一。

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

### 二期再议（2026-10-26 用户：先保留）

- **远程运维通道**：服务器版「我们自己运维」，但当前只能客户主动开放 SSH 才连得上。
  二期要设计一条反向通道（部署时下发一次性密钥 / 客户机主动外连我们的控制端 / 其他方案），
  用于远程升级与排障。本期不做，先靠「升级命令 + 客户 IT 执行」顶着。
- **主机指纹加固**：现在是 TOFU（`StrictHostKeyChecking=accept-new`）。二期可做登记时录入指纹、
  或首次连接在页面弹指纹让客户确认。
- **知识库按租户拆**：现在共享；若将来客户要求数据隔离，`kb_chunks.tenant_id` 列还在，改回过滤即可。

## 资料依据

- Claude Agent SDK（包名/双语言/`query()` API）：https://fast.io/resources/claude-agent-sdk/
- Claude 网关协议（`ANTHROPIC_BASE_URL` 可接任意 Anthropic Messages 网关，"不绑模型"依据）：https://code.claude.com/docs/en/llm-gateway-protocol
- Pi（极简 harness，`pi-ai` 被 DSH 复用）：https://realpython.com/ref/ai-coding-tools/pi/
- 2026 agent 框架格局（Mastra/LangGraph/Vercel AI SDK）：https://www.agentmail.to/blog/best-ai-agent-frameworks-2026
- 向量库评估（pgvector vs FAISS/Qdrant/Chroma 对比）：https://www.bestfreewebresources.com/best-vector-database-local-rag-2026 、https://qdrant.tech/blog/pgvector-tradeoffs/
- Hermes 官方文档（self-improving、20+ 网关平台、6 种 terminal 后端）：https://hermes-agent.nousresearch.com/docs
