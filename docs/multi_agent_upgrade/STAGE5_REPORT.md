# 客服化重构 · 阶段 5 汇报

> 任务书：`docs/multi_agent_upgrade/REFACTOR_PROMPT.md` 阶段 5
> 范围：5.1 ~ 5.5 + 测试 + 文档
> 日期：2026-12-08

---

## 一、结论

阶段 5 **全部完成**（Multi-Agent **基础设施**，不含 Supervisor）。

| 验收项 | 结果 |
|---|---|
| FakeLLM 驱动的业务 Agent 能通过 `AgentAsTool` 返回合法的 `AgentResult` | ✅ `tests/test_multi_agent.py` |
| 子轨迹的 `parent_task_id` 正确 | ✅ 子 `Trace.parent_task_id` 指向父 `task_id` |
| 轨迹查询接口能按根任务聚合 | ✅ `AgentTraceStore.list_by_root()` / `AgentTaskStore.list_by_root()` |
| Single 路径的测试不受影响 | ✅ Single Agent 的 `parent_task_id` 恒为 `None` |

**本阶段刻意不做的事**：Supervisor（阶段 6）、具体业务 Agent（阶段 7/8）。
阶段 5 只交付"底座"—— 没有 Supervisor，这些组件不会被误用。

---

## 二、逐条交付

### 5.1 `AgentRegistry` + `AgentSpec`

参照 `app/skills/registry.py` 与 `metadata.py` 的写法，把"一个业务 Agent 是什么"
抽成**声明式规格**：

```
app/agents/
  spec.py                  AgentSpec / AgentRegistry / YAML 解析
  result.py                AgentResult / PlanStep / PlanState
  builder.py               按 Spec 装配出可运行的 Agent
  agent_as_tool.py         AgentAsTool
  order_fulfilment/
    agent.yaml             示例业务 Agent 规格
```

`AgentSpec` 字段（对应任务书要求的元数据）：

| 字段 | 含义 |
|---|---|
| `name` / `description` | 唯一名 + 一句话说明（给 Supervisor 路由用） |
| `tools` | 可用工具名元组 |
| `prompt_ids` | 提示词 ID（system / next_step / rereading） |
| `model` | 模型名（`None` = 全局默认） |
| `limits` | 执行限制（键名与 `HarnessLimits` 字段同名） |
| `data_scope` | 数据域（none / public / own / internal） |
| `risk` | 风险等级（low / medium / high） |
| `domains` / `keywords` / `intents` | 业务域标签 + 规则路由关键词/正则 |
| `max_turns` | 最多追加追问轮数（阶段 6 用） |

**为什么用 YAML 而不是代码里硬编码**：阶段 6 的 Supervisor 要按问题类型动态选
业务 Agent，阶段 7/8 要加 `CRMAgent` / `ProductAgent`。
如果元数据写在各 Agent 的 `__init__` 里，Supervisor 就得 `isinstance` 一堆判断
才能知道"该派给谁"——那正是要避免的。改配置不用改代码。

#### 元数据缺失即不可用

`AgentSpec.validate()` 对非法 `risk` / `data_scope` / 空 `name` 直接抛
`AgentSpecError`，**不做"半配置降级"**。

理由：半配置的 Agent 会在**运行时**才炸（找不到工具、提示词缺失），
那时已经产生副作用了。宁可启动时就报错。

单个 Agent 配置非法不会拖垮整个注册表 —— 扫描时跳过并记入 `load_errors`，
其余 Agent 照常可用。

#### YAML 解析器：为什么单独写一个

`app/skills/metadata.py` 的 `parse_simple_yaml` **不支持嵌套 dict**，
而 `agent.yaml` 需要 `limits:` / `prompt_ids:` 这类嵌套映射。

**没有去改共享的解析器** —— 那是 Skill 的解析器，`skill.yaml` 全是平铺结构，
改它会波及已上线的 Skill 行为。在 `app/agents/spec.py` 里写了
`parse_agent_yaml`，支持一层嵌套 + 行尾注释，行为与 Skill 解析器对齐。

### 5.2 `AgentResult` / `PlanStep` / `PlanState`

三个概念处在**三个不同层级**，混在一起会导致"计划状态"与"单步结果"互相污染：

| 结构 | 回答的问题 | 生命周期 |
|---|---|---|
| `AgentResult` | 一个子 Agent 执行完得到了什么 | 一次子调用 |
| `PlanStep` | 计划里的一步（谁做、做什么、依赖谁） | 一个计划版本 |
| `PlanState` | 整个计划现在到哪了 | 一个根任务的执行期 |

`PlanStepStatus` 严格区分了 7 个状态：

| 状态 | 含义 | 能否继续 |
|---|---|---|
| `PENDING` | 还没开始 | 是 |
| `RUNNING` | 正在执行 | 是 |
| `DONE` | 成功完成 | 是 |
| `FAILED` | 执行失败 | 依赖它的步骤标记 `SKIPPED` |
| `SKIPPED` | 因依赖失败而跳过 | 否 |
| `WAITING` | 等待用户确认 / 等待人工 | 否（续跑时从此处恢复） |
| `CANCELLED` | 被取消 | 否 |

**`WAITING` 必须单独存在** —— 阶段 7 的写操作确认会让计划停在半路，
如果只有 `RUNNING` 一个中间态，就无法表达"停在这里等用户点确认"。

`PlanState` 提供 `ready_steps()`（依赖全部 DONE 才能执行）、
`has_blocked_steps()`（依赖失败导致阻塞）、`waiting_steps()`（续跑恢复点）。

### 5.3 `AgentAsTool`

业务 Agent 不直接互相调用，而是被包装成**工具**，交给父 Agent 用 function calling 调起来。

**收益**：

1. 父 Agent 只需学一个调用约定（`delegate_to_<agent>(task=...)`），
   而不是为每个业务 Agent 学一套交互协议；
2. 子 Agent 的执行天然受父级控制；
3. 子 Agent 的轨迹独立成条，通过 `root_task_id` / `parent_task_id` 挂回父级。

执行流程：

```
父 Agent 调用 delegate_to_order_fulfilment_agent(task="查一下我的订单状态")
  │
  ├─ 1. 建子 Agent 实例（按 AgentSpec 装配）
  ├─ 2. 建**子 Harness**（超时 = min(子配置超时, 父级剩余时间)）
  ├─ 3. 在 ContextVar 里写入子 task_id（root_task_id / user_id 继承）
  ├─ 4. 跑子 Agent
  ├─ 5. 把 AgentResult 摘要写回**父 Trace**
  └─ 6. 返回 AgentResult 的文本形式给父模型
```

#### 子 Harness 超时不得超过父级剩余时间

任务书的硬要求。实现：

```
child_timeout = min(spec.total_timeout, tool_timeout, parent_remaining)
parent_remaining = parent.total_timeout - 已耗时
```

**为什么这么约束**：如果子 Agent 的超时比父级剩余时间长，
父级已经超时的任务还会继续等子 Agent 跑完 —— 总耗时失控，
父级的超时形同虚设。

父级没设 `total_timeout` 时不约束子级。

#### 失败不外溢

子 Agent 内部炸了（装配失败 / 运行异常）→ 返回 `AgentResult(status=FAILED)`，
**不把异常抛给父级**。父级拿到的是"子 Agent 失败了，原因是什么"，
可以据此决定重试、降级还是转人工。

`AgentStatus` 里 `PARTIAL` 单独存在：子 Agent 整体成功但有工具调用失败时，
父级需要知道"部分信息不可靠"。

#### Pydantic 约束

`BaseTool` 继承自 LangChain 的 `BaseTool`（Pydantic 模型），
**不能随意设置未声明的属性**（`extra='ignore'` 会静默丢弃）。
所以 `spec` / `parent_agent` / `role` 等都声明为**模型字段**。

### 5.4 状态与 Trace 扩展

`AgentExecutionState` / `AgentTrace` / `agent_task` / `agent_trace`
全部增加 `root_task_id` 与 `parent_task_id`。

| 字段 | 语义 |
|---|---|
| `root_task_id` | 根任务 ID。Single 模式 == `task_id`；Multi 模式由 Supervisor 向下传递，**所有层级共享同一个值** |
| `parent_task_id` | 父级任务 ID。根任务为 `None`。用于还原调用树 |

**`root_task_id` 自动兜底**：`AgentExecutionState.model_post_init` 里，
未显式传入时自动取 `task_id`。否则调用方每处都要记得传，
漏一处该记录在按根任务聚合时就"消失"了（`root_task_id` 为 NULL 查不到）。

#### Trace 新增计划记录步骤类型

```python
StepKind.PLAN_UPDATED      # 计划创建/修订
StepKind.PLAN_STEP        # 单个计划步骤的执行
StepKind.AGENT_DISPATCH   # 派发给子 Agent
StepKind.AGENT_RESULT     # 子 Agent 返回结果
```

配套 `TraceStep` 增加 `plan_step_id` / `plan_step_type` / `plan_version`
三个字段 —— 用这三个字段承载"步骤类型"与"计划版本"，
避免为每种计划语义各开一个 TraceStep 字段。

### 5.5 ContextVar 继承 + 业务事件类型

子 Agent **自动继承** `root_task_id` 与 `user_id`（通过阶段 2 已有的
`execution_context` ContextVar），不需要层层手工传参。

子 Harness 结束前把 `AgentResult` 摘要写回**父 Trace**
（`StepKind.AGENT_RESULT`），父级轨迹因此能看到"派了谁、结果如何"。

#### 业务事件类型

```python
BusinessEventKind.PLAN_UPDATED
BusinessEventKind.CONFIRMATION_GRANTED
BusinessEventKind.TICKET_CREATED
BusinessEventKind.HANDOFF
```

**与 `business_audit_log` 分开存储**：那里是**对外可审计的业务日志**，
这里是 **Agent 的运行轨迹**。两者的写入时机、内容粒度、保留期都不同 ——
业务事件将来要暴露给业务系统（工单系统、坐席工作台），
它们的语义要稳定，不能随着执行细节的调整而变。

业务事件统一走 `TraceStep.extra` 传业务字段，写 Trace 前做脱敏
（`api_key` 等敏感键名会被替换成 `[REDACTED]`）。

---

## 三、数据库变更

新增列（迁移脚本 `scripts/migration_s5_multi_agent.sql`）：

| 表 | 新增列 |
|---|---|
| `agent_task` | `root_task_id`, `parent_task_id` |
| `agent_trace` | `root_task_id`, `parent_task_id` |

索引：`idx_agent_task_root` / `idx_agent_trace_root` —— 按根任务聚合是
Multi-Agent 的核心查询路径。

迁移脚本**幂等**（用 `information_schema` 判断列/索引是否存在），
并**回填历史数据**（`root_task_id = task_id`）—— 否则历史记录在按根任务
聚合时会"消失"。

新增聚合查询：

- `AgentTraceStore.list_by_root(root_task_id)` —— 返回各层轨迹的结构化摘要
  （不含完整 steps JSON —— 完整轨迹太大，聚合接口不该全塞进内存）；
- `AgentTaskStore.list_by_root(root_task_id)` —— 返回各层任务状态。

两者都按 `id` 升序 —— 父级先创建、子级后创建，升序即**调用顺序**。

---

## 四、新增文件

```
app/agents/__init__.py
app/agents/spec.py
app/agents/result.py
app/agents/builder.py
app/agents/agent_as_tool.py
app/agents/order_fulfilment/agent.yaml
scripts/migration_s5_multi_agent.sql
tests/test_multi_agent.py
docs/multi_agent_upgrade/STAGE5_REPORT.md
```

修改文件：

```
app/agent/state.py         root_task_id / parent_task_id
app/agent/trace.py         计划步骤类型 + 业务事件类型 + 层级字段
app/agent/task_store.py    层级字段 + list_by_root
app/agent/trace_store.py   层级字段 + list_by_root
```

---

## 五、为下一阶段留下的接口

阶段 6 的 `SupervisorAgent` 需要的三样东西，本阶段都已就位：

1. **按业务域选 Agent** —— `AgentRegistry.by_domain()` /
   `AgentRegistry.route_by_rules()`（规则兜底路由，平票时返回 `None`
   让上层走模型路由 —— 硬选一个比不选更糟）；
2. **把业务 Agent 变成父级的工具** —— `build_agent_tools(specs, parent_agent=...)`；
3. **计划的数据结构** —— `PlanState` / `PlanStep` / `PlanStepStatus`。

阶段 7/8 新增业务 Agent 时**只需加一个 YAML**，不改 Supervisor、不改工厂。

---

## 六、已知边界

- **`AgentAsTool` 目前只支持一层委托**（父 → 子）。多层（子再派子）
  的 `parent_task_id` 链路是通的（每层都指向直接父级），
  但没有专门测试覆盖 —— 阶段 6 的 Supervisor 用不到多层。
- **`AgentSpec.max_turns` / `domains` 目前只是元数据**，
  阶段 6 的 Supervisor 会用 `domains` 做路由、`max_turns` 控制追问轮数。
- **业务 Agent 目前复用通用的 `CustomerServiceAgent` 装配**。
  阶段 7/8 若需要专用 Agent 类，给 `AgentSpec` 加 `class_path` 字段做可选覆盖即可。
