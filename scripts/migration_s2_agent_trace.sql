-- 第二阶段迁移脚本：Agent 执行轨迹
-- 说明：
--   1. 只新增表，不修改项目已有的 5 张业务表；
--   2. 全部使用 IF NOT EXISTS，可重复执行；
--   3. app/db/session.py 的 create_tables() 也会幂等建这两张表，
--      本脚本用于「不改代码直接给已有数据库补表」的场景。
--
-- 执行：mysql -u<user> -p<password> <db> < scripts/migration_s2_agent_trace.sql

CREATE TABLE IF NOT EXISTS agent_trace (
    id                  INT AUTO_INCREMENT PRIMARY KEY,
    task_id             VARCHAR(64)  NOT NULL COMMENT '任务唯一ID',
    conversation_id     VARCHAR(255) NULL,
    user_id             VARCHAR(255) NULL,
    agent_name          VARCHAR(64)  NOT NULL DEFAULT 'CustomerServiceAgent',
    status              VARCHAR(32)  NOT NULL DEFAULT 'RUNNING',
    skill_names         TEXT         NULL COMMENT '本次加载的Skill，逗号分隔',
    step_count          INT          NOT NULL DEFAULT 0,
    tool_call_count     INT          NOT NULL DEFAULT 0,
    tool_error_count    INT          NOT NULL DEFAULT 0,
    prompt_tokens       INT          NOT NULL DEFAULT 0,
    completion_tokens   INT          NOT NULL DEFAULT 0,
    total_tokens        INT          NOT NULL DEFAULT 0,
    elapsed_ms          DOUBLE       NOT NULL DEFAULT 0,
    error_code          VARCHAR(64)  NULL,
    error_message       TEXT         NULL,
    trace_json          TEXT         NOT NULL COMMENT '完整轨迹JSON',
    created_at          DATETIME     DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
    INDEX idx_agent_trace_task_id (task_id),
    INDEX idx_agent_trace_conversation (conversation_id),
    INDEX idx_agent_trace_user (user_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='Agent执行轨迹';

CREATE TABLE IF NOT EXISTS agent_tool_call (
    id              INT AUTO_INCREMENT PRIMARY KEY,
    task_id         VARCHAR(64) NOT NULL,
    tool_call_id    VARCHAR(64) NOT NULL DEFAULT '',
    tool_name       VARCHAR(64) NOT NULL,
    status          VARCHAR(32) NOT NULL DEFAULT 'OK',
    error_code      VARCHAR(64) NULL,
    error_category  VARCHAR(64) NULL,
    error_message   TEXT        NULL,
    args_summary    TEXT        NULL,
    result_summary  TEXT        NULL,
    elapsed_ms      DOUBLE      NOT NULL DEFAULT 0,
    attempt         INT         NOT NULL DEFAULT 1,
    created_at      DATETIME    DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
    INDEX idx_tool_call_task (task_id),
    INDEX idx_tool_call_name (tool_name)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='Agent工具调用记录';
