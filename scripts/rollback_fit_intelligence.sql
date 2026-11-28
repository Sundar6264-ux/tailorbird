-- Removes the shared fit intelligence data (docs/fit-intelligence.md). Turn the
-- fit_intelligence flag off first. The run_jobs and accounts columns are left in
-- place (SQLite cannot drop them cheaply and nothing reads them with the flag off).
DROP TABLE IF EXISTS fit_ai_assessment;
DROP TABLE IF EXISTS account_background_key;
DROP TABLE IF EXISTS fit_events;
DELETE FROM usage_events WHERE kind = 'fit_review' AND cost_basis = 'reserved';
UPDATE run_jobs SET canonical_fit_verdict = NULL, canonical_fit_json = NULL, fit_guidance_used = 0;
UPDATE accounts SET auto_fit_analysis = NULL;
