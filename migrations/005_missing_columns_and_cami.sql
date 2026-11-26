-- ══════════════════════════════════════════════════════════════
-- 005 — Columnas que el código usa y faltaban en 001, + proyecto Cami
--   lyra_users.active_personality    (memory_manager.update_user_personality)
--   lyra_conversations.final_data    (memory_manager.update_conversation_final_data)
-- Sin IF NOT EXISTS: MySQL 8 no lo soporta en ADD COLUMN (MariaDB sí). Aplicar una sola vez.
-- ══════════════════════════════════════════════════════════════

USE lyra_db;

ALTER TABLE lyra_users
    ADD COLUMN active_personality VARCHAR(50) NULL AFTER trust_level;

ALTER TABLE lyra_conversations
    ADD COLUMN final_data JSON NULL AFTER last_message_at;

INSERT IGNORE INTO lyra_projects (slug, name, is_active)
VALUES ('cami', 'Cami', 1);
