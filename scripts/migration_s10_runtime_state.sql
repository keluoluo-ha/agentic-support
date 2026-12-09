-- ============================================================================
-- 阶段 10：多进程运行态持久化（MySQL）
-- 仅新增运行态表与索引，不删除、不改写现有业务数据。
-- 可重复执行；适用于 MySQL 8.0。
-- ============================================================================

DELIMITER $$
CREATE PROCEDURE _s10_runtime_state_v1_create_table_if_missing(IN p_table VARCHAR(64), IN p_ddl TEXT)
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.TABLES
        WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = p_table
    ) THEN
        SET @s10_ddl = p_ddl;
        PREPARE s10_stmt FROM @s10_ddl;
        EXECUTE s10_stmt;
        DEALLOCATE PREPARE s10_stmt;
    END IF;
END$$
DELIMITER ;

CALL _s10_runtime_state_v1_create_table_if_missing('agent_run_state',
'CREATE TABLE `agent_run_state` (
  `id` INT NOT NULL AUTO_INCREMENT,
  `run_id` VARCHAR(64) NOT NULL,
  `chat_id` VARCHAR(255) NULL,
  `user_id` VARCHAR(255) NULL,
  `task_id` VARCHAR(64) NULL,
  `state` VARCHAR(32) NOT NULL DEFAULT ''IDLE'',
  `steps` INT NOT NULL DEFAULT 0,
  `memory_json` TEXT NULL,
  `pending_tool_calls_json` TEXT NULL,
  `execution_json` TEXT NULL,
  `trace_json` MEDIUMTEXT NULL,
  `created_at` DOUBLE NOT NULL DEFAULT 0,
  `updated_at` DOUBLE NOT NULL DEFAULT 0,
  PRIMARY KEY (`id`), UNIQUE KEY `uq_agent_run_state_run_id` (`run_id`),
  KEY `idx_run_state_user` (`user_id`), KEY `idx_run_state_task` (`task_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4');

CALL _s10_runtime_state_v1_create_table_if_missing('agent_checkpoint',
'CREATE TABLE `agent_checkpoint` (
  `id` INT NOT NULL AUTO_INCREMENT,
  `task_id` VARCHAR(64) NOT NULL,
  `step_id` VARCHAR(64) NOT NULL DEFAULT '''',
  `tool_call_id` VARCHAR(64) NOT NULL DEFAULT '''',
  `tool_name` VARCHAR(64) NOT NULL,
  `fingerprint` VARCHAR(64) NOT NULL,
  `args_summary` TEXT NULL,
  `result_summary` TEXT NULL,
  `result_text` TEXT NULL,
  `elapsed_ms` DOUBLE NOT NULL DEFAULT 0,
  `completed_at` DOUBLE NOT NULL DEFAULT 0,
  PRIMARY KEY (`id`), KEY `idx_checkpoint_task` (`task_id`),
  KEY `idx_checkpoint_fingerprint` (`fingerprint`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4');

CALL _s10_runtime_state_v1_create_table_if_missing('agent_confirmation',
'CREATE TABLE `agent_confirmation` (
  `id` INT NOT NULL AUTO_INCREMENT,
  `token` VARCHAR(64) NOT NULL,
  `user_id` VARCHAR(255) NULL,
  `action` VARCHAR(64) NOT NULL,
  `target` VARCHAR(255) NULL,
  `params_digest` VARCHAR(64) NULL,
  `params_summary` VARCHAR(255) NULL,
  `status` VARCHAR(32) NOT NULL DEFAULT ''PENDING'',
  `task_id` VARCHAR(64) NULL,
  `root_task_id` VARCHAR(64) NULL,
  `conversation_id` VARCHAR(255) NULL,
  `created_at` DOUBLE NOT NULL DEFAULT 0,
  `expires_at` DOUBLE NOT NULL DEFAULT 0,
  `confirmed_at` DOUBLE NULL,
  `consumed_at` DOUBLE NULL,
  PRIMARY KEY (`id`), UNIQUE KEY `uq_agent_confirmation_token` (`token`),
  KEY `idx_confirmation_user` (`user_id`), KEY `idx_confirmation_action` (`action`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4');

-- Helper procedure 使用版本化名称保留，避免迁移脚本执行 DROP 操作。
-- agent_task.status 使用既有字段保存 CANCEL_REQUESTED，取消句柄不新增表/字段。
-- 确认运行态表：
-- SHOW TABLES LIKE 'agent_run_state';
-- SHOW TABLES LIKE 'agent_checkpoint';
-- SHOW TABLES LIKE 'agent_confirmation';
