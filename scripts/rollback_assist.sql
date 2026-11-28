-- Rollback for Phase 4. Turn the browser_assist flag off first (that alone removes the
-- feature); run this only to delete the data:  sqlite3 tailorbird.db < scripts/rollback_assist.sql
DROP TABLE IF EXISTS assist_mapping;
DROP TABLE IF EXISTS assist_event;
DROP TABLE IF EXISTS assist_session;
DROP TABLE IF EXISTS assist_profile_event;
DROP TABLE IF EXISTS assist_device;
