-- ============================================================================
-- 客服化重构 · 阶段 5 迁移脚本
-- Multi-Agent 基础设施：为 agent_task / agent_trace 增加任务层级字段
--
-- 新增字段：
--   agent_task.root_task_id    根任务ID（Multi-Agent 聚合用）
--   agent_task.parent_task_id  父级任务ID
--   agent_trace.root_task_id   根任务ID（Multi-Agent 聚合用）
--   agent_trace.parent_task_id 父级任务ID
--
-- 幂等性：全部使用 information_schema 判断列是否存在，可重复执行。
--
-- 执行：
--   mysql -u<user> -p<password> <db> < scripts/migration_s5_multi_agent.sql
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
-- 二、agent_task：任务层级字段
-- ---------------------------------------------------------------------------

CALL _add_col_if_not_exists(
    'agent_task', 'root_task_id',
    'ALTER TABLE `agent_task` ADD COLUMN `root_task_id` VARCHAR(64) NULL COMMENT ''根任务ID（Multi-Agent 聚合用）'' AFTER `agent_name`'
);

CALL _add_col_if_not_exists(
    'agent_task', 'parent_task_id',
    'ALTER TABLE `agent_task` ADD COLUMN `parent_task_id` VARCHAR(64) NULL COMMENT ''父级任务ID'' AFTER `root_task_id`'
);


-- ---------------------------------------------------------------------------
-- 三、agent_trace：轨迹层级字段
-- ---------------------------------------------------------------------------

CALL _add_col_if_not_exists(
    'agent_trace', 'root_task_id',
    'ALTER TABLE `agent_trace` ADD COLUMN `root_task_id` VARCHAR(64) NULL COMMENT ''根任务ID（Multi-Agent 聚合用）'' AFTER `agent_name`'
);

CALL _add_col_if_not_exists(
    'agent_trace', 'parent_task_id',
    'ALTER TABLE `agent_trace` ADD COLUMN `parent_task_id` VARCHAR(64) NULL COMMENT ''父级任务ID'' AFTER `root_task_id`'
);


-- ---------------------------------------------------------------------------
-- 四、索引
-- ---------------------------------------------------------------------------
-- 按根任务聚合是 Multi-Agent 的核心查询路径，必须有索引。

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
    'agent_task', 'idx_agent_task_root',
    'CREATE INDEX `idx_agent_task_root` ON `agent_task` (`root_task_id`)'
);

CALL _add_index_if_not_exists(
    'agent_trace', 'idx_agent_trace_root',
    'CREATE INDEX `idx_agent_trace_root` ON `agent_trace` (`root_task_id`)'
);

DROP PROCEDURE IF EXISTS _add_col_if_not_exists;
DROP PROCEDURE IF EXISTS _add_index_if_not_exists;


-- ---------------------------------------------------------------------------
-- 五、回填历史数据
-- ---------------------------------------------------------------------------
-- 历史记录没有 root_task_id，按根任务聚合时它们会"消失"。
-- Single Agent 模式下 root_task_id == task_id，回填即可让历史数据可查。

UPDATE `agent_task`
   SET `root_task_id` = `task_id`
 WHERE `root_task_id` IS NULL;

UPDATE `agent_trace`
   SET `root_task_id` = `task_id`
 WHERE `root_task_id` IS NULL;


-- ---------------------------------------------------------------------------
-- 六、验证
-- ---------------------------------------------------------------------------

-- SELECT COLUMN_NAME, COLUMN_TYPE, IS_NULLABLE
--   FROM information_schema.COLUMNS
--  WHERE TABLE_SCHEMA = DATABASE()
--    AND TABLE_NAME IN ('agent_task', 'agent_trace')
--    AND COLUMN_NAME IN ('root_task_id', 'parent_task_id');

-- 应无 NULL（回填后）
-- SELECT COUNT(*) FROM agent_task WHERE root_task_id IS NULL;
-- SELECT COUNT(*) FROM agent_trace WHERE root_task_id IS NULL;
