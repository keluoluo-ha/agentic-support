# PROJECT_ANALYSIS.md — 现有项目完整代码分析

> 分析对象：`ai-agent-love-python`（FastAPI 后端），配套前端 `ai-love-fronted`（Vue + Vite）与 `ai-love-uniapp`。
> 分析方式：沿真实调用链阅读源码（`app/main.py → controller → AgentHarness → SupportAgent → ToolCallAgent → LLM / ToolCollection / Memory / RAG / Trace`），所有结论均标注文件路径。
> 分析日期：2026-12-07。本文只做分析，不修改任何代码。

---

## 1. 项目定位与总体印象

| 项目 | 现状 |
|---|---|
| 产品定位 | README 自述为「知爱全域智能体：情感陪伴 / 恋爱咨询 / 日常咨询 / 复杂任务处理」；系统提示词把 Agent 命名为「猪咪」感情咨询顾问（`app/prompts.py` SYSTEM_PROMPT） |
| 后端框架 | FastAPI + Uvicorn，入口 `app/main.py`，3 个路由均挂 `/api` 前缀 |
| Agent 框架 | **自研 ReAct 循环**（`BaseAgent → ReActAgent → ToolCallAgent → SupportAgent`），未使用 LangChain AgentExecutor |
| LLM | 通义千问 qwen-plus，通过 OpenAI 兼容 SDK 直连 DashScope（`app/llm.py`） |
| 对话协议 | SSE 流式（`GET /api/ai/manus/chat`），非流式 `run()` 存在但无 API 暴露 |
| 存储 | MySQL（SQLAlchemy，10 张表）+ PostgreSQL 17 / pgvector（RAG 向量） |
| 消息队列 | RabbitMQ（pika），仅用于情感关怀异步链路 |
| 测试 | `tests/` 25 个文件约 5300 行，全部 Mock，零真实付费调用；`test/` 为早期手工测试脚本 |
| 评测 | `evaluation/` 规则层 + LLM-as-Judge + 失败归因 + 回归对比 |

**一句话结论**：这是一个工程化程度较高的**单 Agent 运行时**——执行循环、执行控制（Harness）、执行状态、轨迹、工具权限、Skill 路由、三层记忆、RAG 统一检索、双层评测都已经具备；但业务层是**情感咨询领域**的，且存在几处"基础设施已建好、生产链路未接通"的断点（见 §7）。

---

## 2. 目录结构与模块职责

```
app/
├── main.py                 FastAPI 入口；startup 调 create_tables()；CORS 仅放行 5173
├── config.py               python-dotenv 读 .env；LLM/MySQL/PG/SearchAPI/RabbitMQ/PDF 目录
├── llm.py                  LLM 封装：重试、超时、Token 统计、流式增量拼接、日志 Advisor
├── prompts.py              SYSTEM_PROMPT / NEXT_STEP_PROMPT / REREADING_PROMPT（情感人设）
├── schema.py                Role / AgentState / ToolCall / Message / Memory 等 Pydantic 模型
├── schema_consultation.py  情感咨询 DTO/VO
│
├── agent/                  ★ 执行层（通用基础设施，与情感业务无关）
│   ├── base.py             主循环 run / run_stream、取消/超时、记忆钩子、运行态恢复
│   ├── react_agent.py      一步 = think + act；异常回灌 Observation
│   ├── toolcall_agent.py   function calling 接工具执行；Skill 注入；续跑
│   ├── support_agent.py    业务装配（10 个工具 + 情感提示词 + Skill 系统）
│   ├── harness.py          执行控制：步数/工具次数/超时/取消/检查点/重试
│   ├── state.py            AgentExecutionState（统一执行状态）+ ToolCallRecord
│   ├── trace.py            AgentTrace / TraceStep、脱敏
│   ├── trace_store.py      agent_trace / agent_tool_call 持久化（MySQL）
│   ├── task_store.py       agent_task 任务状态持久化（MySQL）
│   ├── run_state_store.py  ask_human 续跑快照（进程内字典）
│   ├── checkpoint.py       工具检查点（进程内字典）
│   └── exceptions.py       ErrorCategory / ErrorCode / classify_exception
│
├── tools/                  ★ 工具层
│   ├── base_tool.py        继承 langchain_core.tools.BaseTool，to_param() 兼容旧接口
│   ├── registry.py         ToolRegistry + ToolMetadata + ROLE_TOOLS（角色→工具白名单）
│   ├── tool_collection.py  ToolCollection：按角色过滤可见工具、执行前二次校验
│   └── *Tool.py            10 个工具：DateTime / WebSearch / RAGSearch / AskHuman / Terminate
│                           / FileOperation / PDFGeneration / ResourceDownload / Terminal / WebScraping
├── skills/                 ★ Skill 系统：registry / metadata / selector / loader + 4 个 Skill 目录
├── memory/                 ★ 三层记忆：BudgetedMemory、token_budget、LongTermMemoryStore、MemoryManager
├── rag/                    RAG：vector_store(rag_knowledge) / love_rag(love_knowledge) / retriever(统一检索)
│                           / query_rewriter / eval(离线评测) / docs / love_docs
├── chatmemory/             FileChatMemory / MySQLChatMemory（LangChain BaseChatMessageHistory）
├── advisor/                logger_advisor（LLM 调用日志）、rereading_advisor（约束重读提示）
│
├── mq/                     情感关怀事件：event（契约）/ publisher（发布+拓扑）/ consumer（消费进程）
├── services/               consultation_service / follow_up_service / emotion_profile_service /
│                           emotional_care_post_process —— 全部是情感业务
├── domain/                 consultation_effect_evaluator（咨询效果评估规则）
├── controller/             manus_controller（SSE 对话）/ consultation_controller（/emotional-care）/
│                           file_controller（PDF 下载）
└── db/                     models.py（5 张业务表）、session.py（引擎 + create_tables）

evaluation/                 评测体系（数据集 20 条、Judge、归因、回归）
scripts/                     迁移 SQL、离线演示、文档生成脚本
tests/                       单测 + 集成 + e2e（FakeLLM 在 tests/fakes.py）
workspace/                   FileOperationTool 的受限工作目录（demo.txt / downloads / pdf_reports）
```

### 2.1 业务逻辑 vs 通用基础设施

| 分类 | 模块 | 说明 |
|---|---|---|
| **通用基础设施（可直接复用于客服）** | `agent/` 全部、`tools/base_tool.py`、`tools/registry.py`、`tools/tool_collection.py`、`llm.py`、`memory/`、`rag/retriever.py`、`rag/vector_store.py`、`skills/` 框架代码、`schema.py`、`db/session.py`、`evaluation/` 框架 | 与"情感"无耦合，或耦合仅在配置/文案层 |
| **业务装配层（需改造）** | `agent/support_agent.py`（硬编码 10 个工具 + 情感提示词）、`prompts.py`、`skills/*/skill.yaml + instructions.md`、`tools/RAGSearchTool.py`（描述含"恋爱指导"、`status` 参数为单身/恋爱/已婚） | 业务语义写死在代码/配置里 |
| **情感业务（需停用或转化）** | `mq/`、`services/`、`domain/`、`controller/consultation_controller.py`、`db/models.py` 中 `consultation_record / consultation_follow_up / emotion_profile / processed_event_log`、`rag/love_*`、`memory/long_term._load_profile` | 见 §6 |
| **运维/评测（可扩展复用）** | `evaluation/`、`tests/`、`scripts/` | 数据集需换成客服场景 |

---

## 3. 运行时架构：一次请求是怎么跑的

### 3.1 入口与装配

- `app/main.py`：`include_router` 三次，前缀 `/api`；启动时 `create_tables()` 幂等建表（MySQL 是强依赖）。
- `app/controller/manus_controller.py::chat_stream`（第 115-175 行）：
  1. `normalize_role(role)`：非法角色降级为 `member`；
  2. `SupportAgent(role=...)` —— **每个请求新建一个 Agent 实例**；
  3. `agent.bind_context(conversation_id=chatId, user_id=userId, task_id=run_id)`；
  4. `AgentHarness(agent, DEFAULT_LIMITS)` + `agent.attach_harness(harness)`；
  5. `AgentTaskStore.create(run_id, ...)` 任务落库；
  6. `StreamingResponse(event_generator())` 把 `run_stream` 事件转 SSE；
  7. `finally`：`_persist_trace` / `_persist_task` / `_persist_memory`。

### 3.2 Agent 继承链

| 类 | 文件 | 职责 |
|---|---|---|
| `BaseAgent(ABC)` | `agent/base.py` | 持有 `BudgetedMemory`、`MemoryManager`、`AgentExecutionState`、`AgentTrace`；`run()` / `run_stream()` 两个主循环；取消/截止时间检查；`on_user_input` 钩子；`load_memory_context()`；`_record_tool_call`；`restore_run_state`；抽象 `step()` |
| `ReActAgent(BaseAgent)` | `agent/react_agent.py` | `step()` = `think()` + `act()`；非控制类异常分类后回灌 Observation |
| `ToolCallAgent(ReActAgent)` | `agent/toolcall_agent.py` | `think/think_stream` 调 LLM（function calling）；`act()` 逐个执行工具（ask_human 拦截、预算检查、重复调用拦截、Observation 回灌、terminate）；`_build_system_msgs` 组装 5 段 system 消息；Skill 选择与加载；`attach_harness`；`save_run_state` / `resume_with_human_reply` |
| `SupportAgent(ToolCallAgent)` | `agent/support_agent.py` | 硬编码 10 个工具 → `ToolCollection(role)`；把 `prompts.py` 三段提示词挂到实例属性；接入 `SkillSelector` + `SkillLoader` |

### 3.3 LLM 调用层（`app/llm.py`）

- `LLM` 类：`OpenAI(api_key=DASHSCOPE_API_KEY, base_url=dashscope compatible-mode)`，`max_retries=0`，由本层控制重试（`_is_retryable`：超时/连接/408/429/5xx，指数退避 `0.8 * 2^n`，最多 2 次）。
- 三个对外方法：`ask_tool`、`ask_tool_with_usage`（返回 token 用量）、`ask_tool_stream`（流式，产出 `text / tool_calls / usage` 三种事件，增量拼接 tool_calls 参数）。
- `LoggerAdvisor.around` 记录每次调用的模型、消息、工具。
- 注意：`LLM(model="qwen-plus")` 的默认值是硬编码的；`config.LLM_MODEL_NAME` 只被 `rag/query_rewriter.py` 的 `ChatTongyi` 使用，**主链路的模型名并不读配置**。

### 3.4 工具注册与调度（`app/tools/`）

- `BaseTool` 继承 `langchain_core.tools.BaseTool`，`to_param()` 调 `convert_to_openai_function`。
- `ToolRegistry`：工具实例 + `ToolMetadata`（category / read_only / timeout / min_role / risk）；`ROLE_TOOLS` 定义 `visitor / member / developer` 三角色白名单；未登记工具按 `min_role` 兜底。
- `ToolCollection`：`to_params()` 只暴露**当前角色可见**的工具给模型；`execute()` 执行前再做可见性校验（防模型幻觉出越权工具名）。
- 调度路径：`ToolCallAgent.act()` → 若 `tool_executor` 已注入则走 `Harness.execute_tool`（超时 + 重试 + 检查点），否则 `ToolCollection.execute`。

### 3.5 执行控制（`app/agent/harness.py`）

`HarnessLimits(max_steps=10, max_tool_calls=20, tool_timeout=30s, total_timeout=120s, max_retries=2)`。`run_stream` 在每个事件之间检查取消/截止；`execute_tool` 用 `asyncio.wait_for` 做真超时（同步阻塞调用挪到线程池），可恢复错误指数退避重试，结果写入 `checkpoint_store`（进程内）。非流式 `run()` 用 `asyncio.to_thread + asyncio.run` 在独立线程/事件循环中跑以便 `wait_for` 能打断。

### 3.6 执行状态与轨迹

- `AgentExecutionState`（`agent/state.py`）：task_id / conversation_id / user_id / status(`ExecutionStatus` 7 态) / current_step / loaded_skills / memory_context / tool_calls / final_result / error / token / elapsed / cancel_requested。
- `AgentTrace`（`agent/trace.py`）：按步骤记录 `MODEL_CALL / SKILL_SELECTION / TOOL_CALL / MEMORY_CONTEXT / ERROR / LIFECYCLE`，不记思维链，`redact_text` 脱敏（密钥、手机号、身份证、银行卡）。
- 持久化：`agent_trace`（整份 JSON）、`agent_tool_call`（结构化）、`agent_task`（状态）。均为 best-effort，失败不影响主流程。

### 3.7 Skill 系统（`app/skills/`）

- 每个 Skill = 目录 + `skill.yaml`（keywords / intents 正则 / tools / scenarios / priority / knowledge_collection / enabled）+ `instructions.md`。
- `SkillRegistry` 启动扫描；`SkillSelector` 三通道：规则打分（关键词 +2、正则 +3、开头 +1）→ LLM 择优 → 降级到最高优先级 Skill。
- `ToolCallAgent.on_user_input` → `_run_skill_selection`（线程里跑）→ `SkillLoader.load` → `skill_context` 注入 system 消息。
- 4 个 Skill：`emotional_support(80)`、`relationship_advice(70)`、`daily_consultation(60, rag_knowledge)`、`document_processing(50)`。

### 3.8 记忆（`app/memory/`）

| 层 | 实现 | 存储 |
|---|---|---|
| 短期（工作记忆） | `BudgetedMemory`：默认 4000 token 预算，保留首轮 + 最近 6 条，按轮裁剪，保护 tool_call/tool 配对 | 进程内（Agent 实例属性） |
| 长期·情景 | `LongTermMemoryStore.save_summary`（会话结束写回，summary = 最终回复前 500 字） | MySQL `memory_long_term` |
| 长期·语义 | `upsert_fact`（置信度合并） | MySQL `memory_fact` |
| 画像 | `_load_profile` 读 `EmotionProfile` 表，渲染为「用户画像」always 注入 | MySQL `emotion_profile` |
| 对话历史 | `MySQLChatMemory` / `FileChatMemory`（LangChain BaseChatMessageHistory） | MySQL `chat_message` / 文件 |

### 3.9 RAG（`app/rag/`）

- 索引：`vector_store.py`（`rag_knowledge` 集合，`app/rag/docs/` 6 个 md：账号安全/资费/产品 FAQ/退换政策/客服话术/技术支持）、`love_rag.py`（`love_knowledge` 集合，3 个恋爱问答 md）。Embedding 为 DashScope `text-embedding-v2`（1536 维），切分用 `MyTokenTextSplitter(400/60)` + `MyKeywordEnricher`。
- 检索：`UnifiedRetriever`（`retriever.py`）双集合检索 → 自适应阈值（0.30 → 0.15 → 0.05）→ 内容指纹去重 → 带引用格式化（最多 3000 字）。
- 工具：`RAGSearchTool(name="knowledge_base")`，参数 `query / status(单身|恋爱|已婚) / top_k`。
- `query_rewriter.py`（`QueryRewriter` + `RewriteTransformer` + `QueryExpander`）**未被生产链路引用**，仅在 `test/test_rag.py` 使用。

### 3.10 情感关怀异步链路（`app/mq/` + `services/`）

`ConsultationService.complete` → `EmotionalCareEventPublisher.publish_consultation_completed`（publisher confirm、持久化、DLQ）→ 独立进程 `python -m app.mq.consumer` 消费 → `EmotionalCarePostProcessService.handle`（event_id 幂等 → 更新 `EmotionProfile` → 建 `ConsultationFollowUp` → 用 TTL + 死信投递延迟提醒）→ `_handle_reminder` 推进状态。

---

## 4. 配置、依赖与数据

### 4.1 配置（`app/config.py`）

`DASHSCOPE_API_KEY / LLM_MODEL_NAME / MYSQL_* / PG_* / SEARCH_API_KEY / RABBITMQ_URL / PDF_SAVE_DIR`。全部模块级常量，无校验；`PG_PORT=int(os.getenv("PG_PORT"))` 在缺变量时直接抛错（但 import 时就会执行）。

### 4.2 依赖（`requirements.txt`，文件为 UTF-16LE 无 BOM 编码）

关键包：`fastapi 0.139`、`uvicorn`、`langchain 1.3.14`、`langchain-core 1.4.9`、`langchain-community 0.4.2`、`langchain-openai 1.3.5`、`langchain-postgres 0.0.17`、`langgraph 1.2.9 + checkpoint/prebuilt/sdk`、`langsmith 0.10.4`、`openai 2.45`、`dashscope 1.20.3`、`SQLAlchemy 2.0.51`、`PyMySQL`、`psycopg[pool]`、`pgvector 0.3.6`、`pika 1.3.2`、`pydantic 2.11`、`tiktoken`、`PyYAML`、`reportlab`、`beautifulsoup4`。

> 注意：`langgraph` 已在依赖中，但 `app/` 下**没有任何 `import langgraph`**；`tiktoken` 只用于索引切分，记忆预算用的是启发式估算。

### 4.3 数据库表（MySQL，`create_tables()` 幂等建）

| 表 | 归属 | 用途 |
|---|---|---|
| `chat_message` | 通用 | LangChain 消息 JSON（`MySQLChatMemory`） |
| `memory_long_term` / `memory_fact` | 通用（画像部分偏情感） | 长期情景/语义记忆 |
| `agent_trace` / `agent_tool_call` / `agent_task` | 通用 | 轨迹、工具调用、任务状态 |
| `consultation_record` / `consultation_follow_up` / `emotion_profile` / `processed_event_log` | 情感业务 | 咨询记录、回访、情绪画像、事件幂等日志 |

pgvector：`rag_knowledge`（产品客服文档）、`love_knowledge`（恋爱文档）两个 collection。

---

## 5. API 清单

| 方法 | 路径 | 文件 | 说明 |
|---|---|---|---|
| GET | `/api/ai/manus/chat` | manus_controller | SSE 对话；参数 message / chatId / runId / replyType / userId / role |
| POST | `/api/ai/manus/reply` | manus_controller | ask_human 续跑 |
| POST | `/api/ai/manus/cancel/{run_id}` | manus_controller | 取消任务（进程内句柄） |
| GET | `/api/ai/manus/tasks`、`/tasks/{id}` | manus_controller | 任务列表/详情 |
| GET | `/api/ai/manus/traces`、`/traces/{id}` | manus_controller | 轨迹列表/详情 |
| GET/POST | `/api/emotional-care/*`（8 个端点） | consultation_controller | 画像、咨询开始/完成/详情/历史、回访 pending/complete/skip |
| GET | `/api/files/pdf/list`、`/api/files/pdf/{name}` | file_controller | PDF 列表/下载 |

SSE 协议：`data: <文本增量>`、`event: ask_human`、`event: done`、`event: error`。

---

## 6. 情感业务逻辑盘点

| 模块 | 现状 | 对客服业务的价值 | 处置建议 |
|---|---|---|---|
| `prompts.py` 三段提示词 | 情感人设「猪咪」、危机干预、共情准则 | 结构（角色 + 工作准则 + 下一步引导 + 约束重读）可复用 | **改造**：换文案，保留结构 |
| `skills/emotional_support`、`relationship_advice` | 情感 Skill | 无 | **停用**（`enabled: false`）或迁移 |
| `skills/daily_consultation` | 账号/订单/退换/资费咨询，`rag_knowledge` | 与客服高度重合 | **改造**为客服 Skill |
| `skills/document_processing` | 文件/PDF/下载 | 可作为工单附件、对账单导出 | **保留** |
| `EmotionProfile` + `memory/long_term._load_profile` | 情绪评分/趋势/风险等级 always 注入 | 「画像 always 注入」机制可复用为 **Customer Context** | **改造**：换成客户画像 |
| `ConsultationRecord` / `ConsultationFollowUp` | 咨询记录、回访 | 结构近似「服务工单 / 服务历史」 | **保留为底层能力**：改造为 `service_ticket` / `follow_up` |
| `mq/` 事件、发布者、消费者、DLQ、延迟消息 | 情感关怀闭环 | 通用异步事件基础设施（工单创建、满意度回访、审计落库） | **保留为底层技术能力** |
| `domain/consultation_effect_evaluator` | 咨询效果评估规则 | 回访判定逻辑可借鉴 | 停用或重写为满意度规则 |
| `rag/love_rag.py`、`love_docs`、`love_eval*` | 恋爱知识库 | 无 | **停用** |
| `RAGSearchTool.status` 参数（单身/恋爱/已婚过滤） | 情感过滤 | 无 | **改造**为 `category` 过滤 |
| `consultation_controller` 8 个端点 | 情感业务 API | 无 | **停用** |
| `PDFGenerationTool` 默认文件名 `love_report.pdf`、描述"恋爱咨询报告" | 文案 | 能力可复用 | **改造**文案 |
| 危机转人工（`ask_human` 转接） | 安全边界 | 客服"转人工"场景完全对应 | **转化为通用能力** |

---

## 7. 关键发现（影响升级方案的事实）

以下是代码走读中确认的、与文档/注释描述不一致或影响架构决策的事实：

| # | 发现 | 证据 | 影响 |
|---|---|---|---|
| F1 | **流式主链路没有注入长期记忆/画像** | `base.py` 第 105 行 `load_memory_context()` 只在 `run()` 中调用；`run_stream()`（第 158-252 行）未调用 | 生产走的 SSE 路径上 `memory_context` 恒为空，三层记忆在流式模式下只剩短期窗口 |
| F2 | **跨请求没有对话历史** | 每个请求 `SupportAgent()` 新建，`BudgetedMemory()` 为空；前端只传 `message/chatId/runId/replyType`（`chat.ts` 第 133-145 行）；`MySQLChatMemory` 在 `app/` 内无任何引用 | 同一 `chatId` 的第二次请求看不到上一轮对话；多轮上下文实际不存在 |
| F3 | **角色由客户端查询参数决定** | `chat_stream(role=...)` 直接来自 query string；前端未传，默认 `member` | 任何客户端传 `role=developer` 即可获得 `terminal` 工具——权限提升风险 |
| F4 | **无任何身份认证** | `userId` 为可选 query 参数，由客户端自报 | 无法做客户数据隔离 |
| F5 | 主链路模型名硬编码 | `LLM(model="qwen-plus")`；`LLM_MODEL_NAME` 未用于主链路 | 多 Agent 需要按角色配置不同模型时不便 |
| F6 | 进程内状态：`_ACTIVE`（manus_controller）、`run_state_store`、`checkpoint_store` | 三个模块级字典 | 多 worker / 多副本部署时取消、续跑、检查点失效 |
| F7 | `AgentState`（`schema.py`）与 `ExecutionStatus`（`state.py`）两套状态枚举并存 | 循环控制用前者，生命周期用后者 | Multi-Agent 需要统一或明确分层 |
| F8 | 工具在 `act()` 中**顺序执行** | `toolcall_agent.py` 第 208 行 `for tc in self.tool_calls_buffer` | 多 Agent 并行调度需要新的执行策略 |
| F9 | `langgraph` 在依赖中但未使用 | `app/` 无 `import langgraph` | 引入图编排框架属于"新引入"而非"复用" |
| F10 | `requirements.txt` 为 UTF-16LE 无 BOM | `pip install -r` 会失败（记忆中已记录） | 工程卫生问题，与架构无关但影响部署 |
| F11 | `evaluation/agent_eval_dataset.json` 20 条用例全部面向情感/文档场景 | 字段 `expected_skill / expected_tools / forbidden_terms` | 客服化后评测集需重建 |
| F12 | 单 Agent 装配硬编码在 `SupportAgent.__init__` | 10 个工具逐个实例化 | 新增业务工具需改构造函数；没有"按配置装配"的工厂 |

---

## 8. 信息缺口（未能从代码确认、需要补充查看的内容）

1. **真实业务系统的接口规范**（CRM / ERP / 订单 / 物流）—— 仓库中不存在任何业务系统客户端代码，本次方案按"无真实 API"前提设计 Mock。
2. **部署拓扑**（单进程 uvicorn 还是多 worker；是否有网关/鉴权层）—— 仓库无 Dockerfile / 部署脚本（`backend_boot.log` 仅为本地启动日志）。
3. **前端 `ai-love-uniapp` 的代码**未在本次分析范围内逐行阅读（仅确认 Vite 前端的 `chat.ts` 调用方式）。
4. **数据规模**（客户数、订单量、知识库文档量）—— 影响是否需要 Redis / 向量库分集合。
5. **企业侧权限体系**（客服坐席角色、客户等级）—— 现有 `visitor/member/developer` 三角色是否映射为客服坐席权限，需业务确认。
