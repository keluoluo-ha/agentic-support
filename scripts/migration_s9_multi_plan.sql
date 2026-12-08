-- ============================================================================
-- 客服化重构 · 阶段 9 迁移脚本
-- 多 Agent 协作：为 agent_task / agent_trace 增加计划状态字段
--
-- 新增字段：
--   agent_task.plan_status      计划级状态（PLANNED/RUNNING/WAITING/COMPLETED/...）
--   agent_task.plan_version     计划版本号（每次修订 +1）
--   agent_task.plan_json        计划快照（JSON，供 WAITING 续跑时恢复）
--   agent_trace.plan_version    计划版本号（与计划修订对应）
--
-- 幂等性：全部使用 information_schema 判断列是否存在，可重复执行。
--
-- **注意**：本脚本只做 ADD COLUMN，不删任何列、不改任何现有数据。
--         旧项目仍在用这些表，迁移是纯增量的。
--
-- 执行：
--   mysql -u<user> -p<password> <db> < scripts/migration_s9_multi_plan.sql
-- ============================================================================


-- ---------------------------------------------------------------------------
-- 一、辅助存储过程：列存在则跳过
-- ---------------------------------------------------------------------------

DROP PROCEDURE IF EXISTS _add_col_if_not_exists;

DELIMITER $$

CREATE PROCEDURE _add_col_if_not_exists(
    IN p_table  VARCHAR(64),
    IN p_column VARCHAR(64),
    IN p_ddl    VARCHAR(512)
)
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = DATABASE()
          AND TABLE_NAME   = p_table
          AND COLUMN_NAME  = p_column
    ) THEN
        SET @ddl = p_ddl;
        PREPARE stmt FROM @ddl;
        EXECUTE stmt;
        DEALLOCATE PREPARE stmt;
    END IF;
END$$

DELIMITER ;


-- ---------------------------------------------------------------------------
-- 二、agent_task：计划状态字段
-- ---------------------------------------------------------------------------
-- 为什么计划快照放 agent_task 而不是新建表
-- ----------------------------------------
-- 计划是**一次任务**的属性，不是"轨迹"的属性 ——
-- 轨迹是只追加的流水，计划的**当前状态**是快照（一件事只有一个当前值）。
-- 放同一张表，续跑时按 task_id 取一行就够了。

CALL _add_col_if_not_exists(
    'agent_task', 'plan_status',
    'ALTER TABLE `agent_task` ADD COLUMN `plan_status` VARCHAR(32) NULL COMMENT ''计划级状态（PLANNED/RUNNING/WAITING/COMPLETED/PARTIAL/FAILED/CANCELLED）'' AFTER `status`'
);

CALL _add_col_if_not_exists(
    'agent_task', 'plan_version',
    'ALTER TABLE `agent_task` ADD COLUMN `plan_version` INT NULL COMMENT ''计划版本号（每次修订+1）'' AFTER `plan_status`'
);

CALL _add_col_if_not_exists(
    'agent_task', 'plan_json',
    'ALTER TABLE `agent_task` ADD COLUMN `plan_json` MEDIUMTEXT NULL COMMENT ''计划快照JSON（WAITING续跑时用于恢复）'' AFTER `plan_version`'
);


-- ---------------------------------------------------------------------------
-- 三、agent_trace：计划版本号
-- ---------------------------------------------------------------------------
-- Trace 里已经有 plan_version 字段的**承载**（trace_json 内的 TraceStep），
-- 这一列是为了让"按版本查轨迹"不必解析 JSON。

CALL _add_col_if_not_exists(
    'agent_trace', 'plan_version',
    'ALTER TABLE `agent_trace` ADD COLUMN `plan_version` INT NULL COMMENT ''计划版本号（与计划修订对应）'' AFTER `status`'
);


-- ---------------------------------------------------------------------------
-- 四、索引
-- ---------------------------------------------------------------------------
-- 查"哪些任务在等确认"是阶段 9.3 之后最常见的运维查询：
--   SELECT * FROM agent_task WHERE plan_status = 'WAITING';
-- 没有索引的话，这条查询在任务表变大后会全表扫。

DROP PROCEDURE IF EXISTS _add_index_if_not_exists;

DELIMITER $$

CREATE PROCEDURE _add_index_if_not_exists(
    IN p_table VARCHAR(64),
    IN p_index VARCHAR(64),
    IN p_ddl   VARCHAR(512)
)
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.STATISTICS
        WHERE TABLE_SCHEMA = DATABASE()
          AND TABLE_NAME   = p_table
          AND INDEX_NAME   = p_index
    ) THEN
        SET @ddl = p_ddl;
        PREPARE stmt FROM @ddl;
        EXECUTE stmt;
        DEALLOCATE PREPARE stmt;
    END IF;
END$$

DELIMITER ;

CALL _add_index_if_not_exists(
    'agent_task', 'idx_agent_task_plan_status',
    'CREATE INDEX `idx_agent_task_plan_status` ON `agent_task` (`plan_status`)'
);

CALL _add_index_if_not_exists(
    'agent_trace', 'idx_agent_trace_plan_version',
    'CREATE INDEX `idx_agent_trace_plan_version` ON `agent_trace` (`plan_version`)'
);

DROP PROCEDURE IF EXISTS _add_col_if_not_exists;
DROP PROCEDURE IF EXISTS _add_index_if_not_exists;


-- ---------------------------------------------------------------------------
-- 五、验证
-- ---------------------------------------------------------------------------

-- SELECT COLUMN_NAME, COLUMN_TYPE, IS_NULLABLE
--   FROM information_schema.COLUMNS
--  WHERE TABLE_SCHEMA = DATABASE()
--    AND TABLE_NAME IN ('agent_task', 'agent_trace')
--    AND COLUMN_NAME IN ('plan_status', 'plan_version', 'plan_json');
--
-- 历史数据的 plan_status / plan_version 是 NULL —— 那是 Single 模式的旧记录，
-- 没有计划概念，NULL 是正确的语义，不要回填成 'PLANNED'。
-- SELECT COUNT(*) FROM agent_task WHERE plan_status IS NOT NULL;
