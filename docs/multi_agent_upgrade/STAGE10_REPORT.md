# 阶段 10 报告：安全、监控与部署

## 完成内容

- 增加 `app/auth/`：支持 JWT 与静态 Bearer token，提供用户/角色身份上下文；缺少、过期或签名无效的 token 返回带 `WWW-Authenticate: Bearer` 的 401。生产环境启动时拒绝 `AUTH_DISABLED=true`。
- 请求控制器使用鉴权上下文取身份，不再信任客户端 body/query 中的 `userId`、`role`；文件 PDF 路由增加 agent/admin 权限限制。
- 增加 MySQL 运行态实现：Agent run snapshot、tool checkpoint、一次性确认凭据原子消费，以及依赖 agent_task 状态的跨进程取消标记。
- 增加 metrics 管理接口：overview、tasks、latency、tools、errors，管理角色专用。
- 新增 CI workflow，运行离线单测与 mock 回归 gate；`hard_fail_conditions` 独立于 Judge 分数，一旦命中即阻断。
- 新增 `scripts/migration_s10_runtime_state.sql`，仅创建运行态表，不修改或删除旧表数据；helper procedure 采用版本化名称，不执行 `DROP`。

## 配置

- 默认 `STORAGE_BACKEND=memory`，与本地开发、既有单进程行为兼容。
- 多副本部署需设置 `STORAGE_BACKEND=mysql`，并配置数据库连接；执行 `migration_s10_runtime_state.sql` 后再启动服务。
- 鉴权至少配置 `AUTH_JWT_SECRET` 或 `AUTH_STATIC_TOKENS`。生产环境不得关闭鉴权。

## 验证

- 阶段 10 定向测试覆盖 Bearer 解析、JWT 过期/签名、401 格式、生产启动断言、metrics 管理权限和存储 selector。
- 全量测试结果：928 passed，8 skipped（pytest）。
- 离线 mock gate 用于验证确定性评测链路与硬失败判定，不代表真实模型质量。本地运行 `local_s10_gate` 得到 30 个用例规则通过率 0.60、硬失败 0；报告判定通过是因为未配置最低通过率阈值。真实模型评测应在有凭据环境使用 `--agent-mode real`，并用已审阅的基线配合 `--min-pass-rate`。

## 运维边界

- MySQL 真实并发与跨 worker 集成验证需要可用的 MySQL 服务；离线 CI 不伪装成完成了真实数据库并发验证。
- metrics 使用现有任务/trace/audit 数据聚合，部署后的保留周期和告警阈值由运行环境配置。
