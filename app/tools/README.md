# 统一工具注册表与权限治理

> 第五阶段（任务书第八阶段）交付物。位置：`app/tools/registry.py`、`app/tools/tool_collection.py`
>
> **2026-12 客服化改造**：角色由 `visitor/member/developer` 更名为
> `customer/agent/admin`；**`terminal` 工具彻底移除**（经用户确认），
> `app/tools/TerminalOperationTool.py` 一并删除。

## 交付内容

| 任务书要求 | 状态 |
|---|---|
| 8.1 工具注册表（统一元数据管理） | ✅ |
| 8.2 工具权限控制（按角色/会话声明） | ✅ |
| 8.3 文件类工具越权修复 | ✅ |
| 8.4 工具调用审计 | ✅ |
| **移除 `terminal` 工具**（客服场景不需要任意命令执行） | ✅ |

## 一、工具元数据

原来工具只是一串 `ToolCollection(BaseTool, ...)`，没有元数据。现在每个工具都有结构化描述：

```python
ToolMetadata(
    name="pdf_generate",
    category="file",           # time/search/knowledge/interaction/file/execution
    read_only=False,           # 是否只读
    timeout=60.0,              # 超时（秒）
    min_role="agent",          # 最低角色
    risk="medium",             # low/medium/high
    tags=[],
)
```

`DEFAULT_METADATA` 表为内置工具登记了默认元数据；自定义工具走兜底逻辑（`min_role=customer`）。

> **无 `terminal` 条目** —— 该工具已从项目中彻底移除。

## 二、角色权限模型

按用户确认的方案：**按角色/会话声明**。

| 角色 | 可用工具 | 说明 |
|---|---|---|
| `customer`（默认） | 时间、搜索、知识库、抓网页、提问、结束 | 纯只读咨询 |
| `agent` | customer + 文件读写、PDF 生成、资源下载 | 客服坐席 |
| `admin` | agent（**无终端命令权限**） | 管理员 |

> 旧常量名保留为过渡别名：`ROLE_VISITOR = ROLE_CUSTOMER`、
> `ROLE_MEMBER = ROLE_AGENT`、`ROLE_DEVELOPER = ROLE_ADMIN`。

### 两层保护

**① 可见性层（主要手段）**

```python
tools.set_role(ROLE_CUSTOMER)
tools.to_params()   # -> 给模型的 function calling 参数里根本不含 file_operation
```

越权工具**模型看不到**，比"看到了但被拒绝"更安全 —— 也不会浪费 token。

**② 执行层（纵深防御）**

```python
await tools.execute("pdf_generate", {...})   # role=customer -> ToolPermissionError
```

模型可能"幻觉"出工具名，或历史消息里残留越权调用，所以执行侧也要拦一道。

> 两层都抛 `AgentError` 子类，会被第二阶段的异常分类转成 Observation 回灌给模型
> （模型会收到"该操作被安全策略拒绝，请不要重试"）。

### 可扩展性

不在任何角色表里的工具（自定义/第三方/测试工具），按元数据的 `min_role` 判定，
保证"新加工具不会因为忘了配角色表而永远不可达"。

> 曾经踩坑：最初实现里角色表是**白名单**语义，导致测试用的 `slow_tool` 直接不可达。
> 现在改成"表内按表判定，表外按 min_role 判定"。

## 三、文件类工具安全加固（修复 P0）

第一阶段审查发现的 P0 越权：

> 原 `FileOperationTool.root_dir` 默认是 `.`（项目根），且无任何敏感文件拦截
> → 模型可以直接读到项目根下的 `.env`（含 API Key、数据库口令）。

### 三层防护

**① 工作目录隔离**

| 工具 | 输出/根目录 |
|---|---|
| `file_operation` | `<项目根>/workspace` |
| `pdf_generate` | `<项目根>/workspace/pdf_reports` |
| `resource_download` | `<项目根>/workspace/downloads` |

源码、配置、密钥全部在工作目录之外，**物理上不可达**。

**② 敏感文件黑名单**（即便显式指定 `root_dir` 指到项目根也生效）

- 文件名：`.env` / `.env.local` / `id_rsa` / `credentials` / `master.key` / `.netrc` / `.pgpass` …
- 扩展名：`.key` / `.pem` / `.pfx` / `.p12` / `.jks` / `.keystore` / `.ppk` / `.asc` …
- 目录名：`.git` / `.ssh` / `.aws` / `.azure` / `.gnupg` / `.docker` / `secrets` …

**③ 路径逃逸防护**

- 绝对路径直接拒绝（只允许相对路径）
- `.resolve()` + `relative_to()` 校验，`../` 穿越无效

### 实测验证

```
[已阻断] ../.env            -> path escapes the allowed workspace
[已阻断] C:/Windows/win.ini -> 只允许使用工作目录内的相对路径
[已阻断] .git/config
[已阻断] .env
[已阻断] id_rsa
[已阻断] server.pem
[已阻断] ../.ssh/id_rsa
[已允许] workspace/demo.txt  -> hello
```

### 额外加固

`ResourceDownloadTool` 拒绝下载可执行/脚本类文件（`.exe` / `.sh` / `.bat` / `.ps1` / `.jar` …），
避免"下载即落地可执行文件"。

## 四、工具审计（8.4）

`AgentExecutionState.tool_audit()` 按工具名聚合：

```python
{
  "web_search": {
    "tool_name": "web_search",
    "calls": 3, "errors": 1,
    "success_rate": 0.6667,
    "avg_ms": 233.33, "max_ms": 400.0,
    "error_codes": {"TOOL_NETWORK": 1},
  }
}
```

给 S8 评测、S9 失败归因提供"哪个工具最常出问题"的视角。

## 五、会话角色的传递与落库

```
HTTP ?role=customer
   -> normalize_role()        非法值降级为 customer（不放大权限）
   -> CustomerServiceAgent(role=...)
   -> ToolCollection(role=...)
   -> Trace.session_role
   -> MySQL agent_trace.session_role
```

> **注意**：阶段 2 将移除对请求参数 `role` 的信任 —— 鉴权接入前角色固定为最低权限。

`agent_trace.session_role` 列通过幂等 ALTER 迁移添加
（`create_all` 不会给已存在的表加列，所以单独做了 `_ensure_session_role_column()`）。

## 六、顺带修正的工具名不一致

第一阶段发现 Skill 声明的工具名与实际工具名对不上：

| Skill 里写的 | 实际工具名 |
|---|---|
| `search_web` | `web_search` |
| `rag_search` | `knowledge_base` |
| `pdf_generation` | `pdf_generate` |
| `terminal_operation` | `terminal`（**已移除**） |

S5 一并修正了 4 个 `skill.yaml` 与 4 个 `instructions.md`。

> 这个不一致的实际后果：模型按 Skill 指令去调 `rag_search`，
> 但工具列表里没有这个名字 → 只能靠"未知工具"兜底走弯路。

## 七、测试

```bash
python -m pytest tests/test_tool_registry.py tests/test_tool_audit.py \
                 tests/test_tool_role_api.py tests/test_tool_role_audit.py -v
```

| 文件 | 覆盖 |
|---|---|
| `test_tool_registry.py` | 注册表元数据、角色过滤、执行层权限、文件安全、**terminal 完全不可达** |
| `test_tool_audit.py` | 审计统计 |
| `test_tool_role_api.py` | API 层角色透传与非法值降级 |
| `test_tool_role_audit.py` | 角色落库 |

## 八、设计取舍

| 决策 | 理由 |
|---|---|
| 权限做成角色白名单而非逐工具开关 | 10 个工具逐个配开关容易配错；角色只有 3 个，认知负担小 |
| 越权工具从 `to_params()` 里剔除而非运行时拒绝 | 模型看不到 = 不会浪费 token 去试错，也更安全 |
| 自定义工具按 `min_role` 兜底 | 避免"新加工具忘了配表就不可达"的坑 |
| 文件工具输出统一到 `workspace/` | 单一可写根目录，比每个工具各配各的更容易审计 |
| 不引入权限框架（如 Casbin） | 3 个角色、10 个工具，一份常量表足够；引入框架是过度设计 |
| **彻底移除 `terminal` 而非降级为 admin 权限** | 客服场景无此需求；保留它等于给模型一条任意命令执行通道，风险远大于收益 |
