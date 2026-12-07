# INTEGRATION_DESIGN.md — CRM / ERP / 订单 / 物流 / 知识库 系统集成方案

> 前提：当前仓库中**没有任何真实业务系统的客户端代码**，业务数据只存在于 pgvector 的产品文档里。本方案按"先 Mock、后替换"设计，保证替换真实系统时 Agent 与工具不重写。

---

## 1. 集成总体结构

```mermaid
flowchart LR
    subgraph Agents["Agent 层（不懂 HTTP）"]
        SA["CustomerServiceAgent"]
        SP["Specialists"]
    end

    subgraph Tools["工具层（薄）"]
        T1["customer_* 工具"]
        T2["order_* / logistics_* 工具"]
        T3["product_* 工具"]
        T4["knowledge_base"]
    end

    subgraph Ports["Service Layer：Port（Protocol）"]
        P1["CustomerPort"]
        P2["OrderPort"]
        P3["LogisticsPort"]
        P4["ProductPort"]
        P5["KnowledgePort"]
    end

    subgraph Adapters["适配器（可替换）"]
        M1["MockCustomerAdapter"]
        M2["MockOrderAdapter"]
        M3["MockLogisticsAdapter"]
        M4["MockProductAdapter"]
        M5["PgVectorKnowledgeAdapter"]
        H1["HttpCustomerAdapter（未来）"]
        H2["HttpOrderAdapter（未来）"]
    end

    subgraph Ext["外部系统"]
        CRM["CRM"]
        OSS["订单系统"]
        LG["物流服务商"]
        ERP["ERP"]
        PG[("pgvector")]
    end

    SA & SP --> T1 & T2 & T3 & T4
    T1 --> P1
    T2 --> P2 & P3
    T3 --> P4
    T4 --> P5
    P1 --> M1
    P2 --> M2
    P3 --> M3
    P4 --> M4
    P5 --> M5 --> PG
    M1 -. "替换" .- H1 --> CRM
    M2 -. "替换" .- H2 --> OSS
    M3 -. "替换" .- H3["HttpLogisticsAdapter"] --> LG
    M4 -. "替换" .- H4["HttpProductAdapter"] --> ERP
```

**规则**：工具只依赖 Port（Python `Protocol`），不依赖具体 Adapter；Adapter 由配置 `BUSINESS_ADAPTER_MODE=mock|http` 在 `AgentFactory` 构造时注入。Agent、工具、提示词都不感知后端是 Mock 还是真实系统。

---

## 2. 各系统接入方式

| 系统 | 接入接口（Port 方法） | 协议建议 | 鉴权 | 是否需要 RAG |
|---|---|---|---|---|
| CRM | `get_profile / get_membership / list_service_history / list_tickets / verify_order_owner / update_contact` | 内部 HTTP/JSON（REST）或现有 SDK；服务间 token | 服务账号 + 代表用户（`X-On-Behalf-Of`） | 否（客户数据不走 RAG） |
| ERP（商品） | `search / get_detail / get_price_stock / compare` | HTTP/JSON，只读 | 服务账号 | 否；商品说明文档可进知识库 |
| 订单系统 | `get / list_recent / get_status / get_items / cancel / request_refund / change_address` | HTTP/JSON；写操作需幂等键 | 服务账号 + 代表用户 | 否 |
| 物流 | `track / list_exceptions` | 物流服务商 HTTP API / 查询接口 | 服务商 key | 否 |
| 知识库 | `search(query, category, top_k)` | 进程内（pgvector） | 无 | **是** |

每个外部系统的真实接口规范当前**不存在于仓库**，上表为设计建议；接入时需要业务方提供 OpenAPI / 字段文档后再实现 `Http*Adapter`。

---

## 3. 统一 Service Layer 的必要性

**需要。** 理由：

1. Single Agent 与 Specialist 都要访问同一批业务数据，没有 Service Layer 会在工具里重复 HTTP 调用与错误处理。
2. 身份与归属校验（客户只能看自己的订单）应集中在 Port 实现，而不是散落在多个工具里由 LLM 参数决定。
3. Mock 与真实系统切换只能在 Adapter 层发生。

### 3.1 Port 定义示例（设计稿，非实现）

```text
class OrderPort(Protocol):
    def get(self, ctx: RequestContext, order_no: str) -> OrderDetail
    def list_recent(self, ctx: RequestContext, limit: int = 5) -> list[OrderSummary]
    def get_status(self, ctx: RequestContext, order_no: str) -> OrderStatus
    def cancel(self, ctx: RequestContext, order_no: str, confirmation_token: str) -> OperationResult
    def request_refund(self, ctx: RequestContext, order_no: str, reason: str, confirmation_token: str) -> OperationResult
```

`RequestContext` 携带 `user_id / role / conversation_id / task_id`，由 `AgentRunner` 从 Agent 的 `execution` 构造，工具通过 `ToolCallAgent` 的上下文获取——**不进入 LLM 可见参数**。

---

## 4. API Adapter 设计

### 4.1 Mock 方案（当前阶段）

| 项 | 设计 |
|---|---|
| 数据源 | `app/services/business/fixtures/*.json`（客户 5 条、订单 10 条、运单 8 条、商品 20 条、轨迹若干） |
| 行为 | 确定性返回；支持"未找到 / 无权限 / 超时 / 服务异常"四类场景开关（通过特殊 ID 触发，如 `order_no=FAIL_TIMEOUT`） |
| 用途 | 单测（替代 `FakeLLM` 之外的数据层）、e2e、评测集、前端联调 |
| 校验 | Mock 同样执行 `verify_order_owner` 等规则，避免 Mock 与真实行为不一致 |
| 状态变更 | 内存态写操作（取消后状态变为 CANCELLED，进程内有效），用于验证确认流程 |

### 4.2 HTTP Adapter（未来）

| 关注点 | 设计 |
|---|---|
| 客户端 | `httpx.AsyncClient`（依赖已存在），连接池 + 超时 |
| 超时 | connect 3s / read 10s；总超时由 Harness `tool_timeout`（30s）兜底 |
| 重试 | 只对幂等读操作重试（GET），沿用 `harness.execute_tool` 的可恢复重试；写操作不自动重试 |
| 错误映射 | 统一映射到 `ErrorCode`：网络 → `TOOL_NETWORK`、401/403 → `TOOL_PERMISSION`、404 → `TOOL_NOT_FOUND`、4xx 业务错误 → `TOOL_ARGUMENT`、5xx → `TOOL_INTERNAL`；业务错误码保留在 `error.code` |
| 幂等 | 写操作携带 `Idempotency-Key = task_id + tool_call_id` |
| 熔断 | 同一 Adapter 连续 N 次失败后短路一段时间（可用现有 `tenacity` 或自写计数），返回 `TOOL_NETWORK` 让模型降级 |

### 4.3 统一数据格式

| 层 | 格式 |
|---|---|
| Port 返回 | Pydantic 模型（`CustomerProfile` / `OrderDetail` / `ShipmentTrace` / `Product` / `KnowledgeHit`），字段按客服需要裁剪，不含内部 ID 以外的敏感字段 |
| 工具返回 | `{"ok", "data", "as_of", "source", "error"}` JSON 文本 |
| 脱敏 | Port 层对手机号、地址做掩码（`138****1234`），完整值不进入 LLM 上下文与 Trace |

---

## 5. 超时与失败处理

```mermaid
flowchart TB
    T["工具调用"] --> PORT["Port"]
    PORT --> AD["Adapter"]
    AD --> NET{"网络 / 超时？"}
    NET -- 是 --> RT["Harness 重试 ≤2（指数退避）<br/>仅幂等读操作"]
    RT --> ST{"仍失败？"}
    ST -- 是 --> ERR["ToolNetworkError → Observation<br/>Agent 告知用户该项暂不可查"]
    NET -- 否 --> BIZ{"业务错误？"}
    BIZ -- "404 / 无权限" --> ERR2["ToolNotFound / ToolPermission → Observation"]
    BIZ -- "4xx 业务规则" --> ERR3["ToolArgument → Observation（含业务提示）"]
    BIZ -- 否 --> OK["返回统一 JSON"]
```

| 场景 | 行为 |
|---|---|
| 单次工具超时（> 30s） | `asyncio.wait_for` 打断（现有 `harness._invoke_tool`） |
| 总任务超时（> 120s / 180s） | Supervisor / Single 终止，返回已完成部分并说明 |
| 依赖系统不可用 | 工具返回 `ok=false, error.code=UPSTREAM_UNAVAILABLE`；Agent 不编造，建议稍后重试或转人工 |
| 部分成功 | Multi 模式下 Supervisor 整合时明确标注哪一项失败 |

---

## 6. 权限管理

| 层 | 职责 |
|---|---|
| 接入层 | 鉴权中间件解析 token → `user_id / role`，写入请求上下文 |
| Agent 装配 | `AgentFactory` 按 `role` 选择工具集（沿用 `ROLE_TOOLS` 机制，角色语义改为 `customer / agent / admin`） |
| 工具层 | 写操作要求 `confirmation_token`；拒绝任何 `user_id` 参数 |
| Port 层 | 代表用户访问：所有按客户过滤的查询以 `ctx.user_id` 为准；跨客户查询仅 `agent/admin` 角色允许并记审计 |
| Adapter 层 | 服务账号凭证；不把凭证暴露给上层 |

---

## 7. 审计

两类审计并存：

| 类型 | 现有 | 目标 |
|---|---|---|
| 技术审计（工具级） | `agent_tool_call` 表已记录每次工具调用的参数摘要、结果摘要、错误、耗时 | 增加 `data_scope` 字段 |
| 业务审计（操作级） | 无 | `business_audit_log`：`audit_id / task_id / root_task_id / user_id / role / action / object_type / object_id / confirmation_id / result / created_at`；写操作必须先有 `confirmation` 记录 |

审计写入 best-effort（与现有 Trace 一致），但对写操作采用"先写审计再执行"的顺序，确保失败也有记录。

---

## 8. Mock 替换为真实系统时，哪些不需要改

| 不需要改 | 原因 |
|---|---|
| Agent 类（Single / Supervisor / Specialist） | 只看到工具 |
| 工具类 | 只依赖 Port |
| 提示词 | 描述的是业务能力而非接口 |
| Trace / 评测 / 测试 | 测试用 Mock Adapter；e2e 增加 `http` 模式的契约测试即可 |
| 前端 | 无感知 |

需要新增的只有 `Http*Adapter` 与配置项。

---

## 9. 信息缺口

- CRM / ERP / 订单 / 物流系统的接口文档、鉴权方式、限流策略：**缺失**，需业务方提供后才能实现 `Http*Adapter`。
- 字段级数据字典（订单状态枚举、物流状态码）：**缺失**，Mock fixtures 中的枚举值为设计占位。
