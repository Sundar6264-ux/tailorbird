-- Rollback for Phase 2 (Workspace tables). Turning the workspace_navigation,
-- application_queue and screening_profile flags off is the normal rollback and
-- needs no database change. Run this only to remove the data:
--   sqlite3 tailorbird.db < scripts/rollback_workspace.sql
-- Tailorbird runs and run_jobs are never touched.
DROP TABLE IF EXISTS application_answer;
DROP TABLE IF EXISTS screening_answer_history;
DROP TABLE IF EXISTS screening_answer;
DROP TABLE IF EXISTS workspace_operation;
DROP TRIGGER IF EXISTS application_event_no_delete;
DROP TRIGGER IF EXISTS application_event_no_update;
DROP TABLE IF EXISTS application_event;
DROP TABLE IF EXISTS application;
DROP TRIGGER IF EXISTS job_snapshot_immutable;
DROP TABLE IF EXISTS job_snapshot;
DROP TABLE IF EXISTS job_intake;
