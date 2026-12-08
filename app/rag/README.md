# RAG 统一检索层 + 编排层

> 第七阶段（任务书第七阶段）交付物。位置：`app/rag/retriever.py`
>
> **2026-12 客服化改造**：`love_knowledge`（恋爱知识库）已删除；
> `status`（单身/恋爱/已婚）过滤改为 `category`（售后政策/产品说明/产品常见问题）；
> 评测集由恋爱场景改为客服场景。
>
> **2026-12 阶段 3.4/3.5 改造**：新增 `orchestrator.py`（编排层）、
> `indexer.py`（索引器）；分类元数据写入链路已修复。

## 交付内容

| 任务书要求 | 状态 |
|---|---|
| 7.1 统一检索层（消除三套重复实现） | ✅ |
| 7.2 相似度阈值（自适应） | ✅ |
| 7.3 去重 | ✅ |
| 7.4 引用标注 | ✅ |
| 7.5 评测集扩充到 30~50 条 | ✅（35 条客服用例） |
| 3.4 RAG 编排层（规划→改写→检索→重排→四段式） | ✅ |
| 3.5 知识索引（分类元数据闭环 + 集合隔离） | ✅ |

## 一、为什么要统一

第一阶段审查发现项目里有**三套各写各的**检索逻辑：

| 位置 | 实现 | 阈值 | 去重 | status 过滤 | 引用 |
|---|---|---|---|---|---|
| `app/rag/love_eval.py` | 自定义 `StatusThresholdRetriever` | ✅ | ❌ | ✅ | ❌ |
| `app/tools/RAGSearchTool.py` | `MultiQueryRetriever` + k=3 | ❌ | ❌ | ❌ | ❌ |
| `app/rag/love_rag.py` | 只建索引，不检索 | — | — | — | — |

**最致命的问题**：生产链路（`RAGSearchTool`）的检索质量**低于**离线评测测的那套
—— 评测结论对生产链路**不成立**。而且 Skill 明确要求"标注来源"，
检索结果却根本没有来源标记。

现在三者收敛成一个入口 `UnifiedRetriever`，**评测链路直接跑生产代码**。

## 二、检索流程

```
query
  │
  ├─① 多集合检索      rag_knowledge + product_knowledge（各取 top_k 条）
  │                   category 过滤下推到 PostgreSQL 端（JSONB 过滤）
  │
  ├─② 自适应阈值      严格档 0.30 → 无命中则放宽到 0.15
  │                   再无 → 只保留 ≥ 0.05 的（去掉纯噪声）
  │
  ├─③ 去重            内容指纹（去空白后 MD5），跨集合也去重
  │
  ├─④ 排序 + 输出     带引用标注
  │
  └─RetrievalResult
```

### ① 知识集合

| 集合 | 内容 | 标签 |
|---|---|---|
| `rag_knowledge` | 客服知识库：售后政策 / 产品说明 / 产品常见问题 | 客服知识库 |
| `product_knowledge` | 商品知识库：商品规格、价格、对比 | 商品知识库 |

> **2026-12 改造**：`love_knowledge`（恋爱知识库）及其索引脚本 `love_rag.py` 已删除。
> 迁移脚本会清理对应的向量集合。

### ② 自适应阈值

用户已确认用自适应。理由：

- **固定高阈值** → 用户问了个知识库里没有的问题，Agent 直接说"没检索到"，
  但其实有 0.25 相似度的内容可以参考 → **该答却拒答**；
- **固定低阈值** → 永远返回一堆弱相关内容，白占 token 还干扰模型；
- **自适应**：先严格，够不到再放宽一档，同时记录 `relaxed=True` 和实际阈值，
  **便于评测归因**（能看出有多少比例走了放宽档）。

三档常量：

| 常量 | 值 | 作用 |
|---|---|---|
| `STRICT_SIMILARITY_THRESHOLD` | 0.30 | 严格档 |
| `RELAXED_SIMILARITY_THRESHOLD` | 0.15 | 放宽档 |
| `ABSOLUTE_MIN_SIMILARITY` | 0.05 | 绝对底线（低于此视为噪声） |

### ③ 去重

按**内容指纹**去重（先 `re.sub(r"\s+", "")` 去掉所有空白再 MD5）：

- 同一内容在多个 chunk 里重复出现 → 只留分数最高的
- 同一内容跨集合出现 → 只留分数最高的

去重前的 top_k 是**每集合各取 k 条**，去重后总量可能超过 k —— 这是刻意的：
两个集合各有 3 条，去重后可能剩 4~5 条有效内容。

### ④ 引用标注

```
[1] 来源：客服知识库 / 售后政策.md / 第3节
商品签收后 7 天内可申请无理由退款，需保持商品完好且配件齐全。

[2] 来源：商品知识库 / 产品FAQ.md / 第2节
标准版 99 元/月，含无限次咨询。
```

`RAGSearchTool` 在放宽档时会额外附一句提示：

```
[检索说明：相似度较低（阈值已放宽至 0.15），以下内容可能与问题不完全相关，请谨慎参考]
```

**检索不到时明说**，不让模型编造：

```
[知识库未检索到相关内容] 查询：xxx。请直接基于你的理解回答，并说明这是通用建议而非知识库内容。
```

## 三、分类过滤：`category` 取代 `status`

`RAGSearchTool` 的过滤参数：

| 参数 | 取值 | 说明 |
|---|---|---|
| `category` | `售后政策` / `产品说明` / `产品常见问题` | 可选，留空表示不限 |

> **2026-12 改造**：原 `status`（单身/恋爱/已婚）是恋爱场景的产物，
> 已改为 `category`（客服场景的文档分类）。

## 四、可测试性

`UnifiedRetriever` 的 `stores` 参数接受任何实现
`similarity_search_with_score(query, k, filter)` 的对象 ——
所以**可以用假向量库离线测试，零真实调用、零数据库依赖**。

```python
retriever = UnifiedRetriever(stores={"rag_knowledge": FakeVectorStore([...])})
```

生产环境不传 `stores`，会懒加载默认的两个集合。

## 五、评测集扩充（客服场景 35 条）

`app/rag/customer_eval.py` + `app/rag/customer_eval_dataset.json`
直接调 `UnifiedRetriever`：

| 题型 | 条数 | 说明 |
|---|---|---|
| A-语义模糊 | 8 | 无明确关键词，靠语义匹配 |
| B-多关键词 | 8 | 需要命中多个关键词 |
| C-短query | 8 | 极短 query（"怎么退款"、"发票"） |
| D-HardNegative | 6 | 语义相近但不属于客服范畴的请求 |
| E-口语噪声 | 5 | 口语化、含网络用语 |

| 分类分布 | 条数 |
|---|---|
| 售后政策 | 12 |
| 产品说明 | 12 |
| 产品常见问题 | 11 |

新增用例的 goldKeywords 都对照客服知识库文档的**实际内容**核对过，
不是凭空写的。

- 删掉自实现的 `StatusThresholdRetriever`（重复实现）；
- 删掉 `MultiQueryRetriever`（LLM Query 扩展）—— 它需要真实 LLM 调用，
  而且与统一检索层的设计冲突；
- 消融档位改为：`Baseline-0 纯向量` / `Baseline-1 +自适应阈值` /
  `Baseline-2 +category过滤` / `Full +去重+引用`；
- 指标增加 `Recall@5` 和**阈值放宽率**（自适应阈值的健康度指标）。

## 六、顺带修复的 Bug

**`DashScopeEmbedding` 欠费时抛误导性错误**：

```python
resp = dashscope.TextEmbedding.call(...)
batch_embeds = [item["embedding"] for item in resp.output["embeddings"]]
```

欠费时 dashscope 返回 `status_code=400, code='Arrearage'` 且 `output=None`
→ 抛 `TypeError: 'NoneType' object is not subscriptable`。
这个错误信息**完全误导**（看起来像代码 bug，实际是账号问题），排查时浪费了不少时间。

现在显式检查并抛出可读错误：

```
DashScope Embedding 调用失败: status=400 code=Arrearage message=Access denied...
```

## 七、索引重建

```bash
python -m app.rag.indexer             # 增量（默认，不清库）
python -m app.rag.indexer --recreate  # 全量重建（会清空集合）
```

> ⚠️ 需要 DashScope Embedding 可用。
>
> **默认不预删除集合**：改造前 `save_to_pgvector` 硬编码 `pre_delete_collection=True`，
> 索引中途失败（欠费/断网）就会把知识库清空，生产环境的检索直接退化成
> "什么都查不到"。`--recreate` 保留了这个能力，但改成显式开关。

### 分类元数据（阶段 3.5 修复）

**改造前 `load_all_markdown()` 只写 `keywords`，从不写 `category`** ——
而检索端的 category 过滤、编排层的分类规划、评测的 `CategoryAcc@1`
全都依赖它。**整条分类过滤链路在索引端是断的**。

现在由 `KnowledgeIndexer.load_documents()` 统一写入：

| 元数据 | 来源 |
|---|---|
| `category` | 文件名登记 → 标题线索 → 默认（产品说明） |
| `source` | 文件名 |
| `section` | 块所属小节序号（用于引用标注"第 N 节"） |
| `keywords` | 关键词提取（原有） |

分类映射（`app/rag/indexer.py`）：

| 来源文件 | 分类 |
|---|---|
| `return_policy.md` / `pricing_plan.md` / `account_security.md` / `service_scripts.md` | 售后政策 |
| `technical_support.md` / `product_faq.md` | 产品常见问题 |
| 其余 | 产品说明 |

> `pricing_plan`（资费）和 `account_security`（账号安全）归**售后政策**
> 而非"产品说明"：用户问资费标准时要引用的是**条款**（有条件限制、有效期），
> 不是功能介绍。放错分类会让过滤把正确条款滤掉。

### 知识集合划分（阶段 8.2）

阶段 8 把**商品说明文档**拆成了独立的商品知识集合：

| 集合 | 内容 | 来源文件 |
|---|---|---|
| `rag_knowledge` | 客服知识：政策、资费、账号、话术、故障排查、FAQ | 除商品文档外的全部 |
| `product_knowledge` | **商品说明**：参数、功能、选购对比 | `product_specs.md` |

索引端按集合隔离（`KnowledgeIndexer._is_allowed`），检索端**多集合并行召回**
（`UnifiedRetriever._default_stores`）。

这两件事不矛盾，方向是相反的：

- **索引端隔离**保证精度 —— 商品集合里没有政策文档，
  检索"耳机参数"时不会被退换货条款挤掉名额；
- **检索端并行**保证召回 —— 用户的问题不落在集合边界上。
  "星云 Pro 多少钱"要商品集合，"专业版多少钱"要客服集合，
  "耳机买完能退吗"要客服集合。

索引命令：

```bash
python -m app.rag.indexer --all                  # 索引所有集合
python -m app.rag.indexer --collection product_knowledge
```

> **套餐资费刻意不进商品集合**：`pricing_plan.md` 里的"299 元/月"是
> **订阅服务的价格**，不是**商品售价**。混在一起会让检索把
> "299 元/月"当成耳机价格回答出去 —— 这是事实性错误。

评测（按集合分别跑）：

```bash
python -m app.rag.eval                      # 两个集合都评
python scripts/verify_stage8_rag_baseline.py   # 对比拆分前基线
```

## 八、RAG 编排层（阶段 3.4）

`RAGSearchTool` 不再直接调检索器，走 `RagOrchestrator`：

```
查询规划 → 查询改写 → 多路检索 → 重排 → 四段式结构化
```

| 阶段 | 做什么 | 关键取舍 |
|---|---|---|
| **查询规划** | 判断要不要检索（寒暄不查）、选 `category`、拆多意图子查询 | 纯规则，零 LLM 调用 |
| **查询改写** | 口语 → 知识库用语（"退钱"→"退款"） | 按口语词长度降序替换，避免"退款钱" |
| **多路检索** | 按分数取并集 | 不是拼接 —— 拼接会让第一路的噪声挤掉后面的好结果 |
| **重排** | 分类匹配加成 + 关键词覆盖加成 | 分类匹配是关键：政策类文档应优先于 FAQ 类 |
| **四段式** | ① 直接回答 ② 依据 ③ 补充说明 ④ 后续建议 | 结构上的必填项，不靠模型自觉 |

**四段式**（`FOUR_SECTION_TEMPLATE`，注入 Skill 上下文）把客服最常见的两个失误
（"说了结论但说不清依据"、"漏掉条件限制导致用户误操作"）变成结构上的必填项。

**重排的来源上限**：同一份来源最多贡献 2 条 —— 避免一份长文档的多个分块
占满 top-k，把其它有用的依据挤掉。

## 九、测试

```bash
python -m pytest tests/test_rag_retriever.py tests/test_rag_eval.py -v
```

| 文件 | 覆盖 |
|---|---|
| `test_rag_retriever.py` | 阈值/去重/多集合/引用/**category 过滤**/工具接入（假向量库） |
| `test_rag_eval.py` | 客服评测集质量约束 + 评测链路（假向量库） |
| `test_rag_orchestrator.py` | 查询规划/查询改写/重排/四段式/整条流水线（假向量库） |
| `test_rag_indexer.py` | 分类推导/元数据写入/集合名共用/预删除开关 |

**全部离线，零真实调用。**

## 九、设计取舍

| 决策 | 理由 |
|---|---|
| **统一到一套检索实现** | 评测结论必须对生产链路成立，否则评测无意义 |
| **自适应阈值而非固定阈值** | 固定高阈值会"该答却拒答"；固定低阈值会引入噪声 |
| **去重用内容指纹而非 URL/id** | 同一内容常被切成多块；跨集合也会重复 |
| **检索不到就明说** | Skill 明确要求"检索不到就说检索不到，不要拼凑" |
| **不引入 RAG 框架**（LlamaIndex 等） | 需求是"阈值+去重+引用"三件事，一层封装足够；框架会绑死向量库与 Embedding 实现 |
| **保留 Query 扩展的删除** | 它需要每次查询都调 LLM，成本高且账期不稳；当前评测集已能区分各档位 |
| **删除恋爱知识库而非并列保留** | 客服系统里出现恋爱内容本身就是事故；不是"用不上"，是"不能有" |
