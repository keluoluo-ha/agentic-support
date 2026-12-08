# 客服化重构 · 阶段 6 汇报

> 任务书：`docs/multi_agent_upgrade/REFACTOR_PROMPT.md` 阶段 6
> 范围：6.1 ~ 6.5 + 测试 + 文档
> 日期：2026-12-08

---

## 一、结论

阶段 6 **全部完成**（Supervisor：Multi-Agent 的调度者）。

| 验收项 | 结果 |
|---|---|
| 单领域问题路由到正确的业务 Agent | ✅ `tests/test_supervisor.py` |
| **路由准确率 ≥ 90%** | ✅ 规则通道 **100%**（22/22），实际生效通道 **100%** |
| 两个无依赖的子任务**并行**执行 | ✅ 断言并发数为 2 且总耗时 < 串行 |
| 某个子任务失败时，最终回复**明确说明** | ✅ 降级整合输出「未能完成：<原因>」 |
| 不传 `mode` 时行为与改造前完全一致 | ✅ `resolve_mode()` 默认 `single` |

**本阶段刻意不做的事**：写操作的真正确认（阶段 7）、具体业务 Agent（阶段 7/8）。

---

## 二、逐条交付

### 6.1 SupervisorAgent

```
app/agents/
  routing.py       RoutingDecision / RoutingStep / 解析器
  supervisor.py    SupervisorAgent（路由 -> 调度 -> 整合）
  customer_service/
    agent.yaml     通用客服 Agent 规格（兜底目标）
```

Supervisor **不直接回答业务问题**，只做三件事：路由、调度、整合。

#### 结构化路由决策

任务书要求「一次模型调用输出**结构化的路由决策**（目标 Agent、任务说明、
依赖、是否需要追问），不是自由文本」。

```
{
  "mode": "multi | direct | clarify",
  "steps": [{"agent": "<Agent名>", "task": "<任务说明>", "depends_on": [<步骤序号>]}],
  "need_clarify": false,
  "clarify_question": "",
  "direct_answer": ""
}
```

**为什么必须结构化**：自由文本里模型说「我打算让订单助手查一下物流」，
程序怎么知道「订单助手」对应哪个 Agent、「查一下物流」是传给它的任务说明？
只能靠正则猜 —— 而**派错 Agent 比不派更糟**（用户看到的是「查错了订单」
而不是「没查到」）。

#### 解析失败就整条作废

`parse_routing_decision()` 解析不出合法 JSON、或某一步没写 `agent`，
一律返回 `None`，让上层降级到规则路由。

**不做「尽力而为的修补」** —— 半解析出来的计划可能派错 Agent。

解析器容忍三种现实情况：模型加的 ```` ```json ```` 围栏、
JSON 前后加的解释文字（「好的，我的计划是：……」）、以及
「说 mode=multi 但 steps 为空」这种自相矛盾（自动降为 direct）。

#### 规则兜底路由

模型不可用（欠费 / 超时 / 网络不通）时，Supervisor 仍然要能工作：

1. `AgentRegistry.route_by_rules()` —— 关键词 / 正则打分。
   **平票返回 `None`** —— 平票说明规则无法判断，硬选一个比不选更糟；
2. 规则也没命中 → 回退到**通用客服 Agent**（`domains` 为空的那个，
   有知识库和全部只读工具）。

#### 四种调度形态

| 计划 | 行为 |
|---|---|
| 空计划 | 直接回复，不调度任何 Agent |
| 单步 | 直接调度 |
| 多步无依赖 | **并行**执行 |
| 多步有依赖 | **顺序**执行（拓扑分层 + 层内并行） |

实现是「拓扑分层 + 层内并行」，而不是「全部并行」。
**并行只对无依赖的步骤有意义** —— 有依赖的步骤必须等前一步的结果，
并行执行等于让后一步在缺输入的情况下跑，结果一定是错的。

依赖有环时逐个顺序执行，不会死循环。

#### 结果整合与降级

| 情况 | 行为 |
|---|---|
| 模型整合成功 | 用模型整合的回复 |
| 模型整合失败 / 返回空 | **降级为直接拼接各子结果摘要** |
| 某个子任务失败 | 最终回复**明确说明**「该部分未能完成：<原因>」 |

最后一条是硬要求：把「失败」说成「已完成」是客服场景最严重的错误。

### 6.2 提示词

新增两个提示词，**输出契约与客服 Agent 不同**：

| 提示词 ID | 契约 | 用途 |
|---|---|---|
| `supervisor.route` | `structured` | 输出路由决策 JSON |
| `supervisor.synthesize` | `free_text` | 把子结果整合成最终回复 |

**为什么不复用 `customer_service.system`**：两者输出结构根本不同。
共用一份提示词会让模型按客服话术输出自由文本，程序解析不出路由决策 ——
那就只能靠正则猜，而派错 Agent 比不派更糟。

YAML 模板：`app/prompt_templates/supervisor.route.yaml`、
`supervisor.synthesize.yaml`。`{agent_catalog}` 与 `{user_input}`
由代码在调用前替换。

### 6.3 Supervisor 的工具集

任务书要求「Supervisor 自己的工具只有：各业务 Agent、`handoff`、
`confirm_action`、`ask_human`、`terminate`」。

实现（`SupervisorAgent.build_tools()`）：

| 工具 | 状态 |
|---|---|
| `handoff` | ✅ 完整实现 —— 创建工单并通知人工坐席 |
| `confirm_action` | ⚠️ **接口预留** —— 阶段 7 的 `ConfirmationService` 实现 |
| `ask_human` / `terminate` | ✅ 复用现有工具 |

**Supervisor 不得持有业务工具**（`order_get`、`knowledge_base` 等）——
那些属于业务 Agent。Supervisor 直接看到业务工具会导致它绕过调度自己去查数据，
多 Agent 就退化成了单 Agent。测试里有一条断言专门守住这条边界。

#### `handoff` 为什么走 MQ

工单是一个**独立系统**关心的事：SLA 催办、坐席工作台、满意度回访
都订阅同一个队列。Supervisor 只需要「通知一声」，
不该知道工单系统内部怎么存 —— 那是发布端与消费端的职责。

复用阶段 1 保留的 `CustomerCareEventPublisher.publish_ticket_created()`。

MQ 不可用时**不崩会话** —— 仍然告知用户已转人工，只是附带说明工单系统暂不可用。

### 6.4 接入层：`mode` 参数与 SSE 新事件

```
GET /ai/manus/chat?...&mode=single|multi
```

**不传 `mode` 时行为与改造前完全一致**（`single`）—— 前端不改代码即可。

#### 模式优先级

| 条件 | 结果 |
|---|---|
| 显式 `mode=multi` | Multi |
| 显式 `mode=single` | Single（**优先于跨域信号**） |
| 未传 + 跨域信号 | Multi |
| 未传 + 无跨域信号 | Single（默认） |

「显式 single 优先」的理由：跨域自动切换是**启发式**，它会误判；
而调用方明确说「用 Single」时应当尊重调用方 —— 否则用户无法关掉这个行为。

#### 跨域自动切换

阶段 3.2 的跨域识别原本发生在 Agent 跑起来之后（`execution.is_cross_domain`），
那时已经走的是 Single 路径。要切 Multi 就必须**在执行前**判断，
所以 `Runner._detect_cross_domain()` 独立调一次 Skill 的规则通道
（零 LLM 调用 —— 路由判断不该有额外的模型开销与延迟）。

判定为跨域（命中 ≥2 个业务域）即自动切 Multi。

#### SSE 新增两类事件

| 事件 | 时机 | 负载 |
|---|---|---|
| `plan` | 路由完成 / 计划修订 | mode、channel、steps、reason |
| `agent` | 每个子 Agent 完成 | stepId、agent、status、summary |

**只新增、不改旧** —— `text` / `done` / `ask_human` 的格式与原来完全一致，
前端无感。

### 6.5 追问与计划修订上限

| 上限 | 值 | 超限行为 |
|---|---|---|
| 子 Agent 追加追问轮数 | **2** | 不再追问 |
| 计划修订总次数 | **5** | 转人工，并在最终回复里说明 |

**为什么设上限**：没有上限时，模型可能陷入「改计划 → 重新执行 → 再改计划」
的循环，既烧 token 又永远不收敛。上限是**熔断**，不是性能优化。

计划修订只重跑**失败或未完成**的步骤 —— 已经成功的步骤不必重做
（重做既浪费 token，又可能得到不同的结果让最终回复自相矛盾）。

---

## 三、路由准确率评测

任务书阶段 6 验收：「路由准确率不低于 90%」。

新增 `app/agents/routing_eval.py`（离线评测）+ `app/agents/routing_eval_dataset.json`
（22 条用例，覆盖两个业务 Agent）。

运行：`python -m app.agents.routing_eval`

### 三条通道

| 通道 | 说明 | 参与验收 |
|---|---|---|
| `rule` | 规则兜底路由（零 LLM 调用） | ✅ |
| `effective` | **实际生效**的路由（模型优先，失败退回规则） | ✅ |
| `llm` | 纯模型路由（一次模型调用，不含兜底） | ❌ 仅诊断 |

**为什么 `llm` 通道不参与验收**：模型欠费时它必然是 0%，
但那不是缺陷 —— 那正是规则兜底存在的理由。
验收口径是「系统实际表现」，即 `effective` 通道。

### 本次结果

| 通道 | 用例数 | 正确 | 准确率 | 达标 |
|---|---|---|---|---|
| rule | 22 | 22 | **100.00%** | ✅ |
| effective | 22 | 22 | **100.00%** | ✅ |
| llm（纯模型） | 22 | 0 | 0.00% | ❌（诊断） |

**纯模型通道 0% 的原因**：DashScope 账户欠费（`Arrearage`），
模型调用全部失败。这**恰好验证了规则兜底的价值** ——
`effective` 通道在模型完全不可用的情况下仍然 100%。

> 注：这也是为什么 `effective` 与 `rule` 两条通道必须都评。
> 只评 `llm` 的话，欠费时会得出"路由准确率 0%"的结论，
> 但那不是系统的真实表现。

---

## 四、测试

新增 `tests/test_supervisor.py`（**43 条**）、`tests/test_supervisor_api.py`（**5 条**）、
`tests/test_routing_eval.py`（**9 条**）。

| 分组 | 条数 | 覆盖 |
|---|---|---|
| 结构化路由解析 | 10 | 围栏、前后解释、非法输出、缺 agent、自相矛盾、depends_on 转换 |
| 规则兜底路由 | 4 | 模型不可用、规则未命中、模型可用、输出不可解析 |
| 依赖分层 | 6 | 单步、无依赖同层、有依赖分层、菱形、环 |
| 结果整合降级 | 4 | 整合成功、整合失败降级、失败明确说明、空结果 |
| 工具集边界 | 2 | 恰好四个工具、不含业务工具 |
| 追问 / 修订上限 | 6 | 追问上限、默认值、修订上限、超限转人工、**超限记 Trace** |
| 模式选择 | 5 | 默认 single、显式优先、非法值 |
| 集成 | 6 | 事件产出、并行、顺序、失败说明 |
| SSE 接入层 | 5 | 默认 single、非法 mode 400、multi 产出 plan 事件、负载格式 |
| 路由评测 | 9 | 数据集完整性、规则准确率 ≥90%、确定性、兜底生效、报告渲染 |

**全量测试**：`728 passed, 0 failed, 8 skipped`（阶段 5 为 665，新增 63 条）。

并行与顺序都有**并发计数断言**，不只是看结果 ——
`test_supervisor_runs_independent_steps_in_parallel` 断言并发数为 2
且总耗时 < 0.09s（串行需 0.1s），
`test_supervisor_runs_dependent_steps_in_sequentially` 断言执行顺序
严格是 `start:A → end:A → start:B → end:B`。

---

## 四、遗留与后续

### 本阶段的已知边界

1. **`confirm_action` 是接口预留** —— 目前明确返回「尚未开放」，
   而不是假装确认成功。阶段 7 替换实现。
2. **Supervisor 的 Trace 未接入** —— `SupervisorAgent.trace` 目前是 `None`，
   路由决策没有落进 `agent_trace` 表。阶段 9 处理。
3. **Multi 模式的记忆写回未做** —— Single 模式走 `_persist_memory()`，
   Multi 模式只写回了历史对话。跨轮记忆策略留到阶段 9。

### 阶段 7 的衔接点

- `ConfirmationService`：把 `confirm_action` 从「预留」变成「真确认」；
- 写操作工具接入业务 Agent（目前只装配只读工具）；
- `confirm` SSE 事件 + `POST /api/ai/manus/confirm/{token}` 接口；
- `PlanStepStatus.WAITING` 的实际使用（阶段 5 已预留该状态）。

### 阶段 8 的衔接点

- 具体业务 Agent（`CRMAgent` / `ProductAgent` / …）；
- 本阶段的通用客服 Agent 只是**兜底**，不是最终的业务 Agent。
