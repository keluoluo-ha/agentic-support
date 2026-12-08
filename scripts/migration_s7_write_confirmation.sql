-- ============================================================================
-- 客服化重构 · 阶段 7 迁移脚本
-- 写操作确认：为 business_audit_log 增加确认凭据字段
--
-- 新增字段：
--   business_audit_log.confirmation_token  确认凭据ID（写操作必填）
--
-- 为什么需要独立字段（而不是塞进 detail_json）：
--   审计里最常见的查询是"某张确认凭据对应了哪些操作" ——
--   那是**按凭据聚合**的查询，需要索引。埋在 JSON 里只能全表扫。
--
-- 幂等性：全部使用 information_schema 判断列是否存在，可重复执行。
--
-- 执行：
--   mysql -u<user> -p<password> <db> < scripts/migration_s7_write_confirmation.sql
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
-- 二、business_audit_log：确认凭据字段
-- ---------------------------------------------------------------------------

CALL _add_col_if_not_exists(
    'business_audit_log', 'confirmation_token',
    'ALTER TABLE `business_audit_log` ADD COLUMN `confirmation_token` VARCHAR(64) NULL COMMENT ''确认凭据ID（写操作必填）'' AFTER `detail_json`'
);


-- ---------------------------------------------------------------------------
-- 三、索引
-- ---------------------------------------------------------------------------
-- 按凭据查审计是写操作追溯的主路径。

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
    'business_audit_log', 'idx_biz_audit_confirmation',
    'CREATE INDEX `idx_biz_audit_confirmation` ON `business_audit_log` (`confirmation_token`)'
);


DROP PROCEDURE IF EXISTS _add_col_if_not_exists;
DROP PROCEDURE IF EXISTS _add_index_if_not_exists;
