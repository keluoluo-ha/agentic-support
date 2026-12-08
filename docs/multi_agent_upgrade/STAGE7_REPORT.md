# 客服化重构 · 阶段 7 汇报

> 任务书：`docs/multi_agent_upgrade/REFACTOR_PROMPT.md` 阶段 7
> 范围：7.1 ~ 7.6 + 测试 + 文档
> 日期：2026-12-08

---

## 一、结论

阶段 7 **全部完成**（客户与订单 Agent、写操作确认）。

| 验收项 | 结果 |
|---|---|
| **写操作需要用户确认才能执行** | ✅ 没带凭据时工具**不碰业务数据** |
| **凭据绑定用户 / 动作 / 对象 / 参数摘要** | ✅ 四元组逐条校验 |
| **凭据有效期 5 分钟** | ✅ `CONFIRMATION_TTL_SECONDS = 300` |
| **篡改参数后原确认失效** | ✅ 参数摘要不匹配 -> 凭据直接作废 |
| **写操作先写审计再执行，审计含凭据 ID** | ✅ `detail.phase == "before_execute"` |
| **SSE 推送 `confirm` 事件** | ✅ `event: confirm` |
| **`POST /api/ai/manus/confirm/{token}`** | ✅ 确认后携带凭据重新执行 |

**测试**：791 passed, 0 failed, 8 skipped（新增 63 条）

---

## 二、逐条交付

### 7.1 ConfirmationService

```
app/ports/confirmation.py
```

#### 为什么是"凭据"而不是"一个布尔值"

最直觉的实现是"用户点了确认，就设个 `confirmed=True`"。**那是错的**：

1. **确认的是哪个操作？** 用户确认了"取消订单 SO123"，模型接着说
   "顺便把 SO456 也取消了" —— 只差一个参数，但**用户只确认过第一个**。
   布尔值无法区分，于是第二个操作被静默执行了。
2. **谁确认的？** 凭据必须绑定用户，否则 A 用户的确认可以替 B 用户确认。
3. **确认还有效吗？** 5 分钟前的确认，现在订单状态可能已经变了。

所以凭据绑定四元组：

| 字段 | 防住什么 |
|---|---|
| `user_id` | 跨用户冒用 |
| `action` | 换动作（用"取消"的确认去退款） |
| `target` | 换对象（用"取消 SO1"的确认去取消 SO2） |
| `params_digest` | **篡改参数** |

#### `params_digest` 是关键

确认时算一次哈希，执行时**重算一次并比对**。用户确认
`{"order_id": "SO123", "reason": "不想要了"}`，执行时模型传了
`{"order_id": "SO456"}` —— 哈希对不上，**原确认立即失效**。

摘要**只存哈希不存明文** —— 凭据里不该留用户的地址、手机号原文。
（哈希让"参数有没有变"可判定，又不额外复制一份敏感数据。）

规范化规则：键排序、忽略空值。所以 `{"a":1,"b":2}` 与 `{"b":2,"a":1}`
算出同一个摘要 —— **参数顺序不是篡改**，但值变了就是。

#### 凭据是一次性的

确认后凭据立刻标记为 `CONSUMED`。否则用户确认一次，模型能拿同一个 token
反复执行。

> 实现踩坑：`confirm()` 最初也走了"必须已确认"的校验，导致**待确认凭据永远
> 无法被确认**（死锁）。修法是给内部校验加 `require_confirmed` 开关 ——
> 执行前校验要求已确认，确认动作本身不要求。

### 7.2 写操作工具

```
app/tools/WriteOperationTools.py
```

| 工具 | 动作 | 对象 |
|---|---|---|
| `order_cancel` | 取消订单 | 订单 |
| `order_request_refund` | 申请退款 | 订单 |
| `order_change_address` | 修改收货地址 | 订单 |
| `customer_update_contact` | 更新联系方式 | **当前用户** |

元数据全部标记：

```python
read_only=False
requires_confirmation=True
risk="high"
data_scope=DATA_SCOPE_OWN
required_permissions=["order.write"]
side_effects=["order.status=CANCELLED"]
```

#### 执行流程

```
模型调用写工具
   |
   +-- 没带 confirmation_token -> **不执行**
   |     申请凭据 -> 返回 token + 参数摘要 + 抛 confirm 事件
   |
   +-- 带了 token -> 校验凭据（用户/动作/对象/参数摘要/未过期/未用过）
         |
         +-- 通过 -> **先写审计** -> 执行 Port
         +-- 失败 -> 拒绝执行，原因回灌给模型
```

**"没带 token 就不执行"是整个机制的核心** —— 如果没确认时也能执行，
确认就只是"建议"而不是"闸门"，用户拒绝了照样能取消订单。

#### 归属校验与只读查询完全一致

写操作同样在 Port 层做归属校验，`customer_id` 不匹配一律按 **"不存在"** 处理。
写操作比只读更不能泄露存在性 —— "该订单不属于你"本身就告诉了攻击者
这个订单号是真实的。

#### 执行前再查一次当前状态

凭据申请后订单状态可能变了（申请时"待发货"，确认时已发货）。
`MockOrderAdapter.cancel_order` 在执行前重查 `can_cancel`，
已发货的订单取消不了。

### 7.3 审计：先写后执行

任务书 7.4：「写操作**先写审计再执行**，审计记录必须包含确认凭据的 ID」。

顺序很重要：**先写审计**意味着"我们打算做这件事"这件事本身被记录了。
先执行再写审计的话，执行过程中进程崩溃 —— 这件事就完全没记录。

审计负载：

```json
{
  "tool_name": "order_cancel",
  "action": "order_cancel",
  "target": "SO2026120510002",
  "confirmation_token": "xbZQGl9PQy109wyh...",
  "detail": {
    "confirmation_token": "xbZQGl9PQy109wyh...",
    "params": {"order_id": "SO2026120510002", "reason": ""},
    "params_summary": "取消订单 SO2026120510002",
    "phase": "before_execute"
  }
}
```

`phase: "before_execute"` 让事后能区分"打算做"和"做成了"两条记录。

审计写失败**不阻止执行**（与阶段 4 策略一致：审计是辅助手段，不是主链路
的一环）—— 但要记日志。

### 7.4 SSE `confirm` 事件 + 确认接口

#### 事件通道

工具拿不到外层生成器，所以用 **ContextVar 传回调**：

```
写工具 -> emit_context_event("confirm", payload)
       -> ContextVar 里的回调
       -> BaseAgent.pending_events
       -> 主循环 yield 出去
       -> SSE event: confirm
```

**Multi-Agent 模式的冒泡链路**：

```
写工具 -> 子 Agent.pending_events
       -> AgentAsTool._relay_child_events()
       -> 父层 ContextVar 回调
       -> Supervisor 的队列
       -> SSE
```

不转发的话，Multi 模式下用户永远收不到"请确认这次写操作"的提示 ——
子 Agent 自己截获了事件，但 SSE 是父级在输出。

#### 事件负载

```json
{
  "type": "confirm",
  "data": {
    "token": "xbZQGl9PQy109wyh...",
    "action": "order_cancel",
    "target": "SO2026120510002",
    "paramsSummary": "取消订单 SO2026120510002",
    "expiresInSeconds": 299,
    "toolName": "order_cancel"
  }
}
```

不给前端 `params_digest` —— 那是可被撞库的标识符，没有前端用途。

#### 确认接口

```
POST /api/ai/manus/confirm/{token}
{
  "userId": "C1001",
  "params": {"order_id": "SO2026120510002", "reason": ""}
}
```

响应：

```json
{
  "status": "EXECUTED",
  "action": "order_cancel",
  "target": "SO2026120510002",
  "confirmationToken": "...",
  "result": {"ok": true, "data": {"status": "CANCELLED"}}
}
```

**写操作被拒 -> 返回 400，不是 200。** 这是实现时发现的一个真实 bug：
写工具在凭据校验失败时返回 `ok=false`（而不是抛异常），接口如果只看
HTTP 状态就会把"被拒绝"报成"成功"。现在显式检查 `ok` 字段。

**接口直接调写工具，不走 AgentRunner** —— 用户确认的就是那些参数，
让模型再"翻译"一遍反而多一次出错机会。但**必须注入可信的
RequestContext**，写工具的归属校验完全依赖它。

### 7.5 CRMAgent + OrderFulfilmentAgent 补写工具

```
app/agents/crm/agent.yaml           新增
app/agents/order_fulfilment/agent.yaml   补写工具
```

| Agent | 负责 | 数据域 | 风险 |
|---|---|---|---|
| `CRMAgent` | 客户这个"人"的事：档案、会员、**联系方式**、服务历史 | own | medium |
| `OrderFulfilmentAgent` | 订单这个"单"的事：查询、**取消/退款/改地址**、物流 | own | medium |

为什么联系方式更新放 CRMAgent 而不放 OrderFulfilmentAgent？
因为它操作的对象是**客户档案**而不是订单 —— 归属校验与审计的语义也不同
（"改我的手机号" vs "改这单寄到哪"）。

**把写工具列进 `tools` 是安全的** —— 它们在没带确认凭据时不会执行。
风险等级从 `low` 提到 `medium`，因为含写操作。

路由验证：

```
route "帮我取消订单" -> OrderFulfilmentAgent
route "我想修改手机号" -> CRMAgent
```

### 7.6 Multi 模式的凭据传递

见 7.4 的"事件通道"。凭据本身不需要 Supervisor 显式传递 ——
它是 `ConfirmationService` 里的一个对象，工具执行时按 token 查，
天然与调用链解耦。

---

## 三、测试

```
tests/test_write_confirmation.py   39 条  凭据绑定 / 篡改失效 / 审计先写 / 事件
tests/test_confirm_api.py           8 条  确认接口
```

### 关键不变量（每条都有对应测试）

| 不变量 | 测试 |
|---|---|
| 没确认就不执行 | `test_cancel_without_token_does_not_execute` |
| 换用户被拒 | `test_consume_requires_matching_user` |
| 换动作被拒 | `test_consume_requires_matching_action` |
| 换对象被拒 | `test_consume_requires_matching_target` |
| **篡改参数 -> 原确认失效** | `test_tampered_params_invalidate_confirmation` |
| 凭据一次性 | `test_credential_is_single_use` |
| 过期被拒 | `test_expired_credential_is_rejected` |
| 未确认不能执行 | `test_unconfirmed_credential_cannot_be_consumed` |
| **审计含凭据 ID** | `test_audit_contains_confirmation_token` |
| **审计先于执行** | `test_audit_written_before_execution` |
| 审计失败不阻塞执行 | `test_audit_failure_does_not_block_execution` |
| 写操作同样做归属校验 | `test_cannot_cancel_other_users_order` |
| 已发货订单不能取消 | `test_cannot_cancel_shipped_order` |

### 实现过程中发现并修掉的三个真实 bug

1. **待确认凭据永远无法确认** —— `confirm()` 走了"必须已确认"的校验，死锁。
2. **接口把"被拒绝"报成 200** —— 写工具返回 `ok=false`，接口没检查。
3. **`_require_valid` 对 PENDING 凭据抛 `NOT_FOUND`** —— 错误码语义不对
   （凭据存在，只是没确认）。

### 代码走查后补修的四个缺口

主体实现完成后做了一次全链路走查（对照阶段 8/9/10 的依赖项），
发现四个**会让"写操作确认"在真实链路里失效**的缺口。四个都不是
"功能没做"，而是"做了但接不上"——单测全绿，但端到端跑不通。

#### 缺口 1：子 Agent 返回 WAITING 被当成 FAILED

`Supervisor._execute_step` 里是 `DONE if result.success else FAILED`。
子 Agent 因为等待用户确认而返回 `AgentStatus.WAITING` 时，`success`
是 False —— 于是步骤被标成 **FAILED**，引发两个错误：

1. `plan.any_failed()` 为真 -> 触发**计划修订**，重跑这个步骤。
   而写操作的凭据是**一次性**的，重跑必然因"凭据已被使用"被拒 ——
   用户确认了，结果系统告诉他"失败了"。
2. 最终整合把"等待确认"说成"该部分未能完成" —— 用户以为出错了。

修法：`WAITING` -> `PlanStepStatus.WAITING`（这个枚举阶段 5 就预留了，
注释里明确写了"阶段 7 的写操作确认会让计划停在半路"）。

同时修了整合层：`_concatenate` 与 `_synthesize_prompt` 都把 WAITING
渲染成"需要您确认"，而不是"未能完成"。

#### 缺口 2：检查点会绕过写操作

`Harness.execute_tool` 的检查点机制：命中同参数指纹就**直接复用结果**
不重复执行。对只读工具这是对的（省一次查询）。对写操作是错的：

- 续跑时模型会重新发起同一个写操作，带的是**新申请**的凭据，
  但参数相同 -> 指纹相同 -> 命中旧检查点 -> **新凭据被白白消耗**，
  写操作却没执行；
- 更糟的是复用等于**跳过凭据校验** —— 一个已消费（甚至已过期）
  的凭据会被当成"执行成功"。

修法：写操作（`requires_confirmation=True` 或 `read_only=False`）
**永远真跑**。凭据校验是它唯一的闸门，不能被优化掉。

#### 缺口 3：`confirm_action` 还是占位

阶段 6 留的 `ConfirmActionTool` 一直返回"当前版本尚未开放写操作确认"。
Supervisor 拿不到确认请求 —— 任务书 7.3 要求"Multi 模式下由 Supervisor
持有并传递凭据"，这条没兑现。

修法：接上真实的 `ConfirmationService`，申请凭据 + 抛 `confirm` 事件。

保持 Supervisor **不持有业务写工具**（否则它会绕过子 Agent 直接改数据，
Multi-Agent 就退化成 Single-Agent）。Supervisor 的 `confirm_action`
申请的是"动作 + 对象 + 摘要"级凭据（参数待业务 Agent 补全），
真正的执行仍由业务 Agent 用**自己算出的参数摘要**走主路径 ——
这样参数摘要始终由知道确切参数的一方算出。

#### 缺口 4：审计里的凭据 ID 没法查

`confirmation_token` 只存在于 `detail_json` 里。审计最常见的查询是
"某张凭据对应了哪些操作" —— 那是**按凭据聚合**，需要索引。
埋在 JSON 里只能全表扫。

修法：`business_audit_log` 加 `confirmation_token` 独立列（带索引）
+ 迁移脚本 `scripts/migration_s7_write_confirmation.sql`。

### 补修的测试

```
tests/test_stage7_gaps.py   16 条  WAITING 语义 / 检查点绕过 / confirm_action / 审计列
```

关键不变量：

| 不变量 | 测试 |
|---|---|
| WAITING 不被当成 FAILED | `test_waiting_result_maps_to_waiting_step_status` |
| WAITING 不触发计划修订 | `test_waiting_step_does_not_trigger_plan_revision` |
| 等待确认不说成"未能完成" | `test_concatenation_does_not_call_waiting_a_failure` |
| **写操作绕过检查点** | `test_write_tool_ignores_checkpoint` |
| 只读工具仍复用检查点 | `test_read_tool_still_reuses_checkpoint` |
| `confirm_action` 真的申请凭据 | `test_requests_real_credential` |
| `confirm_action` 抛 confirm 事件 | `test_emits_confirm_event` |
| Supervisor 持有待确认动作 | `test_supervisor_records_pending_confirmations` |
| 审计顶层带 `confirmation_token` | `test_audit_event_carries_confirmation_token` |

---

## 四、已知边界（留给后续阶段）

1. **`ConfirmationService` 是进程内的** —— 生产多副本部署时，
   A 副本申请的凭据在 B 副本上查不到。阶段 10 的
   「取消句柄、续跑状态、检查点增加 MySQL 实现」要一并处理。
2. **写操作没有真正的回滚** —— 确认后执行成功即不可撤销。
   阶段 9（取消/补偿）处理。
3. **Multi 模式未写回长期记忆** —— 阶段 9 统一。
4. **地址明文出现在工具入参里** —— 模型能看到用户新地址。
   这是必要的（模型要理解用户说什么），但要注意不要把它写进
   非脱敏的日志。已确保 Port 返回时掩码。
5. **`ConfirmActionTool`（Supervisor 的）已接入** —— 阶段 6 留下的
   「尚未开放」已替换为真实的 `ConfirmationService` 调用。
   注意它与业务写工具的**主路径**分工不同：Supervisor 申请的是
   「动作 + 对象 + 摘要」级凭据（参数未知），业务 Agent 走的是
   「动作 + 对象 + 精确参数摘要」级凭据。执行永远由业务 Agent 做 ——
   Supervisor 不持有业务写工具。
6. **`pending_confirmations` 只是镜像** —— Supervisor 上的这个列表用于
   观测与 Trace，凭据的权威存储是 `ConfirmationService`。
   两者分离是刻意的：Supervisor 进程重启时凭据不会跟着丢（凭据在
   `ConfirmationService` 里），但观测列表会丢。
7. **子 Agent 的 WAITING 会阻塞整条计划** —— 阶段 9 要求"并行子任务中
   有需要确认的，暂停整个计划等待确认"，当前实现是单步等待，
   并行场景下的整体暂停留给阶段 9。
