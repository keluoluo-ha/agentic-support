# CURRENT_ARCHITECTURE.md — 当前系统架构与 Single Agent 执行流程

> 本文描述**现状**（以代码为准），所有图均可在对应文件中找到依据。目标架构见 `TARGET_ARCHITECTURE.md`。

---

## 1. 系统上下文

```mermaid
flowchart LR
    subgraph Clients["客户端"]
        FE["ai-agent-love-fronted<br/>Vue + Vite :5173"]
        UNI["ai-love-uniapp"]
    end

    subgraph Backend["ai-agent-love-python（FastAPI :8000）"]
        MC["manus_controller<br/>/api/ai/manus/*"]
        CC["consultation_controller<br/>/api/emotional-care/*"]
        FC["file_controller<br/>/api/files/pdf/*"]
        AG["SupportAgent（每请求新建）"]
        HZ["AgentHarness"]
        MQP["EmotionalCareEventPublisher"]
        SVC["Consultation / FollowUp /<br/>EmotionProfile Service"]
    end

    subgraph Worker["独立进程"]
        CONS["python -m app.mq.consumer"]
        POST["EmotionalCarePostProcessService"]
    end

    subgraph Storage["存储与外部服务"]
        MySQL[("MySQL<br/>10 张表")]
        PG[("PostgreSQL + pgvector<br/>rag_knowledge / love_knowledge")]
        RMQ[["RabbitMQ<br/>events / reminders / DLQ / delay_wait"]]
        DASH["DashScope<br/>qwen-plus / text-embedding-v2"]
        SEARCH["searchapi.io（百度搜索）"]
    end

    FE -- "SSE GET /api/ai/manus/chat" --> MC
    UNI --> MC
    MC --> AG --> HZ
    AG --> DASH
    AG --> PG
    AG --> SEARCH
    MC --> MySQL
    CC --> SVC --> MySQL
    SVC --> MQP --> RMQ --> CONS --> POST --> MySQL
    POST -- "延迟提醒" --> RMQ
    FC -- "PDF 下载" --> FE
```

**依赖强度**：MySQL 为强依赖（启动建表、Agent 实例化时 `MemoryManager` 即持有 store，但读写均 try/except 降级）；pgvector、SearchAPI、RabbitMQ 为延迟连接，缺失时只影响对应工具/接口。

---

## 2. 分层架构（代码视角）

```mermaid
flowchart TB
    L1["接入层<br/>manus_controller / consultation_controller / file_controller"]
    L2["装配层<br/>SupportAgent（工具集 + 提示词 + Skill 系统）"]
    L3["执行控制层<br/>AgentHarness：步数 / 工具次数 / 超时 / 取消 / 检查点 / 重试"]
    L4["Agent 循环层<br/>ToolCallAgent → ReActAgent → BaseAgent<br/>think / act / run_stream"]
    L5["能力层<br/>LLM · ToolCollection/ToolRegistry · SkillSelector/Loader · MemoryManager · UnifiedRetriever"]
    L6["基础设施层<br/>MySQL(SQLAlchemy) · pgvector · RabbitMQ(pika) · DashScope · Trace/State/Checkpoint"]

    L1 --> L2 --> L3 --> L4 --> L5 --> L6
```

各层的"情感耦合度"：

| 层 | 耦合点 | 耦合程度 |
|---|---|---|
| 接入层 | 无（接口名 `manus` 是通用命名） | 无 |
| 装配层 | `prompts.py` 文案、`RAGSearchTool` 描述/参数、Skill 列表 | **高** |
| 执行控制层 | 无 | 无 |
| Agent 循环层 | `on_user_input` 默认空实现；Skill 注入是可选的 | 无 |
| 能力层 | `UnifiedRetriever.COLLECTION_LABELS`（恋爱知识库）、`LongTermMemoryStore._load_profile`（情绪画像）、Skill 元数据 | 中 |
| 基础设施层 | 数据表 `emotion_profile / consultation_*`、队列名 `emotional_care_*` | 中 |

---

## 3. Single Agent 实际执行流程（流式，生产路径）

```mermaid
sequenceDiagram
    autonumber
    participant FE as 前端 chat.ts
    participant MC as manus_controller.chat_stream
    participant SA as SupportAgent(ToolCallAgent)
    participant HZ as AgentHarness
    participant SK as SkillSelector/Loader
    participant LLM as LLM(DashScope)
    participant TC as ToolCollection
    participant DB as MySQL(Trace/Task/Memory)

    FE->>MC: GET /api/ai/manus/chat?message&chatId&runId
    MC->>MC: normalize_role(role)（非法→member）
    MC->>SA: new SupportAgent(role)
    Note over SA: ToolCollection(10 个工具, role)<br/>SYSTEM/NEXT/REREADING 提示词<br/>attach_skills(selector, loader)
    MC->>SA: bind_context(chatId, userId, run_id)
    MC->>HZ: new AgentHarness(agent, DEFAULT_LIMITS)
    MC->>SA: attach_harness(h) → tool_executor = h.execute_tool
    MC->>DB: AgentTaskStore.create(RUNNING)
    MC-->>FE: StreamingResponse(SSE)

    loop 每一步（≤ max_steps=10）
        MC->>SA: harness.run_stream → agent.run_stream(message)
        Note over SA: execution.mark_running / trace.start<br/>update_memory(user, message)
        SA->>SK: on_user_input → select_skill（规则→LLM→降级）
        SK-->>SA: skill_context（instructions.md）
        Note over SA: ⚠ run_stream 不调用 load_memory_context()<br/>memory_context 恒为空
        SA->>SA: _build_system_msgs（system / memory / skill / next / rereading）
        SA->>SA: memory_manager.model_messages()（4000 token 裁剪）
        SA->>LLM: ask_tool_stream(messages, system, tools=可见工具)
        LLM-->>SA: text 增量 … tool_calls 拼接完成
        SA-->>MC: {"type":"text"}* → FE: data: …
        alt 有 tool_calls
            loop 每个 tool_call（顺序）
                SA->>HZ: execute_tool(name,args)
                HZ->>HZ: 检查点命中？→ 复用结果
                HZ->>TC: wait_for(execute, 30s)，可恢复错误重试≤2
                TC->>TC: 可见性二次校验 → tool.ainvoke
                TC-->>HZ: 结果 / 异常
                HZ-->>SA: result_text, checkpoint
                Note over SA: 失败→AgentError→Observation 回灌 memory<br/>成功→tool_message 写入 memory<br/>Trace(TOOL_CALL)
            end
            alt 工具是 ask_human
                SA-->>MC: WAITING_FOR_HUMAN
                MC-->>FE: event: ask_human
            else 工具是 terminate
                SA-->>MC: FINISHED
                MC-->>FE: event: done
            end
        else 纯文本
            Note over SA: state=FINISHED, last_step_answer
            SA-->>MC: done
            MC-->>FE: event: done {"status":"FINISHED"}
        end
    end

    MC->>DB: _persist_trace(agent_trace / agent_tool_call)
    MC->>DB: _persist_task(agent_task)
    MC->>DB: _persist_memory(memory_long_term[:500])
```

### 3.1 非流式 `run()` 的差异

`BaseAgent.run()`（`base.py` 第 97-155 行）与流式版结构相同，但**会调用 `load_memory_context()`**（第 105 行），因此画像 + 长期记忆只在非流式路径生效。非流式路径目前没有 API 暴露，仅被 `evaluation/run_eval.py` 与测试使用。

### 3.2 system 消息组装顺序（`_build_system_msgs`）

```mermaid
flowchart LR
    S1["① system_prompt<br/>SYSTEM_PROMPT（情感人设）"] --> S2["② memory_context<br/>流式下为空"] --> S3["③ skill_context<br/>instructions.md"] --> S4["④ next_prompt<br/>NEXT_STEP_PROMPT"] --> S5["⑤ rereading_prompt<br/>REREADING_PROMPT"] --> M["+ memory_manager.model_messages()<br/>（token 预算裁剪后的历史）"]
```

---

## 4. 工具调用与权限模型

```mermaid
flowchart TB
    R["role（query 参数）"] --> N["normalize_role → visitor / member / developer"]
    N --> COL["ToolCollection(role)"]
    COL --> VIS["visible_tools = registry.allowed_for_role(role)"]
    VIS --> P["to_params() 只把可见工具给模型"]
    P --> LLM["LLM 决定调用哪个工具"]
    LLM --> ACT["act()"]
    ACT --> EXE["ToolCollection.execute(name,args)"]
    EXE --> CHK{"name 在 visible_tool_map？"}
    CHK -- 否 --> PERM["ToolPermissionError → Observation"]
    CHK -- 是 --> INV["tool.ainvoke（Pydantic 参数校验）"]
```

| 工具 | 角色 | 风险 | 只读 | 超时 |
|---|---|---|---|---|
| get_current_datetime | visitor+ | low | 是 | 5s |
| web_search | visitor+ | low | 是 | 30s |
| knowledge_base（RAG） | visitor+ | low | 是 | 30s |
| web_scraping | visitor+ | medium | 是 | 30s |
| ask_human / terminate | visitor+ | low | 是 | 120s / 5s |
| file_operation / pdf_generate / resource_download | member+ | medium | 否 | 15/60/60s |
| terminal | developer | high | 否 | 30s |

**安全评估**：可见性过滤 + 执行侧二次校验是良好的纵深防御；文件工具限制在 `workspace/` 并做路径逃逸校验（`FileOperationTool.py` 第 101-105 行）。但角色来源是客户端可控的 query 参数（见 PROJECT_ANALYSIS F3），且无身份认证（F4）。

---

## 5. 状态与持久化

```mermaid
erDiagram
    AGENT_TASK ||--o{ AGENT_TRACE : "task_id"
    AGENT_TRACE ||--o{ AGENT_TOOL_CALL : "task_id"
    MEMORY_LONG_TERM }o--|| USER : user_id
    MEMORY_FACT }o--|| USER : user_id
    EMOTION_PROFILE }o--|| USER : user_id
    CONSULTATION_RECORD ||--o{ CONSULTATION_FOLLOW_UP : consultation_id
    CONSULTATION_RECORD }o--|| USER : user_id
    CHAT_MESSAGE }o--|| SESSION : session_id

    AGENT_TASK {
        string task_id PK
        string conversation_id
        string user_id
        string agent_name
        string status
        int current_step
        int total_tokens
        string error_code
    }
    AGENT_TRACE {
        string task_id
        string agent_name
        string session_role
        int step_count
        int tool_call_count
        text trace_json
    }
    AGENT_TOOL_CALL {
        string task_id
        string tool_name
        string status
        string error_code
        float elapsed_ms
    }
    MEMORY_LONG_TERM {
        string user_id
        string conversation_id
        text summary
        int importance
    }
    MEMORY_FACT {
        string user_id
        string fact_key
        text fact_value
        int confidence
    }
    EMOTION_PROFILE {
        string user_id
        int current_emotion_score
        string risk_level
    }
    CONSULTATION_RECORD {
        int id PK
        string user_id
        string status
        string effect_level
    }
    CONSULTATION_FOLLOW_UP {
        int id PK
        string consultation_id
        string status
        datetime planned_at
    }
    CHAT_MESSAGE {
        int id PK
        string session_id
        text message
    }
```

进程内状态（不持久化、不跨 worker）：

| 对象 | 位置 | 作用 | 丢失后果 |
|---|---|---|---|
| `BudgetedMemory.messages` | Agent 实例 | 本轮工作记忆 | 请求结束即丢（F2） |
| `_ACTIVE[run_id]` | manus_controller | 取消句柄 | 其他 worker 无法取消 |
| `run_state_store` | run_state_store.py | ask_human 续跑快照 | 换 worker 续跑 404 |
| `checkpoint_store` | checkpoint.py | 工具结果复用 | 重放时重复副作用 |

---

## 6. 情感业务闭环（现有）

```mermaid
flowchart LR
    A["POST /emotional-care/consultations<br/>开始咨询（记录 before 情绪）"] --> B["对话（SupportAgent）"]
    B --> C["POST .../complete<br/>记录 after 情绪 + 效果评估"]
    C --> D["publish_consultation_completed<br/>（confirm + 持久化）"]
    D --> Q1[["emotional_care_events"]]
    Q1 --> E["Consumer._on_message"]
    E --> F["PostProcessService<br/>event_id 幂等 → 更新 EmotionProfile<br/>→ 建 FollowUp → 排延迟提醒"]
    F --> W[["emotional_care_delay_wait<br/>TTL 到期死信"]]
    W --> Q2[["emotional_care_reminders"]]
    Q2 --> G["_handle_reminder<br/>PENDING → REMINDED"]
    G --> H["POST /follow-ups/{id}/complete"]
    H --> I["publish_follow_up_completed"]
    I --> Q1
    F -. "失败 nack(requeue=False)" .-> DLQ[["emotional_care_*_dlq"]]
```

该链路是**通用的事件驱动后处理框架**（契约对象、幂等、DLQ、延迟投递、优雅停机都已具备），业务语义只存在于 `EmotionalCareEvent` 的三个事件类型和 `PostProcessService` 的处理逻辑里。

---

## 7. 前后端交互流程

```mermaid
sequenceDiagram
    participant U as 用户
    participant FE as ChatPanel.vue / chat.ts
    participant BE as FastAPI

    U->>FE: 输入消息
    FE->>BE: GET /api/ai/manus/chat?message=…&chatId=…（fetch + ReadableStream）
    loop SSE
        BE-->>FE: data: <增量>
        FE->>FE: 逐字追加到气泡
    end
    BE-->>FE: event: done
    alt Agent 调用 ask_human
        BE-->>FE: event: ask_human {runId, question, options}
        U->>FE: 填写回答
        FE->>BE: POST /api/ai/manus/reply {runId, answer}
        BE-->>FE: 继续 SSE（同上）
    end
    FE->>FE: 若 done.data 含 fileName/downloadUrl → 展示 PDF 下载（/api/files/pdf/）
```

注意：前端**不传** `userId` 与 `role`，因此当前所有会话均为 `member` 角色、无 user_id → 长期记忆的写回（`_persist_memory` 在 `user_id` 为空时直接 return）实际不产生数据。

---

## 8. 当前架构特征总结

| 维度 | 评价 |
|---|---|
| 分层清晰度 | 好：接入 / 装配 / 控制 / 循环 / 能力 / 基础设施六层职责明确，依赖方向单一 |
| 可观测性 | 好：Trace + Task + ToolCall 三张表 + `/traces` 接口 + 评测归因 |
| 执行可靠性 | 好：超时、重试、取消、步数上限、重复调用拦截、Observation 回灌 |
| 权限 | 中：工具级角色过滤到位，但角色来源与身份认证缺失 |
| 记忆 | 中：机制完整，但流式路径未接通长期记忆、跨请求无历史（F1/F2） |
| 可扩展为 Multi-Agent | 中：`ToolCallAgent` 可被多实例化为不同角色的 Agent；但缺少 Agent 注册、结果协议、并行执行、父子任务关联 |
| 业务耦合 | 装配层硬编码，业务与基础设施可通过"装配层替换"解耦，无需重写循环层 |
| 部署 | 单进程假设；三处进程内状态阻碍多 worker |
