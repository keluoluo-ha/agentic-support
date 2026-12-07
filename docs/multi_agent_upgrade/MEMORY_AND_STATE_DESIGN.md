# MEMORY_AND_STATE_DESIGN.md — Memory、Session、Agent State 与上下文管理

---

## 1. 现有 Memory 是否适合客服场景

| 现有层 | 实现评价 | 客服场景适配 | 结论 |
|---|---|---|---|
| 短期 `BudgetedMemory` | 按轮裁剪、保护 tool 配对、4000 token 预算，设计合理 | 适合；客服对话工具调用多，预算可按 Agent 配置 | **保留** |
| 长期情景 `memory_long_term` | summary = 最终回复前 500 字，无 LLM 提炼；按重要度排序取 5 条 | 可用；但客服更需要"上次问题是否解决 / 偏好联系方式" | **保留，摘要来源改为结构化 `AgentResult`** |
| 长期语义 `memory_fact` | 置信度合并、键值事实 | 适合存"偏好：短信通知 / 常用地址城市"等 | **保留** |
| 画像 `EmotionProfile` always 注入 | 情绪评分等字段对客服无意义 | 需换成客户画像 | **替换 Profile Provider** |
| 对话历史 `MySQLChatMemory` | 已实现但未接入 Agent 链路（F2） | 必须接通 | **接入** |
| 流式路径记忆注入 | `run_stream()` 不调用 `load_memory_context()`（F1） | 必须修复 | **修复** |
| 进程内 run_state / checkpoint | 单 worker 可用 | 多 worker 不可用 | **增加 MySQL 实现** |

---

## 2. 目标：五类状态

```mermaid
flowchart LR
    CM["Conversation Memory<br/>会话消息（跨请求）"]
    SS["Session State<br/>一次运行的可续跑状态"]
    CC["Customer Context<br/>客户画像与偏好（跨会话）"]
    AS["Agent State<br/>单个 Agent 一次执行的状态"]
    TS["Task State<br/>Supervisor 的计划与子任务状态"]

    DB1[("chat_message")] --- CM
    DB2[("agent_run_state")] --- SS
    DB3[("memory_fact / memory_long_term / CRM")] --- CC
    DB4[("agent_task / agent_trace")] --- AS
    DB5[("agent_task.plan_json")] --- TS
```

| 状态 | 生命周期 | 存储 | 谁读写 |
|---|---|---|---|
| Conversation Memory | 会话级（天-月） | MySQL `chat_message`（现有表） | `AgentRunner` 加载；`AgentRunner` 写回 |
| Session State | 一次运行（分钟-天，等待用户） | MySQL `agent_run_state`（新表，替代进程内字典） | `AgentRunner` / `run_state_store` |
| Customer Context | 客户级（长期） | CRM（经 Port）+ `memory_fact` | `MemoryManager` |
| Agent State | 一次执行（秒-分钟） | 进程内 `AgentExecutionState`，结束后写 `agent_task` / `agent_trace` | `BaseAgent` |
| Task State | 一次 Multi 运行 | 进程内 `PlanState`，结束后写 `agent_task.plan_json` | `SupervisorAgent` |

---

## 3. Conversation Memory

```mermaid
sequenceDiagram
    participant R as AgentRunner
    participant H as ChatHistoryStore（MySQLChatMemory 封装）
    participant M as BudgetedMemory
    participant LLM as LLM

    R->>H: load_recent(conversation_id, max_turns=6, max_tokens=2000)
    H-->>R: 历史 Message 列表（user/assistant）
    R->>M: 预填历史（在 system 消息之后、本轮 user 之前）
    R->>LLM: model_messages()（预算裁剪）
    LLM-->>R: 最终回复
    R->>H: append(conversation_id, [user_msg, assistant_final])
```

- 只持久化 **user 消息与最终 assistant 回复**，不持久化中间 `tool_calls / tool` 消息（避免历史被工具 JSON 撑爆，与现有 `save_summary` 只取最终回复的思路一致）。
- 历史预填占用的 token 计入 `BudgetedMemory` 预算（4000），因此单轮工具交互仍有余量；可在客服 Agent 配置中提高到 6000。
- 现有 `MySQLChatMemory`（LangChain `BaseChatMessageHistory`）可直接作为 `ChatHistoryStore` 的实现，它已修复表名、缓存与连接池问题。

---

## 4. Session State

| 项 | 设计 |
|---|---|
| 内容 | `run_id / conversation_id / user_id / root_task_id / agent_name / memory 快照 / steps / state / pending_tool_calls / plan（Multi）` |
| 存储 | 新增 `MySqlAgentRunStateStore(AgentRunStateStore)`，与现有 `InMemoryAgentRunStateStore` 同接口；通过配置选择 |
| 过期 | TTL 30 分钟（客服场景用户很少在数小时后回来续答） |
| 续跑 | `resume_with_human_reply` 现有逻辑不变；Multi 模式下由 Supervisor 的 `confirm / ask_human` 触发等待，子 Agent 永不进入等待 |

---

## 5. Customer Context

| 来源 | 字段 | 注入方式 |
|---|---|---|
| CRM（经 `CustomerPort`） | 会员等级、注册时长、近 30 天工单数、偏好联系方式 | 摘要为 ≤ 300 字文本，注入 system 消息（替代现有「用户画像」块） |
| `memory_fact` | 用户在对话中确认过的稳定偏好 | 现有机制 |
| `memory_long_term` | 最近 5 次会话摘要 | 现有机制（上限 1500 字） |

- **脱敏**：Customer Context 不含手机号、地址等完整值；只含"已验证手机尾号 1234"等可用信息。
- **Multi 模式**：Supervisor 只注入会员等级等非敏感摘要用于调度；Specialist 按需通过 Port 读取明细（不预注入，减少泄露面与 token）。
- **Profile Provider**：`LongTermMemoryStore._load_profile` 改为接受 `ProfileProvider` 协议，客服实现读 CRM + `memory_fact`，情感实现保留但不装配。

---

## 6. Agent State

### 6.1 现有两套枚举的分工

| 枚举 | 位置 | 含义 | 保留原因 |
|---|---|---|---|
| `schema.AgentState` | `schema.py` | 循环内部状态（IDLE / RUNNING / FINISHED / ERROR / WAITING_FOR_HUMAN） | `run()` 的 `while` 条件依赖它；改动会影响全部现有测试 |
| `state.ExecutionStatus` | `state.py` | 对外的任务结果状态（7 态） | Trace / Task / 评测均依赖 |

**不合并**，只在 `AgentExecutionState` 上扩展字段：

| 新增字段 | 类型 | 用途 |
|---|---|---|
| `root_task_id` | str | 根任务 ID；Single 下等于 `task_id` |
| `parent_task_id` | str \| None | 父 Agent 的 task_id |
| `mode` | `single \| multi` | 执行模式 |
| `data_scopes_touched` | list[str] | 本次触及的数据域（审计统计） |

### 6.2 Multi-Agent 的状态隔离

- 每个 Agent 实例独享 `BudgetedMemory`、`AgentExecutionState`、`AgentTrace`、Harness。
- 子 Agent 之间**不共享**工作记忆；Supervisor 传给子 Agent 的是任务文本（含必要参数）。
- 避免冲突的关键：子 Agent 只读业务数据、写操作必须带确认凭据，因此即使两个子 Agent 并行也不会对同一对象产生冲突写；若未来出现"同时修改同一订单"的场景，由 Port 层的乐观锁（版本号）兜底。

---

## 7. Task State（Supervisor 计划）

```text
PlanState
├─ root_task_id
├─ steps: list[PlanStep]
│    ├─ step_id
│    ├─ agent_name（目标 Specialist，可在执行时更新）
│    ├─ task（交给子 Agent 的任务说明）
│    ├─ depends_on: list[step_id]
│    ├─ status: PENDING | DISPATCHED | RUNNING | SUCCEEDED | FAILED | SKIPPED | NEEDS_CONFIRMATION
│    ├─ result: AgentResult | None
│    └─ attempts: int
└─ revision: int（每次改计划 +1，写入 Trace）
```

- 计划变更（追加步骤、改目标 Agent）写入 `AgentTrace`（新增 `StepKind.PLAN`），保证可追溯。
- 计划持久化到 `agent_task.plan_json`（新列），用于事后分析与评测"计划是否合理"。

---

## 8. 上下文长度与 Token 成本控制

| 控制 | 现有 | 目标 |
|---|---|---|
| 短期预算 | 4000 token，保首轮 + 最近 6 条 | Single 6000；Supervisor 4000（历史 + 子结果摘要）；Specialist 3000（任务 + 工具结果） |
| 工具结果长度 | `RAGSearchTool` 格式化上限 3000 字；其他工具 `str(result)` 无上限 | 所有业务工具结果 ≤ 2000 字（超限截断并提示"结果已截断，请缩小范围"） |
| 子结果回传 | 无 | `AgentResult.summary` ≤ 500 字；`data` 仅在整合需要时透传 |
| 记忆上下文 | 1500 字上限（`MemoryManager.max_context_chars`） | 保留 |
| 工具描述 | 10 个工具全量给模型 | 按 Agent 装配子集，Single 模式下工具 ≤ 20 个 |
| 估算方式 | 启发式（`token_budget.estimate_tokens`） | 保留；真实用量从 `LLMUsage` 回填 Trace |

---

## 9. 客户数据隔离

| 措施 | 说明 |
|---|---|
| 身份来源 | 只信任鉴权中间件解析出的 `user_id`，不接受 query/body 中的 user_id |
| 查询过滤 | Port 层所有客户相关查询带 `ctx.user_id` 条件 |
| 归属校验 | `CustomerPort.verify_order_owner(user_id, order_no)`，不通过返回 `TOOL_PERMISSION` |
| 记忆隔离 | `memory_*` 表以 `user_id` 为索引，`MemoryManager.build_context` 只按 `user_id` 取 |
| 会话隔离 | `chat_message.session_id` 由服务端生成并与 `user_id` 绑定；加载历史时校验归属 |
| 坐席代查 | `agent/admin` 角色可代查其他客户，但必须在审计中记录"坐席 ID + 被查客户 ID" |

---

## 10. 避免重复存储

| 数据 | 唯一存储位置 | 不重复存 |
|---|---|---|
| 原始对话 | `chat_message` | 不再往 `memory_long_term` 存原文摘要以外的内容 |
| 工具结果 | Agent 工作记忆（进程内） | Trace 只存摘要（现有 `summarize_text` 300 字） |
| 子 Agent 结果 | Supervisor 工作记忆 + 子 Trace 摘要 | 不整份复制进 Supervisor 的长期记忆 |
| 客户信息 | CRM | 本地只缓存脱敏摘要到 Customer Context，不落库 |

---

## 11. 信息缺口

- 对话历史的保留期限与合规要求（是否允许存储客户对话原文）：需业务与法务确认。
- 坐席是否需要"接管"对话（人在环）：影响 Session State 设计（需增加 `handoff` 后的会话归属字段）。
