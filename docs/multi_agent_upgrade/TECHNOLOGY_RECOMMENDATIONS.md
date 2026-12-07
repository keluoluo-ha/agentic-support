# TECHNOLOGY_RECOMMENDATIONS.md — 技术选型与框架引入建议

> 原则：现有模块能解决的不引入新依赖；每项给出"解决什么问题 / 是否必需 / 现有替代 / 引入成本 / 影响 / 推荐度"。

---

## 1. 依赖现状（`requirements.txt`）

已安装但与 Agent 编排相关的包：`langchain 1.3.14`、`langchain-core 1.4.9`、`langchain-community 0.4.2`、`langchain-openai 1.3.5`、`langchain-postgres 0.0.17`、`langgraph 1.2.9`（含 checkpoint / prebuilt / sdk）、`langsmith 0.10.4`、`openai 2.45`、`dashscope 1.20.3`、`pgvector 0.3.6`、`pika 1.3.2`、`tiktoken`、`tenacity 9.1.4`、`httpx 0.28.1`。

实际在 `app/` 中被 import 的：`langchain_core`（BaseTool、消息）、`langchain_community`（ChatTongyi、TextLoader）、`langchain_postgres`（PGVector）、`openai`、`dashscope`、`sqlalchemy`、`pika`、`tiktoken`（仅索引切分）、`httpx`（间接）。**`langgraph` / `langsmith` / `tenacity` 未被使用。**

---

## 2. 逐项评估

### 2.1 LangGraph

| 项 | 评估 |
|---|---|
| 解决什么问题 | 把 Agent 流程建模为状态图；内置 checkpoint / 持久化 / 人工中断 / 并行分支 / 可视化 |
| 是否必需 | **否**。Supervisor 的"计划 → 调度 → 整合"可以用现有 `BaseAgent` 循环 + `asyncio.gather` 实现；现有 `Harness` 已提供超时、重试、检查点 |
| 现有模块能否替代 | `BaseAgent.run_stream`（循环）、`HarnessLimits`（控制）、`checkpoint_store` + `run_state_store`（恢复）、`WAITING_FOR_HUMAN`（人工中断） |
| 引入成本 | 低（已在依赖中），但**迁移成本高**：需要把 `AgentExecutionState` / `AgentTrace` / `ToolCollection` 映射到 Graph State 与节点，现有 25 个测试文件大部分需要重写 |
| 对现有项目影响 | 大；Single 路径也会被迫改写才能统一 |
| 推荐度 | ★★☆☆☆ —— 暂不引入；当出现"需要跨请求持久化的长流程（如多天工单处理）"时再评估 |

### 2.2 LangChain

| 项 | 评估 |
|---|---|
| 解决什么问题 | 工具协议、消息模型、向量库集成、ChatModel 封装 |
| 是否必需 | 已在用，保持现状即可 |
| 现有用法 | `BaseTool` + `convert_to_openai_function`；`PGVector`；`ChatTongyi`（仅查询改写）；`BaseChatMessageHistory` |
| 建议 | **不扩大使用范围**：不用 `AgentExecutor` / `Runnable` 编排，Agent 循环继续手写；LLM 继续用 `app/llm.py`（OpenAI 兼容 SDK）以保留 token 统计与重试控制 |
| 推荐度 | 维持现状 |

### 2.3 LlamaIndex

| 项 | 评估 |
|---|---|
| 解决什么问题 | 文档索引与检索编排 |
| 是否必需 | 否。现有 `UnifiedRetriever` 已实现多集合、阈值、去重、引用 |
| 引入成本 | 中（新依赖 + 重写检索与评测） |
| 影响 | `evaluation/` 与 `app/rag/eval/` 全部重做 |
| 推荐度 | ★☆☆☆☆ —— 不引入 |

### 2.4 MCP（Model Context Protocol）

| 项 | 评估 |
|---|---|
| 解决什么问题 | 用统一协议把外部工具/数据源暴露给 Agent |
| 是否必需 | 否（当前阶段）。现有 `ToolRegistry` + `BaseTool` 已满足工具治理 |
| 适用场景 | 若未来 CRM / 物流团队以 MCP Server 形式提供能力，可在 Adapter 层接一个 MCP Client，把远端工具映射为 `BaseTool` |
| 引入成本 | 中（新依赖 + 鉴权 + 超时映射） |
| 影响 | 若只在 Adapter 层引入，对 Agent 无影响 |
| 推荐度 | ★★☆☆☆ —— 作为未来选项，不进入当前路线图 |

### 2.5 Vector Database

| 项 | 评估 |
|---|---|
| 现状 | PostgreSQL + pgvector，两个 collection，`UnifiedRetriever` 统一检索 |
| 是否必需 | 是（知识库问答） |
| 建议 | 保留；新增 `cs_knowledge`（客服政策）、`product_knowledge`（产品说明）集合；现有 `rag_knowledge` 的 6 篇文档可迁入 `cs_knowledge`；`love_knowledge` 停用 |
| 注意 | 索引脚本 `vector_store.save_to_pgvector` 使用 `pre_delete_collection=True`，重建索引时会清空集合，需按集合拆分脚本 |
| 推荐度 | 维持现状 + 扩集合 |

### 2.6 Redis

| 项 | 评估 |
|---|---|
| 解决什么问题 | 跨进程共享：取消句柄 `_ACTIVE`、`run_state_store`、`checkpoint_store`；未来可做限流与缓存 |
| 是否必需 | **取决于部署形态**。单 worker 不需要；多 worker / 多副本必需（或用 MySQL 实现） |
| 现有替代 | `AgentRunStateStore` 是 ABC，可直接新增 MySQL 实现（项目已有 MySQL，无新依赖） |
| 引入成本 | 低-中（新服务 + 依赖） |
| 影响 | 三个进程内 store 各加一个实现类 |
| 推荐度 | ★★★☆☆ —— 第 8 阶段按部署需要决定；优先 MySQL 实现，因为项目原则是"复用现有依赖" |

### 2.7 Message Queue（RabbitMQ）

| 项 | 评估 |
|---|---|
| 现状 | 已用于情感关怀事件：发布确认、持久化、DLQ、TTL 延迟、幂等日志 |
| 是否必需 | 是，但**不用于 Agent 编排**（Agent 间通信在请求内完成） |
| 目标用途 | 转人工工单创建、服务完成后的满意度回访、审计异步入库（可选） |
| 改动 | 新增事件类型（`TICKET_CREATED` / `SESSION_COMPLETED`），消费者按类型分发；队列名从 `emotional_care_*` 迁移为 `customer_care_*`（或保留并新增） |
| 推荐度 | 复用 |

### 2.8 其他 Agent 编排框架（AutoGen / CrewAI / OpenManus 等）

| 项 | 评估 |
|---|---|
| 解决什么问题 | 多 Agent 对话 / 角色扮演 / 任务分解 |
| 是否必需 | 否 |
| 影响 | 与自研运行时（状态、轨迹、权限、评测）冲突 |
| 推荐度 | ☆☆☆☆☆ —— 不引入 |

### 2.9 鉴权库

| 项 | 评估 |
|---|---|
| 解决什么问题 | 签发与校验 JWT |
| 是否必需 | 是（企业客服必须鉴权） |
| 选项 | ① 对接企业现有 SSO / 网关（优先，零新依赖，后端只校验网关透传的头）；② `PyJWT`（约 1 个依赖） |
| 推荐 | 先确认企业网关是否已鉴权；若后端自行鉴权则引入 `PyJWT` |
| 推荐度 | ★★★★★（必须有一层鉴权） |

### 2.10 配置校验库（pydantic-settings）

| 项 | 评估 |
|---|---|
| 现状 | `config.py` 模块级 `os.getenv`，`PG_PORT=int(os.getenv("PG_PORT"))` 缺变量即崩 |
| 是否必需 | 否 |
| 建议 | Multi-Agent 需要按 Agent 配置模型与限制，用 `pydantic-settings` 可以少写校验代码；也可以继续用 dataclass |
| 推荐度 | ★★★☆☆ —— 可选 |

### 2.11 可观测性（LangSmith / OpenTelemetry）

| 项 | 评估 |
|---|---|
| 现状 | `langsmith` 已在依赖但未使用；自有 Trace 三张表 + `/traces` 接口 |
| 建议 | 先把自有 Trace 扩展为父子结构并做一个简单的 Trace 查看页；LangSmith 需要外发数据，企业客服场景涉及客户数据，默认不开启 |
| 推荐度 | ★★☆☆☆ |

---

## 3. 汇总表

| 技术 | 必需 | 推荐度 | 进入路线图的阶段 |
|---|---|---|---|
| LangGraph | 否 | ★★ | 不进入 |
| LangChain（现状用法） | 已在用 | 维持 | — |
| LlamaIndex | 否 | ★ | 不进入 |
| MCP | 否 | ★★ | 不进入（未来 Adapter 层可选） |
| pgvector | 是 | 维持 + 扩集合 | 第 1 阶段 |
| Redis | 视部署 | ★★★ | 第 8 阶段（优先 MySQL 实现） |
| RabbitMQ | 是 | 复用 | 第 5-7 阶段（工单事件） |
| 其他编排框架 | 否 | ☆ | 不进入 |
| 鉴权（SSO / PyJWT） | 是 | ★★★★★ | 第 0 / 8 阶段（第 0 阶段先堵住角色参数漏洞） |
| pydantic-settings | 否 | ★★★ | 可选 |

**新增依赖合计：0-1 个（PyJWT，且仅当企业无统一鉴权网关时）。**
