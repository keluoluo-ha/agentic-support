# 系统架构

> 知爱全域智能体（`ai-agent-love-python`）—— 手写 ReAct Agent 工程化改造全景。
>
> 本文覆盖 **S2 ~ S10** 全部改造后的架构、数据流、关键设计与阶段索引。

---

## 一、整体架构

```
                         ┌──────────────────────────────────────┐
                         │        FastAPI (/api)                │
                         │  manus_controller · consultation · file│
                         └───────────────┬──────────────────────┘
                                         │  SSE (text / ask_human / done)
                                         ▼
┌────────────────────────────────────────────────────────────────────────────┐
│                          Agent 执行层                                       │
│                                                                            │
│  ┌──────────┐   ┌──────────┐   ┌────────────┐   ┌──────────────┐         │
│  │ Harness  │──▶│ ReAct    │──▶│ ToolCall   │──▶│ SupportAgent │         │
│  │ 执行控制 │   │ Agent    │   │ Agent      │   │ 业务装配      │         │
│  │ 步数/超时│   │ 状态机   │   │ 工具执行   │   │              │         │
│  │ 取消/检查点│  │          │   │            │   │              │         │
│  └──────────┘   └──────────┘   └────────────┘   └──────────────┘         │
│        │              │              │                 │                   │
│        │              │              │                 ├─ Skill 系统      │
│        │              │              │                 ├─ Tool Registry  │
│        │              │              │                 └──────────────── │
│        │              │              │                                     │
│        │              │              │        ┌──────────────────────────┐ │
│        │              │              │───────▶│ 三层记忆 MemoryManager │ │
│        │              │              │        └──────────────────────────┘ │
│        │              │              │                    │                │
│        └──────────────┴──────────────┴────────────────────┘                │
│                               │                                           │
│                               ▼                                           │
│         ┌─────────────────────────────────────────┐                       │
│         │  统一执行状态 AgentExecutionState        │                       │
│         │  执行轨迹   AgentTrace                  │                       │
│         └───────────────┬─────────────────────────┘                       │
└─────────────────────────┼──────────────────────────────────────────────┘
                          ▼
      ┌────────────┬────────────┬────────────┬────────────┬────────────┐
      │  MySQL     │ pgvector   │ RabbitMQ  │  Tool 层   │ 评测层     │
      │ 业务/记忆   │ RAG 知识库 │ 情感关怀   │ 10+ 工具   │ evaluation │
      └────────────┴────────────┴────────────┴────────────┴────────────┘
```

### 分层职责

| 层 | 目录 | 职责 | 不负责 |
|---|---|---|---|
| 接入层 | `app/controller/` | HTTP/SSE 协议、参数校验、角色归一化 | 业务逻辑 |
| 执行控制层 | `app/agent/harness.py` | 步数/工具次数/超时/取消/检查点 | 推理逻辑 |
| 推理层 | `app/agent/{base,react_agent,toolcall_agent}.py` | 状态机、模型调用、工具执行 | 权限、限流 |
| 能力编排层 | `app/skills/` `app/tools/registry.py` | Skill 路由、工具治理与权限 | 具体实现 |
| 记忆层 | `app/memory/` | 短期预算、长期记忆、画像注入 | 存储实现（复用 SQLAlchemy） |
| 知识层 | `app/rag/` | 统一检索、引用、重排 | Agent 调度 |
| 数据层 | `app/db/` `app/chatmemory/` | 持久化 | — |
| 评测层 | `evaluation/` | 规则校验、Judge、归因、回归对比 | 运行时依赖 |

---

## 二、一次请求的完整数据流

以 `GET /api/ai/manus/chat?message=...&role=member` 为例：

```
 1. normalize_role(role)              非法值降级为 member（不放大权限）
 2. SupportAgent(role=...)            装配工具集（按角色过滤）+ Skill 系统
 3. AgentHarness(agent, DEFAULT_LIMITS)
      ├─ max_steps=10  max_tool_calls=20
      ├─ tool_timeout=30s  total_timeout=120s
      └─ agent.attach_harness(harness)  → 工具执行改走 Harness 通道
 4. AgentTaskStore.create(run_id)      任务落库（状态可观测）
 5. ─── SSE 流开始 ───
 6. Agent.run_stream()
      ├─ execution.mark_running() / trace.start()
      ├─ bind_context(conversation_id, user_id, task_id)
      ├─ update_memory("user", msg)    → 写入 BudgetedMemory
      ├─ on_user_input(msg)            → Skill 选择（规则 → LLM → 降级）
      │                                 写入 Trace(SKILL_SELECTION) + execution.loaded_skills
      ├─ load_memory_context()         → 画像(always) + 长期记忆
      │                                 写入 Trace(MEMORY_CONTEXT)
      │
      └─ while steps < max_steps:
           ├─ _check_cancelled() / _check_deadline()
           ├─ think_stream()
           │    ├─ _build_system_msgs()
           │    │    ① SYSTEM_PROMPT
           │    │    ② 记忆上下文        ← 画像 always 注入
           │    │    ③ Skill 指令        ← 按需加载
           │    │    ④ NEXT_STEP_PROMPT / REREADING_PROMPT
           │    ├─ memory_manager.model_messages()   ← token 预算裁剪
           │    ├─ llm.ask_tool_stream(tools=to_params())  ← 角色过滤后的工具
           │    └─ Trace(MODEL_CALL) + token 累计
           ├─ 有工具调用 → act()
           │    ├─ Harness.execute_tool()
           │    │    ├─ 检查点命中？→ 直接复用结果（不重复副作用）
           │    │    ├─ asyncio.wait_for（真超时，同步阻塞挪线程池）
           │    │    └─ 可恢复错误有限重试（指数退避）
           │    ├─ 失败 → AgentError 分类 → Observation 回灌（**不中断整轮**）
           │    └─ Trace(TOOL_CALL) + execution.tool_calls
           └─ 无工具调用 → FINISHED
 7. ─── SSE 流结束 ───
 8. finally:
      ├─ _persist_trace(agent)     → MySQL agent_trace
      ├─ _persist_task(agent)      → MySQL agent_task
      └─ _persist_memory(agent)    → 长期记忆写回（情景摘要 + 语义事实）
```

### SSE 协议（前端 `ai-love-uniapp` 依赖，未变更）

```
data: <文本增量>\n\n
event: ask_human\ndata: {"runId":..., "question":..., "options":[...]}\n\n
event: done\ndata: {"status": "FINISHED"}\n\n
```

---

## 三、关键设计决策

### 3.1 统一执行状态 + Trace（S2）

**问题**：原先 `state: AgentState` 之外，task_id / 步骤 / 工具记录 / token / 耗时
散落在各类的属性里 —— 无法统一导出，也无法被评测系统消费。

**方案**：

- `AgentExecutionState`（Pydantic）：一次执行的完整状态
- `AgentTrace`：结构化执行轨迹，**只记决策不记思维链**，全部脱敏

`redact_text` / `redact_mapping` 处理 API Key、密码、手机号、身份证、银行卡。

### 3.2 工具失败不中断对话（S2）

```
工具异常 → classify_exception() → AgentError(类别 + 稳定错误码)
        → to_observation() → 作为 tool message 回灌
        → 模型自己决定"改参数重试"还是"换方案"
```

错误分类决定重试策略：

| 类别 | 含义 | 重试 |
|---|---|---|
| `RECOVERABLE` | 网络抖动、临时不可用 | ✅ 有限次 |
| `TIMEOUT` | 超时 | ✅ 有限次 |
| `ARGUMENT` | 参数非法 | ❌ 立即回灌 |
| `PERMISSION` | 权限拦截 | ❌ 立即回灌 |
| `NOT_FOUND` | 资源不存在 | ❌ 立即回灌 |
| `CANCELLED` | 用户终止/总超时 | ❌ 终止任务 |

### 3.3 Harness 执行控制（S3）

不引入工作流引擎，Harness 是 Agent 的一层"装饰器"：

- 只在**步骤边界**协作式取消（正在进行的 LLM 流式调用无法强行打断，
  但流结束后立即检测到并停止）
- 工具超时用 `asyncio.wait_for` **真超时**（同步阻塞部分用 `asyncio.to_thread` 挪走）
- 检查点按 `工具名+参数指纹` 复用结果，避免重复副作用

### 3.4 Skill 系统（S4）

```
用户输入
  ├─① 规则通道（主通道，零 LLM 调用）
  │    关键词子串 +2（前 10 字再 +1）/ 意图正则 +3
  ├─② LLM 通道（增强，规则未命中时择优）
  └─③ 降级（LLM 欠费/超时 → 弱规则命中或默认 Skill）
```

**关键点**：`skill.yaml`（元数据，注册时读）与 `instructions.md`（正文，选中时才读）
分离 —— 避免把 4 个 Skill 的全部指令塞进上下文。

Skill 指令作为**独立 system message** 注入，不污染角色 prompt。

### 3.5 工具注册表与权限（S5）

**两层防护**：

| 层 | 手段 | 效果 |
|---|---|---|
| 可见性层 | `to_params()` 剔除越权工具 | 模型**根本看不到**，省 token 且更安全 |
| 执行层 | `execute()` 二次校验 | 纵深防御，防幻觉工具名 |

角色矩阵：

| 角色 | 工具 |
|---|---|
| `visitor` | 时间、搜索、知识库、抓网页、提问、结束 |
| `member`（默认） | visitor + 文件读写、PDF 生成、资源下载 |
| `developer` | member + 终端命令 |

**文件类工具三层防护**：工作目录隔离（`<root>/workspace`）+ 敏感文件黑名单
（`.env`/`.git`/`.ssh`/`*.pem`…）+ 路径逃逸防护（`resolve()` + `relative_to()`）。

### 3.6 三层记忆（S6）

```
短期记忆  BudgetedMemory    token 预算窗口，保留 system + 首个用户轮 + 最近 N 轮
                            严格保持 tool_call / tool_result 配对
长期记忆  LongTermMemoryStore  MySQL 独立表（memory_long_term / memory_fact）
                            情景（会话摘要）+ 语义（跨会话事实，置信度合并）
画像      EmotionProfile     always 注入（在 Skill 上下文之前）
```

不引入 Mem0 —— 现有 SQLAlchemy + MySQL 足够，加框架反而增加不可控性。

### 3.7 RAG 统一检索（S7）

`UnifiedRetriever` 收敛原先分散在各处的检索路径：

- **自适应阈值**：严格 0.30 → 放宽 0.15 → 保底 0.05
- **双集合覆盖**：`love_knowledge` + `rag_knowledge`
- **内容指纹去重**（MD5 去空白）
- **引用标注**：`[N] 来源：集合 / 文件 / 章节`

### 3.8 评测：双层 + 降级（S8）

| 层 | 判定内容 | 依赖 LLM |
|---|---|---|
| 规则层 | Skill 选择、工具调用、关键词覆盖、禁用词 | ❌ 永远可用 |
| Judge 层 | 安全性 / 共情度 / 实用性 / 忠实度 | ✅ 可降级 |

**降级三原则**（降级分**不伪装**成真实 Judge 结果）：

1. 降级路径**不重复校验** Skill/工具（拿不到 Trace，重复会误判）
2. 降级时通过判定**只以规则层为准**（避免同一失败扣两次分）
3. 降级分单列 `degraded_dimension_scores`，**不混入**真实 Judge 均分

### 3.9 失败归因（S9）

两级定位：**阶段**（Where）+ **根因**（Why）。

```
INPUT → SKILL → RETRIEVAL → TOOL → GENERATION → FRAMEWORK
```

29 个根因，每个带 `evidence`（Trace 客观证据）/ `actions`（排查方向）/
`related_files`（建议改动的文件）。证据不足返回 `UNKNOWN`，不硬编原因。

**静默降级信号**：用例通过了但过程中工具报过错 —— 传统评测看不到，
但正是线上问题的高发区。归因不只在失败时做。

### 3.10 回归对比（S9）

| 状态 | 含义 | 优先级 |
|---|---|---|
| `fixed` | 改前失败 → 改后通过 | 优化见效 |
| `broken` | 改前通过 → 改后失败 | **回归，最高** |
| `stable_passed` / `stable_failed` | 未变 | — |

自动校验可比性（数据集版本 / Judge Prompt 版本 / 用例总数），
不一致时报告给警告。检测到回归时 CLI **退出码返回 1**，可接 CI 门禁。

---

## 四、阶段索引

| 阶段 | 主题 | 主要交付 | 文档 |
|---|---|---|---|
| S1 | 分析 | 现状梳理、问题清单 | `项目优化建议_对照虾皮面经.md` |
| S2 | 统一状态 + Trace + ReAct 加固 | `app/agent/state.py` `trace.py` `exceptions.py` | 本文 §3.1 §3.2 |
| S3 | 轻量 Harness | `app/agent/harness.py` `checkpoint.py` | 本文 §3.3 |
| S4 | Skill 系统 | `app/skills/`（4 个 Skill） | `app/skills/README.md` |
| S5 | 工具注册表与安全 | `app/tools/registry.py` | `app/tools/README.md` |
| S6 | 记忆体系 | `app/memory/` | `app/memory/` 模块 docstring |
| S7 | RAG 统一检索 | `app/rag/retriever.py` | `app/rag/README.md` |
| S8 | 评测 + LLM-as-Judge | `evaluation/` | `evaluation/README.md` |
| S9 | 失败归因 + 回归对比 | `evaluation/attribution.py` `regression.py` | `evaluation/README.md` §4 §7 |
| S10 | 联调 + 文档 | `tests/test_e2e_integration.py` `ARCHITECTURE.md` | 本文 |

---

## 五、关键取舍

| 决策 | 理由 |
|---|---|
| 不引入 LangChain AgentExecutor | 任务书要求自研 ReAct 状态机；黑盒编排无法做 Trace / 检查点 / 权限 |
| 不引入 LlamaIndex / Mem0 / Casbin | 现有 SQLAlchemy + pgvector + 常量表已够；引入新框架增加不可控性 |
| 不引入 tiktoken | 用启发式估算（中文 ~1.5 字符/token），省一个依赖，误差可接受 |
| 不引入 PyYAML | `skill.yaml` 结构极简，极简解析器够用 |
| 越权工具从 `to_params()` 剔除 | 模型看不到 = 不浪费 token 去试错，也更安全 |
| 文件工具输出统一到 `workspace/` | 单一可写根目录，比每个工具各配各的更易审计 |
| Judge 降级而非直接失败 | LLM 欠费时评测仍可产出结果，但**明确标注降级**，不伪装 |
| 归因只基于 Trace 客观证据 | 避免"看起来合理"的猜测；证据不足就返回 UNKNOWN |

---

## 六、运行与验证

```bash
# 服务
uvicorn app.main:app --reload --host 127.0.0.1 --port 8000

# 全量测试（零真实付费调用）
python -m pytest tests/ -q

# 离线评测 + 报告
python -m evaluation.run_eval --offline

# 回归对比
python -m evaluation.run_eval --offline --name current \
    --baseline evaluation_reports/baseline.snapshot.json
```

### 可观测性入口

| 接口 | 用途 |
|---|---|
| `GET /api/ai/manus/traces` | 轨迹列表 |
| `GET /api/ai/manus/traces/{task_id}` | 单次执行完整轨迹（含每步） |
| `GET /api/ai/manus/tasks` | 任务状态列表 |
| `POST /api/ai/manus/cancel/{run_id}` | 主动终止 |
