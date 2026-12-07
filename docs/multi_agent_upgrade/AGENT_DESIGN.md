# AGENT_DESIGN.md — Agent 拆分合理性、职责、工具、数据权限与协作

---

## 1. 拆分合理性分析（为什么不是机械的 5 个 Agent）

### 1.1 逐维度评估任务书给出的 5 个候选

| 维度 | CRM | ERP（商品） | Order | Logistics | Knowledge |
|---|---|---|---|---|---|
| 业务职责边界 | 清晰：客户/会员/服务历史 | 清晰：商品/价格/库存 | 清晰：订单查询与操作 | **模糊**：物流是订单的一个属性（按 order_id 查轨迹） | **模糊**：知识检索是所有 Agent 都需要的能力 |
| 数据来源 | CRM 系统 | ERP 系统 | 订单系统 | 物流服务商 API（通常以订单/运单为键） | 文档库 / pgvector |
| 工具调用边界 | 独立 | 独立 | 独立 | 依赖订单号；"查物流"通常先"查订单" | 已是工具 `knowledge_base` |
| 业务流程独立性 | 独立 | 独立 | 独立 | 低：常与订单同一问句 | 低：是回答的输入而非独立流程 |
| 与其他 Agent 的依赖 | 被订单查询依赖（校验客户归属）→ 改为 Service 层校验 | 无 | 依赖 CRM 校验归属（在 Port 层完成） | 依赖订单 | 无 |
| 调用频率 | 中 | 中 | **高** | 中（多随订单一起问） | **高**（几乎每次回答） |
| 执行复杂度 | 低-中（多表聚合） | 低（查询为主） | 中（含写操作：取消/退款/改地址） | 低 | 低（单次检索） |
| 独立成 Agent 的收益 | 多步：会员等级 → 权益 → 历史工单 | 多步：比价 / 多 SKU 库存 | 写操作需要确认流程 | 几乎没有 | 几乎没有 |
| 独立成 Agent 的成本 | +1 次 LLM 调用 | +1 次 | +1 次 | +1 次、多一跳 | +1 次、多一跳，FAQ 延迟翻倍 |

### 1.2 结论

| 任务书候选 | 建议 | 理由 |
|---|---|---|
| CRM Agent | **独立 Agent** | 数据域独立、涉及客户隐私、需要多步聚合 |
| ERP Agent | **独立 Agent（命名 Product Agent）** | 数据域独立；"ERP"在企业语境里范围过大，客服实际只触及商品/价格/库存，按实际职责命名 |
| Order Agent | **独立 Agent，并把物流能力并入（Order & Fulfilment Agent）** | 物流查询以订单/运单为键；"我的订单到哪了"是一个意图；拆成两个 Agent 会在同一问句上产生两次路由 |
| Logistics Agent | **不独立，作为订单 Agent 内的 `logistics_*` 工具 + 独立的 LogisticsPort** | 工具与 Port 独立可测、可替换真实物流 API；未来物流问题复杂化（多包裹、异常件处理流程）时再升级为 Agent |
| Knowledge Agent | **不独立；`knowledge_base` 作为所有 Agent 共享的工具；RAG 检索由 KnowledgePort 提供** | 检索是一次工具调用而非多步决策；每个 Agent 都需要引用政策；独立 Knowledge Agent 只增加一跳 |
| （补充）Handoff | **不是 Agent，是工具 `handoff`** | 转人工是动作 |

**推荐 Agent 数量：Supervisor + 3 个 Specialist（CRM / Order & Fulfilment / Product）+ Single（CustomerServiceAgent）。** 物流与知识作为共享能力。

**备选（如果业务方坚持 5 个）**：保留上表结构，把 `logistics_*` 工具单独装配成 `LogisticsAgent`，把 `knowledge_base` + 深度检索（多轮检索、跨文档对比）装配成 `KnowledgeAgent`。代价：Supervisor 候选从 3 个变 5 个（路由难度上升）、FAQ 类问题多一次 LLM 调用、知识类问题 token 成本约翻倍。两种方案在代码上只差 Registry 配置，可以在第 6 阶段后用评测数据决定。

---

## 2. Agent 总览

```mermaid
flowchart TB
    SA["CustomerServiceAgent（Single）<br/>工具：全部业务工具 + 知识 + 通用"]
    SUP["SupervisorAgent（Multi 入口）<br/>工具：agent-as-tool ×3 / handoff / confirm / terminate"]
    CRM["CRMAgent<br/>工具：customer_*"]
    ORD["OrderFulfilmentAgent<br/>工具：order_* / logistics_*"]
    PRD["ProductAgent<br/>工具：product_*"]
    KB["knowledge_base（共享工具）"]
    SH["Service Layer：CustomerPort / OrderPort /<br/>LogisticsPort / ProductPort / KnowledgePort"]

    SUP --> CRM & ORD & PRD
    SA --> KB
    CRM & ORD & PRD --> KB
    SA --> SH
    CRM & ORD & PRD --> SH
    KB --> SH
```

---

## 3. 各 Agent 详细设计

### 3.1 CustomerServiceAgent（Single）

| 项 | 内容 |
|---|---|
| 继承 | `ToolCallAgent` |
| 职责 | 独立完成意图理解、问题解答、客户/商品/订单/物流查询、知识检索、写操作确认、多轮对话 |
| 提示词 | `prompts/customer_service.py`（见 TARGET_ARCHITECTURE §2.2） |
| 工具 | `get_current_datetime`、`knowledge_base`、`customer_get_profile`、`customer_get_membership`、`customer_list_service_history`、`product_search`、`product_get_price_stock`、`order_get`、`order_list_recent`、`order_get_status`、`logistics_track`、`logistics_list_exceptions`、`order_cancel`（写）、`order_request_refund`（写）、`customer_update_contact`（写）、`ask_human`、`confirm_action`、`handoff`、`terminate`、`web_search`、文件类工具（按角色） |
| 数据访问 | 通过 Port；客户域数据按 `ctx.user_id` 过滤 |
| 输入 | 用户消息 + 对话历史 + Customer Context |
| 输出 | SSE 文本流；写操作产出 `confirm` 事件 |
| 不依赖 | Supervisor、AgentRegistry、AgentAsTool |

### 3.2 SupervisorAgent（Multi）

| 项 | 内容 |
|---|---|
| 继承 | `BaseAgent`（自己实现 `step()` = plan/dispatch/integrate 的状态推进；`think_stream` 直接用注入的 LLM 流式输出整合阶段的文本） |
| 职责 | 理解需求 → 制定计划 → 选择并调度 Specialist → 并行/顺序执行 → 整合结果 → 失败恢复 |
| 提示词 | `prompts/supervisor.py`：只做调度与整合，不直接回答业务事实；候选 Agent 列表由 Registry 动态拼接 |
| 工具 | `crm_agent` / `order_agent` / `product_agent`（AgentAsTool，由 Registry 生成）、`handoff`、`confirm_action`、`terminate` |
| 数据访问 | **无业务数据工具**；只读 Customer Context 的非敏感摘要（会员等级）用于调度提示 |
| 输入 | 用户消息 + 对话历史 |
| 输出 | SSE：`plan` 事件 → 每步 `agent` 事件（开始/结束/状态）→ 整合文本 → `done` |
| 预算 | `max_steps=8`、`total_timeout=180s`（可配置）；每个子调用 `total_timeout ≤ 父级剩余时间 - 30s` |

### 3.3 CRMAgent

| 项 | 内容 |
|---|---|
| 工具 | `customer_get_profile`、`customer_get_membership`、`customer_list_service_history`、`customer_list_tickets`、`knowledge_base`（会员政策） |
| 数据 | 客户基础信息（脱敏后）、会员等级/积分/权益、历史服务记录、工单 |
| 权限 | 只读；`customer_update_contact` 归属 Single Agent（或后续开放给 CRM Agent 并要求 confirm） |
| 输出 `AgentResult` | `summary`（自然语言摘要）、`data`（结构化：等级、积分、最近工单）、`citations`（知识来源）、`warnings` |

### 3.4 OrderFulfilmentAgent

| 项 | 内容 |
|---|---|
| 工具 | `order_get`、`order_list_recent`、`order_get_status`、`order_get_items`、`logistics_track`、`logistics_list_exceptions`、`order_cancel`（写，需 confirm）、`order_request_refund`（写，需 confirm）、`order_change_address`（写，需 confirm）、`knowledge_base`（退换货政策） |
| 数据 | 订单主档、明细、状态流水、运单与轨迹、异常件 |
| 权限 | 读：按 `ctx.user_id` 校验订单归属；写：必须携带有效 `confirmation_token` |
| 输出 | 同上，`data` 含订单号、状态、预计到达、异常标记；写操作额外返回 `operation_id`（审计用） |

### 3.5 ProductAgent

| 项 | 内容 |
|---|---|
| 工具 | `product_search`、`product_get_detail`、`product_get_price_stock`、`product_compare`、`knowledge_base`（产品 FAQ） |
| 数据 | 商品主数据、价格、库存、规格 |
| 权限 | 只读；无客户数据 |
| 输出 | 商品列表 / 详情 / 对比表 |

---

## 4. 工具设计规范（Single 与 Specialist 共用同一份）

### 4.1 工具命名与元数据

沿用 `ToolRegistry.ToolMetadata`，新增两个字段：

| 字段 | 类型 | 用途 |
|---|---|---|
| `data_scope` | `customer \| order \| product \| knowledge \| none` | 审计与权限按数据域统计 |
| `requires_confirmation` | `bool`（默认 False） | 写操作标记；`act()` 在执行前拦截，产出 `confirm` 事件 |

### 4.2 工具输入约束

- 不接受 `user_id` 参数（身份来自上下文）。
- 查询类工具接受业务键（`order_no`、`sku`、`keywords`）。
- 写操作工具接受 `confirmation_token`，Port 层校验 token 与操作对象一致。

### 4.3 工具返回格式

统一为 JSON 文本（便于子 Agent 结构化读取，也便于 Single Agent 直接引用）：

```json
{"ok": true, "data": {...}, "as_of": "2026-12-07T16:00:00+08:00", "source": "order_port", "error": null}
```

失败时 `{"ok": false, "error": {"code": "ORDER_NOT_FOUND", "message": "..."}}`；`ToolCollection` 抛出的 `AgentError` 仍按现有机制转 Observation。

---

## 5. Agent Registry 设计

参照 `app/skills/registry.py` + `metadata.py` 的"目录 + 元数据文件"模式：

```
app/agents/
├── registry.py          # AgentRegistry：name -> AgentSpec
├── factory.py           # build(agent_name, ctx) -> BaseAgent
├── protocol.py          # AgentResult / PlanStep / PlanState
├── supervisor.py        # SupervisorAgent
├── agent_as_tool.py     # AgentAsTool
└── specs/
    ├── customer_service.yaml
    ├── crm_agent.yaml
    ├── order_agent.yaml
    └── product_agent.yaml
```

`AgentSpec` 字段（与 `SkillMetadata` 同风格）：`name`、`description`（给 Supervisor 路由用）、`extends`（`toolcall`）、`tools`（工具名列表）、`prompt_file`、`skills`（可选）、`model`（可选，覆盖默认）、`limits`（HarnessLimits 子集）、`data_scopes`、`risk`。

注册表提供 `descriptions_for_prompt()`（与 `metadata_to_prompt` 等价）给 Supervisor 拼"候选 Agent 列表"。

---

## 6. Agent Result Protocol

```text
AgentResult
├─ agent_name: str
├─ task_id: str                 # 子执行 task_id
├─ parent_task_id: str
├─ status: SUCCESS | FAILED | TIMEOUT | PERMISSION_DENIED | NEEDS_CONFIRMATION
├─ summary: str                 # ≤ 500 字，供整合
├─ data: dict                   # 结构化结果（可空）
├─ citations: list[{source, section}]
├─ warnings: list[str]
├─ error: {code, message} | null
├─ tokens: {prompt, completion}
└─ elapsed_ms: float
```

- 子 Agent 的 `terminate` 返回值即 `AgentResult` 的序列化文本；`AgentAsTool._arun` 反序列化后返回给 Supervisor。
- Supervisor 只读 `status / summary / citations / warnings / error`，`data` 按需透传给整合阶段（受长度预算约束）。

---

## 7. Agent 间协作流程

### 7.1 单域问题（Multi 模式下）

```mermaid
sequenceDiagram
    participant U as 用户
    participant S as Supervisor
    participant O as OrderFulfilmentAgent
    participant P as OrderPort

    U->>S: "订单 A20261201 到哪了"
    S->>S: plan(): 1 步 → order_agent
    S->>O: task="查询订单 A20261201 状态与物流"
    O->>P: order_get("A20261201")（校验归属）
    P-->>O: 订单（已发货，运单 SF123）
    O->>P: logistics_track("SF123")
    P-->>O: 轨迹
    O-->>S: AgentResult{SUCCESS, summary, data}
    S->>S: integrate(): 流式输出
    S-->>U: "您的订单已发货，当前在…预计…"
```

### 7.2 跨域并行问题

```mermaid
sequenceDiagram
    participant S as Supervisor
    participant O as OrderFulfilmentAgent
    participant Pd as ProductAgent
    participant C as CRMAgent

    S->>S: plan(): 2 步，无依赖
    par 并行
        S->>O: task="查最近一笔订单状态"
        O-->>S: AgentResult{SUCCESS}
    and
        S->>Pd: task="查该订单商品的库存与价格"
        Pd-->>S: AgentResult{SUCCESS}
    end
    S->>S: integrate()
    S-->>S: 最终回复
```

### 7.3 依赖 + 失败恢复

```mermaid
sequenceDiagram
    participant S as Supervisor
    participant O as OrderFulfilmentAgent
    participant C as CRMAgent

    S->>O: task="取消订单 X"（写操作）
    O->>O: order_cancel 需 confirm → 返回 NEEDS_CONFIRMATION
    O-->>S: AgentResult{NEEDS_CONFIRMATION, pending_token}
    S-->>S: SSE event: confirm {token, action}
    Note over S: 用户确认（POST /confirm/{token}）
    S->>O: task="取消订单 X", params{confirmation_token}
    O-->>S: AgentResult{SUCCESS, operation_id}
```

### 7.4 依赖关系图

```mermaid
flowchart LR
    SUP[Supervisor] --> CRM & ORD & PRD
    ORD -. "归属校验" .-> CUSTSVC[CustomerPort.verify_owner]
    SA[CustomerServiceAgent] --> CRM & ORD & PRD
    CRM & ORD & PRD --> KB[knowledge_base]
```

Agent 之间**没有直接调用**；所有跨域依赖（订单归属校验）下沉到 Service Layer，避免 Agent 互相依赖。

---

## 8. 哪些能力属于共享 Service 而不是 Agent

| 能力 | 归属 | 原因 |
|---|---|---|
| 订单归属校验 | `CustomerPort.verify_order_owner(user_id, order_no)` | 两个 Agent（Single / Order）都需要；属于数据访问规则 |
| 确认凭据校验 | `ConfirmationService` | 所有写操作共用 |
| 知识检索 | `KnowledgePort` + `knowledge_base` 工具 | 所有 Agent 共用 |
| 敏感字段脱敏 | `trace.redact_text` 扩展 + Port 层字段级脱敏 | 不应让 LLM 看到完整手机号/地址 |
| 转人工 | `handoff` 工具 → 工单事件（RabbitMQ） | 动作，不是决策 |
| 会话摘要写回 | `AgentRunner`（现有 `_persist_memory` 外提） | 与 Agent 类型无关 |
