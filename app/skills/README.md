# Skill 系统

> 第四阶段（任务书第六阶段）交付物。位置：`app/skills/`

## 目录结构

```
app/skills/
├── __init__.py          对外入口
├── metadata.py          SkillMetadata + 极简 YAML 解析 + 规则打分
├── registry.py          SkillRegistry：扫描 skill.yaml
├── selector.py          SkillSelector：规则优先 + LLM 择优 + 降级
├── loader.py            SkillLoader：按需加载 instructions.md
├── emotional_support/       情感陪伴与情绪疏导
│   ├── skill.yaml
│   └── instructions.md
├── relationship_advice/     恋爱关系咨询
├── daily_consultation/      日常事务咨询
└── document_processing/     文件与文档处理
```

## 一个 Skill 是什么

一个目录，含两个文件：

| 文件 | 作用 | 何时被读 |
|---|---|---|
| `skill.yaml` | 元数据：名称、描述、触发关键词、意图正则、推荐工具、场景、优先级 | **注册表扫描时**（一次） |
| `instructions.md` | 指令正文：角色设定 + 执行准则 + 反例 | **选中该 Skill 时**（按需） |

**分开的原因**：Selector 只需要「选哪个」，不需要正文。正文按需加载能避免把 4 个 Skill 的全部指令塞进上下文。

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
   └─③ 降级
        LLM 欠费/超时/异常 → 落到弱规则命中或默认 Skill
        **任何情况下都返回一个可用 Skill**
```

### 为什么这样设计

DashScope 账期不稳定 + 真实调用有成本，而 Skill 选择是**主链路**（每次对话都要走）。
所以：

- **规则通道必须独立可用** —— 零 LLM 调用、确定性、可测试、可解释；
- **LLM 通道是增强** —— 能处理「我现在心情很差」这类无关键词的隐含意图；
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

## 接入方式

```python
from app.agent.support_agent import SupportAgent

# 默认已接入
agent = SupportAgent()
agent.skill_selector      # SkillSelector
agent.skill_loader        # SkillLoader

# 不需要 Skill 时可关闭（行为与接入前完全一致）
agent = SupportAgent(enable_skills=False)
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

## 可观测性

| 位置 | 内容 |
|---|---|
| Trace `StepKind.SKILL_SELECTION` | skill_name / channel / confidence / matched_keywords / candidates / llm_error |
| `AgentExecutionState.loaded_skills` | 已加载的 Skill（名称/版本/原因） |
| `AgentTrace.selected_skills` | 同上（冗余一份，方便直接读 Trace） |
| MySQL `agent_trace.skill_names` | 落库后的 Skill 名（逗号分隔） |

## 扩展一个新 Skill

1. 建目录 `app/skills/<name>/`
2. 写 `skill.yaml`：

```yaml
name: my_skill
description: 一句话说明这个 Skill 做什么
version: 1.0.0
keywords:
  - 触发词
intents:
  - "(正则).*(意图)"
tools:
  - tool_name
scenarios:
  - scenario
priority: 50
knowledge_collection: love_knowledge
enabled: true
```

3. 写 `instructions.md`（角色 + 执行准则 + 可用工具 + 反例）
4. `get_registry(refresh=True)` 或重启即可生效 —— **无需改代码**

## 设计取舍

| 决策 | 理由 |
|---|---|
| 不引入 PyYAML | requirements 里没有；skill.yaml 结构极简（只有标量和列表），极简解析器够用。少一个依赖 |
| 不引入 LangChain 框架 | 任务书明确要求复用现有代码，不引入新框架 |
| 选择器是纯规则 + LLM 组合，不用向量检索 | Skill 只有 4~10 个，规则匹配更快、更准、更可解释；向量检索是过度设计 |
| Skill 指令作为独立 system message | 不污染角色 prompt；便于在 Trace 里区分「角色设定」和「当前技能」 |

## 测试

```bash
python -m pytest tests/test_skills.py tests/test_skill_agent_integration.py tests/test_skill_api.py -v
```

- `test_skills.py`（33 用例）：元数据解析、注册表、规则通道、LLM 通道、降级、加载器
- `test_skill_agent_integration.py`（7 用例）：Skill → 指令注入 → ReAct 执行
- `test_skill_api.py`（2 用例）：API 层轨迹记录

全部使用 `FakeLLM`，**零真实模型调用**。
