# Skill 系统

> 第四阶段（任务书第六阶段）交付物。位置：`app/skills/`
>
> **2026-12 客服化改造**：情感类 Skill（`emotional_support` / `relationship_advice`）
> 已删除；新增**客服专属 Skill 根目录** `app/skills/customer_service/`，
> `CustomerServiceAgent` 只装载该根目录，**不会加载到其它任何 Skill**。

## 目录结构

```
app/skills/
├── __init__.py          对外入口
├── metadata.py          SkillMetadata + 极简 YAML 解析 + 规则打分
├── registry.py          SkillRegistry：扫描 skill.yaml（支持多根目录）
├── selector.py          SkillSelector：规则优先 + LLM 择优 + reconcile + 降级
├── loader.py            SkillLoader：按需加载 instructions.md
├── customer_service/               ★ 客服专属 Skill 根目录
│   ├── customer_service/           ← 通用兜底（domain=general）
│   │   ├── skill.yaml
│   │   └── instructions.md
│   ├── account_billing/            ← 账号与账单（domain=account_billing）
│   │   ├── skill.yaml
│   │   └── instructions.md
│   ├── order_after_sales/          ← 订单与售后（domain=order_after_sales）
│   │   ├── skill.yaml
│   │   └── instructions.md
│   └── product_inquiry/            ← 商品咨询（domain=product_inquiry）
│       ├── skill.yaml
│       └── instructions.md
├── daily_consultation/              日常事务咨询（通用，客服 Agent 不可见）
└── document_processing/             文件与文档处理（通用，客服 Agent 不可见）
```

> **阶段 3.2**：客服 Skill 拆成三个**领域** Skill + 一个通用兜底。
> 原先只有一个泛化的 `customer_service`，关键词互相打架
> （"退款"既属账号又属售后）。`daily_consultation` 的内容并入 `account_billing`。

### 两个根目录的意义

`SkillRegistry` 支持 `roots=[...]`：

```python
# 通用注册表：扫描 app/skills/ 下所有子目录
get_registry()                      # daily_consultation / document_processing

# 客服注册表：只扫描 app/skills/customer_service/
get_customer_service_registry()     # 只有 customer_service
```

`CustomerServiceAgent` 用的是**后者**。这是**目录级隔离**而非关键词过滤 ——
即使通用目录里新增了不适用的 Skill，客服 Agent 也**根本看不到**它，
不存在"误选"的可能。

## 一个 Skill 是什么

一个目录，含两个文件：

| 文件 | 作用 | 何时被读 |
|---|---|---|
| `skill.yaml` | 元数据：名称、描述、触发关键词、意图正则、推荐工具、场景、优先级 | **注册表扫描时**（一次） |
| `instructions.md` | 指令正文：角色设定 + 执行准则 + 反例 | **选中该 Skill 时**（按需） |

**分开的原因**：Selector 只需要「选哪个」，不需要正文。正文按需加载能避免把所有 Skill 的指令塞进上下文。

## 双通道选择

```
用户输入
   │
   ├─① 规则通道（主通道，零 LLM 调用）
   │    关键词子串匹配 (+2，出现在开头再 +1)
   │    意图正则匹配 (+3)
   │    同分时按 priority 取高者
   │
   ├─② LLM 通道（增强通道）
   │    规则未命中时，从候选 Skill 中择优
   │
   ├─③ reconcile（阶段 3.2）← 规则与模型冲突时裁决
   │
   └─④ 降级
        LLM 欠费/超时/异常 → 落到弱规则命中或默认 Skill
        **任何情况下都返回一个可用 Skill**
```

### 为什么这样设计

DashScope 账期不稳定 + 真实调用有成本，而 Skill 选择是**主链路**（每次对话都要走）。
所以：

- **规则通道必须独立可用** —— 零 LLM 调用、确定性、可测试、可解释；
- **LLM 通道是增强** —— 能处理「我东西有问题你帮我看看」这类无关键词的隐含意图；
- **LLM 失败必须静默降级** —— 绝不能因为模型欠费导致整个 Agent 不可用。

判定阈值：

| 常量 | 值 | 含义 |
|---|---|---|
| `RULE_CONFIDENCE_THRESHOLD` | 2 | 规则分数 ≥2 视为命中，直接选定 |
| `WEAK_MATCH_THRESHOLD` | 1 | 分数为 1 视为弱命中，先让 LLM 择优 |
| `CONFIDENCE_THRESHOLD` | 0.4 | 归一化置信度阈值 |

## 打分规则

| 匹配方式 | 分值 |
|---|---|
| 关键词子串命中 | +2 |
| 关键词出现在输入前 10 字 | 额外 +1 |
| 意图正则命中 | +3 |
| 同分 | `priority` 降序 |

关键词匹配**大小写不敏感且去重**（`pdf` / `PDF` / `Pdf` 只算一次）。

## reconcile：规则与模型的裁决（阶段 3.2）

规则通道是**确定性**的，模型通道是**概率性**的。两者冲突时：

| 场景 | 裁决 |
|---|---|
| 规则强命中 + 模型选了别的 + 模型置信度低 | **保留规则** |
| 规则强命中 + 模型选了同一个 | 采纳模型（标记 `reconciled`） |
| 规则弱命中 + 模型选了别的 | **采纳模型**（更灵活） |
| 两边都不够自信 | 回退规则 |

> **为什么"规则强命中不被低置信度模型推翻"**：关键词命中是**可复现**的事实
> （"我要退款"必然命中退款关键词），而模型在长对话里容易跑偏。
> 让概率覆盖确定性会导致"同一个问题两次路由到不同 Skill"这种事发生，
> 行为也无法复现。

裁决说明记在 `SkillSelection.reconcile_note` 里，写进 Trace。

## 跨域识别（阶段 3.2）

规则命中 **≥2 个领域**时，标记 `is_cross_domain=True` + `suggested_mode="multi"`，
写入 `AgentExecutionState`（`is_cross_domain` / `cross_domains` / `suggested_mode`）。

```
"我要退款，另外这个产品的参数是什么"
  -> rule_domains=['product_inquiry', 'order_after_sales']
  -> is_cross_domain=True, suggested_mode='multi'
```

阶段 6 的 Supervisor 据此决定是否切换 Multi Agent 模式。

**通用兜底域不参与跨域判定** —— `customer_service`（`domain=general`）跟什么都"沾边"，
把它算进去会让几乎所有问题都被判成跨域。

## 兜底选通用 Skill（阶段 3.2）

降级时**优先选 `domain=general` 的 Skill**，而不是 `priority` 最高的。

没有领域关键词的问题（"你好"）不应该加载一整套售后规范 —— 既浪费上下文，
又容易让模型误以为用户要办售后。

## 接入方式

```python
from app.agent.customer_service_agent import CustomerServiceAgent

# 默认已接入，且只装载客服 Skill 根目录
agent = CustomerServiceAgent()
agent.skill_selector      # SkillSelector
agent.skill_loader        # SkillLoader
agent.skill_selector.registry.has("customer_service")   # True
agent.skill_selector.registry.has("daily_consultation") # False

# 不需要 Skill 时可关闭（行为与接入前完全一致）
agent = CustomerServiceAgent(enable_skills=False)
```

执行流程中的注入点：

```
BaseAgent.run()
  └─ 收到 user_prompt
       └─ on_user_input(user_prompt)        ← 基类空实现，ToolCallAgent 覆写
            └─ select_skill(user_input)
                 ├─ SkillSelector.select()   ← 规则/LLM/降级
                 ├─ SkillLoader.load()       ← 读 instructions.md
                 └─ 写入 Trace + AgentExecutionState
       └─ 后续每次 think() 时，把 Skill 指令作为独立 system message 注入
```

## 客服 Skill 的内容约定

`app/skills/customer_service/` 下各 Skill 的 `instructions.md` 强调：

1. **事实优先** —— 涉及资费/政策/操作步骤必须先检索知识库，严格依据检索结果回答；
2. **不承诺结果和时效** —— 不说「已经帮您退款」「3 天内到账」；
3. **信息不足先问** —— 用 `ask_human` 索要必要信息，绝不索取密码/验证码；
4. **超出能力转人工** —— 先尽力检索与回答，再考虑转人工；
5. **四段式回答**（阶段 3.4）—— ① 直接回答 ② 依据 ③ 补充说明 ④ 后续建议。

各领域 Skill 的侧重点：

| Skill | 额外强调 |
|---|---|
| `account_billing` | 账号安全只教路径不代替操作；金额一律引用条款不自己算 |
| `order_after_sales` | 订单状态必须查不能猜；写操作必须走确认流程 |
| `product_inquiry` | 对比类问题要给对比维度；外部信息要标注来源 |

## 可观测性

| 位置 | 内容 |
|---|---|
| Trace `StepKind.SKILL_SELECTION` | skill_name / channel / confidence / matched_keywords / candidates / llm_error / **reconcile_note / rule_domains / is_cross_domain / suggested_mode** |
| `AgentExecutionState.loaded_skills` | 已加载的 Skill（名称/版本/原因） |
| `AgentExecutionState.cross_domains` | 命中的业务域（阶段 3.2） |
| `AgentTrace.selected_skills` | 同上（冗余一份，方便直接读 Trace） |
| MySQL `agent_trace.skill_names` | 落库后的 Skill 名（逗号分隔） |

## 扩展一个新 Skill

1. 建目录 `app/skills/customer_service/<name>/`（放进客服根目录才会被客服 Agent 看到）
2. 写 `skill.yaml`：

```yaml
name: my_skill
description: 一句话说明这个 Skill 做什么
version: 1.0.0
domain: general          # 业务域（阶段 3.2）：跨域识别用
keywords:
  - 触发词
intents:
  - "(正则).*(意图)"
tools:
  - tool_name
scenarios:
  - customer_service
priority: 50
knowledge_collection: rag_knowledge
enabled: true
```

`domain` 取值约定：

| domain | 含义 |
|---|---|
| `general` | 通用兜底（不参与跨域判定，降级时优先选中） |
| `account_billing` | 账号与账单 |
| `order_after_sales` | 订单与售后 |
| `product_inquiry` | 商品咨询 |

3. 写 `instructions.md`（角色 + 执行准则 + 可用工具 + 反例）
4. `get_customer_service_registry(refresh=True)` 或重启即可生效 —— **无需改代码**

## 设计取舍

| 决策 | 理由 |
|---|---|
| 不引入 PyYAML | requirements 里没有；skill.yaml 结构极简（只有标量和列表），极简解析器够用。少一个依赖 |
| 不引入 LangChain 框架 | 任务书明确要求复用现有代码，不引入新框架 |
| 选择器是纯规则 + LLM 组合，不用向量检索 | Skill 只有几个，规则匹配更快、更准、更可解释；向量检索是过度设计 |
| Skill 指令作为独立 system message | 不污染角色 prompt；便于在 Trace 里区分「角色设定」和「当前技能」 |
| 客服 Skill 用独立根目录而非关键词过滤 | 目录级隔离是**结构性保证**；过滤永远有漏网之鱼 |

## 测试

```bash
python -m pytest tests/test_skills.py tests/test_skill_agent_integration.py tests/test_skill_api.py -v
```

- `test_skills.py`：元数据解析、注册表、**客服根目录隔离**、规则通道、LLM 通道、降级、加载器
- `test_skill_agent_integration.py`：Skill → 指令注入 → ReAct 执行
- `test_skill_api.py`：API 层轨迹记录

全部使用 `FakeLLM`，**零真实模型调用**。
