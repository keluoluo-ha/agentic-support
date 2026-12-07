# MIGRATION_ROADMAP.md — 从当前项目升级到目标系统的实施路线图

> 本文不给出工期承诺（无代码依据的工作量估算不可靠），改用"复杂度 / 优先级 / 依赖 / 验收标准 / 风险"描述每个阶段。每个阶段结束都必须：① 现有测试全部通过；② 离线评测报告与基线对比无退化。

---

## 0. 总览与推荐顺序

```mermaid
flowchart LR
    P0["阶段 0<br/>基础修复"] --> P1["阶段 1<br/>Single Agent 客服化"]
    P1 --> P2["阶段 2<br/>业务 Tools + Service Layer（Mock）"]
    P2 --> P3["阶段 3<br/>Multi-Agent 基础设施"]
    P3 --> P4["阶段 4<br/>Supervisor"]
    P4 --> P5["阶段 5<br/>CRM + Order 核心 Specialist"]
    P5 --> P6["阶段 6<br/>Product Agent + 知识集合"]
    P6 --> P7["阶段 7<br/>协作：并行 / 复杂任务 / 失败恢复"]
    P7 --> P8["阶段 8<br/>安全 / 监控 / 评测 / 部署"]
```

| 阶段 | 复杂度 | 优先级 | 可独立交付 | 主要风险 |
|---|---|---|---|---|
| 0 基础修复 | 低 | P0 | 是 | 流式路径接通记忆后 token 增加 |
| 1 Single 客服化 | 中 | P0 | 是（最小可用客服） | 提示词质量 |
| 2 Tools + Service Layer | 中 | P0 | 是 | Mock 与真实行为偏差 |
| 3 Multi 基础设施 | 中 | P1 | 否（为 4-6 铺路） | 过度设计 |
| 4 Supervisor | 高 | P1 | 是 | 路由/计划准确率 |
| 5 CRM + Order Specialist | 中 | P1 | 是 | 数据归属校验遗漏 |
| 6 Product + 知识集合 | 低 | P2 | 是 | 索引脚本误删集合 |
| 7 协作与恢复 | 高 | P2 | 是 | 并行下 token 与延迟 |
| 8 安全 / 监控 / 评测 / 部署 | 中 | P1（安全部分应前移） | 是 | 企业鉴权方案未定 |

**兼容性策略**：阶段 0-2 只新增文件或做向后兼容的参数扩展；`SupportAgent` 与情感路由在第 1 阶段通过配置开关停用，但文件保留。前端在第 1 阶段之前无需改动（`mode` 缺省为 `single`，SSE 原事件不变）。

---

## 阶段 0：基础修复（不改变业务）

| 项 | 内容 |
|---|---|
| 目标 | 修复 PROJECT_ANALYSIS §7 中 F1-F4、F5、F7，让后续阶段建立在正确的运行时之上 |
| 涉及模块 | `agent/base.py`、`agent/toolcall_agent.py`、`llm.py`、`controller/manus_controller.py`、`memory/manager.py`、`chatmemory/MySQLChatMemory.py`、`app/main.py` |
| 新增 | 无（或 `AgentRunner` 雏形，见阶段 1） |
| 修改 | ① `run_stream()` 在 `on_user_input` 后调用 `load_memory_context()`；② `ToolCallAgent.__init__(..., llm=None)`，`llm or LLM()`；③ `LLM(model=config.LLM_MODEL_NAME)`；④ `chat_stream` 的 `role` 改为只接受服务端推导（过渡方案：删除 `role` query 参数，固定 `member`，直到第 8 阶段接入鉴权）；⑤ `AgentRunner` 在请求开始按 `chatId` 加载历史、结束写回 |
| 复用 | `MySQLChatMemory`、`BudgetedMemory`、`MemoryManager` |
| 技术难点 | 历史预填与 `BudgetedMemory` 的"保首轮"逻辑配合（首轮应是本次会话的首轮，而非本次请求的首条） |
| 依赖条件 | 无 |
| 验收标准 | ① 同一 `chatId` 连续两次请求，第二次模型可见第一次的问答；② 流式请求的 Trace 中出现 `MEMORY_CONTEXT` 步骤；③ 传 `role=developer` 不再获得 `terminal`；④ 全部现有测试通过；评测报告与基线一致 |
| 主要风险 | token 用量上升（历史 + 画像进入上下文），需观察评测中的 `total_tokens` |

---

## 阶段 1：Single Agent 客服化

| 项 | 内容 |
|---|---|
| 目标 | 原 Agent 成为独立客服 Agent，能用知识库回答客服问题，不依赖任何 Multi-Agent 模块 |
| 涉及模块 | `agent/support_agent.py`、`prompts.py`、`skills/*`、`tools/RAGSearchTool.py`、`rag/retriever.py`、`evaluation/agent_eval_dataset.json`、`app/main.py` |
| 新增 | `app/agents/customer_service_agent.py`、`prompts/customer_service.py`、`skills/customer_service/{account_billing,order_inquiry,after_sales,product_consult}/`、`app/agents/factory.py`（最小版：只构造 Single） |
| 修改 | `RAGSearchTool` 描述与 `status → category`；`UnifiedRetriever.COLLECTION_LABELS` 增加 `cs_knowledge`；`main.py` 用 `FEATURE_EMOTIONAL_CARE` 开关控制情感路由 |
| 复用 | `ToolCallAgent`、Harness、Trace、Skill 框架、`UnifiedRetriever` |
| 技术难点 | 客服提示词的"先查后答 / 不编造 / 转人工"边界写法；Skill 关键词覆盖客服意图 |
| 依赖条件 | 阶段 0 |
| 验收标准 | ① 20 条以上客服用例（账号、资费、退换、产品 FAQ、闲聊、越界请求）通过率 ≥ 原情感用例通过率；② 越界请求（"帮我改价格"）正确拒绝或转人工；③ `SupportAgent` 与情感路由可通过配置完全关闭且服务正常启动；④ 前端不改代码可正常对话 |
| 主要风险 | 评测集重建工作量；DashScope 账期不稳定时 Judge 降级（评测框架已支持） |

---

## 阶段 2：业务 Tools 与 Service Layer（Mock）

| 项 | 内容 |
|---|---|
| 目标 | 客户 / 订单 / 物流 / 商品查询能力进入 Single Agent，数据来自 Mock；为真实系统替换预留接口 |
| 涉及模块 | 新增 `app/services/business/`（ports、adapters、fixtures、context）；`app/tools/business/`；`tools/registry.py`（元数据字段、角色矩阵）；`agents/factory.py`（装配业务工具） |
| 新增 | 5 个 Port、4 个 Mock Adapter、`RequestContext`、约 12 个业务工具、`ConfirmationService`（只读阶段可先占位）、`business_audit_log` 表 |
| 修改 | `ToolMetadata` 增加 `data_scope`、`requires_confirmation`；`ROLE_TOOLS` 改为客服角色矩阵 |
| 复用 | `BaseTool`、`ToolRegistry`、`ToolCollection`、`Harness` 的超时/重试 |
| 技术难点 | `RequestContext` 如何从 `ToolCallAgent` 传到工具（不进入 LLM 参数）：建议通过工具实例的 `set_context(ctx)` 在每次执行前注入，或 `contextvars` |
| 依赖条件 | 阶段 1 |
| 验收标准 | ① Single Agent 能回答"我的订单到哪了 / 这个商品有货吗 / 我的会员等级"；② 查询不属于自己的订单返回权限错误且不泄露订单存在性；③ 每个工具有单测（Mock Port）；④ 替换为 `Http*Adapter` 的配置开关存在（实现可为空壳） |
| 主要风险 | `ToolCallAgent.act()` 与 `Harness._invoke_tool` 调用 `ToolCollection.execute(name, args)`，需要扩展为可携带上下文——改动点在 `tool_collection.execute` 签名（向后兼容加可选参数） |

---

## 阶段 3：Multi-Agent 基础设施

| 项 | 内容 |
|---|---|
| 目标 | 建立 Agent Registry、Result Protocol、Agent-as-Tool、父子状态/轨迹，不包含真正的 Supervisor |
| 涉及模块 | 新增 `app/agents/{registry,protocol,agent_as_tool,specs/}`；修改 `agent/state.py`、`trace.py`、`trace_store.py`、`task_store.py`、`scripts/migration_s4_agent_hierarchy.sql` |
| 新增 | `AgentRegistry`、`AgentSpec`、`AgentResult`、`PlanStep`、`AgentAsTool`、`StepKind.PLAN` |
| 修改 | `AgentExecutionState` 增加 `root_task_id / parent_task_id / mode`；`AgentTrace` 同步；`agent_task` / `agent_trace` 增加 `root_task_id`、`parent_task_id`、`plan_json` 列（幂等 ALTER，参照 `trace_store._ensure_session_role_column` 的写法） |
| 复用 | `SkillRegistry` / `SkillMetadata` 的模式；`Harness`、`Trace`、`TaskStore` |
| 技术难点 | 子 Agent 的 `AgentResult` 如何从 `terminate` 的字符串返回值转为结构化（约定 `terminate` 返回 JSON 文本，`AgentAsTool` 反序列化）；子 Harness 的超时预算传递 |
| 依赖条件 | 阶段 2 |
| 验收标准 | ① 用 FakeSpecialist（FakeLLM 驱动）通过 `AgentAsTool` 调用，返回合法 `AgentResult`；② 子 Trace 带正确的 `parent_task_id`，`GET /traces?rootTaskId=` 能聚合；③ Single 路径测试全部不受影响 |
| 主要风险 | 过度设计；保持 Registry 只做元数据与构造，不引入插件系统 |

---

## 阶段 4：Supervisor Agent

| 项 | 内容 |
|---|---|
| 目标 | `mode=multi` 可用：计划 → 调度 → 整合；先支持串行与并行只读查询 |
| 涉及模块 | 新增 `app/agents/supervisor.py`、`prompts/supervisor.py`；修改 `agents/factory.py`（按 mode 分流）、`controller/manus_controller.py`（`mode` 参数、新 SSE 事件）、`run_state_store`（Supervisor 等待确认） |
| 新增 | `SupervisorAgent(BaseAgent)`、SSE 事件 `plan` / `agent` |
| 修改 | `chat_stream` 增加 `mode: str = "single"`；`AgentRunner` 统一两条路径的构造/持久化 |
| 复用 | `BaseAgent` 主循环骨架、`Harness`、`LLM.ask_tool_stream`（整合阶段流式输出） |
| 技术难点 | `act()` 中的并行调度与 Trace 记录顺序；整合阶段 LLM 失败时的降级拼接 |
| 依赖条件 | 阶段 3 |
| 验收标准 | ① 单域问题路由到正确 Specialist（评测集路由准确率 ≥ 90%，只读 Mock 数据）；② 两步无依赖问题并行执行，总耗时 < 串行之和；③ 某个 Specialist 失败时最终回复明确说明；④ `mode` 缺省仍为 Single，前端不传 `mode` 行为不变 |
| 主要风险 | 路由错误（选错 Specialist）；延迟与 token 高于 Single——需要评测对比两种模式 |

---

## 阶段 5：CRM Agent 与 Order & Fulfilment Agent

| 项 | 内容 |
|---|---|
| 目标 | 两个核心 Specialist 上线，并打通写操作确认流程与审计 |
| 涉及模块 | `app/agents/specs/{crm_agent,order_agent}.yaml`、对应提示词、`tools/business/*`、`ConfirmationService`、`app/audit/`、RabbitMQ 工单事件 |
| 新增 | `CRMAgent` / `OrderFulfilmentAgent` 装配、`confirm_action` 工具、`POST /api/ai/manus/confirm/{token}`、`TICKET_CREATED` 事件 |
| 修改 | `manus_controller` SSE 增加 `confirm` 事件；`mq/event.py` 增加事件类型（或新建 `customer_care_event.py`） |
| 复用 | 阶段 2 的工具（同一份）；`ask_human` 的等待/续跑机制；RabbitMQ 发布/消费框架 |
| 技术难点 | Multi 模式下确认发生在 Supervisor 层，而写操作在 Specialist 内：需要 Supervisor 持有 token 并在重试时传给 Specialist |
| 依赖条件 | 阶段 4 |
| 验收标准 | ① 取消订单流程：Agent 发起确认 → 用户确认 → 执行 → 审计记录含 confirmation_id；② 未确认时写操作被拒绝；③ token 与参数绑定，篡改参数后确认失效；④ 归属校验覆盖所有订单接口 |
| 主要风险 | 写操作幂等与重复执行；Mock 阶段无法验证真实业务规则 |

---

## 阶段 6：Product Agent 与知识集合

| 项 | 内容 |
|---|---|
| 目标 | 商品域 Specialist；客服知识库集合化（政策 / 产品 FAQ / 售后） |
| 涉及模块 | `app/agents/specs/product_agent.yaml`、`rag/vector_store.py`（按集合索引）、`app/rag/docs/` 迁移为 `knowledge_docs/customer_service/` |
| 新增 | `ProductAgent` 装配、`cs_knowledge` / `product_knowledge` 索引脚本 |
| 修改 | `UnifiedRetriever._default_stores` 集合列表改为配置；`RAGSearchTool.category` 过滤 |
| 复用 | `UnifiedRetriever`、`token_text_splitter`、`keyword_enricher` |
| 技术难点 | `save_to_pgvector(pre_delete_collection=True)` 会清空集合，必须按集合隔离脚本 |
| 依赖条件 | 阶段 5 |
| 验收标准 | ① RAG 离线评测（`app/rag/eval`）在客服数据集上召回率不低于现有 `rag_knowledge` 的结果；② 商品比较类问题正确调用 `product_compare` |
| 主要风险 | 文档质量决定回答质量 |

---

## 阶段 7：多 Agent 协作与复杂任务

| 项 | 内容 |
|---|---|
| 目标 | 依赖链、动态改计划、部分失败降级、确认后重试、转人工 |
| 涉及模块 | `app/agents/supervisor.py`、`protocol.py`（`PlanState`）、`evaluation/`（Multi 用例） |
| 新增 | 依赖步骤跳过、计划修订记录、降级整合策略、`handoff` → 工单 |
| 修改 | 评测框架增加"路由准确率 / 子任务成功率 / 并行正确性"指标 |
| 复用 | `Harness` 的超时/重试、`ErrorCategory` |
| 技术难点 | 计划修订的可追溯（每次修订写 Trace）；并行子任务其中一个 `NEEDS_CONFIRMATION` 时的处理（暂停整条计划等待确认） |
| 依赖条件 | 阶段 5、6 |
| 验收标准 | ① 复合问题（订单状态 + 库存 + 会员权益）三步并行/顺序正确；② 任一子任务超时时其他结果仍能返回；③ 评测报告中 Multi 用例通过率与 Single 在同一用例上的差距可量化 |
| 主要风险 | Token 成本：Multi 用例的 token 显著高于 Single，需要"默认 Single、复杂意图才 Multi"的策略数据支撑 |

---

## 阶段 8：安全、监控、系统测试与部署

| 项 | 内容 |
|---|---|
| 目标 | 达到企业可用：鉴权、审计、多 worker、监控、回归门禁 |
| 涉及模块 | 新增 `app/auth/`；修改 `config.py`、`run_state_store.py`、`checkpoint.py`、`manus_controller.py`（`_ACTIVE`）、`main.py`（中间件） |
| 新增 | 鉴权中间件、`MySqlAgentRunStateStore`、`MySqlCheckpointStore`、跨 worker 取消（DB 轮询或 Redis）、指标接口（任务数 / 成功率 / P95 耗时 / token / 各工具错误率，数据来自现有三张表）、部署脚本 |
| 修改 | 配置分组与校验；`requirements.txt` 转 UTF-8（F10） |
| 复用 | `agent_task` / `agent_trace` / `agent_tool_call` 作为指标数据源；`evaluation/run_eval.py --offline` 作为回归门禁 |
| 技术难点 | 跨 worker 取消；鉴权方案取决于企业网关 |
| 依赖条件 | 阶段 5-7 |
| 验收标准 | ① 无 token 请求 401；② 两个 worker 下续跑与取消可用；③ 回归门禁在 CI 中运行；④ 审计表记录所有写操作 |
| 主要风险 | 企业鉴权 / 网关方案未定；多 worker 下 LLM 并发触发 DashScope 限流 |

> **安全前移说明**：阶段 0 已堵住 `role` 参数漏洞；阶段 2 已实现 Port 层归属校验与审计表；阶段 5 已实现确认机制。阶段 8 的鉴权如果企业已有统一方案，可以提前到阶段 1 之前实施。

---

## 开发优先级与实施顺序总结

1. **先修再建**（阶段 0）：记忆与历史不接通，任何 Agent 都答不好多轮问题。
2. **Single 先可用**（阶段 1-2）：Single Agent 是 Multi 的组件提供者（Specialist = Single 的子集），先把 Single 做扎实，Multi 只是在其上加编排。
3. **Multi 基础设施先行、Supervisor 其后**（阶段 3-4）：先有协议与注册表，Supervisor 才不会硬编码。
4. **核心域优先**（阶段 5）：订单与客户是客服最高频问题。
5. **安全与评测贯穿**：每个阶段的验收标准都包含测试通过和评测对比。
