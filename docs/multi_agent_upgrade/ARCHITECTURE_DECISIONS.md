# ARCHITECTURE_DECISIONS.md — 关键架构决策记录（ADR）

> 每条 ADR 包含：背景（代码依据）、备选方案、决策、理由、风险与缓解。

---

## ADR-01：Multi-Agent 编排方式——手写 Supervisor（Agent-as-Tool）而非 LangGraph

**背景**：`langgraph 1.2.9` 已在 `requirements.txt`，但 `app/` 中无任何引用；项目已有自研 ReAct 循环（`agent/base.py`、`toolcall_agent.py`）、执行控制（`harness.py`）、统一状态与轨迹（`state.py`、`trace.py`）以及 25 个测试文件。

**备选**：
- A. 手写 `SupervisorAgent`，Specialist 以 Agent-as-Tool 形式被调用（复用 function calling）。
- B. 用 LangGraph `StateGraph` 重建编排，节点为 Specialist。
- C. Supervisor 也用 `ToolCallAgent`，Specialist 作为普通工具。

**决策**：A。

**理由**：
1. 现有运行时的可观测性（Trace / Task / ToolCall 三表 + 评测归因）是项目最有价值的资产，A 让 Multi 路径的每一步都自然落入同一套记录。
2. B 需要把 `AgentExecutionState` / `AgentTrace` / `ToolCollection` 映射到 Graph State，并重写大部分测试；对 Single 路径没有收益。
3. C 代码最少，但 `ToolCallAgent.act()` 是顺序执行（`toolcall_agent.py` 第 208 行），无法并行，且需要修改 Single 路径依赖的类。

**风险与缓解**：并行调度、计划修订需要自己实现并测试（路线图阶段 4、7）；若未来需要跨请求持久化的长流程，再评估迁移到 LangGraph（Agent-as-Tool 的 `AgentResult` 协议可以平移为节点输出）。

---

## ADR-02：Agent 拆分——Supervisor + 3 个 Specialist，物流并入订单、知识作为共享工具

**背景**：任务书给出 CRM / ERP / Order / Logistics / Knowledge 五个候选；现有 `knowledge_base` 已是所有 Skill 共用的工具（`registry.ROLE_TOOLS` 对 visitor 开放），物流在客服语境下以订单为查询键。

**备选**：
- A. 3 个 Specialist（CRM / Order & Fulfilment / Product），物流为工具、知识为共享工具。
- B. 5 个 Specialist 与任务书一一对应。

**决策**：A，保留通过 Registry 配置升级到 B 的能力。

**理由**：独立 Agent 的价值在于"需要多步决策的领域"；物流与知识检索都是单次工具调用，独立成 Agent 只增加一次 LLM 调用与一跳延迟。详见 AGENT_DESIGN §1。

**风险与缓解**：若物流异常处理流程变复杂（多包裹、理赔），把 `logistics_*` 工具装配成独立 Agent 即可，工具与 Port 不需要改动。

---

## ADR-03：Supervisor 的路由是否复用 Skill 选择器

**背景**：`app/skills/selector.py` 已实现"规则打分 → LLM 择优 → 降级"的路由，元数据驱动。

**备选**：
- A. Supervisor 直接用一次 LLM 调用做计划与路由。
- B. 复用 `SkillSelector` 的规则通道作为快速路由，未命中再走 LLM。

**决策**：A 为主，B 作为可选加速（规则命中且只有一个目标 Agent 时跳过计划调用）。

**理由**：Supervisor 需要输出结构化计划（多步、依赖），规则通道只能做单标签分类；但高频单意图问题（"查订单"）用规则可以省一次 LLM 调用。

**风险与缓解**：规则关键词需要维护，且误路由比多一次调用代价更高；上线前用评测集比较两种通道的准确率。

---

## ADR-04：业务系统接入——Port + Adapter，先 Mock

**背景**：仓库中无任何 CRM / ERP / 订单 / 物流客户端；现有工具（如 `WebSearchTool`）直接在 `_run` 中发 HTTP。

**备选**：
- A. 业务工具直接调用 HTTP（与 `WebSearchTool` 同风格）。
- B. 工具只依赖 Port Protocol，Adapter 可替换（Mock / HTTP）。

**决策**：B。

**理由**：Single 与 Specialist 共用工具；Mock 是无真实 API 时唯一能测试的方式；替换真实系统时只换 Adapter。

**风险与缓解**：多一层抽象；Port 方法保持与业务动作一一对应，避免做成通用 DAO。

---

## ADR-05：状态模型——保留两套枚举，分层扩展而不合并

**背景**：`schema.AgentState`（5 态，循环控制）与 `state.ExecutionStatus`（7 态，任务结果）并存（F7）。

**备选**：
- A. 合并为一套枚举。
- B. 保留两套，明确分工，新增 `PlanState` 只属于 Supervisor。

**决策**：B。

**理由**：`AgentState` 被 `run()` 的 `while` 条件与 `WAITING_FOR_HUMAN` 判断直接使用；合并会波及全部现有测试，收益只是概念整洁。

**风险与缓解**：文档需明确两者含义（MEMORY_AND_STATE_DESIGN §6.1），避免新增代码混用。

---

## ADR-06：记忆接通方式——请求级加载对话历史，而非把 Agent 实例缓存到会话

**背景**：每请求新建 `SupportAgent`，`BudgetedMemory` 为空（F2）；`run_state_store` 是进程内字典。

**备选**：
- A. 按 `conversation_id` 缓存 Agent 实例（有状态会话）。
- B. 每请求新建 Agent，从 `chat_message` 加载历史预填。

**决策**：B。

**理由**：A 使单 worker 假设更重、内存随会话增长、多 worker 不可用；B 与现有"无状态请求 + 持久化"的设计一致，`MySQLChatMemory` 已实现可直接接入。

**风险与缓解**：每次请求多一次 DB 读取；`MySQLChatMemory` 已有缓存，且按 `session_id` 索引存在。

---

## ADR-07：写操作确认——复用 ask_human 的等待/续跑机制，增加确认凭据

**背景**：`ask_human` 已实现"暂停 → `WAITING_FOR_HUMAN` → `run_state_store` 保存 → `/reply` 续跑"（`toolcall_agent.py` 第 214-217 行、第 395-411 行）。

**备选**：
- A. 写操作直接执行，依赖提示词约束。
- B. 写操作前必须获得服务端签发的确认凭据，复用 ask_human 的暂停机制等待用户。

**决策**：B。

**理由**：提示词约束不可靠；凭据绑定用户、动作、对象与参数摘要，可以防止"确认 A 执行 B"。

**风险与缓解**：Multi 模式下确认发生在 Supervisor 层、执行在 Specialist 内，需要 Supervisor 持有并传递凭据（路线图阶段 5）。

---

## ADR-08：角色与身份——角色由服务端身份推导，客户端不再传 `role`

**背景**：`chat_stream(role=...)` 来自 query 参数（F3），`userId` 亦由客户端自报（F4）。

**备选**：
- A. 保持 query 参数，前端负责传正确值。
- B. 鉴权中间件解析 token 得到 `user_id / role`，控制器不接受客户端传入的身份参数。

**决策**：B。过渡期（阶段 0）先固定角色为最低权限，直到鉴权接入。

**理由**：客户端可控的权限参数等价于没有权限控制。

**风险与缓解**：企业鉴权方案未定；若企业有统一网关，后端只需信任网关透传头。

---

## ADR-09：情感业务处置——配置开关停用，不删除

**背景**：情感业务（咨询、回访、画像、MQ 事件、恋爱知识库）与客服无关，但其 MQ 框架、Profile 注入机制、续跑机制可复用。

**决策**：`FEATURE_EMOTIONAL_CARE=false` 时不挂载路由、Skill `enabled: false`、Agent 不再装配；表与文件保留。RabbitMQ 框架改为承载工单事件；画像注入改为可插拔 Profile Provider。

**理由**：遵守"不删除现有文件"的工作纪律；降低回滚成本。

**风险与缓解**：停用代码长期不维护会腐化；在 README 标注"遗留模块"。

---

## ADR-10：进程内状态的持久化——优先 MySQL 实现，Redis 按需

**背景**：`_ACTIVE`、`run_state_store`、`checkpoint_store` 为进程内字典（F6）；`AgentRunStateStore` 已是 ABC；项目原则是复用现有依赖。

**备选**：
- A. 新增 MySQL 实现。
- B. 引入 Redis。

**决策**：A 优先；当取消信号的实时性要求高（轮询延迟不可接受）时引入 Redis。

**理由**：MySQL 已是强依赖，无新增运维；取消信号可用短轮询（1-2 秒）实现。

**风险与缓解**：轮询增加 DB 压力；只对运行中的任务轮询，任务结束即停止。

---

## ADR-11：模型配置——LLM 可注入并按 Agent 配置模型

**背景**：`ToolCallAgent.__init__` 内部 `self.llm = LLM()`，模型名硬编码 `qwen-plus`（F5）。

**决策**：`ToolCallAgent(tools, llm=None)`，`llm or LLM(model=config.LLM_MODEL_NAME)`；`AgentSpec.model` 可覆盖。Supervisor 可用更强模型，Specialist 可用更快模型。

**风险与缓解**：不同模型的 function calling 稳定性差异；在评测集中按 Agent 分别回归。

---

## 决策与路线图阶段对照

| ADR | 落地阶段 |
|---|---|
| ADR-08 角色/身份 | 阶段 0（过渡）/ 阶段 8（鉴权） |
| ADR-06 记忆接通 | 阶段 0 |
| ADR-11 模型注入 | 阶段 0 |
| ADR-09 情感停用 | 阶段 1 |
| ADR-04 Port/Adapter | 阶段 2 |
| ADR-01 手写 Supervisor | 阶段 3-4 |
| ADR-05 状态分层 | 阶段 3 |
| ADR-02 Agent 拆分 | 阶段 5-6 |
| ADR-07 写操作确认 | 阶段 5 |
| ADR-03 路由通道 | 阶段 7（评测后决定） |
| ADR-10 进程内状态持久化 | 阶段 8 |
