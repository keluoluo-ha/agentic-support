# 客服化重构 · 阶段 3 汇报

> 任务书：`docs/multi_agent_upgrade/REFACTOR_PROMPT.md` 阶段 3
> 范围：3.1 ~ 3.5 + 测试 + 文档
> 日期：2026-12-07

---

## 一、结论

阶段 3 **全部完成**。

| 验收项 | 结果 |
|---|---|
| 提示词可外置、带版本、缺失时降级 | ✅ YAML + 注册表 + `prompt_hash` 入 Trace |
| Agent 可按配置装配 | ✅ `AgentFactory` + `AgentConfig` |
| Skill 按业务域拆分、路由准确 | ✅ 三领域 + 通用兜底，规则通道全对 |
| 实时业务事实不进长期记忆 | ✅ 写入侧过滤 + 读取侧兜底 |
| 检索链路完整（规划→改写→检索→重排→结构化） | ✅ `RagOrchestrator` |
| 分类过滤在索引端打通 | ✅ **修复了一个此前未发现的断链** |
| 全部测试通过 | ✅ **513 passed, 8 skipped, 0 failed** |
| 离线评测无回归 | ✅ task_success_rate 0.36 → **0.64** |

---

## 二、逐条交付

### 3.1 提示词注册表 + AgentFactory

**问题**：提示词是 `app/prompts.py` 的 Python 常量。改一次提示词要改代码、
走评审、要发版 —— 而提示词恰恰是**高频迭代的业务资产**（语气、政策口径、话术）。
而且线上跑的是哪版提示词，事后说不清。

**方案**：提示词外置为 YAML + 注册表。

```
app/prompt_templates/
    customer_service.system.yaml      # id / version / output_contract + 正文
    customer_service.next_step.yaml
    customer_service.rereading.yaml
```

正文用 `---` 分隔后**按原样字符串**处理 —— 提示词里有冒号、引号、缩进列表，
当成 YAML 值解析会频繁踩转义问题。

| 能力 | 实现 |
|---|---|
| 版本可见 | `prompt_hash` 记入 `AgentTrace.prompt_hashes` |
| 降级 | 文件缺失/损坏 → 回退内置提示词，**删掉整个目录系统照常跑** |
| 契约 | `output_contract` 声明期望输出结构（free_text / tool_call_or_text / structured） |

**AgentFactory**（`app/agent/factory.py`）把"Agent 的组成"抽成配置：
`AgentConfig(role / tool_names / prompt_ids / skill_root / limits)`。
阶段 5 的多 Agent 会复用它 —— 不用再硬编码在 `CustomerServiceAgent.__init__` 里。

### 3.2 客服 Skill 领域拆分 + reconcile + 跨域信号

**问题**：原先只有一个泛化的 `customer_service` Skill，关键词互相打架
（"退款"既属账号又属售后），路由结果不可预期。

**方案**：拆成三个**领域** Skill + 一个通用兜底。

| Skill | domain | 覆盖 |
|---|---|---|
| `account_billing` | account_billing | 登录密码、账号安全、套餐资费、发票、续费 |
| `order_after_sales` | order_after_sales | 下单查询、物流、退货退款、换货、投诉 |
| `product_inquiry` | product_inquiry | 功能参数、选购对比、兼容性、使用场景 |
| `customer_service` | general | 转人工、问候、其它（兜底） |

`daily_consultation` 内容并入 `account_billing`。

**reconcile（规则与模型裁决）**：规则是确定性的，模型是概率性的，冲突时：

| 场景 | 裁决 |
|---|---|
| 规则强命中 + 模型选了别的 + 模型置信度低 | **保留规则** |
| 规则强命中 + 模型选了同一个 | 采纳模型（`reconciled`） |
| 规则弱命中 + 模型选了别的 | **采纳模型** |
| 两边都不够自信 | 回退规则 |

> 关键取舍：**规则强命中不被低置信度模型推翻**。关键词命中是可复现的事实
> （"我要退款"必然命中），让概率覆盖确定性会导致"同一问题两次路由到不同 Skill"。

**跨域信号**：命中 ≥2 个领域 → `is_cross_domain=True` + `suggested_mode="multi"`，
写入 `AgentExecutionState`。阶段 6 的 Supervisor 据此切换模式。

**顺带修的两个路由问题**：

1. 降级时**优先选通用兜底**而非 priority 最高者 —— 否则"你好"会加载一整套售后规范；
2. 通用域（`general`）**不参与跨域判定** —— 它跟什么都沾边。

### 3.3 长期记忆治理 ★

这是阶段 3 **最重要**的一项。三个治理问题：

| 问题 | 后果 |
|---|---|
| 敏感信息原样入库 | 手机号/地址/身份证长期留存 |
| **实时业务事实被当成稳定事实** | 订单早发货了，模型还在用过期事实回答 —— 不报错，只是**一本正经地说错话** |
| 冲突事实无法裁决 | 两条事实一起塞给模型，模型自己挑 —— 结果不可复现 |

**治理流程**（`app/memory/governance.py`）：

```
脱敏 → 实时业务事实黑名单 → 冲突检测 → 按来源优先级合并
```

**来源优先级**：`rule(40) > session(30) > customer(20) > global(10)`。
规则最高（系统的确定性判断最可信），全局最低（公开常识不该覆盖用户具体信息）。

**实时业务事实黑名单**的判据：**「这个值明天还成立吗？」** 不成立的就不该记。
覆盖订单状态、库存、余额/金额、时效承诺、运单号/订单号。

**写入侧 + 读取侧双保险**：写入前过治理器；召回时再过滤一次
（老数据没经过治理，召回时也拦一道）。

治理结果记入 Trace（`StepKind.MEMORY_PERSIST`）——"为什么这句话没被记住"可追溯。

### 3.4 轻量 RAG 编排层

**问题**：`RAGSearchTool` 直接调检索器，中间缺了几步，导致客服场景检索质量上不去：
没有查询规划（不知道用哪个 category、没发现多意图）、没有改写（口语匹配不上文档）、
没有重排（相似度高 ≠ 最该引用）、输出没有结构化（模型自由发挥，漏掉"注明依据"）。

**方案**（`app/rag/orchestrator.py`）：

```
查询规划 → 查询改写 → 多路检索 → 重排 → 四段式结构化
```

| 阶段 | 关键取舍 |
|---|---|
| 查询规划 | 纯规则零 LLM；平手时**不分类**（错误过滤比不过滤更糟） |
| 查询改写 | 口语按**长度降序**替换（否则"退钱"→"退款钱"这种半成品） |
| 多路检索 | 按分数取**并集**而非拼接（拼接会让第一路噪声挤掉后面几路好结果） |
| 重排 | 分类匹配加成 + 关键词覆盖加成；同来源最多 2 条（防一份文档霸屏） |
| 四段式 | ① 直接回答 ② 依据 ③ 补充说明 ④ 后续建议 |

**为什么强制四段式**：客服回答最常见的两个失误是"说了结论但说不清依据"和
"漏掉条件限制导致用户误操作"。四段式把这两点变成**结构上的必填项**，
而不是靠模型自觉。模板注入 Skill 上下文，四个领域 Skill 都已加入该约定。

**重排里的分类匹配加成**是客服场景的关键：用户问"退款政策"时，
一条 `category="产品常见问题"` 的文档即使字面相似度更高，也不该排在
`category="售后政策"` 的文档前面 —— **该引用哪份文档本身就是答案质量的一部分**。

### 3.5 知识集合分类整理 + 索引器集合隔离

**发现并修复了一个此前未察觉的断链**：

`load_all_markdown()` 只写 `keywords`，**从不写 `category`** ——
而检索端的 category 过滤、编排层的分类规划、评测的 `CategoryAcc@1`
全都依赖这个元数据。**整条分类过滤链路在索引端是断的**，
过滤条件永远匹配不上，等于整个分类特性在生产中**从未生效**。

（评测用例用的是假向量库、假文档自带 category，所以离线指标看不出来 ——
这就是"评测链路和生产链路不完全等价"的又一次实例。）

**修复**（`app/rag/indexer.py`，`KnowledgeIndexer`）：

| 能力 | 说明 |
|---|---|
| 分类推导 | 文件名登记 → 标题线索 → 默认（产品说明） |
| 集合名共用常量 | `COLLECTION_NAME` 索引端与读取端共用，杜绝"写进去了但查不到" |
| 默认不预删除 | 预删除意味着"索引失败 = 知识库清空" |
| 索引清单 | `IndexManifest` 记录来源与分类分布 |

分类映射上两个刻意的选择：`pricing_plan`（资费）和 `account_security`
（账号安全）归**售后政策**而非"产品说明" —— 用户问资费标准时要引用的是
**条款**（有条件限制、有效期），不是功能介绍。放错分类会让过滤把正确条款滤掉。

**顺带修的隐患**：改造前 `save_to_pgvector` 硬编码 `pre_delete_collection=True` ——
索引中途失败（欠费/断网）就把知识库清空，生产环境检索直接退化成"什么都查不到"。
现在默认不预删除，`--recreate` 变成显式开关。

---

## 三、改动统计

| 文件 | 类型 | 说明 |
|---|---|---|
| `app/prompts_registry.py` | 新增 | 提示词注册表（加载 / 哈希 / 降级） |
| `app/prompt_templates/*.yaml` | 新增 | 三条提示词（带版本与契约） |
| `app/agent/factory.py` | 新增 | AgentFactory + AgentConfig |
| `app/memory/governance.py` | 新增 | 记忆治理（脱敏 / 黑名单 / 冲突裁决） |
| `app/rag/orchestrator.py` | 新增 | RAG 编排层（规划→改写→重排→四段式） |
| `app/rag/indexer.py` | 新增 | 知识索引器（分类元数据闭环） |
| `app/skills/customer_service/*` | 新增 3 目录 | 三个领域 Skill |
| `app/skills/selector.py` | 改造 | reconcile + 跨域识别 + 兜底优先通用域 |
| `app/skills/metadata.py` | 改造 | 新增 `domain` 字段 |
| `app/memory/manager.py` | 改造 | 写入侧治理 + 读取侧过滤 |
| `app/agent/runner.py` | 改造 | 走 AgentFactory + 提示词哈希入 Trace |
| `app/tools/RAGSearchTool.py` | 改造 | 接入编排层 |
| `app/rag/vector_store.py` | 改造 | 集合名共用常量 + 走索引器 |

---

## 四、测试

**513 passed, 8 skipped, 0 failed**（阶段 2 为 384，新增 129 个）

| 新增测试文件 | 覆盖 |
|---|---|
| `test_prompts_registry.py` | YAML 两段式解析 / 哈希稳定性 / 损坏文件降级 |
| `test_agent_factory.py` | 配置装配 / 角色限权 / Skill 挂载 / 哈希 |
| `test_memory_governance.py` | 脱敏 / 实时事实识别 / 冲突裁决 / 来源优先级 |
| `test_memory_manager_governance.py` | 治理接入 Manager 后的实际行为 |
| `test_rag_orchestrator.py` | 规划 / 改写 / 重排 / 四段式 / 流水线降级 |
| `test_rag_indexer.py` | 分类推导 / 元数据写入 / 集合名共用 / 预删除开关 |

**离线评测**：task_success_rate 0.36 → **0.64**，
skill_selection_accuracy 1.0，hard_fail_count 0 —— 无回归。

---

## 五、下一阶段（阶段 4）

| 任务 | 内容 |
|---|---|
| 4.1 | CRM 接入：`CustomerProfileProvider` 实现（经 `CustomerPort`） |
| 4.2 | 业务工具接入：订单查询、物流跟踪（受角色权限管控） |
| 4.3 | 工单事件闭环与 SLA |
| 4.4 | 多轮上下文与长期记忆的跨会话一致性验证 |
