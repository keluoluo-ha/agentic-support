# TARGET_ARCHITECTURE.md — Single Agent + Multi-Agent 目标架构

> 设计原则：**复用现有运行时，新增最小必要的编排层**。现有 `BaseAgent/ToolCallAgent/AgentHarness/ToolRegistry/Memory/RAG/Trace` 全部保留，Multi-Agent 通过"Agent 即工具"的方式在现有 function calling 机制上实现，不引入图编排框架。

---

## 1. 总体架构

```mermaid
flowchart TB
    subgraph Clients["客户端"]
        FE["Web / 小程序"]
    end

    subgraph API["接入层（FastAPI）"]
        AUTH["AuthMiddleware<br/>token → user_id / role"]
        MC["manus_controller<br/>GET /api/ai/manus/chat?mode=single|multi"]
        CF["confirm_controller<br/>POST /api/ai/manus/confirm/{token}"]
    end

    subgraph Runner["执行服务层（新增，两条路径共用）"]
        AR["AgentRunner<br/>构造 → 执行 → 持久化 → SSE 事件"]
        AF["AgentFactory<br/>按 mode + role 装配"]
        AREG["AgentRegistry<br/>Supervisor / Specialist 元数据"]
    end

    subgraph Single["模式一：Single Agent（独立路径）"]
        CSA["CustomerServiceAgent<br/>extends ToolCallAgent"]
        HZ1["AgentHarness"]
    end

    subgraph Multi["模式二：Multi-Agent（独立路径）"]
        SUP["SupervisorAgent<br/>extends BaseAgent（计划 / 调度 / 整合）"]
        HZ2["AgentHarness"]
        AAT["AgentAsTool ×N<br/>crm_agent / order_agent / product_agent"]
        subgraph Spec["Specialist Agents（extends ToolCallAgent）"]
            CRM["CRMAgent"]
            ORD["OrderFulfilmentAgent"]
            PRD["ProductAgent"]
        end
        HZ3["子 Harness（每子调用一个）"]
    end

    subgraph Shared["共享能力层"]
        LLM["LLM（可注入，按 Agent 配置模型）"]
        TOOLS["ToolRegistry / ToolCollection<br/>角色过滤 + 可见性校验"]
        BT["Business Tools（只写一份）<br/>customer_* / order_* / logistics_* / product_*"]
        KT["knowledge_base（RAG）"]
        CT["通用工具：ask_human / confirm / handoff / terminate"]
        MEM["MemoryManager<br/>Conversation / Customer Context / LongTerm"]
        SK["Skill 系统（客服话术）"]
    end

    subgraph Services["业务 Service Layer（新增）"]
        PORT["Ports（Protocol）<br/>CustomerPort / OrderPort /<br/>LogisticsPort / ProductPort"]
        MOCK["Mock Adapters（JSON fixtures）"]
        HTTP["HTTP Adapters（未来）"]
    end

    subgraph Infra["基础设施"]
        MY[("MySQL：agent_task / agent_trace /<br/>agent_tool_call / chat_message / memory_* /<br/>business_audit_log")]
        PG[("pgvector：cs_knowledge / product_knowledge")]
        RMQ[["RabbitMQ：工单 / 回访事件"]]
    end

    FE --> AUTH --> MC
    MC --> AR --> AF
    AF -- "mode=single" --> CSA --> HZ1
    AF -- "mode=multi" --> SUP --> HZ2
    SUP --> AAT
    AAT --> CRM & ORD & PRD
    CRM & ORD & PRD --> HZ3

    CSA --> Shared
    SUP --> Shared
    CRM & ORD & PRD --> Shared
    BT --> PORT
    KT --> PG
    PORT --> MOCK
    PORT -. "未来" .-> HTTP
    AR --> MY
    RMQ --> MY
```

---

## 2. 模式一：Single Agent 架构

### 2.1 转型方式

| 现有 | 目标 | 改动 |
|---|---|---|
| `SupportAgent`（硬编码 10 个工具 + 情感提示词） | `CustomerServiceAgent`（extends `ToolCallAgent`） | 由 `AgentFactory` 传入工具集与提示词；类本身只负责把工具集、提示词、Skill 选择器挂到实例属性 |
| `prompts.py` 情感文案 | `prompts/customer_service.py` | 新文案，结构不变 |
| 10 个通用工具 | 通用工具（datetime / web_search / knowledge_base / ask_human / terminate / handoff）+ 业务工具（customer_* / order_* / logistics_* / product_*）+ 文件类工具（按角色） | 文件/终端工具按角色决定是否装配 |
| `daily_consultation` Skill | `account_billing` / `order_inquiry` / `after_sales` / `product_consult` | 内容重写 |
| `EmotionProfile` 注入 | Customer Context（会员等级 / 近期订单摘要 / 历史工单） | Profile Provider 可插拔 |

### 2.2 客服提示词设计（结构）

```text
[角色] 你是「{企业名}」的智能客服，名字是「{agent_name}」。
[能力边界] 你可以查询：客户信息、订单、物流、商品、知识库。你不能：修改价格、承诺退款时效、透露其他客户信息。
[工作准则]
 1. 先查后答：涉及订单/物流/库存/价格，必须调用对应工具，不得凭记忆回答。
 2. 引用来源：知识库回答须标注来源文档；工具数据须说明查询时间。
 3. 信息不足：缺少订单号/手机号时，用 ask_human 向用户索要，不猜测。
 4. 写操作：任何会改变业务状态的操作（取消订单、退款、修改地址/客户信息）必须先调用 confirm 获得用户明确确认。
 5. 转人工：涉及投诉升级、法律纠纷、权限外操作，调用 handoff 并给出工单号。
 6. 不编造：知识库与工具都没有的信息，明确告知"暂未查到"。
 7. 结束：问题解决后调用 terminate。
[下一步引导] 分析用户最新消息 → 判断意图（查订单 / 查物流 / 查商品 / 查政策 / 写操作 / 闲聊）→ 选择工具 → 执行 → 基于结果回复。
[约束重读] 回答前核对：只依据工具结果与知识库；写操作必须已经 confirm。
```

### 2.3 业务 Tools 使用方式

工具只经 Port 访问数据，调用链：`CustomerServiceAgent.act() → Harness.execute_tool → ToolCollection.execute → Tool.ainvoke → Port.method`。

工具参数中**不接受 user_id**（身份来自上下文），涉及客户归属的查询由 Port 用 `ctx.user_id` 做校验。

### 2.4 Memory 与多轮对话

| 层 | 用法 |
|---|---|
| Conversation Memory | 请求开始时 `AgentRunner` 按 `conversation_id` 从 `chat_message` 加载最近 N 轮（默认 6 轮 / 2000 token），写入 `BudgetedMemory`；请求结束时把本轮 user / assistant 消息追加回 `chat_message` |
| 短期工作记忆 | `BudgetedMemory` 4000 token 预算（现有） |
| Customer Context | `MemoryManager.build_context(user_id)` → 客户画像 + 长期语义事实（上限 1500 字，现有）；**在 `run_stream()` 中也要调用**（修复 F1） |
| 长期记忆 | 会话结束 `persist_session`（现有） |

### 2.5 独立运行保证

- `CustomerServiceAgent` 不 import `SupervisorAgent`、`AgentRegistry`、`AgentAsTool`。
- `mode=single` 时 `AgentFactory` 不构造任何 Multi-Agent 模块。
- 现有 `tests/test_agent_execution.py`、`test_harness*.py`、`test_e2e_integration.py` 继续作为 Single 路径的回归测试。

---

## 3. 模式二：Multi-Agent 架构

### 3.1 Supervisor 职责

1. **理解与规划**：一次 LLM 调用输出结构化计划（`PlanStep[]`），每步指定目标 Agent、任务说明、依赖关系。
2. **路由**：从 `AgentRegistry` 取候选 Specialist 的名称 + 描述（与现有 `metadata_to_prompt` 同风格），交给 LLM 选择；规则通道可复用 `SkillSelector` 的关键词打分逻辑做快速路由。
3. **调度**：无依赖的步骤 `asyncio.gather` 并行；有依赖的顺序执行；每步有独立超时（≤ 父级剩余时间）。
4. **整合**：所有步骤完成后，一次 LLM 调用基于各 `AgentResult` 生成最终回复（要求引用子结果、不添加子结果之外的事实）。
5. **失败恢复**：子 Agent 失败 → 重试一次（可恢复错误）或降级（告知用户该项暂不可查）/ 转人工。
6. **不直接访问业务数据**：Supervisor 的工具集只有 `agent-as-tool`、`handoff`、`terminate`、`confirm`。

### 3.2 Specialist 职责

每个 Specialist：`extends ToolCallAgent`，拥有本域工具集 + 本域提示词 + 本域 Skill（可选）。输出 `AgentResult`（结构化摘要 + 引用 + 是否需要确认）。

### 3.3 通信方式

```mermaid
flowchart LR
    SUP["SupervisorAgent"] -- "function calling：<br/>{agent, task, params}" --> AAT["AgentAsTool._arun"]
    AAT -- "AgentResult（JSON）" --> SUP
    AAT -- "构造子 Agent + 子 Harness" --> SP["Specialist（独立 BudgetedMemory）"]
    SP -- "Tool 调用" --> PORT["Business Port"]
    SP -- "AgentResult" --> AAT
```

- 同步、请求内、无消息总线：Agent 之间通过**函数调用的入参/返回值**通信，天然适合 SSE 长连接场景。
- 不共享 `BudgetedMemory`：Supervisor 把必要的上下文（用户问题摘要、已知参数如订单号）作为 `task` 文本传给子 Agent；子 Agent 不回传完整对话，只回传 `AgentResult`。
- 共享只读上下文：`user_id / role / conversation_id / root_task_id` 通过 `bind_context` 下发。

### 3.4 调度机制与动态路由

```mermaid
flowchart TB
    IN["用户消息 + 对话历史"] --> PL["plan()：1 次 LLM 调用<br/>输出 PlanStep[]"]
    PL --> CHK{"PlanStep 数量"}
    CHK -- 0 --> DIRECT["Supervisor 直接回复<br/>（寒暄 / 简单问题）"]
    CHK -- 1 --> R1["单步：直接调度目标 Agent"]
    CHK -- "≥2（无依赖）" --> PAR["asyncio.gather 并行"]
    CHK -- "≥2（有依赖）" --> SEQ["按依赖顺序执行"]
    R1 & PAR & SEQ --> AGG["收集 AgentResult[]"]
    AGG --> OK{"全部成功？"}
    OK -- 是 --> INT["integrate()：1 次 LLM 调用生成回复"]
    OK -- 否 --> REC["失败恢复：重试 / 降级 / 转人工"]
    REC --> INT
    DIRECT --> OUT["SSE：text / done"]
    INT --> OUT
```

动态路由：每步的目标 Agent 由 LLM 在**当前步骤执行时**决定（而非计划阶段一次定死），因此第 2 步可以基于第 1 步的结果改变目标（例如订单 Agent 发现已发货，Supervisor 决定调用物流能力）。

### 3.5 并行与顺序执行

- 并行：`SupervisorAgent.act()` 对 `PlanStep` 无依赖的子任务用 `asyncio.gather(..., return_exceptions=True)`；每个子任务有独立 Harness 与超时；结果按 `step_id` 归位。
- 顺序：有依赖的步骤在上一步 `AgentResult.status == SUCCESS` 后才调度；上一步失败则后续依赖步骤标记 `SKIPPED`。
- 现有 `ToolCallAgent.act()` 是顺序执行（F8）；Supervisor 是独立子类，自己实现并行调度，不修改 `ToolCallAgent.act()` 的顺序语义（避免影响 Single 路径）。

### 3.6 结果整合机制

`integrate()` 把 `AgentResult[]` 压缩成表格化文本（每个子结果最多 N 字，含 `summary` / `citations` / `warnings`），再要求 LLM：
1. 逐项回应；
2. 标注每项来源（哪个 Agent / 哪条知识）；
3. 不补充子结果中没有的事实；
4. 如有 `needs_confirmation`，先发起确认。

### 3.7 失败恢复机制

| 失败类型 | 处理 | 依据 |
|---|---|---|
| 子 Agent 可恢复错误（网络/超时） | 子 Harness 内部已重试 ≤2 次；Supervisor 层再重试 1 次 | `harness.py` 第 261-300 行 |
| 子 Agent 不可恢复错误（权限/参数） | 不重试；Supervisor 在回复中说明该项无法完成并给出替代方案 | `exceptions.py` `ErrorCategory` |
| 子 Agent 达到步数上限 | 视为失败，记录 `AGENT_MAX_STEPS` | `base.py` 第 126 行 |
| 子任务超时 | 子 Harness `total_timeout` 触发；Supervisor 收到 `TIMEOUT` 结果 | `harness.py` 第 151-157 行 |
| Supervisor 自身失败 | 由外层 `AgentRunner` 的 Harness 兜底，SSE 返回友好文案 | `base.py` 第 245-252 行 |
| 整合阶段 LLM 失败 | 降级：直接拼接各子 `summary` 返回（不走 LLM） | 新增降级逻辑 |

---

## 4. 两种模式的关系

### 4.1 共存与切换

```mermaid
flowchart LR
    REQ["GET /api/ai/manus/chat?mode=…"] --> AF{"AgentFactory.create(mode, role)"}
    AF -- "single（默认）" --> S["CustomerServiceAgent + Harness"]
    AF -- "multi" --> M["SupervisorAgent + Harness + AgentAsTool[]"]
    S --> R["AgentRunner（同一套：执行 / Trace / Task / Memory / SSE）"]
    M --> R
```

- 切换粒度：**每请求**。默认 `single`；`multi` 可按以下任一策略启用：显式参数、配置全局默认、意图复杂度（后续可加"Single Agent 判断需要多域时建议切换"）。
- 两种模式在同一个进程、同一个端口、同一个 SSE 协议下共存。

### 4.2 共享矩阵

| 资产 | Single | Multi-Supervisor | Multi-Specialist | 共享方式 |
|---|---|---|---|---|
| `ToolCallAgent` 循环 | ✅ 作为实现基类 | ❌（Supervisor 独立子类） | ✅ 作为实现基类 | 继承 |
| `BaseAgent` 主循环 / 取消 / 续跑 | ✅ | ✅ | ✅ | 继承 |
| `AgentHarness` | ✅ | ✅（父级限制） | ✅（子级更紧限制） | 实例化多次 |
| 业务 Tools | ✅ 全部 | ❌ | ✅ 本域 | 同一个类，不同装配 |
| `knowledge_base` | ✅ | ❌ | ✅ | 同上 |
| `ask_human` / `terminate` | ✅ | ✅ | ❌（子 Agent 不直接问用户，由 Supervisor 代问） | 同上 |
| Service Layer（Ports） | ✅ | ❌ | ✅ | 同一 Port 实例 |
| `MemoryManager` / 长期记忆 | ✅ | ✅（只读 Customer Context） | ❌（用任务摘要代替） | 同一类 |
| Conversation Memory | ✅ 加载历史 | ✅ 加载历史 | ❌ | 同一加载器 |
| `AgentExecutionState` / `AgentTrace` | ✅ | ✅ | ✅（带 `parent_task_id`） | 同一类 |
| Skill 系统 | ✅ | 可选（路由规则） | 可选（本域话术） | 同一框架 |
| SSE 事件格式 | ✅ | ✅ | — | 同一 |

### 4.3 各自执行状态的管理

| 状态 | Single | Multi |
|---|---|---|
| `AgentExecutionState` | 1 个（task_id = run_id） | Supervisor 1 个（task_id = run_id，root_task_id = 自身）；每个子调用 1 个（task_id 新建，parent_task_id = Supervisor 的） |
| `AgentTrace` | 1 条 | 1 + N 条，`agent_name` 区分，`root_task_id` 聚合 |
| `agent_task` | 1 行 | 1 行（root）+ N 行（子，可选） |
| `BudgetedMemory` | 1 个 | Supervisor 1 个 + 每个子 Agent 1 个（子 Agent 结束即丢） |
| `run_state_store`（等待用户） | ask_human | Supervisor 的 `confirm/ask_human`；子 Agent 不进入等待 |
| `checkpoint_store` | 按 task_id | 按 task_id（子 Agent 各自的 task_id，天然隔离） |

### 4.4 保证 Single Agent 不受 Multi-Agent 改造影响

1. `CustomerServiceAgent` 与 `SupervisorAgent` 零 import 关系。
2. Multi-Agent 新增的模块全部是新文件（`app/agents/`、`app/services/business/`），对现有文件只有"可选参数 + 向后兼容"的改动（例如 `ToolCallAgent.__init__(llm=None)`，默认行为不变）。
3. 现有测试全部保留并通过，作为 Single 路径的回归门禁；新增 Multi 测试独立成文件。
4. `mode` 缺省值 `single`，现有前端不改也能继续工作。

---

## 5. 推荐架构与选择理由

**推荐：Agent-as-Tool 的 Supervisor 架构（手写，基于现有 ToolCallAgent + Harness），不引入 LangGraph。**

| 备选 | 优点 | 缺点 | 结论 |
|---|---|---|---|
| A. Agent-as-Tool Supervisor（推荐） | 复用现有 function calling / Registry / Harness / Trace；Supervisor 可以用同一套 `ToolCollection` 管理子 Agent 的可见性；调试、评测、Trace 全部沿用；新增 Specialist 只需注册 | 并行调度需要 Supervisor 自己实现；计划-执行在一个循环里，不如图结构直观 | **采用** |
| B. LangGraph StateGraph | 显式状态图、内置 checkpoint、可视化；`langgraph` 已在 requirements 中 | 项目从未使用，属于全新引入；需要把现有 `AgentExecutionState/Trace/Harness` 映射到 Graph State；对现有 Single 路径无收益 | 暂不采用，保留为 ADR-01 的备选 |
| C. Supervisor 也用 `ToolCallAgent`（子 Agent 作为普通工具） | 代码最少 | 无法做并行（`act()` 顺序执行）、无法注入计划状态；修改 `ToolCallAgent` 会影响 Single 路径 | 部分借鉴：子 Agent 的包装方式相同，但 Supervisor 独立实现 `act()` |
| D. AutoGen / CrewAI 等编排框架 | 开箱即用 | 与现有自研运行时冲突，需要重写记忆/轨迹/权限 | 不采用 |

选择 A 的核心理由：**现有项目最有价值的资产是运行时与可观测性，而不是某个框架**；Agent-as-Tool 让 Multi-Agent 的每一步都落在现有的 `ToolCallRecord` / `AgentTrace` / `Harness` 里，评测体系（`evaluation/`）可以几乎不改地覆盖 Multi 路径。
