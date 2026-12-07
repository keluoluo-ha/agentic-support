-- ============================================================================
-- 客服化重构 · 阶段 1 迁移脚本（PostgreSQL / pgvector 部分）
-- 删除恋爱知识库向量集合
--
-- ⚠️ 破坏性操作：会 DROP 表，不可恢复。执行前请确认已备份（pg_dump）。
--    幂等性：使用 IF EXISTS，可重复执行。
--
-- 执行：
--   psql -h <host> -U <user> -d <pg_db> -f scripts/migration_s4_drop_emotional_data.pg.sql
-- ============================================================================


-- ---------------------------------------------------------------------------
-- 一、检查：当前库里有哪些 langchain_* 集合表
-- ---------------------------------------------------------------------------
-- 建议执行迁移前先跑这段，确认实际表名与你的环境一致：

-- SELECT table_name FROM information_schema.tables
--   WHERE table_schema = 'public'
--     AND table_name LIKE 'langchain_%'
--   ORDER BY table_name;

-- 典型输出（langchain-postgres 的命名规则）：
--   langchain_love_knowledge_collection
--   langchain_love_knowledge_embedding
--   langchain_product_knowledge_collection
--   langchain_product_knowledge_embedding
--   langchain_rag_knowledge_collection
--   langchain_rag_knowledge_embedding


-- ---------------------------------------------------------------------------
-- 二、删除恋爱知识库集合
-- ---------------------------------------------------------------------------

-- 集合元数据表
DROP TABLE IF EXISTS langchain_love_knowledge_collection CASCADE;

-- 向量表
DROP TABLE IF EXISTS langchain_love_knowledge_embedding CASCADE;


-- ---------------------------------------------------------------------------
-- 三、清理可能残留的孤儿向量
-- ---------------------------------------------------------------------------
-- 若之前手工往向量表插过数据、集合表已被删除，这里做一次兜底清理：

-- DELETE FROM langchain_love_knowledge_embedding
--   WHERE collection_id NOT IN (
--       SELECT id FROM langchain_love_knowledge_collection
--   );


-- ---------------------------------------------------------------------------
-- 四、验证
-- ---------------------------------------------------------------------------
-- 应返回 0 行：

-- SELECT table_name FROM information_schema.tables
--   WHERE table_schema = 'public'
--     AND table_name LIKE 'langchain_love_knowledge%';

-- psql -h <host> -U <user> -d <pg_db> -c "\dt langchain_*"
