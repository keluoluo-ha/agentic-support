# Multi-Agent 智能客服架构升级方案 — 文档索引

> 基于对 `ai-agent-love-python` 当前代码的完整走读（2026-12-07），只输出分析与设计，不修改任何业务代码。
> 与项目根目录原有 `GAP_ANALYSIS.md`（Python vs Java 功能对比）无关，该文件未改动。

| # | 文档 | 内容 |
|---|---|---|
| 1 | [PROJECT_ANALYSIS.md](PROJECT_ANALYSIS.md) | 现有项目完整代码分析：目录、调用链、基础设施、情感业务盘点、12 条关键发现 |
| 2 | [CURRENT_ARCHITECTURE.md](CURRENT_ARCHITECTURE.md) | 当前架构图、Single Agent 实际执行时序、工具权限模型、状态与持久化、情感闭环 |
| 3 | [GAP_ANALYSIS.md](GAP_ANALYSIS.md) | 33 项能力逐项判定（复用/改造/新增/停用），10 个特别问题的回答 |
| 4 | [TARGET_ARCHITECTURE.md](TARGET_ARCHITECTURE.md) | Single + Multi 目标架构、Supervisor 职责与调度、两种模式共享矩阵 |
| 5 | [AGENT_DESIGN.md](AGENT_DESIGN.md) | Agent 拆分合理性、推荐 Agent 数量、每个 Agent 的工具/数据/权限、Result Protocol、协作时序 |
| 6 | [INTEGRATION_DESIGN.md](INTEGRATION_DESIGN.md) | Port + Adapter 集成方案、Mock、超时/失败、统一格式、审计 |
| 7 | [MEMORY_AND_STATE_DESIGN.md](MEMORY_AND_STATE_DESIGN.md) | Conversation / Session / Customer Context / Agent State / Task State |
| 8 | [SECURITY_DESIGN.md](SECURITY_DESIGN.md) | 鉴权、客户身份校验、角色×工具矩阵、写操作确认、审计、Supervisor 权限边界 |
| 9 | [TECHNOLOGY_RECOMMENDATIONS.md](TECHNOLOGY_RECOMMENDATIONS.md) | LangGraph / LangChain / LlamaIndex / MCP / Redis / MQ 等逐项评估 |
| 10 | [MIGRATION_ROADMAP.md](MIGRATION_ROADMAP.md) | 9 个阶段（含阶段 0 基础修复）：目标、模块、难点、验收标准、风险 |
| 11 | [ARCHITECTURE_DECISIONS.md](ARCHITECTURE_DECISIONS.md) | 11 条 ADR：备选方案、决策、理由、风险 |
| 12 | [REFACTOR_PROMPT.md](REFACTOR_PROMPT.md) | 可直接复制给编码 Agent 的完整改造 prompt（纪律、阶段任务、验收标准、汇报格式） |

### 阶段汇报

| 阶段 | 文档 | 结论 |
|---|---|---|
| 阶段 1 | [STAGE1_REPORT.md](STAGE1_REPORT.md) | 情感业务整体移除，客服化基础完成 |
| 阶段 2 | [STAGE2_REPORT.md](STAGE2_REPORT.md) | AgentRunner 统一入口 + ContextVar + 角色鉴权修复 |
| 阶段 3 | [STAGE3_REPORT.md](STAGE3_REPORT.md) | 提示词注册表 + Skill 领域拆分 + 记忆治理 + RAG 编排层 |
| 阶段 4 | [STAGE4_REPORT.md](STAGE4_REPORT.md) | RequestContext + Port/Adapter + 业务工具 + 护栏 + 审计表 |
| 阶段 5 | [STAGE5_REPORT.md](STAGE5_REPORT.md) | AgentRegistry + AgentSpec + AgentResult/PlanStep/PlanState + AgentAsTool + 任务层级字段 |
| 阶段 6 | [STAGE6_REPORT.md](STAGE6_REPORT.md) | SupervisorAgent + 结构化路由 + 并行/顺序调度 + `mode` 参数与 plan/agent 事件 + 路由准确率评测 |
| 阶段 7 | [STAGE7_REPORT.md](STAGE7_REPORT.md) | 写操作确认流程（一次性凭据 + 确认端点 + 审计前置）+ CRMAgent |
| 阶段 8 | [STAGE8_REPORT.md](STAGE8_REPORT.md) | ProductAgent + `product_compare` + 商品知识集合拆分 + 商品域/资费域边界修复 |
| 阶段 9 | [STAGE9_REPORT.md](STAGE9_REPORT.md) | 步骤依赖跳过 + 计划版本与 Trace 落库 + 目标 Agent 改派 + WAITING 续跑 + 并行遇确认暂停 + 三项协作指标与 Single/Multi 对比 |
| 阶段 10 | [STAGE10_REPORT.md](STAGE10_REPORT.md) | Bearer 鉴权 + 多进程 MySQL 运行态存储 + 管理端指标 + 离线评测 CI 门禁 + 增量迁移脚本 |

## 核心结论

1. **现状**：一个工程化程度较高的单 Agent 运行时（循环 + Harness + 状态 + 轨迹 + 工具治理 + Skill 路由 + 三层记忆 + RAG + 评测），业务层是情感咨询。存在 4 个必须先修的基础问题：流式路径不注入长期记忆、跨请求无对话历史、角色由客户端参数决定、无身份认证。
2. **目标架构**：Agent-as-Tool 的手写 Supervisor + 3 个 Specialist（CRM / Order & Fulfilment / Product），物流与知识作为共享工具；Single Agent 与 Multi-Agent 共享运行时，执行路径互不引用。不引入 LangGraph 等新框架。
3. **改造顺序**：阶段 0 修基础 → 阶段 1-2 Single 客服化 + Mock 业务工具 → 阶段 3-4 Multi 基础设施 + Supervisor → 阶段 5-6 核心 Specialist → 阶段 7 协作 → 阶段 8 安全/监控/部署。
