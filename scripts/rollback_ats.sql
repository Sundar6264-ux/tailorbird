-- Rollback for Phase 3. Turning direct_apply and every direct_apply_<provider> flag
-- off is the normal rollback and needs no database change (applications fall back to
-- "finish on the employer site"). Run this only to remove the data:
--   sqlite3 tailorbird.db < scripts/rollback_ats.sql
-- Applications and their states are not touched; a submitted application stays submitted.
DROP TABLE IF EXISTS ats_webhook_event;
DROP TABLE IF EXISTS submission_attempt;
DROP TABLE IF EXISTS submission_authorization;
DROP TABLE IF EXISTS application_field_value;
DROP TABLE IF EXISTS application_form;
DROP TABLE IF EXISTS ats_credential;
