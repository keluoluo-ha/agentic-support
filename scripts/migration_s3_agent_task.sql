-- 第三阶段迁移脚本：Agent 任务状态表
--
-- 说明：
--   1. 只新增表，不修改已有表；
--   2. 全部使用 IF NOT EXISTS，可重复执行；
--   3. app/db/session.py 的 create_tables() 也会幂等建这张表。
--
-- 执行：mysql -u<user> -p<password> <db> < scripts/migration_s3_agent_task.sql

CREATE TABLE IF NOT EXISTS agent_task (
    id               INT AUTO_INCREMENT PRIMARY KEY,
    task_id          VARCHAR(64) NOT NULL UNIQUE COMMENT '任务唯一ID',
    conversation_id  VARCHAR(255) NULL,
    user_id          VARCHAR(255) NULL,
    agent_name       VARCHAR(64)  NOT NULL DEFAULT 'CustomerServiceAgent',
    status           VARCHAR(32)  NOT NULL DEFAULT 'CREATED' COMMENT 'CREATED/RUNNING/SUCCESS/FAILED/CANCELLED',
    current_step     INT          NOT NULL DEFAULT 0,
    total_tokens     INT          NOT NULL DEFAULT 0,
    elapsed_ms       DOUBLE       NOT NULL DEFAULT 0,
    error_code       VARCHAR(64)  NULL,
    error_message    TEXT         NULL,
    result_summary   TEXT         NULL,
    created_at       DATETIME     DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
    updated_at       DATETIME     DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间',
    INDEX idx_agent_task_conversation (conversation_id),
    INDEX idx_agent_task_user (user_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='Agent任务状态';
