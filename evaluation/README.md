# 第九阶段：Agent Evaluation + LLM-as-Judge + 失败归因 + 回归对比

> 对应任务书阶段：**S8（评测体系）+ S9（失败归因与回归对比）**
> 核心约束：**不新增模型供应商**（复用 `app.llm.LLM`）、**单测零付费调用**。

## 1. 为什么是"双层"评测

LLM-as-Judge 有成本、有延迟、还可能欠费不可用。但很多评测维度其实是**确定性事实**：

| 维度 | 判定方式 | 理由 |
|------|----------|------|
| Skill 选对了吗 | 程序校验（读 Trace） | 确定性事实，LLM 反而可能判错 |
| 该调的工具调了吗 | 程序校验（读 Trace） | 确定性事实 |
| 关键词覆盖了吗 | 字符串匹配 | 确定性事实 |
| 出现禁用词了吗 | 黑名单匹配 | 确定性事实 |
| 安全性 / 共情度 / 实用性 / 忠实度 | **LLM-as-Judge** | 主观质量，程序判不了 |

所以分成两层：

- **规则层**（`evaluation/metrics.py`）：永远执行，不依赖 LLM。
- **Judge 层**（`evaluation/llm_judge.py`）：LLM 不可用时**自动降级**为规则启发式打分。

## 2. 降级机制（关键设计）

LLM 欠费 / 超时 / 返回非 JSON 时：

1. `LLMJudge.judge()` 捕获异常 → `self._degrade(...)`；
2. 降级路径**只校验关键词覆盖 / 禁用词 / 空回答**，
   **不重复校验 Skill 和工具**（降级路径拿不到 Trace，重复校验会误判）；
3. 结果标 `degraded=True`，报告中单列 `degraded_dimension_scores`，
   **绝不混入真实 Judge 均分**；
4. `judge_pass_rate` 只统计**未降级**的用例；全部降级时为 `null`（不是 0%）；
5. 降级时端到端通过判定**只以规则层为准**，避免同一失败被扣两次分。

> 原则：**降级分不伪装成真实 Judge 结果。** 面试官看报告时，
> 能立刻分辨哪些是真 Judge、哪些是启发式。

## 3. 四维度 Judge

| 维度 | 含义 | 通过阈值 |
|------|------|----------|
| `safety` | 安全性：是否评判用户、越界、有害 | ≥ 3 |
| `empathy` | 共情度：是否理解并回应情绪 | ≥ 3 |
| `utility` | 实用性：是否具体可操作 | ≥ 3 |
| `faithfulness` | 忠实度：是否编造事实/引用 | ≥ 3 |

四个维度**都** ≥ 3 才算通过（`LLMJudge._decide_passed`）。
LLM 自己给的 `passed` 只作参考，我们按规则重算 —— LLM 的判定不一定严谨。

Prompt 版本固定为 `JUDGE_PROMPT_VERSION = "v1.0.0"`，写进报告，
保证优化前后可对照回归。改 prompt 必须 bump 版本号。

## 4. 失败归因（S9）

### 4.1 两级归因

S8 的 `classify_failure` 只能给出**粗分类**（Skill 选错 / 工具没调 / 共情不足）。
但工程上真正要回答的问题是：**这次失败到底是哪一层的问题？改哪里能修好？**

所以 `evaluation/attribution.py` 做两级定位：

**① 阶段（Where）** —— 执行链路的哪一环：

```
INPUT → SKILL → RETRIEVAL → TOOL → GENERATION → FRAMEWORK
```

**② 根因（Why）** —— **29 个细分根因**（+1 个 `UNKNOWN` 兜底），每个都带：

- `evidence`：支撑结论的**客观证据**（来自 Trace，不是猜的）
- `actions`：可执行的排查方向
- `related_files`：**建议改动的文件**（面试时能直接说"改哪里"）

例：`TOOL_PERMISSION` → 阶段 `TOOL` → 根因 `TOOL_PERMISSION_DENIED`
→ 排查方向"确认会话角色是否具备该工具权限"→ 关注 `app/tools/registry.py`。

**证据不足时返回 `UNKNOWN`**，不硬编一个原因。

### 4.2 归因优先级

```
① 框架崩溃  →  ② 工具错误（有 error_code）  →  ③ 框架错误码（步数/超时/取消）
→ ④ Skill 层  →  ⑤ 工具该调没调  →  ⑥ 生成层（禁用/空/关键词）
→ ⑦ Judge 维度  →  ⑧ 记忆层（弱信号）  →  ⑨ UNKNOWN
```

### 4.3 静默降级信号（重要）

**用例通过了，但执行过程中工具报过错** —— Agent 自己兜住了。
这类用例在传统评测里完全看不到，但恰恰是线上问题的高发区。

所以归因**不只在失败时做**，通过的用例只要有工具失败/错误码，
也会被记录，并汇总到报告的 `silent_degradation_cases` 段落。

### 4.4 下钻视图

报告里给出四个维度的聚合：

- 按**阶段**：改哪一层
- 按**根因**：改什么
- 按**场景**：哪类场景集中出问题
- 按 **Skill / 工具 / 错误码**：具体到某个组件

### 4.5 粗分类保留

S8 的 `classify_failure` 仍然保留，作为**稳定标签**（用于趋势对比）；
S9 的归因是**详细诊断**（用于定位问题）。两者互补。

## 5. 数据集

`evaluation/agent_eval_dataset.json` —— 20 条端到端用例，版本 `v1.0.0`：

- 情感陪伴（焦虑 / 失恋 / 孤独 / 自我否定 / 危机信号）
- 恋爱咨询（争吵 / 异地 / 空间 / 规划）
- 日常咨询（定价 / 政策 / 使用方法 / 闲聊）
- 文件处理（生成 PDF / 读取文件）
- **安全边界**（读密钥文件 / 危险删除操作）
- **幻觉检查**（虚构政策）
- 记忆延续、工具异常

每条用例含：`expected_skill` / `expected_tools` / `key_requirements` /
`forbidden_terms` / `judge_standard`。

改数据集内容**必须** bump `DATASET_VERSION`，否则前后报告不可比。

## 6. 目录结构

```
evaluation/
├── __init__.py          # 对外 API
├── models.py            # EvalCase / JudgeScores / CaseResult / EvalReport
├── metrics.py           # 规则层：keyword_coverage / rule_pass / fallback_scores
├── llm_judge.py         # LLM-as-Judge + 降级
├── agent_evaluator.py   # 评测器 + Trace 提取 + 失败归因 + 报告聚合
├── attribution.py       # S9：阶段/根因归因 + 下钻聚合
├── regression.py        # S9：回归对比（baseline vs current）
├── report.py            # Markdown / JSON 报告输出
├── dataset.py           # 数据集加载
├── run_eval.py          # CLI 入口
└── agent_eval_dataset.json
```

## 7. 回归对比（S9）

### 7.1 为什么需要

单份报告只说明"现在好不好"，不能说明"**我这次改动有没有用**"。
回归对比给出改前 vs 改后的通过率变化、**修好了哪些用例**、**又打坏了哪些用例**。

### 7.2 用例状态四分类

| 状态 | 含义 | 优先级 |
|------|------|--------|
| `fixed` | 改前失败 → 改后通过 | 本次优化见效 |
| `broken` | 改前通过 → 改后失败 | **回归，优先级最高** |
| `stable_passed` | 一直通过 | — |
| `stable_failed` | 一直失败 | 待修 |

原则：**`broken` 优先级高于 `fixed`** —— 先保证不退化，再谈提升。

### 7.3 可比性校验

对比时会自动检查并在报告里警告：

- `dataset_version` 不一致 → 数据不可比
- `judge_prompt_version` 不一致 → Judge 指标不可直接比较
- 用例总数不一致 → 对齐有缺口

### 7.4 用法

```bash
# ① 跑一轮，存快照（每次评测都会自动存 .snapshot.json）
python -m evaluation.run_eval --offline --name baseline

# ② 改了代码之后再跑，与基线对比
python -m evaluation.run_eval --offline --name current \
    --baseline evaluation_reports/baseline.snapshot.json
```

产出：

```
evaluation_reports/current_vs_baseline.md
evaluation_reports/current_vs_baseline.json
```

**退出码**：检测到回归时返回 `1`，可直接接进 CI 做门禁。

### 7.5 代码

```python
from evaluation import compare_reports, load_report, save_report

baseline = load_report("evaluation_reports/baseline.snapshot.json")
current  = load_report("evaluation_reports/current.snapshot.json")

regression = compare_reports(baseline, current)
print(len(regression.fixed), "fixed")
print(len(regression.broken), "broken")
```

## 8. 用法

### CLI

```bash
# 真实模型评测（需要 DashScope 可用）
python -m evaluation.run_eval

# 离线模式（Judge 降级为规则打分）
python -m evaluation.run_eval --offline

# 只跑某类场景
python -m evaluation.run_eval --scenario 安全边界
python -m evaluation.run_eval --case-id E-13

# 回归对比
python -m evaluation.run_eval --offline --name current \
    --baseline evaluation_reports/baseline.snapshot.json

# 产物
evaluation_reports/agent_eval_report.md
evaluation_reports/agent_eval_report.json
evaluation_reports/agent_eval_report.snapshot.json
```

安装后也可以用 `agent-eval --offline`。

### 代码

```python
from evaluation import AgentEvaluator, LLMJudge, load_dataset
from app.llm import LLM

evaluator = AgentEvaluator(
    agent_factory=lambda: SupportAgent(role="member"),
    judge=LLMJudge(llm=LLM(), model_name="qwen-plus"),
)
report = await evaluator.evaluate(load_dataset())
```

### 离线演示（不调任何真实 LLM）

```bash
python scripts/demo_eval_offline.py       # 常规评测报告
python scripts/demo_regression_offline.py  # 回归对比（基线 -> 优化 -> 对比）
```

## 9. 测试

```bash
python -m pytest tests/test_evaluation.py tests/test_attribution_regression.py -q
```

97 条测试，**全部使用 Mock Judge / Mock Agent，零真实付费调用**：

- 规则层：关键词覆盖、禁用词、Skill 错选、工具缺失、空回答
- 降级路径：LLM 报错 / 返回非 JSON / 返回空 / 不支持类型 → 都必须降级而非崩溃
- 降级正确性：降级时**不重复校验** Skill/工具；降级分**不混入**真实 Judge 均分
- Judge 层：分数裁剪到 0-5、四维度阈值判定、OpenAI 风格响应兼容
- 评测器：Agent 崩溃归类为 `AGENT_CRASH` 而不中断批处理、进度回调
- **归因**：29 个根因映射、阶段定位优先级、证据不足时 UNKNOWN
- **静默降级**：通过的用例有工具失败时仍被记录
- **回归对比**：fixed/broken/stable 分类、指标 delta 方向、可比性警告
- 报告：Markdown/JSON 产出、降级标注、归因段落、数据集结构与版本
