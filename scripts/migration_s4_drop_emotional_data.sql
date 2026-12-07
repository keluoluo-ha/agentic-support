-- ============================================================================
-- 客服化重构 · 阶段 1 迁移脚本
-- 清理情感业务遗留的数据表 / 字段 / 向量集合 / 消息队列
--
-- ⚠️ 破坏性操作：会 DROP 表与集合，数据不可恢复。
--    执行前请确认已备份（mysqldump + pg_dump）。
--
-- 幂等性：全部使用 IF EXISTS，可重复执行，不会报错。
--
-- 执行：
--   mysql -u<user> -p<password> <db> < scripts/migration_s4_drop_emotional_data.sql
--   psql -h <host> -U <user> -d <pg_db> -f scripts/migration_s4_drop_emotional_data.pg.sql
-- ============================================================================


-- ---------------------------------------------------------------------------
-- 一、MySQL：删除情感业务数据表
-- ---------------------------------------------------------------------------

-- 咨询记录（情感咨询主表）
DROP TABLE IF EXISTS consultation_record;

-- 咨询回访记录
DROP TABLE IF EXISTS consultation_follow_up;

-- 情感画像表（阶段 1 已改为可插拔 Profile Provider，不再使用物理表）
DROP TABLE IF EXISTS emotion_profile;

-- 情感关怀事件处理日志（若旧版本按事件类型分表）
DROP TABLE IF EXISTS emotional_care_log;


-- ---------------------------------------------------------------------------
-- 二、MySQL：清理残留字段
-- ---------------------------------------------------------------------------

-- memory_long_term.emotion_tags —— 阶段 1 起 ORM 不再映射、代码不再写入
-- 注意：MySQL 8 不支持 IF EXISTS 形式的 DROP COLUMN，
--       下面用 information_schema 判断存储过程方式做幂等删除。
-- 若你的 MySQL 版本不支持存储过程，可手工执行或忽略报错。

DROP PROCEDURE IF EXISTS _drop_col_if_exists;

DELIMITER $$

CREATE PROCEDURE _drop_col_if_exists(
    IN p_table  VARCHAR(64),
    IN p_column VARCHAR(64)
)
BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = DATABASE()
          AND TABLE_NAME   = p_table
          AND COLUMN_NAME  = p_column
    ) THEN
        SET @ddl = CONCAT('ALTER TABLE `', p_table, '` DROP COLUMN `', p_column, '`');
        PREPARE stmt FROM @ddl;
        EXECUTE stmt;
        DEALLOCATE PREPARE stmt;
    END IF;
END$$

DELIMITER ;

CALL _drop_col_if_exists('memory_long_term', 'emotion_tags');

DROP PROCEDURE IF EXISTS _drop_col_if_exists;


-- ---------------------------------------------------------------------------
-- 三、PostgreSQL：删除恋爱知识库向量集合
-- ---------------------------------------------------------------------------
-- ⚠️ pgvector 的 LangChain 集合通常由多个表组成：
--      langchain_<collection>_embedding  （向量表）
--      langchain_<collection>_collection （集合元数据表）
--    本脚本只删这两个表，不碰其它集合（如 rag_knowledge / product_knowledge）。
--    请先执行 scripts/migration_s4_drop_emotional_data.pg.sql 检查实际表名。

-- 集合元数据表
DROP TABLE IF EXISTS langchain_love_knowledge_collection CASCADE;

-- 向量表
DROP TABLE IF EXISTS langchain_love_knowledge_embedding CASCADE;


-- ---------------------------------------------------------------------------
-- 四、RabbitMQ：删除情感关怀队列
-- ---------------------------------------------------------------------------
-- ⚠️ 阶段 1 任务书明确要求：「在用户确认前不删除服务端的旧队列」。
--    因此本节**默认注释掉**，确认后再启用。
--    新队列名：customer_care_ticket / customer_care_sla / customer_care_satisfaction

-- DELETE FROM rabbitmq_queue WHERE name IN (
--     'emotional_care_ticket',
--     'emotional_care_sla',
--     'emotional_care_satisfaction'
-- );


-- ---------------------------------------------------------------------------
-- 五、验证
-- ---------------------------------------------------------------------------
-- 执行后可用下面的语句确认清理结果（应全部返回 0 行）：

-- SELECT TABLE_NAME FROM information_schema.TABLES
--   WHERE TABLE_SCHEMA = DATABASE()
--     AND TABLE_NAME IN ('consultation_record','consultation_follow_up',
--                         'emotion_profile','emotional_care_log');

-- SELECT TABLE_NAME, COLUMN_NAME FROM information_schema.COLUMNS
--   WHERE TABLE_SCHEMA = DATABASE()
--     AND TABLE_NAME = 'memory_long_term'
--     AND COLUMN_NAME = 'emotion_tags';

-- -- MySQL
-- mysql -u<user> -p<password> -e "SHOW TABLES LIKE 'consultation%'; SHOW TABLES LIKE 'emotion%';"

-- -- PostgreSQL
-- psql -h <host> -U <user> -d <pg_db> -c "\dt langchain_love*"
