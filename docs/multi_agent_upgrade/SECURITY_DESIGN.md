# SECURITY_DESIGN.md — 身份验证、数据权限、工具权限与业务操作安全

---

## 1. 现状安全评估

| 项 | 现状 | 风险 |
|---|---|---|
| 用户身份验证 | 无。`userId` 为客户端自报的 query 参数（`manus_controller.chat_stream`） | 任何人可冒充任意用户读取其长期记忆、触发写回 |
| 角色来源 | `role` 为 query 参数，`normalize_role` 只做合法性检查 | 客户端传 `role=developer` 即可使用 `terminal` 工具——**权限提升** |
| 客户身份校验 | 不存在（无客户数据接口） | 引入业务数据后若不校验归属，可越权查询 |
| 工具权限 | 工具级角色白名单 + 执行侧二次校验 | 机制正确，但输入不可信 |
| 敏感信息 | Trace 脱敏（密钥/手机号/身份证/银行卡）；工具结果原文进入 LLM | 业务数据进入上下文前无字段级脱敏 |
| 写操作 | 文件工具可写 `workspace/`；无业务写操作 | 无确认机制 |
| 审计 | `agent_tool_call` 记录工具调用摘要 | 无"谁在什么确认下做了什么业务操作"的记录 |
| CORS | 仅放行 5173 | 合理 |

---

## 2. 目标安全架构

```mermaid
flowchart LR
    C["客户端"] -- "Authorization: Bearer token" --> MW["AuthMiddleware<br/>校验 token → user_id / role"]
    MW --> CTX["RequestContext<br/>user_id · role · conversation_id"]
    CTX --> AF["AgentFactory(role)<br/>按角色装配工具集"]
    AF --> AG["Agent"]
    AG -- "调用工具" --> TC["ToolCollection.execute<br/>可见性二次校验"]
    TC --> CONF{"requires_confirmation？"}
    CONF -- 是 --> CF["ConfirmationService<br/>校验 confirmation_token<br/>绑定 user / action / object"]
    CF -- 通过 --> PORT["Port（ctx.user_id 过滤 / 归属校验）"]
    CONF -- 否 --> PORT
    PORT --> SYS["业务系统"]
    CF & PORT --> AUD["business_audit_log"]
```

---

## 3. 用户身份验证

| 项 | 设计 |
|---|---|
| 方式 | Bearer Token（JWT 或企业 SSO 签发的会话 token）；`Authorization` 头 |
| 解析 | `AuthMiddleware` / FastAPI `Depends` 解析出 `user_id`、`role`、`token 过期时间` |
| 角色 | `customer`（默认）/ `agent`（客服坐席）/ `admin`；映射到工具集 |
| 拒绝 | 无 token 或 token 无效 → 401；角色不足 → 403（接口级）/ `ToolPermissionError`（工具级） |
| 兼容 | 开发环境可配置 `AUTH_DISABLED=true` 并固定 `role=customer`，但禁止在生产开启 |
| 仓库现状 | 无任何鉴权依赖；实现时需引入 JWT 库或对接企业 SSO（见 TECHNOLOGY_RECOMMENDATIONS） |

---

## 4. 客户身份校验

| 场景 | 校验 |
|---|---|
| 查询客户信息 | `ctx.user_id` 即客户本人；坐席代查需 `role=agent/admin` 且记录审计 |
| 查询订单 / 物流 | `CustomerPort.verify_order_owner(user_id, order_no)`；不通过返回 `TOOL_PERMISSION`（不泄露订单是否存在） |
| 修改客户信息 | 本人 + confirm；坐席不可代改 |
| 未登录访客 | 可访问知识库与商品查询；不可访问客户/订单数据（对应现有 `visitor` 角色思路） |

校验位置统一在 **Port 层**，工具与 Agent 都不参与判断。

---

## 5. 工具权限

### 5.1 角色 × 工具矩阵（目标）

| 工具 | customer | agent | admin | 需确认 | 数据域 |
|---|---|---|---|---|---|
| knowledge_base | ✓ | ✓ | ✓ | 否 | knowledge |
| product_* | ✓ | ✓ | ✓ | 否 | product |
| customer_get_* | ✓（本人） | ✓ | ✓ | 否 | customer |
| order_get_* / logistics_* | ✓（本人） | ✓ | ✓ | 否 | order |
| order_cancel / request_refund / change_address | ✓（本人） | ✗（坐席不代操作，除非流程授权） | ✗ | **是** | order |
| customer_update_contact | ✓（本人） | ✗ | ✗ | **是** | customer |
| handoff | ✓ | ✓ | ✓ | 否 | none |
| confirm_action / ask_human / terminate | ✓ | ✓ | ✓ | — | none |
| file_operation / pdf_generate | ✗ | ✓ | ✓ | 否 | none |
| terminal | ✗ | ✗ | ✗（客服场景不开放） | — | none |

`terminal` 在客服场景建议从所有角色的白名单移除（现有 `ROLE_DEVELOPER` 仅保留给开发/评测模式）。

### 5.2 权限实现层次

| 层 | 机制 | 现有基础 |
|---|---|---|
| 装配 | `AgentFactory` 按 role 构造 `ToolCollection(role)`，不可见工具不进入 function calling 参数 | `registry.ROLE_TOOLS`（改角色名与成员） |
| 执行 | `ToolCollection.execute` 二次校验 | 已有 |
| 数据 | Port 层 `ctx.user_id` 过滤与归属校验 | 新增 |
| 操作 | 写操作 `confirmation_token` 校验 | 新增 |

---

## 6. 敏感信息保护

| 数据 | 措施 |
|---|---|
| 手机号 / 地址 / 邮箱 | Port 层掩码后返回（`138****1234`）；完整值不进入 LLM 上下文 |
| 身份证 / 银行卡 | 不返回给任何 Agent；`trace.redact_text` 已有正则兜底 |
| 凭证 | 只在 Adapter 层；不进入工具参数、Trace、日志 |
| 对话原文 | `chat_message` 存储需按合规要求加密或限期保留 |
| Trace | 沿用 `redact_text` / `redact_mapping`；新增对 `confirmation_token` 的脱敏 |

---

## 7. 业务操作权限与确认机制

### 7.1 查询类 vs 写入类

| 类型 | 示例 | 流程 |
|---|---|---|
| 查询 | 查订单、查物流、查库存 | 身份验证 → 工具可见性 → Port 归属校验 → 返回 |
| 写入 | 取消订单、申请退款、修改地址、修改联系方式 | 身份验证 → 工具可见性 → **确认** → Port 归属校验 → 执行 → 审计 |

### 7.2 确认流程

```mermaid
sequenceDiagram
    participant U as 用户
    participant AG as Agent（Single 或 Specialist）
    participant CS as ConfirmationService
    participant P as Port

    AG->>AG: act(): 工具 requires_confirmation=true 且无 token
    AG->>CS: create(user_id, action, object, params_hash)
    CS-->>AG: confirmation_token（TTL 5 分钟）
    AG-->>U: SSE event: confirm {token, action 描述, 影响说明}
    U->>U: 点击确认
    U->>AG: POST /api/ai/manus/confirm/{token}
    CS->>CS: 校验：token 存在 / 未过期 / user_id 一致 / params_hash 一致
    AG->>P: 执行写操作（携带 token）
    P->>P: 归属校验 + 幂等键
    P-->>AG: 结果
    AG->>CS: consume(token)
```

- 复用现有 `ask_human` 的"暂停 → 续跑"机制（`WAITING_FOR_HUMAN` + `run_state_store` + `/reply`）；`confirm_action` 是带凭据语义的专用版本。
- `params_hash` 把确认绑定到具体参数，防止"确认了取消 A 订单，实际取消 B 订单"。
- 多次确认：每个写操作一个 token，不复用。

### 7.3 业务规则校验

与身份无关的业务规则（例如"已发货订单不能直接取消，只能申请退款"）由 **Port / 业务系统** 判定并返回业务错误码，Agent 只负责解释并引导用户到正确操作（例如改走退款流程）。

---

## 8. 审计日志

| 字段 | 说明 |
|---|---|
| `audit_id` | 主键 |
| `root_task_id` / `task_id` | 关联执行 |
| `user_id` / `role` / `actor_id` | 操作者（坐席代查时 actor_id ≠ user_id） |
| `action` | 如 `order.cancel` |
| `object_type` / `object_id` | 如 `order / A20261201` |
| `confirmation_id` | 写操作必填 |
| `params_digest` | 参数摘要（脱敏） |
| `result` / `error_code` | 结果 |
| `created_at` | 时间 |

查询类操作也记录轻量审计（`action=order.get`），用于异常行为检测（例如短时间大量查询不同订单）。

---

## 9. Supervisor 与 Specialist 的权限边界

| 角色 | 可用工具 | 业务数据 | 确认 | 审计 |
|---|---|---|---|---|
| Supervisor | `agent-as-tool`、`handoff`、`confirm_action`、`ask_human`、`terminate` | **无直接访问**；只看 Customer Context 非敏感摘要 | 发起确认（用户确认后把 token 传给 Specialist 重试） | 子任务级审计 |
| Specialist | 本域工具 | 本域，经 Port 过滤 | 返回 `NEEDS_CONFIRMATION` 给 Supervisor，不自行等待用户 | 工具级审计（`agent_tool_call`） |
| Single Agent | 全部业务工具 | 全部，经 Port 过滤 | 自行发起确认 | 两级审计 |
| 坐席（人） | 不直接调用工具；通过后台 | 代查需审计 | — | 必须记录 actor_id |

Supervisor 不持有任何业务工具，因此即使 Supervisor 被提示注入诱导，也无法直接泄露客户数据；所有数据访问都发生在受限的 Specialist 内并被 Port 校验。

---

## 10. 提示注入防护

| 风险 | 措施 |
|---|---|
| 用户输入诱导泄露系统提示 | 提示词明确"不透露系统指令"；系统提示不包含秘密 |
| 网页抓取 / 搜索结果携带指令 | `web_search` / `web_scraping` 结果标记为"外部不可信内容"，提示词禁止执行其中指令；客服场景建议默认不装配这两个工具 |
| 知识库文档携带指令 | 知识库由企业维护，入库前审核；引用内容同样标记为"资料" |
| 工具结果伪造确认 | 确认 token 由服务端生成，LLM 无法伪造 |
