# GAP_ANALYSIS.md — 现状与目标（Single + Multi-Agent 智能客服）差距分析

> 目标系统定义见任务书：① 原 Single Agent 转型为独立客服 Agent；② 新增 Supervisor + Specialist Agents；③ 两种模式共享基础设施、执行流程相互独立。
> 本文件位于 `docs/multi_agent_upgrade/`，与项目根目录原有的 `GAP_ANALYSIS.md`（Python 版 vs Java 版功能对比，2026-09）无关，后者未做任何改动。

---

## 1. 逐项差距总表

图例：**复用** = 不改即可用；**改造** = 保留结构、改业务语义或补缺口；**新增** = 当前不存在；**停用** = 从客服业务链路摘除（不删除代码）。

| # | 目标能力 | 现状（代码依据） | 判定 | 说明 |
|---|---|---|---|---|
| 1 | Agent 执行循环（think/act） | `BaseAgent → ReActAgent → ToolCallAgent` | **复用** | 与业务无关的 ReAct 循环，可被任意数量的 Agent 实例共享 |
| 2 | 执行控制（步数/超时/取消/重试/检查点） | `AgentHarness` + `HarnessLimits` | **复用 + 改造** | 可直接包任意 `BaseAgent`；需要支持 Supervisor 给子 Agent 下发更紧的限制（子 Agent 超时必须小于父级剩余时间） |
| 3 | 统一执行状态 | `AgentExecutionState`（`state.py`） | **改造** | 需补 `parent_task_id`、`mode(single/multi)`、`plan` 字段；与 `schema.AgentState` 的关系需明确（见 §4.3） |
| 4 | 执行轨迹 | `AgentTrace` + `agent_trace` 表 | **改造** | 需支持父子 Trace 关联（Supervisor 一条、每个 Specialist 一条）、按 `root_task_id` 聚合查询 |
| 5 | LLM 调用层 | `app/llm.py`，模型名硬编码 `qwen-plus` | **改造** | 支持按 Agent 配置模型（Supervisor 可用更强模型，Specialist 可用更快模型）；支持注入而非 `ToolCallAgent.__init__` 内部 `LLM()` |
| 6 | Tool Calling 与工具注册 | `ToolRegistry` / `ToolCollection` / `BaseTool` | **复用 + 改造** | 注册机制可复用；需新增"按名字集合装配"（替代 `SupportAgent.__init__` 的硬编码）；元数据需补 `data_scope`、`requires_confirmation` |
| 7 | 角色权限 | `ROLE_TOOLS` 三角色白名单 | **改造** | 角色语义从 visitor/member/developer 映射为客户/坐席/管理员；角色来源必须从服务端身份推导（当前是 query 参数，F3） |
| 8 | 业务工具（客户/商品/订单/物流） | **不存在** | **新增** | 需经 Service Layer（Port + Adapter）接入，不能直接在 Tool 里写 HTTP |
| 9 | 知识库检索 | `RAGSearchTool` + `UnifiedRetriever` + pgvector | **改造** | 工具描述与 `status` 参数是情感语义；集合需增加客服知识集合；检索器本身可直接复用 |
| 10 | Prompt 管理 | `prompts.py` 三段常量 | **改造** | 拆为"每个 Agent 一组提示词"，按 Agent 配置加载；结构（角色/准则/引导/约束重读）保留 |
| 11 | Skill 路由 | `SkillRegistry/Selector/Loader` + 4 个 Skill | **复用框架 + 改造内容** | 框架可复用为"客服话术 Skill"；情感 Skill 停用；也可作为 Supervisor 路由的规则通道（见 ADR-03） |
| 12 | 短期记忆 | `BudgetedMemory` + `token_budget` | **复用** | 每 Agent 实例一份；Multi-Agent 下每个子 Agent 独享自己的工作记忆 |
| 13 | 跨请求对话历史 | `MySQLChatMemory` 存在但未接入；前端不传历史 | **改造（接通）** | 请求开始时按 `conversation_id` 加载最近 N 轮；当前完全缺失（F2） |
| 14 | 长期记忆注入 | `MemoryManager.build_context` 仅在 `run()` 生效 | **改造（修复）** | 流式路径必须调用 `load_memory_context()`（F1） |
| 15 | 客户画像 | `EmotionProfile` always 注入 | **改造** | 换成 Customer Context（会员等级、历史工单、偏好），来源 CRM |
| 16 | 会话状态（run state） | `run_state_store` 进程内字典 | **改造** | 多 worker 部署需 MySQL/Redis 实现；接口 `AgentRunStateStore(ABC)` 已是抽象类，可直接加实现类 |
| 17 | 任务状态 | `agent_task` 表 + `AgentTaskStore` | **复用 + 改造** | 增加 `root_task_id`、`agent_name` 已有；增加子任务行 |
| 18 | 任务规划 / Supervisor | **不存在** | **新增** | Planner（单次/多步）+ 调度（串行/并行）+ 整合 |
| 19 | Agent Registry | **不存在**（有 `SkillRegistry` 可参照） | **新增** | 元数据驱动注册 Specialist（名称、描述、工具、数据域、风险等级） |
| 20 | Agent Result Protocol | **不存在**（工具结果是自由文本） | **新增** | 结构化 `AgentResult`，Supervisor 据此整合与失败恢复 |
| 21 | 任务执行追踪（父子） | 单层 `task_id` | **改造** | `root_task_id` + 每个子 Agent 独立 Trace |
| 22 | 身份认证 | **不存在** | **新增** | 鉴权中间件；`userId` 从 token 解析 |
| 23 | 客户身份校验 | **不存在** | **新增** | 查询他人订单/客户信息必须校验归属 |
| 24 | 写操作确认 | `ask_human` 可暂停等待 | **改造** | 把 ask_human 泛化为"确认类工具"，并记录确认凭据 |
| 25 | 审计日志 | `agent_tool_call`（工具级） | **改造** | 增加业务操作审计（谁、何时、对哪个对象、做了什么、结果） |
| 26 | 脱敏 | `trace.redact_text` | **复用** | 直接用于业务数据进入 Trace/日志前 |
| 27 | 事件驱动后处理 | RabbitMQ 发布/消费/幂等/DLQ/延迟 | **复用框架 + 改造事件类型** | 事件类型从情感关怀换成工单/回访/满意度 |
| 28 | 评测体系 | `evaluation/`（20 条情感用例） | **复用框架 + 重建数据集** | 需新增客服用例、Multi-Agent 用例（路由准确率、并行正确性、子任务失败恢复） |
| 29 | 测试基础设施 | `tests/fakes.py` FakeLLM / RecordingTool | **复用 + 扩展** | 需新增 FakeSpecialistAgent、FakeBusinessPort |
| 30 | SSE 协议 | `data / ask_human / done / error` | **复用 + 扩展** | 增加 `mode`、`agent`（当前执行的 Agent 名）、`confirm` 事件 |
| 31 | 配置管理 | `config.py` 模块级常量 | **改造** | 增加模式开关、各 Agent 的模型/限制、业务系统 endpoint（Mock 开关） |
| 32 | 前端 | `chat.ts` 只传 message/chatId/runId/replyType | **改造** | 传 token；展示当前 Agent / 计划步骤；确认交互组件 |
| 33 | 情感业务（consultation/emotion/love_rag） | 完整存在 | **停用** | 不删除，配置开关关闭路由与 Skill |

---

## 2. 关键问题的明确回答

### 2.1 当前项目已经具备什么能力？

- 一个**与业务无关的 ReAct Agent 运行时**（循环、状态、轨迹、异常分类、续跑）。
- 一个**执行控制层**（Harness）。
- 一套**工具治理**（元数据、角色过滤、执行侧校验、超时/重试/检查点）。
- 一套**可降级的路由机制**（Skill 选择：规则 → LLM → 兜底）。
- 一套**三层记忆实现**（短期 token 预算、长期情景/语义、画像注入）—— 但流式路径未接通。
- 一套**统一 RAG 检索**（多集合、自适应阈值、去重、引用）。
- 一套**事件驱动后处理框架**（RabbitMQ）。
- 一套**评测与归因框架**。

### 2.2 哪些能力可以直接复用？

`agent/base.py`、`react_agent.py`、`toolcall_agent.py`、`harness.py`、`trace.py`、`exceptions.py`、`checkpoint.py`、`run_state_store.py`（接口）、`task_store.py`、`trace_store.py`、`tools/base_tool.py`、`tools/registry.py`、`tools/tool_collection.py`、`memory/short_term.py`、`memory/token_budget.py`、`memory/long_term.py`（除 `_load_profile`）、`rag/retriever.py`、`skills/` 框架、`llm.py`、`schema.py`、`evaluation/` 框架、`tests/fakes.py`。

### 2.3 哪些能力需要改造？

| 模块 | 改造点 | 改动规模 |
|---|---|---|
| `agent/support_agent.py` | 从"硬编码装配"改为"按配置装配"；重命名为 `CustomerServiceAgent`；工具集来自工厂 | 小（文件本身 70 行） |
| `prompts.py` | 拆为按 Agent 分组的提示词；新增客服人设 | 小 |
| `agent/base.py` | `run_stream()` 补 `load_memory_context()`；`bind_context` 增加 `root_task_id` | 小 |
| `agent/toolcall_agent.py` | `LLM` 改为可注入；`act()` 增加并行执行开关；子 Agent 不注入 Skill 时跳过选择 | 小-中 |
| `agent/state.py` | 增加 `parent_task_id`、`mode`、`plan` | 小 |
| `agent/trace.py` / `trace_store.py` | 增加 `root_task_id` 列与聚合查询 | 小-中 |
| `tools/registry.py` | 元数据增加 `data_scope` / `requires_confirmation`；角色语义映射 | 小 |
| `tools/RAGSearchTool.py` | 文案与 `status` → `category` | 小 |
| `memory/long_term.py` | `_load_profile` 抽象为可插拔的 Profile Provider | 小 |
| `memory/manager.py` | 增加按会话加载历史的入口 | 中 |
| `controller/manus_controller.py` | 增加鉴权依赖、`mode` 参数、Agent 工厂、SSE 新事件 | 中 |
| `config.py` | 分组配置 + 校验 | 小 |
| `evaluation/agent_eval_dataset.json` | 重建客服用例 | 中 |
| 前端 `chat.ts` | token、mode、新事件 | 中 |

### 2.4 哪些能力需要新增？

| 新增模块 | 职责 | 参照的现有实现 |
|---|---|---|
| `app/agents/registry.py`（Agent Registry） | 注册 Supervisor 与 Specialist 的元数据与构造工厂 | `app/skills/registry.py` |
| `app/agents/factory.py` | 按 `mode + role` 构造 Agent 及其工具集 | `SupportAgent.__init__` 的逻辑外提 |
| `app/agents/supervisor.py` | 计划、调度、整合、失败恢复 | 无（新增） |
| `app/agents/protocol.py` | `AgentResult` / `AgentTaskSpec` / `PlanStep` | `state.py` 的 Pydantic 风格 |
| `app/agents/agent_as_tool.py` | 把 Specialist 包装成 Supervisor 可调用的工具 | `tools/base_tool.py` |
| `app/services/business/ports.py` | 业务系统 Port（Protocol） | `run_state_store.py` 的 ABC 风格 |
| `app/services/business/adapters/mock_*.py` | Mock 适配器（JSON fixtures） | 无 |
| `app/services/business/adapters/http_*.py` | 真实 HTTP 适配器（未来） | 无 |
| `app/tools/business/*.py` | 客户/商品/订单/物流工具 | 现有工具的 `BaseTool` 子类写法 |
| `app/auth/*` | 鉴权与身份解析 | 无 |
| `app/audit/*` | 业务操作审计 | `trace_store.py` 的写法 |
| 客服知识文档 + 索引脚本 | `knowledge_docs/customer_service/*.md` | `app/rag/docs/` |

### 2.5 哪些模块需要解耦？

1. **提示词与装配**：`SupportAgent` 直接 import `prompts.py` 常量 → 改为按 Agent 配置注入。
2. **LLM 与 Agent**：`ToolCallAgent.__init__` 内部 `self.llm = LLM()` → 改为构造参数注入（默认仍 `LLM()`，向后兼容）。
3. **画像与长期记忆**：`LongTermMemoryStore._load_profile` 直接 import `EmotionProfile` → 抽象 Profile Provider。
4. **业务系统访问与工具**：当前没有业务系统访问，但新增时必须从第一步就走 Port，禁止在 Tool 里直接 `requests.get`。
5. **路由注册**：`main.py` 逐个 include → 情感路由用配置开关控制是否挂载。
6. **Skill 内容与 Skill 框架**：Skill 框架保留，Skill 目录按业务域拆分（`skills/customer_service/*`）。

### 2.6 哪些模块需要重构？

只有 `manus_controller.py` 的 `chat_stream` 需要**中等重构**：当前把"构造 Agent → 构造 Harness → 落库 → SSE → 持久化"全部写在一个函数里，Single/Multi 两种模式会复制这段逻辑。应抽出 `AgentRunner`（或 `run_service`）统一处理"构造 → 执行 → 持久化"，控制器只负责协议转换。

### 2.7 哪些模块需要停用？

`consultation_controller`、`services/consultation_service.py`、`services/follow_up_service.py`、`services/emotion_profile_service.py`、`services/emotional_care_post_process.py`、`domain/consultation_effect_evaluator.py`、`mq/event.py` 的事件类型、`rag/love_rag.py`、`rag/love_docs/`、`skills/emotional_support`、`skills/relationship_advice`、`db/models.py` 中 4 张情感表（表保留，不再写入）。

**停用方式**：配置开关 `FEATURE_EMOTIONAL_CARE=false` → 不挂载路由、Skill `enabled: false`、`SupportAgent` 不再装配。不删除文件、不删表。

### 2.8 当前架构是否适合直接扩展 Multi-Agent？

**适合扩展，不适合"直接"扩展。**

- 适合的理由：运行时（循环 + 控制 + 状态 + 轨迹 + 工具治理）是通用的；`ToolCallAgent` 本质是"一个带工具集的 LLM 循环"，把它实例化多次、各配不同工具集与提示词，就是 Specialist；Supervisor 把 Specialist 当作工具调用，可以复用整套 function calling 机制，不需要引入图编排框架。
- 不能"直接"的理由：缺少 §2.4 中的 Registry / Protocol / Supervisor / Port / Auth 五类模块；`act()` 顺序执行不支持并行；状态与轨迹没有父子关系；三处进程内状态阻碍多 worker；F1-F4 四个基础问题必须先修，否则 Multi-Agent 会把问题放大（例如 5 个 Agent 都读不到对话历史）。

### 2.9 是否需要引入新的框架或依赖？

**必需：无。** 可选：鉴权库（如 `python-jose` / `PyJWT`，或复用企业现有 SSO SDK）、Redis（多 worker 时）、`httpx`（已在依赖中，用于真实业务系统适配器）。详见 `TECHNOLOGY_RECOMMENDATIONS.md`。

### 2.10 是否需要调整数据结构和 API？

| 类型 | 调整 |
|---|---|
| 新表 | `agent_run_plan`（或复用 `agent_task` 增加 `plan_json` 列）、`business_audit_log`、`confirmation_token`（或复用 run_state） |
| 改表 | `agent_task` / `agent_trace` 增加 `root_task_id`、`mode`、`parent_task_id` |
| 不改 | 10 张现有表结构不变（情感表保留不写） |
| API | `GET /api/ai/manus/chat` 增加 `mode` 参数与鉴权头；SSE 增加 `agent` / `plan` / `confirm` 事件；新增 `POST /api/ai/manus/confirm/{token}`；其余接口保持 |

---

## 3. 特别分析

### 3.1 现有 Single Agent 如何转型为客服 Agent

| 步骤 | 改动 | 依据 |
|---|---|---|
| 1 | 修复 F1/F2：流式路径加载记忆、按 `conversation_id` 加载历史 | `base.py` 第 171-181 行、`chat.ts` 第 133-145 行 |
| 2 | 新建客服提示词组（角色：企业客服；准则：先查后答、不编造价格/政策、写操作需确认、超范围转人工；下一步引导按客服意图重写） | `prompts.py` 结构 |
| 3 | 用 Agent 工厂替换硬编码：`CustomerServiceAgent = ToolCallAgent + 客服工具集 + 客服提示词`，不继承 `SupportAgent` | `support_agent.py` 第 36-48 行 |
| 4 | 接入业务工具（经 Port） | 无 |
| 5 | Skill 内容替换：`daily_consultation` → `account_and_billing` / `order_inquiry` / `after_sales` 等 | `skills/daily_consultation/skill.yaml` |
| 6 | RAG：新增客服知识集合，`RAGSearchTool` 文案与参数通用化 | `RAGSearchTool.py` 第 39-45 行 |

### 3.2 如何在保留 Single Agent 的同时引入 Supervisor

Supervisor 是**一个新的 `BaseAgent` 子类**，而不是修改 `ToolCallAgent`。Single Agent 路径的代码（`CustomerServiceAgent`）不 import 任何 Supervisor 模块；Supervisor 通过 Agent Registry 按名字拿 Specialist 的工厂。两条路径在控制器层由 `mode` 参数分流。

### 3.3 两种运行模式如何共享底层能力

共享：`llm.py`、`harness.py`、`state.py`、`trace.py`、`exceptions.py`、`tools/registry.py`、`tool_collection.py`、`memory/*`、`rag/retriever.py`、`db/*`、`task_store.py`、`trace_store.py`、SSE 事件格式、`AgentRunner`（构造→执行→持久化）。

### 3.4 两种模式如何保持执行流程独立

- Single：`AgentRunner` 直接构造 `CustomerServiceAgent` + Harness，执行 `run_stream`，一条 Trace，一个 task。
- Multi：`AgentRunner` 构造 `SupervisorAgent` + Harness；Supervisor 在自己的 `act()` 中调用 `agent-as-tool`，每个子调用创建独立 Specialist 实例 + 独立 Harness + 独立 Trace（带 `parent_task_id`）。
- 互不引用：`CustomerServiceAgent` 与 `SupervisorAgent` 之间没有 import 关系，只共享基类与基础设施。

### 3.5 是否需要统一 Agent State

需要，但是**分层统一**而非合并：

| 层 | 现有 | 目标 |
|---|---|---|
| 循环控制状态 | `schema.AgentState`（IDLE/RUNNING/FINISHED/ERROR/WAITING_FOR_HUMAN） | 保留，表示"某个 Agent 实例当前处于循环的哪个阶段" |
| 任务生命周期 | `state.ExecutionStatus`（7 态） | 保留，表示"一次执行的结果状态" |
| 新增：编排状态 | 无 | `PlanState`（PENDING / DISPATCHED / RUNNING / SUCCEEDED / FAILED / SKIPPED），只属于 Supervisor |
| 新增：关联 | 无 | `root_task_id` / `parent_task_id` 贯穿 `AgentExecutionState`、`AgentTrace`、`agent_task` |

### 3.6 是否需要 Agent Registry

需要。没有 Registry，Supervisor 只能硬编码 Specialist 列表，新增 Agent 要改 Supervisor 代码。Registry 让"Supervisor 可调度哪些 Agent"变成配置，并给 Supervisor 提供"候选 Agent 描述列表"用于路由。

### 3.7 是否需要 Task Planner

需要轻量版，但**不建议独立成复杂的规划器**。客服场景 80% 是单意图问题（查订单 / 查政策 / 查物流），直接路由即可；只有复合问题（"我上周买的手机什么时候到，如果不到了能不能退"）需要拆成多步。推荐：Supervisor 一次 LLM 调用输出"计划"（0-1 个或多个子任务），不引入单独的 Planner 模型调用。

### 3.8 是否需要统一 Agent Result Protocol

需要。当前工具返回自由文本（`str(result)`），Supervisor 无法区分"子 Agent 成功但没查到"与"子 Agent 执行失败"。结构化结果是失败恢复与整合的前提。

### 3.9 是否需要任务执行追踪

需要，在现有 `agent_task` + `agent_trace` 上扩展父子关系即可，不需要新建独立系统。

### 3.10 如何避免重复开发业务工具

工具只写一份，放在 `app/tools/business/`，Single Agent 与对应 Specialist **共用同一个工具类**。区别只在"谁装配了它"：Single Agent 装配全部业务工具；Specialist 只装配自己域的工具。工具内部只调用 Port，不感知调用者是哪个 Agent。

---

## 4. 风险与前置条件

| 风险 | 说明 | 缓解 |
|---|---|---|
| 基础缺陷被放大 | F1-F4 在 Multi-Agent 下影响 ×N | 路线图第 0 阶段先修 |
| Token 成本上升 | Multi-Agent 至少 2 次 LLM 调用（Supervisor + Specialist）+ 整合 | 默认 Single；Multi 只对复合意图启用；子 Agent 使用小预算 |
| 延迟上升 | 串行调度使用户等待时间倍增 | 独立子任务并行；Supervisor 的整合步与最后一个子任务结果合并 |
| 权限面扩大 | 业务工具涉及客户数据 | Port 层统一做身份与归属校验，Tool 层不信任 LLM 参数中的 user_id |
| 评测失真 | 现有 20 条评测用例全部是情感场景 | 第 1 阶段同步重建评测集，作为后续每个阶段的回归基线 |
| 前端兼容 | SSE 新增事件 | 保留原事件不变，新事件前端未识别时忽略 |
