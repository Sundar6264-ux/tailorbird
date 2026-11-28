-- Rollback for Phase 1 (Flockara unified identity). Run only if you must remove
-- the identity tables; turning the unified_identity flag off is the normal
-- rollback and needs no database change.
--
--   sqlite3 tailorbird.db < scripts/rollback_identity.sql
--
-- What this does:
--   * deletes accounts that Flockara sign up created (flockara_managed = 1) that
--     hold no resumes and no runs. A managed account WITH data is left in place
--     so nothing a person uploaded is destroyed; it has no password and cannot be
--     signed in to until an admin resets it.
--   * drops every identity table. Legacy accounts, resumes, runs and their
--     logins are not touched.
--   * leaves accounts.flockara_managed in place (an additive column is harmless
--     and SQLite cannot cheaply drop columns on older versions).

DELETE FROM accounts
 WHERE flockara_managed = 1
   AND slug NOT IN (SELECT account_slug FROM account_resumes)
   AND slug NOT IN (SELECT account_slug FROM runs WHERE account_slug IS NOT NULL);

DROP TABLE IF EXISTS identity_cleanup;
DROP TABLE IF EXISTS identity_audit;
DROP TABLE IF EXISTS auth_attempt;
DROP TABLE IF EXISTS link_flow;
DROP TABLE IF EXISTS oauth_code;
DROP TABLE IF EXISTS identity_token;
DROP TABLE IF EXISTS identity_session;
DROP TABLE IF EXISTS legacy_account_link;
DROP TABLE IF EXISTS product_access;
DROP TABLE IF EXISTS identity_email;
DROP TABLE IF EXISTS flockara_identity;
