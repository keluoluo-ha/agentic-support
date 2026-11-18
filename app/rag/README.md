# RAG 统一检索层

> 第七阶段（任务书第七阶段）交付物。位置：`app/rag/retriever.py`

## 交付内容

| 任务书要求 | 状态 |
|---|---|
| 7.1 统一检索层（消除三套重复实现） | ✅ |
| 7.2 相似度阈值（自适应） | ✅ |
| 7.3 去重 | ✅ |
| 7.4 引用标注 | ✅ |
| 7.5 评测集扩充到 30~50 条 | ✅（39 条） |

## 一、为什么要统一

第一阶段审查发现项目里有**三套各写各的**检索逻辑：

| 位置 | 实现 | 阈值 | 去重 | status 过滤 | 引用 |
|---|---|---|---|---|---|
| `app/rag/love_eval.py` | 自定义 `StatusThresholdRetriever` | ✅ | ❌ | ✅ | ❌ |
| `app/tools/RAGSearchTool.py` | `MultiQueryRetriever` + k=3 | ❌ | ❌ | ❌ | ❌ |
| `app/rag/love_rag.py` | 只建索引，不检索 | — | — | — | — |

**最致命的问题**：生产链路（`RAGSearchTool`）的检索质量**低于**离线评测测的那套
—— 评测结论对生产链路**不成立**。而且 `relationship_advice` Skill 明确要求
"标注来源"，检索结果却根本没有来源标记。

现在三者收敛成一个入口 `UnifiedRetriever`，**评测链路直接跑生产代码**。

## 二、检索流程

```
query
  │
  ├─① 多集合检索      love_knowledge + rag_knowledge（各取 top_k 条）
  │                   status 过滤下推到 PostgreSQL 端（JSONB 过滤）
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
[1] 来源：恋爱知识库 / 恋爱常见问题和回答 - 恋爱篇.md / 第3节
先冷静情绪，可暂时离开现场或做几次深呼吸。之后真诚倾听对方诉求……

[2] 来源：产品知识库 / 产品FAQ.md / 第2节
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

## 三、可测试性

`UnifiedRetriever` 的 `stores` 参数接受任何实现
`similarity_search_with_score(query, k, filter)` 的对象 ——
所以**可以用假向量库离线测试，零真实调用、零数据库依赖**。

```python
retriever = UnifiedRetriever(stores={"love_knowledge": FakeVectorStore([...])})
```

生产环境不传 `stores`，会懒加载默认的两个集合。

## 四、评测集扩充（25 → 39 条）

| 题型 | 原 | 现 | 说明 |
|---|---|---|---|
| A-语义模糊 | 5 | 8 | 无明确关键词，靠语义匹配 |
| B-多关键词 | 5 | 8 | 需要命中多个关键词 |
| C-短query | 5 | 8 | 极短 query（"家务谁做"、"钱怎么管"） |
| D-HardNegative | 5 | 7 | 语义相近但状态/主题不同 |
| E-口语噪声 | 5 | 8 | 口语化、含网络用语、含 emoji 倾向 |

| 状态分布 | 原 | 现 |
|---|---|---|
| 单身 | 7 | 12 |
| 恋爱 | 10 | 14 |
| 已婚 | 8 | 13 |

新增用例的 goldKeywords 都对照 `app/rag/love_docs/` 的**实际文档内容**核对过，
不是凭空写的。

## 五、评测链路改造

`app/rag/love_eval.py` 改为直接调 `UnifiedRetriever`：

- 删掉自实现的 `StatusThresholdRetriever`（重复实现）；
- 删掉 `MultiQueryRetriever`（LLM Query 扩展）—— 它需要真实 LLM 调用，
  而且与统一检索层的设计冲突；
- 消融档位改为：`Baseline-0 纯向量` / `Baseline-1 +自适应阈值` /
  `Baseline-2 +status过滤` / `Full +去重+引用`；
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

当前 `ai_agent_support` 库里的向量集合是空的（`vector` 扩展已装，但没有任何
`langchain_*` 表）。需要重建：

```bash
python -m app.rag.love_rag          # 重建 love_knowledge
python -m app.rag.vector_store       # 重建 rag_knowledge（产品 FAQ）
```

> ⚠️ 需要 DashScope Embedding 可用（当前账号欠费，调用会失败）。
> `love_knowledge` 有 15 个问答小节（单身 5 / 恋爱 5 / 已婚 5）。

## 八、测试

```bash
python -m pytest tests/test_rag_retriever.py tests/test_rag_eval.py -v
```

| 文件 | 用例 | 覆盖 |
|---|---|---|
| `test_rag_retriever.py` | 27 | 阈值/去重/多集合/引用/工具接入（假向量库） |
| `test_rag_eval.py` | 15 | 评测集质量约束 + 评测链路（假向量库） |

**全部离线，零真实调用。**

## 九、设计取舍

| 决策 | 理由 |
|---|---|
| **统一到一套检索实现** | 评测结论必须对生产链路成立，否则评测无意义 |
| **自适应阈值而非固定阈值** | 固定高阈值会"该答却拒答"；固定低阈值会引入噪声 |
| **去重用内容指纹而非 URL/id** | 同一内容常被切成多块；跨集合也会重复 |
| **检索不到就明说** | Skill 明确要求"检索不到就说检索不到，不要拼凑" |
| **不引入 RAG 框架**（LlamaIndex 等） | 需求是"阈值+去重+引用"三件事，一层封装足够；框架会绑死向量库与 Embedding 实现 |
| **保留 Query 扩展的删除** | 它需要每次查询都调 LLM，成本高且账期不稳；当前 39 条评测集已能区分各档位 |
