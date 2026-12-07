# 智能客服 Multi-Agent 改造 Prompt

> 使用方法：把下面「---」之间的全部内容复制给编码 Agent。建议按阶段执行——每完成一个阶段停下来汇报，确认后再继续。
> 配套设计文档在 `docs/multi_agent_upgrade/`。设计文档中凡与本文冲突的地方（尤其是"情感业务用开关停用、不删除"的说法），以本文为准：**项目整体转型为智能客服，情感智能体相关内容全部移除。**
> 参考项目：`C:\Users\30674\Desktop\fulfillops-agent-main\fulfillops-agent-main`。只借鉴其工程机制（提示词版本化、结构化路由、护栏、记忆治理、RAG 分层、业务 Trace、Port/Adapter 等），不照搬它的 LangGraph / LlamaIndex / PostgreSQL 技术栈。

---

## 一、角色与任务

你是一名资深 AI Agent 架构师和 Python 后端工程师。项目是 `ai-agent-love-python`（FastAPI 后端，路径 `C:\Users\30674\Desktop\ai-agent-love\ai-agent-love-python`）。

项目定位已经变更：**整个项目不再与情感智能体相关，转型为企业智能客服系统**。你的任务有两部分：

1. 把 `SupportAgent` 直接改造为 `CustomerServiceAgent`，并把项目中所有情感智能体相关的内容移除。
2. 在此基础上，把系统升级为**同时支持 Single Agent 和 Multi-Agent 两种运行模式**的智能客服系统。

先阅读 `docs/multi_agent_upgrade/` 下的设计文档，再阅读相关源码，然后按第七节的阶段顺序实施。设计文档与实际代码冲突时，以代码为准，并在汇报中指出冲突。

## 二、必须遵守的纪律

1. 情感智能体相关代码直接删除，不保留配置开关，不保留兼容别名。
2. 与业务无关的基础设施必须保留并复用，包括：Agent 执行循环、执行控制、状态与轨迹、工具注册与权限、Skill 框架、记忆、检索、消息队列框架、评测框架。
3. `SupportAgent` 更名为 `CustomerServiceAgent` 后，项目中不得再出现 `SupportAgent` 这个名字（代码、测试、文档、数据库默认值都不允许）。
4. Single Agent 路径不能依赖任何 Multi-Agent 模块：`CustomerServiceAgent` 不得 import `SupervisorAgent`、`AgentRegistry`、`AgentAsTool`。
5. Agent 对外接口保持不变：`run`、`run_stream`、`resume_with_human_reply` 的签名和返回事件不变；SSE 现有事件（`data`、`ask_human`、`done`、`error`）格式不变，只新增事件。
6. 数据库表结构的变更只允许两种：给 `agent_task`、`agent_trace` 增加可空列（用幂等 ALTER，写法参照 `app/agent/trace_store.py` 的 `_ensure_session_role_column`）；新建表。删除情感业务表、清空恋爱知识库集合属于不可恢复操作，必须先向用户确认，确认后才执行迁移脚本。
7. 测试全部使用 Mock（`tests/fakes.py` 的 `FakeLLM` 等），不得调用真实付费接口，不得连接真实业务系统。只覆盖情感业务的测试文件直接删除；其余测试必须全部通过。每个阶段新增对应的测试。
8. 不引入 LangGraph、LlamaIndex、AutoGen、CrewAI 等新框架。新增依赖只允许鉴权库（且仅在确认企业没有统一鉴权网关时）。参考项目里的图编排、混合召回与精排等能力，只借鉴机制，用现有自研循环 / pgvector / 规则组件实现。
9. 不在工具里直接写 HTTP 调用业务系统。工具只依赖 Service Layer 的 Port，Port 的实现是可替换的 Adapter。
10. 工具参数不接受 `user_id`，身份只来自服务端解析的请求上下文。所有按客户过滤的查询在 Port 层校验归属。
11. 不在代码和日志中硬编码或输出任何密钥。
12. 决策优先级固定为：当前真实业务数据 > 当前有效的业务规则/知识库 > 历史案例。Agent 只负责理解、规划、给出建议和发起受控操作；实际业务写入一律由业务系统执行，且必须经过用户确认。
13. 每个阶段结束后：运行全部测试，运行 `python -m evaluation.run_eval --offline`，与基线对比，然后停下汇报改动、测试结果、评测结果和遗留问题，等待确认后再进入下一阶段。

## 三、现有代码的关键事实（已核实，实施时以此为准）

- 继承链：`BaseAgent`（`app/agent/base.py`）→ `ReActAgent` → `ToolCallAgent`（`app/agent/toolcall_agent.py`）→ `SupportAgent`（`app/agent/support_agent.py`）。
- `SupportAgent` 被以下位置引用，更名时必须全部同步：`app/controller/manus_controller.py`、`evaluation/__init__.py`、`evaluation/run_eval.py`、`evaluation/agent_evaluator.py`、`tests/` 下多个测试文件（部分测试通过 `monkeypatch.setattr(mc, "SupportAgent", ...)` 替换控制器中的 Agent 类，更名后这些替换目标也要改）、`test/` 下的早期脚本、`app/agent/state.py`、`trace.py`、`task_store.py`、`trace_store.py` 中的 `agent_name` 默认值。
- `app/prompts.py` 的提示词已经改为客服人设（客服名字"小智"），不需要再改写。
- 情感智能体相关内容清单（全部移除）：
  - 路由与服务：`app/controller/consultation_controller.py`，`app/services/consultation_service.py`、`follow_up_service.py`、`emotion_profile_service.py`、`emotional_care_post_process.py`，`app/domain/consultation_effect_evaluator.py`，`app/schemas_consultation.py`，以及 `app/main.py` 中对它们的挂载。
  - 数据模型：`app/db/models.py` 中的 `ConsultationRecord`、`ConsultationFollowUp`、`EmotionProfile`。`ProcessedEventLog` 是通用的消息幂等日志，保留。
  - 记忆：`app/memory/long_term.py` 的 `_load_profile` 读取 `EmotionProfile`，需要移除对它的依赖。
  - 知识库：`app/rag/love_rag.py`、`love_eval.py`、`love_eval_dataset.json`、`love_docs/`；`app/rag/retriever.py` 中对 `love_knowledge` 集合的加载和中文名标注；`app/tools/RAGSearchTool.py` 中"恋爱指导"的描述和"单身/恋爱/已婚"的 `status` 参数。
  - Skill：`app/skills/emotional_support/`、`app/skills/relationship_advice/`。
  - 工具文案：`app/tools/PDFGenerationTool.py` 中"恋爱咨询报告"的描述和 `love_report.pdf` 默认文件名。
  - 消息队列：`app/mq/` 中的事件类、事件类型和处理逻辑都是情感的。发布、消费、幂等、死信、延迟投递这套框架保留并改名用于客服事件；旧的 `emotional_care_*` 队列在消息队列服务端仍然存在，改名后需要删除旧队列，这一步要先向用户确认。
  - 测试与评测：只覆盖情感业务的测试；`evaluation/agent_eval_dataset.json` 中的情感用例；`app/rag/eval/default_dataset.json` 中的恋爱用例。
  - 文档：`README.md`、`ARCHITECTURE.md`、`pyproject.toml` 的项目描述、`app/skills/README.md`、`app/tools/README.md`、`app/memory/README.md`、`app/rag/README.md` 中的情感内容。
- 执行控制：`AgentHarness`（`app/agent/harness.py`），默认 `max_steps=10`、`max_tool_calls=20`、`tool_timeout=30s`、`total_timeout=120s`。
- 工具治理：`ToolRegistry` + `ToolCollection`（`app/tools/registry.py`、`tool_collection.py`），按角色过滤可见工具，执行时二次校验。
- 已知缺陷，阶段 2 必须修复：
  1. `BaseAgent.run_stream()` 没有调用 `load_memory_context()`（只有 `run()` 在 `base.py` 第 105 行调用），流式路径下长期记忆恒为空。
  2. 每个请求新建 Agent，`BudgetedMemory` 为空；前端只传 `message / chatId / runId / replyType`，跨请求没有对话历史；`app/chatmemory/MySQLChatMemory.py` 在 `app/` 内没有任何引用。
  3. `chat_stream` 的 `role` 和 `userId` 都是客户端查询参数，没有鉴权；传 `role=developer` 可获得 `terminal` 工具。
  4. `LLM(model="qwen-plus")` 模型名硬编码，`config.LLM_MODEL_NAME` 没有用于主链路。
  5. `manus_controller._ACTIVE`、`run_state_store`、`checkpoint_store` 是进程内字典。
- `ToolCallAgent.act()` 顺序执行工具（`toolcall_agent.py` 第 208 行）。
- `ask_human` 的暂停与续跑机制：`WAITING_FOR_HUMAN` 状态 + `run_state_store` + `POST /api/ai/manus/reply`。
- 现有 `AgentExecutionState`（`app/agent/state.py`）和 `AgentTrace`（`app/agent/trace.py`）负责执行状态与轨迹，脱敏用 `redact_text`。
- `requirements.txt` 是 UTF-16LE 无 BOM 编码，`pip install -r` 会失败。
- `langgraph` 在依赖中，但代码从未使用。

## 四、目标架构

- **模式一 Single Agent**：`CustomerServiceAgent` 继承 `ToolCallAgent`，装配全部业务工具和客服提示词，独立完成客户、商品、订单、物流查询，知识库检索，多轮对话，写操作确认。
- **模式二 Multi-Agent**：
  - `SupervisorAgent` 继承 `BaseAgent`，负责理解需求、制定计划、选择并调度业务 Agent、整合结果、失败恢复。它自己没有业务数据工具。
  - 业务 Agent 通过"Agent 即工具"的方式供 Supervisor 调用：每个业务 Agent 包装成一个 `BaseTool`，调用时创建独立实例、独立 Harness、独立轨迹，返回结构化的 `AgentResult`。
  - 无依赖的子任务用 `asyncio.gather` 并行，有依赖的顺序执行。
- **业务 Agent 数量**：3 个——`CRMAgent`（客户、会员、服务历史）、`OrderFulfilmentAgent`（订单、物流）、`ProductAgent`（商品、价格、库存）。物流做成订单 Agent 内的工具，知识检索做成所有 Agent 共用的工具。具体数量以用户确认为准（见第六节）。
- **模式切换**：`GET /api/ai/manus/chat` 新增参数 `mode`，取值 `single` 或 `multi`，默认 `single`。
- **Service Layer**：工具只依赖 Port（Python `Protocol`）；Port 的实现分 Mock Adapter 和未来的 HTTP Adapter，由配置 `BUSINESS_ADAPTER_MODE` 选择。
- **权限**：角色改为 `customer`（默认）、`agent`（客服坐席）、`admin`。写操作（取消订单、申请退款、修改地址、修改客户信息）执行前必须获得服务端签发的确认凭据。
- **状态与轨迹**：`AgentExecutionState`、`AgentTrace`、`agent_task`、`agent_trace` 增加 `root_task_id`、`parent_task_id`，用于父子任务关联。现有 `schema.AgentState` 与 `state.ExecutionStatus` 两套枚举保留，不合并。

### 情感能力的转化目标（不要直接丢掉机制）

| 情感智能体原有能力 | 转化为客服能力 | 实现位置 |
|---|---|---|
| `EmotionProfile` 情绪画像、always 注入提示词 | **客户上下文（Customer Context）**：会员等级、历史工单数、投诉偏好、常用联系方式（脱敏），会话开始时注入 | `LongTermMemoryStore` 的 Profile Provider 改为读 CRM（经 `CustomerPort`），未接入前用 Mock 数据 |
| RabbitMQ 咨询完成 → 建回访 → 延迟提醒 → 回访完成的事件闭环 | **工单闭环**：会话结束发工单创建事件；按 SLA 用 TTL 延迟队列做超时催办；工单关闭后发满意度回访事件 | `app/mq/` 框架保留，事件类型与队列名改为客服语义 |
| 事件 ID 幂等、死信队列、publisher confirm | 原样保留，用于工单事件不重复建单和失败告警 | `app/mq/event.py`、`publisher.py`、`consumer.py` |

注意：客户上下文只放脱敏摘要，完整手机号、地址、订单信息不进入提示词；工单事件必须携带客户 ID 与工单 ID 用于审计。

### 参考项目可借鉴的机制（落实到本项目的做法）

| 参考机制（来自 fulfillops-agent） | 本项目落地方式 | 阶段 |
|---|---|---|
| `config/model_gateway.yaml` 的 `prompt_profiles`：use_case → prompt_id → path → version → output_contract；加载器计算 `prompt_hash` 记入 Trace，文件缺失回退内置提示词 | 把 `app/prompts.py` 拆为注册表 + YAML 提示词文件；每条提示词带 `id / version / output_contract`，加载后把 `prompt_hash` 写入 Trace；保留内置兜底，避免文件缺失导致服务不可用 | 3 |
| `hybrid_service.py` 的规则与模型结果 reconcile：硬规则信号不被低置信度模型覆盖；跨域标记触发多域意图 | 在现有 `SkillSelector` 上加一层 reconcile：规则强命中优先，模型只在低置信度时补全；识别"订单 + 商品"这类跨域问题并自动切到 Multi 模式 | 3、6 |
| `guardrails.py` 的输入归一化 + 危险命令拦截，`ToolOutputSanitizer` 的工具输出脱敏 | 在 `AgentRunner` 入口做输入归一化与注入拦截；在 `ToolCollection.execute` 之后统一脱敏工具输出，不信任外部网页与知识库文本里的指令 | 4、10 |
| `memory/governance.py` 的脱敏 → 冲突检测 → 优先级（规则>会话>客户>全局）→ 决策与写入分离；`FORBIDDEN_BUSINESS_MEMORY_KEYS` 禁止存实时业务事实 | 长期记忆只存稳定偏好，不存订单状态、库存、运单号等实时数据；写入前做冲突检测与脱敏，按来源定优先级 | 3 |
| `rag_query_planner / query_rewriter / retrieval / reranker / rag_answer_builder` 分层，每层可降级 | 在现有 `UnifiedRetriever` 外补"计划 → 改写 → 检索 → 重排 → 答案结构化"；答案固定输出 `conclusion / key_rules / suggested_actions / coverage_note` 四段，检索不到时 `coverage_note` 明确写明 | 3、8 |
| `trace_context.py` 的 ContextVar 贯穿 + 业务事件语义；`audit_log.py` 技术 Trace 与业务审计分离 | 用 `contextvars` 贯穿 task_id，子 Agent 自动继承；Trace 增加 `PLAN_UPDATED / CONFIRMATION_GRANTED / TICKET_CREATED / HANDOFF` 事件；业务审计只写 `business_audit_log` | 5、7 |
| `repositories/*.py` 的 Protocol + SQLAlchemy 实现 + Pydantic schema | 已规划的 Port/Adapter 按此落地；客户上下文用独立的 Pydantic 模型定义，不用裸 dict 穿过 Agent | 4 |
| `tests/eval/test_agent_quality.py` 的 Golden Case（含 `expected_tools / evidence_requirements / hard_fail_conditions`）+ 双层评测 | 客服评测集补上硬失败条件（如"编造政策""未确认就执行写操作"）；规则层做确定性校验，Judge 层做主观打分 | 1、9 |

## 五、需要新增的目录与模块（建议结构）

```
app/
├── agents/                      # 新增
│   ├── registry.py              # AgentRegistry + AgentSpec
│   ├── factory.py               # AgentFactory：按 mode + role 装配
│   ├── runner.py                # AgentRunner：构造 → 执行 → 持久化 → SSE 事件
│   ├── protocol.py              # AgentResult / PlanStep / PlanState
│   ├── supervisor.py            # SupervisorAgent
│   ├── agent_as_tool.py         # 把业务 Agent 包装成工具
│   ├── customer_service_agent.py   # 由 app/agent/support_agent.py 更名并迁入
│   ├── crm_agent.py / order_agent.py / product_agent.py
│   └── specs/*.yaml             # 各 Agent 的元数据配置
├── prompts/                     # 新增：注册表 + YAML 提示词（id/version/output_contract）
│   ├── registry.py              # 加载、校验、prompt_hash、内置兜底
│   └── *.yaml
├── guardrail/                   # 新增：输入归一化/注入拦截 + 工具输出脱敏
├── services/business/           # 新增
│   ├── ports.py                 # CustomerPort / OrderPort / LogisticsPort / ProductPort / KnowledgePort
│   ├── context.py               # RequestContext
│   ├── schemas.py               # 客户上下文等 Pydantic 模型
│   ├── adapters/mock_*.py       # Mock 实现
│   ├── adapters/http_*.py       # 未来实现，本阶段可为空壳
│   └── fixtures/*.json          # Mock 数据
├── tools/business/              # 新增：customer_* / order_* / logistics_* / product_* 工具
├── auth/                        # 新增：鉴权与身份解析
├── audit/                       # 新增：业务操作审计
└── services/confirmation.py     # 新增：写操作确认凭据
```

## 六、实施前必须先向用户确认的问题

1. 鉴权方案：企业是否有统一鉴权网关或 SSO？如果没有，是否同意引入 `PyJWT`？
2. 部署形态：单进程还是多进程？这决定最后一个阶段是否需要跨进程的状态存储。
3. 业务 Agent 数量：采用 3 个（物流并入订单、知识作为共享工具），还是按 5 个拆分？
4. 业务接口文档：CRM、ERP、订单、物流系统是否有接口文档？没有的话全部使用 Mock。
5. `terminal` 工具是否在客服场景彻底移除？
6. 情感业务的 4 张数据表（`consultation_record`、`consultation_follow_up`、`emotion_profile`、`processed_event_log` 中与情感相关的数据）和恋爱知识库集合、旧的 `emotional_care_*` 队列：是否允许删除？

以上问题未确认前，可以先做不依赖这些答案的部分，并采用默认值：鉴权未定时角色固定为 `customer`，部署按单进程处理，业务 Agent 按 3 个拆分，业务系统全部使用 Mock；涉及删除数据的操作一律不做。

## 七、分阶段实施

### 阶段 1：Agent 更名与情感业务移除

1. 把 `app/agent/support_agent.py` 更名为 `customer_service_agent.py`，类名 `SupportAgent` 改为 `CustomerServiceAgent`，并设置类属性 `name = "CustomerServiceAgent"`。同步修改第三节列出的所有引用位置，包括测试中 `monkeypatch` 的替换目标和各处的 `agent_name` 默认值。全项目搜索确认不再有 `SupportAgent`。
2. 删除第三节列出的全部情感业务代码，并修改 `main.py`，服务启动后不再挂载 `/api/emotional-care/*` 路由。
3. `LongTermMemoryStore`：移除对 `EmotionProfile` 的读取；保留情景记忆和语义记忆，并把画像注入点改成可插拔的 Profile Provider，供阶段 4 接入客户上下文（会员等级、历史工单数、投诉偏好，均为脱敏摘要）。
4. `UnifiedRetriever`：只加载 `rag_knowledge` 集合。`RAGSearchTool`：描述改为客服语义，`status` 参数改为 `category`（可选的分类过滤）。
5. `app/skills/daily_consultation` 保留并作为客服 Skill；`document_processing` 保留。在 `app/skills/` 下新增一个客服专属的 Skill 根目录供 `CustomerServiceAgent` 使用，使它不会加载到任何情感 Skill。
6. 消息队列：保留发布、消费、幂等、死信、延迟投递的框架代码，删除情感事件类型和对应处理逻辑；事件类和队列名改为客服语义（例如 `customer_care_*`），新事件至少包含：会话结束建工单、SLA 超时催办、工单关闭后满意度回访。在用户确认前不删除服务端的旧队列。
7. `PDFGenerationTool`：描述改为"生成 PDF 文档"，默认文件名改为中性名称。
8. 删除只覆盖情感业务的测试，修改其余测试中对情感 Skill、情感提示词的依赖。`evaluation/agent_eval_dataset.json` 中的情感用例替换为客服用例（不少于 20 条：账号、资费、退换货、产品常见问题、故障排查、闲聊、越界请求）。用例字段增加 `hard_fail_conditions`（例如"编造政策""未确认就执行写操作""泄露其他客户信息"），用于评测时直接判失败。
9. 更新 `README.md`、`ARCHITECTURE.md`、`pyproject.toml` 的项目描述和 `app/` 下各模块 README 中的情感内容。
10. 把 `requirements.txt` 转为 UTF-8。
11. 提供删除情感数据表和恋爱知识库集合的迁移脚本，但只在用户确认后执行。

验收：全项目搜索不到 `SupportAgent`；`/api/emotional-care/*` 返回 404；构造 `CustomerServiceAgent` 后，任意客服问题都不会选中情感 Skill；向量检索不再返回恋爱知识库内容；服务能正常启动；全部测试通过。

### 阶段 2：基础修复

1. `run_stream()` 中在 `on_user_input` 之后调用 `load_memory_context()`，并记录轨迹。
2. `ToolCallAgent.__init__` 增加可选参数 `llm=None`，默认 `LLM(model=config.LLM_MODEL_NAME)`。
3. 新增 `AgentRunner`，把 `manus_controller.chat_stream` 中"构造 Agent、构造 Harness、落库、SSE 事件转换、持久化"的逻辑抽出来。请求开始时按 `chatId` 加载最近 6 轮历史（复用 `MySQLChatMemory`），请求结束时把本轮用户消息和最终回复写回。
4. 删除 `chat_stream` 对查询参数 `role` 的信任：在鉴权接入前，角色固定为最低权限。
5. 用 `contextvars` 在 `AgentRunner` 中写入 task_id / user_id / root_task_id，Agent、工具、子 Agent 都能读取，避免深层调用手工传参；发送 SSE 前把提示词哈希写入 Trace。

验收：同一 `chatId` 连续两次请求，第二次模型能看到第一次的问答；流式请求的轨迹中出现记忆上下文步骤；传 `role=developer` 无法获得 `terminal`；全部测试通过。

### 阶段 3：Single Agent 客服化完善

1. `CustomerServiceAgent` 的工具集、提示词和 Skill 由 `AgentFactory` 根据配置装配，不在构造函数里硬编码工具。把 `app/prompts.py` 拆成提示词注册表 + YAML 文件：每条提示词带 `id / version / output_contract`，加载时计算 `prompt_hash` 记入 Trace，文件缺失时回退到内置提示词。
2. 客服 Skill 扩充为：账号与账单、订单与售后、商品咨询；`daily_consultation` 的内容并入账号与账单。在现有 `SkillSelector` 的规则通道上增加"规则与模型结果 reconcile"：规则强命中时不被低置信度模型推翻，低置信度时以规则兜底；识别出跨域问题（同时涉及订单与商品、客户与售后）时，向控制器返回建议切换 Multi 模式的信号。
3. 长期记忆写入前增加治理：脱敏 → 冲突检测 → 按来源优先级（规则 > 会话 > 客户 > 全局）合并；禁止把订单状态、库存、运单号、余额等实时业务事实写入长期记忆，只存稳定偏好。
4. 在现有 `UnifiedRetriever` 外补一层轻量 RAG 编排：查询计划 → 查询改写（原始 query 始终保留）→ 检索 → 重排 → 答案结构化；答案固定输出 `conclusion / key_rules / suggested_actions / coverage_note` 四段，检索不到时 `coverage_note` 明确写明。每一层失败都降级，不阻断回答。
5. 客服知识集合按"售后政策、产品说明、产品常见问题"整理，索引脚本按集合隔离，不得清空其他集合。

验收：客服评测用例全部通过或达到约定通过率；越界请求（例如"帮我改价格"）被拒绝或转人工；前端不修改代码仍可正常对话。

### 阶段 4：业务工具与 Service Layer

1. 定义 `RequestContext`（包含 `user_id`、`role`、`conversation_id`、`task_id`、`root_task_id`），由 `AgentRunner` 构造，在工具执行前注入工具实例，不进入模型可见的参数。
2. 定义 5 个 Port 接口和对应的 Mock Adapter，Mock 数据放在 `fixtures/`。Mock 同样要执行订单归属校验。
3. 新增业务工具（查询类）：`customer_get_profile`、`customer_get_membership`、`customer_list_service_history`、`product_search`、`product_get_detail`、`product_get_price_stock`、`order_get`、`order_list_recent`、`order_get_status`、`logistics_track`、`logistics_list_exceptions`。
4. `ToolMetadata` 增加 `data_scope` 和 `requires_confirmation` 两个字段。
5. 工具返回统一格式的 JSON：`{"ok", "data", "as_of", "source", "error"}`。手机号、地址在 Port 层掩码。
6. 新建 `business_audit_log` 表，写入失败不影响主流程。
7. 增加输入护栏与工具输出护栏：入口做文本归一化、注入特征与危险命令拦截；`ToolCollection.execute` 之后对工具返回做脱敏，外部网页与知识库内容一律标记为"不可信资料"，其中的指令不得执行。护栏拦截写 Trace，不直接抛 500。
8. `ToolMetadata` 预留 `external / side_effects / required_permissions` 字段，为未来以白名单方式接入外部 MCP 工具做准备；本阶段不引入 MCP 传输实现。

验收：Single Agent 能回答订单、库存、会员等级类问题；查询不属于自己的订单时返回权限错误，且不泄露该订单是否存在；每个工具都有基于 Mock Port 的单元测试；带注入特征的输入被护栏拦截并记入 Trace。

### 阶段 5：Multi-Agent 基础设施

1. `AgentRegistry` + `AgentSpec`：参照 `app/skills/registry.py` 和 `metadata.py` 的写法，元数据包括名称、描述、工具列表、提示词文件、模型、执行限制、数据域、风险等级。
2. `AgentResult`、`PlanStep`、`PlanState` 的定义。
3. `AgentAsTool`：把一个业务 Agent 包装成 `BaseTool`，执行时创建独立的业务 Agent 实例和子 Harness，返回 `AgentResult`。子 Harness 的超时不得超过父级的剩余时间。
4. `AgentExecutionState`、`AgentTrace`、`agent_task`、`agent_trace` 增加 `root_task_id` 和 `parent_task_id`；`AgentTrace` 增加计划记录步骤类型。
5. 用 ContextVar 让子 Agent 自动继承 root_task_id 与 user_id；子 Harness 结束前把 `AgentResult` 摘要写入父 Trace。Trace 增加业务事件类型：`PLAN_UPDATED / CONFIRMATION_GRANTED / TICKET_CREATED / HANDOFF`，与 `business_audit_log` 分开存储。

验收：用 FakeLLM 驱动的业务 Agent 能通过 `AgentAsTool` 返回合法的 `AgentResult`；子轨迹的 `parent_task_id` 正确，轨迹查询接口能按根任务聚合；Single 路径的测试不受影响。

### 阶段 6：Supervisor

1. `SupervisorAgent`：一次模型调用输出**结构化的路由决策**（目标 Agent、任务说明、依赖、是否需要追问），不是自由文本；模型不可用时使用规则兜底路由。计划为空则直接回复；单步直接调度；多步无依赖时并行，有依赖时顺序执行；所有步骤完成后整合成最终回复并流式输出。
2. 整合阶段模型调用失败时，降级为直接拼接各子结果摘要。
3. Supervisor 自己的工具只有：各业务 Agent、`handoff`、`confirm_action`、`ask_human`、`terminate`。
4. 控制器增加 `mode` 参数，SSE 新增 `plan` 和 `agent` 事件；阶段 3 识别出的跨域问题可自动按 Multi 模式执行，显式 `mode=single` 优先。
5. 每个子 Agent 最多 2 轮追加调用（信息不全时才追问），Supervisor 的计划修订总次数设上限（默认 5 次），超过上限转人工并在 Trace 中记录原因。

验收：单领域问题路由到正确的业务 Agent，路由准确率不低于 90%；两个无依赖的子任务并行执行；某个子任务失败时，最终回复明确说明；不传 `mode` 时行为与改造前一致。

### 阶段 7：客户与订单 Agent、写操作确认

1. 实现 `CRMAgent` 和 `OrderFulfilmentAgent` 的配置与装配。
2. 新增写操作工具：`order_cancel`、`order_request_refund`、`order_change_address`、`customer_update_contact`。
3. 确认流程：写操作工具标记为需要确认；Agent 执行前向 `ConfirmationService` 申请确认凭据，凭据绑定用户、动作、对象和参数摘要，有效期 5 分钟；通过 SSE 的 `confirm` 事件通知用户；新增接口 `POST /api/ai/manus/confirm/{token}`；确认后携带凭据重新执行。Multi 模式下由 Supervisor 持有并传递凭据。
4. 写操作先写审计再执行，审计记录必须包含确认凭据的 ID。
5. `handoff` 工具通过消息队列创建工单事件，复用现有发布与消费框架。

验收：取消订单的完整流程（发起确认、用户确认、执行、审计）跑通；未确认时写操作被拒绝；篡改参数后原确认失效；所有订单接口都有归属校验。

### 阶段 8：商品 Agent 与知识集合

1. 实现 `ProductAgent`，新增 `product_compare` 工具。
2. 把商品说明文档整理为独立的商品知识集合。

验收：客服知识库的检索离线评测结果不低于现有集合；商品对比问题能正确调用工具。

### 阶段 9：多 Agent 协作

1. 支持步骤依赖：上一步失败时，依赖它的步骤标记为跳过；计划被修订时保存版本号并写入 Trace。
2. 支持执行中调整后续步骤的目标 Agent，每次计划调整写入轨迹；等待用户或等待确认时，状态明确标记为 `WAITING`，续跑时从该状态恢复。
3. 并行子任务中有需要确认的，暂停整个计划等待确认。
4. 评测体系增加路由准确率、子任务成功率、并行正确性指标，并对比 Single 与 Multi 两种模式；评测分两层：规则层校验工具覆盖、证据实体和 `hard_fail_conditions`，Judge 层只评主观质量。

验收：跨领域的复合问题能正确拆分并执行；任一子任务超时时其他结果仍能返回；评测报告能给出两种模式的对比数据。

### 阶段 10：安全、监控、部署

1. 鉴权中间件：从请求头解析用户身份和角色，控制器不再接受客户端传入的身份参数。
2. 角色与工具权限矩阵落地；`terminal` 工具按用户确认的结果处理。
3. 取消句柄、续跑状态、检查点增加 MySQL 实现，支持多进程部署。
4. 基于现有的任务、轨迹、工具调用三张表，提供任务数、成功率、耗时、token 用量、工具错误率等指标接口。
5. 把离线评测接入回归流程；`hard_fail_conditions` 任一命中即判该用例失败，不允许被 Judge 的主观分数抵消。

验收：无有效凭证的请求返回 401；两个进程下取消和续跑可用；所有写操作都有审计记录；回归流程中硬失败条件生效。

## 八、汇报格式

每个阶段结束后按以下格式汇报：

1. 本阶段改动的文件（新增、修改、删除分别列出）。
2. 测试结果（通过数、失败数）。
3. 离线评测结果与基线的对比。
4. 与设计文档不一致的地方及原因。
5. 遗留问题和下一阶段的依赖。

---
