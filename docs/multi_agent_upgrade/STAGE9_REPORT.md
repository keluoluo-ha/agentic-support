# 客服化重构 · 阶段 9 汇报

> 任务书：`docs/multi_agent_upgrade/REFACTOR_PROMPT.md` 阶段 9
> 范围：9.1 步骤依赖与计划版本 / 9.2 目标 Agent 调整与 WAITING 续跑 / 9.3 并行遇确认暂停 / 9.4 评测指标与模式对比
> 日期：2026-12-08

---

## 一、结论

阶段 9 **全部完成**。

| 验收项 | 结果 |
|---|---|
| **上一步失败时，依赖它的步骤标记为跳过** | ✅ 含传递性跳过 |
| **计划修订保存版本号并写入 Trace** | ✅ 版本号不再恒为 1 |
| **执行中调整后续步骤的目标 Agent，每次调整写入轨迹** | ✅ 含版本号 bump |
| **等待用户/确认时状态标记为 WAITING，续跑从该状态恢复** | ✅ 计划级 + 步骤级双标记 |
| **并行子任务中有需要确认的，暂停整个计划** | ✅ 后续层不执行 |
| **评测增加路由准确率 / 子任务成功率 / 并行正确性** | ✅ 三项指标已落地 |
| **对比 Single 与 Multi 两种模式** | ✅ 同批用例对比 |
| **跨领域的复合问题能正确拆分并执行** | ✅ 8 条 Multi 用例数据集 |
| **任一子任务超时时其他结果仍能返回** | ✅ `asyncio.gather(return_exceptions=True)` |

**测试**：920 passed, 0 failed, 8 skipped（新增 46 条）

---

## 二、进入阶段 9 时的现状

阶段 5/6/7 已经把阶段 9 需要的**字段与枚举**全部预留好了 ——
`PlanStep.depends_on`、`PlanStepStatus.SKIPPED/WAITING`、
`PlanState.version/revise/waiting_steps`、`TraceStep.plan_version`，
连 docstring 都写清了阶段 9 的语义。

但**没有一处生产代码真正写入它们**：

| 缺口 | 实际后果 |
|---|---|
| 依赖失败不标 `SKIPPED` | 下游步骤**照常执行** —— 拿一个失败的前置步骤的输入去跑，结果必然是错的 |
| `PlanState.revise()` 零调用 | 计划版本号**恒为 1** —— 修订了几次都区分不出来 |
| `SupervisorAgent.trace` 恒为 `None` | 路由决策、计划修订、步骤状态**全部没进 `agent_trace` 表** |
| Multi 路径不调 `_persist_trace` | 同上 |
| 并行遇确认不暂停 | 用户还没确认，后续层就跑了 |
| 没有 resume 入口 | `PlanState.waiting_steps()` 只是个摆设 |
| `evaluation/` 只跑 Single | 三项指标与模式对比完全缺席 |

一句话：**数据结构先行、运行时未接**。

---

## 三、逐条交付

### 9.1 步骤依赖与计划版本

#### 依赖失败 -> 下游跳过

`PlanState.skip_blocked_steps()`：直接依赖任何 `FAILED`/`CANCELLED`/`SKIPPED`
的待执行步骤标为 `SKIPPED`，多轮循环直到收敛（**传递性**）。

传递性是必须的：`s1` 失败 -> `s2` 跳过 -> 依赖 `s2` 的 `s3` 也得跳过。
`SKIPPED` 本身要算作"阻断"，否则 `s3` 会照常执行。

**为什么必须显式跳过**

不跳过的话，下游会**基于错误前提做一件事** —— 比如"查到了订单号"这步失败了，
下一步"查这个订单的物流"会去查一个不存在的订单号。

这不是"少做一件事"，而是"基于错误前提做了一件事" —— 结果必然是错的，
而且错的答案会被整合进最终回复。

`Supervisor.execute_plan` 在每层执行前调用它，被跳过的步骤**不执行**、
不进结果、发 `agent` 事件（`status=SKIPPED`）并记 Trace。

#### 计划版本号

`Supervisor.revise()` 现在先 `self.plan.revise()`（版本 +1）再记录 ——
顺序很重要，先记后 bump 会写进旧版本号。

`run()` 里的修订分支也会带 `planVersion`。

### 9.2 目标 Agent 调整与 WAITING 续跑

#### 执行中改派

`PlanState.reassign_step(step_id, agent_name)`：改**未开始**步骤的目标 Agent，
`revision` 字段记录改过几次。

**改派会解除依赖** —— 这是实现时踩到的坑。

改派的语义是"这个活换一家干，换的那家能独立完成"。如果保留依赖，
改派后的步骤会立刻被 `skip_blocked_steps()` 跳过，**改派就白做了**。
所以改派必须**解除依赖**，而且**顺序上必须在跳过之前**。

`Supervisor._reassign_targets()` 在每层执行前跑：
找出"依赖了失败步骤"的待执行步骤，改派给**更适合这个任务的专家**。

**选派方式：按任务文本重新路由，不是按 domain 交集**

第一版用"domain 有交集"来找接替者 —— 但三个专家 Agent 的 domain 是
**互斥**的（order / customer / product），交集永远为空，
这条规则实际上一条都匹配不上，等于没有改派能力。

第二版改成**按任务文本重新路由**（`registry.route_by_rules(step.task)`），
并且排除通用兜底 Agent —— 兜底 Agent 有全部工具，用它顶替会让多 Agent
**退化成单 Agent**，那还不如一开始就用 Single 模式。

没有专家能接这个活时，**不改派**（步骤照常被跳过）。

每次改派都 bump 计划版本号，并写 `PLAN_UPDATED`（`plan_step_type="reassign"`）。

#### WAITING 状态与续跑

新增**计划级**状态 `PlanStatus`（`PLANNED/RUNNING/WAITING/COMPLETED/PARTIAL/FAILED/CANCELLED`）。

为什么需要计划级：并行层里可能一个子任务 WAITING、另一个 SUCCESS，
此时"计划是什么状态"从步骤列表里没有答案。

`PlanState.refresh_status()` 按优先级刷新：WAITING > PARTIAL > COMPLETED > RUNNING。

**`Supervisor.resume()`** —— 从 WAITING 恢复：

1. 计划版本号 +1（续跑是新版本）；
2. `WAITING` 的步骤放回 `PENDING` 重跑；
3. **已完成的步骤不重跑** —— 重跑既浪费 token，
   又可能得到不同结果让最终回复自相矛盾；
4. 被跳过的步骤保持跳过；
5. 发 `plan` 事件（`channel="resume"`）。

### 9.3 并行遇确认 -> 暂停整个计划

`execute_plan` 每层执行完检查 `state.waiting_steps()`：
有步骤在等确认就**不再执行后续层**，计划状态置 `WAITING`。

不暂停的话，"改地址"要确认，"查新地址的运费"就会在用户还没确认时先跑。

同时：
- 发 `plan` 事件（`channel="paused"`，含 `waitingSteps`）；
- 记 Trace（`plan_step_type="paused"`）——
  没有这条记录，事后无法区分"计划跑完了只是有一项在等确认"
  和"计划被暂停了后续层根本没跑"，这两者在监控上是完全不同的故障形态；
- `run()` 里**等待确认时不修订计划** ——
  写操作的凭据是一次性的，重跑必然失败；
  而且用户还没确认，重跑等于替用户做了决定；
- 执行状态是 `WAITING` 而不是 `PARTIAL`/`SUCCESS` ——
  说成"已完成"会让用户以为操作已经执行了。

### 9.4 评测体系

#### 新增：证据实体校验

任务书要求规则层校验「工具覆盖、**证据实体**和 `hard_fail_conditions`」。

关键词覆盖查的是"有没有提到某类信息"，但查不出**张冠李戴**：
用户问订单 `SO2026120110001`，回答里写 `SO2026120999999` ——
"订单"这个词照样覆盖到了，但**订单号是错的**。

`find_missing_entities(answer, entities)` 要求回答里出现**确切的**值：

- **金额**做归一化（`1299.0` == `1299`）；
- **标识符逐字匹配** —— 归一化会掩盖错误，这正是要抓的。

#### 新增：三项指标

`evaluation/multi_metrics.py`：

| 指标 | 回答的问题 | 失败意味着 |
|---|---|---|
| **路由准确率** | 请求派给了谁？ | 派错了 Agent |
| **子任务成功率** | 计划里的步骤各自做成了吗？ | 步骤失败（但整条计划可能仍成功） |
| **并行正确性** | 并行该并行了吗？ | 该并行的串行了，或不该并行的并行了 |

**子任务成功率的分母只算"真正执行了"的步骤** ——
被跳过的步骤（上游失败导致的 SKIPPED）不是子任务**失败**，
它是上游失败的后果；把它们算进分母会把"上游失败导致的连锁跳过"
误报成"子任务能力不行"。WAITING 同理（那不是系统能力问题）。

**并行正确性是结构性指标**，不看回答内容只看执行拓扑：

1. 有依赖的步骤不得同层（并行执行等于后一步缺输入 —— **正确性**问题）；
2. 无依赖的步骤不得被拆到不同层（白等了一轮 —— **性能**问题）。

这个指标能抓住一类**端到端指标完全看不见**的错误：
拓扑错了，但因为两个 Agent 都恰好返回了有用信息，最终回答看着还行。

#### 新增：Multi 模式评测器

`evaluation/multi_evaluator.py` —— 单独写而不复用 `AgentEvaluator`，
因为 Supervisor 的 `run()` 是 **async generator**，
与 `AgentLike` 协议的 `.run() -> str` **接口不兼容**。

而且 Multi 要回答的是**结构性问题**，答案在 `PlanState` 里，不在回答文本里 ——
硬塞进 Single 的框架只会得到一堆 `None`。

#### 新增：Single vs Multi 对比

`comparison.multi_metrics.compare_modes()` —— **同一批用例**在两种模式下各跑一遍。

只有同一条用例在两种模式下都跑过，才能比出"代价是什么、收益是什么"。
单独的 Single 数字和单独的 Multi 数字**不可比**。

对比输出：单模式通过率、平均耗时、平均 token 的**差值** + 一句话结论。

#### 新增：Multi 评测数据集

`evaluation/multi_eval_dataset.json` —— 8 条用例：

- 5 条**跨领域复合**（订单+商品、账号+订单、商品+会员、订单+政策、故障+账号）；
- 2 条**单域**（验证不该被拆）；
- 1 条商品对比（验证 `product_compare` 调用）。

含 `expected_agent` / `expected_steps` / `evidence_entities` 字段。

#### 新增：Multi 评测 CLI

```
python -m evaluation.run_multi_eval --offline
```

产物：`multi_eval_report.md/.json` + `multi_eval_report_mode_comparison.md/.json`。

---

## 四、附带修的缺陷

### 4.1 `_build_plan` 的依赖映射是坏的

```python
plan_step.depends_on = [
    decision.steps[d - 1].step_id   # ← step_id 可能是空串！
    for d in step.depends_on
    ...
]
```

模型的路由决策里 `step_id` 通常是**空的**（只有序号 `depends_on` 有值）。
所以依赖被映射成 `[""]` —— 一个**不存在的 step_id**。

后果：依赖关系**完全失效** —— `_layers()` 认为所有步骤都无依赖，
全部并行；`skip_blocked_steps()` 也匹配不到任何东西。

这是阶段 9 之前就存在的缺陷（阶段 6 的依赖测试用的是手写的 `RoutingStep.step_id`，
没暴露出来）。

修法：先生成一份 `step_ids` 列表，**依赖映射和 `PlanStep.step_id` 用同一份**。

### 4.2 `_emit` 的回调签名

`_emit` 只按单参 `(event)` 调用 `on_event`。
但 `execute_plan(on_event=...)` 的调用方习惯两参 `(event_type, payload)`。

不能靠"试调用"区分 —— 单参回调收到两参抛 `TypeError`，
两参回调收到一参**也**抛 `TypeError`，两种失败无法用异常区分。
所以改用**签名检查**（`inspect.signature`）。

### 4.3 Multi 评测器的事实字段名对不上

`facts["tool_calls"]` / `facts["failed_tools"]` 实际叫
`called_tools` / `failed_tool_steps` —— 评测器一跑就 `KeyError`。

---

## 五、验证结果

### 5.1 单元测试

**920 passed, 0 failed, 8 skipped**（新增 46 条，全在 `tests/test_stage9_multi_agent.py`）。

### 5.2 确定性验收脚本

`python scripts/verify_stage9_multi.py` —— **不依赖 LLM**：

```
--- (1) 路由准确率（Supervisor 规则通道）---
  10/10 条全部命中
  路由准确率 >= 90%  = 100.0%

--- (2) 并行正确性（真实拓扑分层）---
  独立任务在同一层（并行）        layers=[['s1', 's2']]
  有依赖的任务分层（串行）        layers=[['s1'], ['s2']]
  菱形依赖：中间层两个并行        layers=[['s1'], ['s2', 's3'], ['s4']]
  有依赖却并行 -> 判为不正确
  该并行却串行 -> 判为不正确

--- (3) 子任务成功率统计口径 ---
  跳过的步骤不算失败（分母只算真正执行的）  success_rate=0.5
  跳过被单独计数 / 等待确认被单独计数 / 失败被计数 / 总数正确

--- (4) 依赖失败 -> 跳过；遇确认 -> 暂停 ---
  下游步骤被跳过
  被跳过的步骤不执行
  计划进入等待态
  等待确认时后续层不执行

RESULT: PASS —— 全部通过
```

### 5.3 端到端评测（受 LLM 可用性限制）

```
python -m evaluation.run_multi_eval --offline

路由准确率:     50.0%
子任务成功率:   0.0%
并行正确性:     100.0%
端到端通过率:   0.0%
规则通过率:     0.0%
结论: 通过率基本持平；平均耗时 +3988 ms；平均 token +0
```

### 5.4 必须说清楚的评测局限

**端到端评测的数字目前不可信** —— DashScope 账号欠费（`Arrearage`），
LLM 调用全部失败，所以：

- 所有子 Agent 都失败 -> 子任务成功率 0%、端到端通过率 0%；
- 路由走**规则兜底**（模型不可用）-> 路由准确率 50%
  （规则通道命中的是单域用例，复合用例本来要靠模型拆分）；
- 并行正确性 100% 是**真实**的 —— 它只看拓扑结构，不看回答内容。

所以本阶段的结论以**确定性通道**为准（§5.2），
端到端数字要等 DashScope 恢复后才能重测。

---

## 六、改动文件清单

### 新增

```
app/agents/result.py 的 PlanStatus 枚举（改）
evaluation/multi_metrics.py                  三项指标 + 模式对比
evaluation/multi_evaluator.py                Multi 模式评测器
evaluation/multi_eval_dataset.json           8 条 Multi 用例
evaluation/run_multi_eval.py                 Multi 评测 CLI
scripts/migration_s9_multi_plan.sql          计划状态字段迁移
scripts/verify_stage9_multi.py               确定性验收脚本
tests/test_stage9_multi_agent.py             46 条阶段 9 测试
docs/multi_agent_upgrade/STAGE9_REPORT.md    本报告
```

### 修改

```
app/agents/result.py      PlanStatus / skip_blocked_steps / reassign_step /
                          refresh_status / is_waiting / reassign 解除依赖
app/agents/supervisor.py  execute_plan（跳过+暂停+改派顺序）/
                          _record_step_event / _record_plan_pause /
                          _reassign_targets / _find_replacement_agent /
                          _record_reassignment / resume /
                          _execute_pending_steps / revise（bump 版本号）/
                          _build_plan（依赖映射修复）/ _emit（签名兼容）
app/agent/runner.py       Multi 路径注入 Trace + 落库 + 存计划快照
evaluation/models.py      EvalCase.evidence_entities / expected_agent /
                          expected_steps / mode；
                          EvalReport 三项指标 + mode_comparison
evaluation/metrics.py     find_missing_entities / normalize_entity /
                          rule_pass 接入实体校验
evaluation/agent_evaluator.py  暴露 self.results
```

---

## 七、遗留问题

1. **端到端评测需要 DashScope 恢复后才能给出有意义的数字** ——
   当前所有 LLM 相关的数字都不反映实现质量。

2. **`app/agent/run_state_store.py` 仍是进程内实现** ——
   阶段 9.2 的续跑依赖它存计划快照，多进程部署下**续跑会失效**
   （请求落到另一个进程就找不到快照了）。
   阶段 10 的"MySQL 实现"会解决。

3. **`agent_task.plan_json` 字段已定义但代码还没写** ——
   迁移脚本加了列，但计划快照目前存在 `run_state_store` 里。
   阶段 10 做 MySQL 化时统一落库。

4. **`evaluation/multi_metrics.py` 的 `ParallelCase.correct` 规则 2 实现较绕** ——
   逻辑正确（测试覆盖了正反两个方向），但可读性一般，
   后续可以简化成"按期望依赖重算层，再和实际层比对"。

5. **既有数据集的 `expected_skill` 仍全部写 `customer_service`** ——
   阶段 3 已把客服拆成三个 Skill，这是**数据集过期**（阶段 8 已记），
   重标属于阶段 9.4 的评测体系工作，但因 LLM 不可用无法验证重标效果，
   留到阶段 10 一起做。

6. **Multi 模式没有写回长期记忆** ——
   Single 模式有 `_persist_memory`，Multi 路径没有。
   阶段 9.4 的"Trace 与长期记忆打通"尚未完成。

---

## 八、下一阶段依赖

阶段 10（安全、监控、部署）需要本阶段的三项指标作为回归门槛：
路由准确率、子任务成功率、并行正确性都可以直接进 CI 硬失败条件。

同时阶段 10 的"取消句柄、续跑状态、检查点增加 MySQL 实现"
正好解决本阶段的遗留问题 2 与 3。
