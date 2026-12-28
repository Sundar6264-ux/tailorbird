-- Structured data migrated from resume-pipeline's flat files, plus tables the
-- new app owns going forward. logins.csv is NOT migrated here - the brief
-- treats it as fine to leave as append-only CSV, so login_log.py keeps writing
-- to app/legacy/logins.csv unchanged.

CREATE TABLE IF NOT EXISTS accounts (
    slug TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    -- Login handle, distinct from slug (which is derived from the account's
    -- label). Seeded from the account's own resume filename during migration
    -- since that's a stable, already-unique value every account has; nothing
    -- stops it being changed to something else later.
    username TEXT NOT NULL UNIQUE,
    salt_b64 TEXT NOT NULL,
    password_hash_b64 TEXT NOT NULL,
    created_at TEXT NOT NULL,
    -- Needed for automated password reset. Nullable since the 5 accounts
    -- migrated from users.json never had an email on file anywhere -
    -- forgot-password can't reach those until one is added.
    email TEXT,
    -- Replaces the old shared-PUBLIC_FORM_PASSWORD tier now that every login
    -- requires a named account: an admin account sees every resume (not just
    -- its own granted ones) and can bill the server's LLM key behind
    -- the PUBLIC_SUBMIT_PASSWORD checkpoint, same privilege the shared
    -- password used to grant, just tied to an identified person instead of
    -- an anonymous secret.
    is_admin INTEGER NOT NULL DEFAULT 0,
    -- 1 for an account created by Flockara sign up (see app/identity). Such an
    -- account has no usable password of its own and is skipped by the legacy
    -- login lookup, so it can never shadow or lock out a real legacy account
    -- that happens to share its email.
    flockara_managed INTEGER NOT NULL DEFAULT 0,
    -- Automatic AI review of fit results found in Job Portal (app/intelligence).
    -- NULL = follow FIT_ENRICH_AUTO_DEFAULT; 1 on; 0 off. Spends the account's own key.
    auto_fit_analysis INTEGER
);

CREATE TABLE IF NOT EXISTS resumes (
    slug TEXT PRIMARY KEY,
    data_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    -- Who may edit/delete/manage the API key of this resume, distinct from
    -- who may merely select it for a tailoring run (account_resumes below).
    -- NULL = no recorded owner (legacy data, or deliberately admin-managed) -
    -- editable only by an admin until one is assigned. ON DELETE SET NULL so
    -- deleting the owning account falls the resume back to admin-owned
    -- rather than raising or cascading a delete other accounts still use it.
    owner_account_slug TEXT REFERENCES accounts(slug) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS account_resumes (
    account_slug TEXT NOT NULL REFERENCES accounts(slug) ON DELETE CASCADE,
    resume_slug TEXT NOT NULL REFERENCES resumes(slug) ON DELETE CASCADE,
    -- 'use' (default): may select this resume for a tailoring run, may not
    -- change it. 'edit': the optional non-owner "editor" role - may edit
    -- like the owner. The owner's own row is normally 'edit' too, though
    -- resumes.can_edit() never actually depends on that - it checks
    -- owner_account_slug first and permission only as a secondary grant.
    permission TEXT NOT NULL DEFAULT 'use',
    PRIMARY KEY (account_slug, resume_slug)
);

-- Mirrors resume_store.py's two on-disk key formats exactly (locked = the
-- passphrase-encrypted .key.enc JSON blob, plain = the legacy unencrypted
-- .key file) so existing ciphertext can be copied in without re-encrypting.
CREATE TABLE IF NOT EXISTS api_keys (
    resume_slug TEXT PRIMARY KEY REFERENCES resumes(slug) ON DELETE CASCADE,
    locked INTEGER NOT NULL,          -- 1 = passphrase-encrypted, 0 = legacy plaintext
    plaintext_key TEXT,               -- set when locked = 0
    salt_b64 TEXT,                    -- set when locked = 1
    ciphertext_b64 TEXT,              -- set when locked = 1
    scrypt_n INTEGER,
    scrypt_r INTEGER,
    scrypt_p INTEGER
);

CREATE TABLE IF NOT EXISTS jd_index (
    owner TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    job_id TEXT NOT NULL,
    pdf_path TEXT NOT NULL,
    delivered_at TEXT NOT NULL,
    PRIMARY KEY (owner, fingerprint)
);

-- Replaces login_log.py's logins.csv for the new app going forward (the old
-- app keeps writing its own CSV, untouched). One row per successful login OR
-- submission, mirroring the two record_login() call sites in public_intake.py.
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    occurred_at TEXT NOT NULL,
    login_kind TEXT NOT NULL,      -- 'shared' | 'account'
    identity TEXT NOT NULL,        -- 'shared form' or the account label
    detail TEXT NOT NULL DEFAULT '',  -- e.g. a submit event's resume/jobs/request_id summary
    location TEXT NOT NULL DEFAULT ''
);

-- One row per submitted run. Replaces bulk_runner.py's bulk_status.json /
-- sessions/_requests/<id>.json files with a queryable table; the arq task
-- updates this row's status as the run progresses.
CREATE TABLE IF NOT EXISTS runs (
    request_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    login_kind TEXT NOT NULL,           -- 'shared' | 'account'
    account_slug TEXT REFERENCES accounts(slug),
    resume_slug TEXT NOT NULL,
    resume_snapshot_json TEXT NOT NULL, -- resume_json as submitted, incl. page/C2C prefs
    to_email TEXT NOT NULL,
    processing_mode TEXT NOT NULL,      -- 'batch' | 'instant'
    cache_choice TEXT,                  -- 'auto' | 'always' | 'fast' | 'never' | NULL (instant)
    cache_split INTEGER NOT NULL DEFAULT 1,
    fit_floor INTEGER NOT NULL,
    rescore INTEGER NOT NULL,
    page_mode TEXT,                     -- 'auto' | '1' | '2', NULL when c2c_enabled
    c2c_enabled INTEGER NOT NULL DEFAULT 0,
    c2c_pages INTEGER,
    c2c_gate_optional INTEGER NOT NULL DEFAULT 0,
    thinking_effort TEXT NOT NULL,
    smart_effort INTEGER NOT NULL DEFAULT 0, -- 1 = auto-downgrade effort for strong/good-fit jobs (see app/worker.py)
    api_key_source TEXT NOT NULL,       -- 'server' | 'own'
    session_dir TEXT NOT NULL,
    status TEXT NOT NULL,               -- 'running' | 'done' | 'mail_failed' | 'error'
    jobs_total INTEGER NOT NULL DEFAULT 0,
    jobs_succeeded INTEGER,
    jobs_failed INTEGER,
    output_dir TEXT,
    mail_error TEXT,
    error_message TEXT
);

-- One row per submit-button click (app/idempotency.py). The intake form
-- generates a fresh random token once per page load and resubmits it on
-- every retry of the same click (double-click, browser back/forward,
-- bfcache resume) - a payload_hash mismatch means the token is being
-- reused for a genuinely different submission, which we treat as a fresh
-- claim attempt rather than trusting the stale token.
CREATE TABLE IF NOT EXISTS submission_tokens (
    token TEXT PRIMARY KEY,
    account_slug TEXT REFERENCES accounts(slug) ON DELETE CASCADE,
    payload_hash TEXT NOT NULL,
    request_id TEXT,
    created_at TEXT NOT NULL
);

-- The jobs a run was submitted with (pasted rows + uploaded .txt files).
CREATE TABLE IF NOT EXISTS run_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id TEXT NOT NULL REFERENCES runs(request_id) ON DELETE CASCADE,
    stem TEXT NOT NULL,
    jd_text TEXT NOT NULL,
    source TEXT NOT NULL,  -- 'paste' | 'upload'
    -- Per-job application tracker (app/account_routes.py's Applications tab).
    -- company/role come from app/job_naming.py's free heuristic on `stem`;
    -- outcome/resume_pdf_filename are filled in by app/worker.py once the
    -- run finishes; application_status is user-edited from the tracker.
    company TEXT,
    role TEXT,
    outcome TEXT NOT NULL DEFAULT 'pending',           -- 'pending'|'succeeded'|'failed'|'duplicate'|'skipped'
    failure_reason TEXT,
    resume_pdf_filename TEXT,                          -- joined with runs.output_dir to locate it
    application_status TEXT NOT NULL DEFAULT 'not_applied',
    status_updated_at TEXT,
    cover_letter_text TEXT,                             -- app/cover_letter.py, generated on demand
    interview_prep_text TEXT,                           -- app/interview_prep.py, generated on demand
    interview_prep_tier TEXT,                           -- 'quick' | 'thorough', whichever produced it
    -- What the pipeline actually judged about this job (added 2026-09-02).
    -- process_queue returns all of this per job and app/worker.py used to hand
    -- it to the results email and then discard it, so the only copy lived in a
    -- report.txt attachment and could never be joined against the real
    -- application outcome recorded above. See app/runs.py record_job_scores.
    match_score_before INTEGER,     -- master resume vs JD, the fit screen
    match_score_after INTEGER,      -- the rendered 2-page PDF vs JD, the ATS number
    fit_verdict TEXT,               -- strong fit | good fit | stretch | poor fit
    fit_rationale TEXT,             -- 2-3 sentences, the "is this worth applying to" read
    missing_must_haves TEXT,        -- comma separated; requirements nothing can cover
    needs_review INTEGER NOT NULL DEFAULT 0,  -- after-score below MATCH_SCORE_THRESHOLD
    effort_used TEXT,               -- effort that actually produced the PDF; differs from
                                    -- the run's setting when the truncation retry fired
    pipeline_warnings TEXT,         -- newline separated advisories (ATS-INVISIBLE, gaps, ...)
    -- Shared fit intelligence (added 2026-09-21, docs/fit-intelligence.md).
    canonical_fit_verdict TEXT,     -- good_fit | stretch | not_fit | needs_clarification (Job Portal's engine)
    canonical_fit_json TEXT,        -- the canonical fit, including any AI review merged into it
    fit_guidance_used INTEGER NOT NULL DEFAULT 0,  -- 1 when that evidence went into the tailoring call
    -- Soft delete from the tracker. NULL = live. Set from the Applications
    -- tab's per-row Delete: the row leaves every tracker view and stat but is
    -- restorable from the "Recently deleted" panel for 7 days, after which
    -- app/worker.py's purge_deleted_jobs cron removes the row and its PDF.
    -- No index: run_jobs is small (grows a few rows per run) and every query
    -- that filters deleted_at already narrows by account or request first.
    deleted_at TEXT
);

-- Mirrors bulk_runner's state["batches"] list (recover_batch.batch_record
-- entries) as rows instead of a JSON array.
CREATE TABLE IF NOT EXISTS run_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id TEXT NOT NULL REFERENCES runs(request_id) ON DELETE CASCADE,
    batch_id TEXT NOT NULL,
    label TEXT NOT NULL,
    requests INTEGER NOT NULL,
    recorded_at TEXT NOT NULL
);

-- One-time backfill of the old app's sessions/_requests/<id>.json files, so a
-- request_id handed out by the old app still resolves in /status here. NOT
-- live-synced (the old app keeps writing its own files, untouched) - column
-- names deliberately match runs' so app/templates/partials/status_result.html
-- can render either table's row with no special-casing.
CREATE TABLE IF NOT EXISTS legacy_runs (
    request_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    status TEXT NOT NULL,
    to_email TEXT NOT NULL,
    owner TEXT NOT NULL,
    jobs_total INTEGER NOT NULL,
    jobs_succeeded INTEGER,
    jobs_failed INTEGER,
    batch_count INTEGER NOT NULL DEFAULT 0,
    output_dir TEXT,
    mail_error TEXT,
    error_message TEXT
);

-- Self-serve account requests. Deliberately separate from `accounts` -
-- submitting this form never creates a usable login on its own, only an
-- admin (is_admin account) approving it does. The password is hashed at
-- request time (same scrypt scheme as accounts.py) so the plaintext is never
-- stored anywhere, not even transiently for the admin to see at review time.
-- The uploaded resume is raw (PDF or text). At review time the admin can
-- either build the structured JSON by hand or use app/resume_parser.py's
-- "Auto-fill from resume" action to have the model extract it - either way the
-- admin reviews/edits before approving, same as any other saved resume.
CREATE TABLE IF NOT EXISTS account_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    label TEXT NOT NULL,
    username TEXT NOT NULL,
    email TEXT NOT NULL,
    salt_b64 TEXT NOT NULL,
    password_hash_b64 TEXT NOT NULL,
    resume_filename TEXT,
    resume_content BLOB,
    resume_mimetype TEXT,
    status TEXT NOT NULL DEFAULT 'pending',  -- 'pending' | 'approved' | 'rejected'
    requested_at TEXT NOT NULL,
    reviewed_at TEXT,
    reviewed_by TEXT,       -- admin account slug who acted on it
    review_note TEXT
);

-- Durable send queue for account-lifecycle emails (app/outbox.py) - signup
-- receipt, the admin new-request alert, approve/reject notices, password
-- resets. Before this, app/mailer.py's send_soon() fired a plain daemon
-- thread with no record anywhere: a brief SMTP outage or a process restart
-- mid-send lost the notification silently, with only a log line to show it
-- was ever attempted. A row here is written BEFORE any send is attempted,
-- so it survives either failure mode for the retry cron to pick back up.
CREATE TABLE IF NOT EXISTS notification_outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    to_email TEXT NOT NULL,
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    reply_to TEXT,
    brand TEXT NOT NULL DEFAULT 'tailorbird',
    created_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',  -- 'pending' | 'sending' | 'sent' | 'dead'
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    next_attempt_at TEXT NOT NULL,
    claimed_at TEXT,
    sent_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_outbox_pending ON notification_outbox(status, next_attempt_at);

-- Account-scoped bring-your-own key for the self-serve dashboard
-- (app/account_routes.py) - one key funds everything that account does
-- there. Deliberately separate from `api_keys` (keyed by resume_slug),
-- which stays exactly as-is for the admin/shared intake page's own-key
-- flow (app/routes.py, app/api_keys.py). Same scrypt+Fernet scheme as that
-- table, see app/account_keys.py.
CREATE TABLE IF NOT EXISTS account_api_keys (
    account_slug TEXT PRIMARY KEY REFERENCES accounts(slug) ON DELETE CASCADE,
    locked INTEGER NOT NULL,
    plaintext_key TEXT,
    salt_b64 TEXT,
    ciphertext_b64 TEXT,
    scrypt_n INTEGER,
    scrypt_r INTEGER,
    scrypt_p INTEGER
);

-- One row per billable action taken by an account: a submitted tailoring
-- run, or a dashboard resume auto-fill call. See app/usage.py. cost_usd is
-- always a real number computed from cost_model.py's published rates,
-- never fabricated - cost_basis says whether it rests on the actual token
-- usage the LLM provider billed (a resume_parse call, or a batch run once
-- app/worker.py's usage_report.fetch_actual_usage() comes back) or a
-- pre-run estimate (an instant-mode run, or a batch run before it finishes).
CREATE TABLE IF NOT EXISTS usage_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    -- Nullable, SET NULL rather than CASCADE (changed 2026-09-02).
    -- app/accounts.py delete() deliberately preserves `runs` by nulling its
    -- FK first, then this table used to cascade the whole billing ledger away
    -- anyway - every tailor_run, resume_parse, cover_letter, interview_prep
    -- and duplicate_saved row for that account, gone on an admin click. For an
    -- app whose rule is that every cost shown is real and never fabricated,
    -- silently destroying the financial record is the wrong default.
    account_slug TEXT REFERENCES accounts(slug) ON DELETE SET NULL,
    occurred_at TEXT NOT NULL,
    kind TEXT NOT NULL,             -- 'tailor_run' | 'resume_parse'
    request_id TEXT REFERENCES runs(request_id),  -- NULL for resume_parse
    cost_usd REAL NOT NULL,
    cost_basis TEXT NOT NULL,       -- 'estimated' | 'actual'
    jobs_count INTEGER,             -- tailor_run only
    detail TEXT NOT NULL DEFAULT ''
);

-- One tailoring charge per run, enforced rather than assumed (added
-- 2026-09-02). Before this, a run executed twice (see app/worker.py's
-- WorkerSettings) wrote two tailor_run rows for the same request_id and
-- double counted real spend on the Billing tab. SQLite treats NULLs as
-- distinct, so resume_parse / duplicate_saved rows with no request_id are
-- unaffected.
CREATE UNIQUE INDEX IF NOT EXISTS idx_usage_once_per_run
    ON usage_events(request_id, kind) WHERE request_id IS NOT NULL;

-- Indexes. MUST come after every CREATE TABLE above: CREATE INDEX IF NOT
-- EXISTS still fails outright if the table does not exist yet, so placing
-- these mid-file broke every brand-new database (and therefore
-- scripts/migrate_to_new_server.sh) while looking fine on an existing one.
-- Each column below is joined or filtered on by app/runs.py or app/usage.py.
CREATE INDEX IF NOT EXISTS idx_run_jobs_request ON run_jobs(request_id);
CREATE INDEX IF NOT EXISTS idx_run_batches_request ON run_batches(request_id);
CREATE INDEX IF NOT EXISTS idx_runs_account ON runs(account_slug, created_at);
CREATE INDEX IF NOT EXISTS idx_usage_account ON usage_events(account_slug, occurred_at);
CREATE INDEX IF NOT EXISTS idx_account_resumes_account ON account_resumes(account_slug);


-- ===========================================================================
-- Flockara unified identity (Phase 1, 2026-09-20). Purely additive: none of the
-- tables above are changed except accounts.flockara_managed. Legacy logins keep
-- working with or without these tables. Timestamps here are UTC ISO strings
-- (YYYY-MM-DDTHH:MM:SSZ), unlike the older local-time columns above.
-- Rollback: scripts/rollback_identity.sql.
-- ===========================================================================

CREATE TABLE IF NOT EXISTS flockara_identity (
    id TEXT PRIMARY KEY,                       -- opaque, e.g. fid_<32 hex>
    primary_email TEXT NOT NULL,
    email_verified_at TEXT,
    display_name TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',     -- active | suspended | deleted
    password_salt_b64 TEXT NOT NULL,
    password_hash_b64 TEXT NOT NULL,
    auth_version INTEGER NOT NULL DEFAULT 0,   -- bumped on credential change, kills every session
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_login_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_identity_primary_email ON flockara_identity(LOWER(primary_email));

CREATE TABLE IF NOT EXISTS identity_email (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    identity_id TEXT NOT NULL REFERENCES flockara_identity(id) ON DELETE CASCADE,
    email TEXT NOT NULL,
    verified_at TEXT,
    is_primary INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT 'signup',     -- signup | legacy_tailorbird | legacy_jobportal
    created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_identity_email_unique ON identity_email(LOWER(email));
CREATE UNIQUE INDEX IF NOT EXISTS idx_identity_email_primary ON identity_email(identity_id) WHERE is_primary = 1;

CREATE TABLE IF NOT EXISTS product_access (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    identity_id TEXT NOT NULL REFERENCES flockara_identity(id) ON DELETE CASCADE,
    product TEXT NOT NULL CHECK (product IN ('tailorbird', 'jobportal')),
    status TEXT NOT NULL CHECK (status IN ('not_requested', 'pending', 'active', 'denied', 'suspended')),
    requested_at TEXT,
    approved_at TEXT,
    approved_by TEXT,
    denied_at TEXT,
    suspended_at TEXT,
    metadata TEXT NOT NULL DEFAULT '{}',
    UNIQUE (identity_id, product)
);

CREATE TABLE IF NOT EXISTS legacy_account_link (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    identity_id TEXT NOT NULL REFERENCES flockara_identity(id) ON DELETE CASCADE,
    product TEXT NOT NULL CHECK (product IN ('tailorbird', 'jobportal')),
    legacy_user_id TEXT NOT NULL,              -- the product's own account slug
    linked_at TEXT NOT NULL,
    linked_by_method TEXT NOT NULL,            -- password_both | provisioned | admin
    last_verified_at TEXT,
    UNIQUE (product, legacy_user_id),          -- one legacy account, one identity
    UNIQUE (identity_id, product)              -- one legacy account per product per identity
);

CREATE TABLE IF NOT EXISTS identity_session (
    id TEXT PRIMARY KEY,                       -- sha256 of the cookie token, never the token
    identity_id TEXT NOT NULL REFERENCES flockara_identity(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    auth_time TEXT NOT NULL,                   -- when the password was last typed
    expires_at TEXT NOT NULL,
    revoked_at TEXT,
    auth_version INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_identity_session_identity ON identity_session(identity_id);

CREATE TABLE IF NOT EXISTS identity_token (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    identity_id TEXT NOT NULL REFERENCES flockara_identity(id) ON DELETE CASCADE,
    purpose TEXT NOT NULL,                     -- verify_email | reset_password
    email TEXT,
    token_hash TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    used_at TEXT
);

CREATE TABLE IF NOT EXISTS oauth_code (
    code_hash TEXT PRIMARY KEY,
    client_id TEXT NOT NULL,
    identity_id TEXT NOT NULL REFERENCES flockara_identity(id) ON DELETE CASCADE,
    redirect_uri TEXT NOT NULL,
    code_challenge TEXT NOT NULL,
    nonce TEXT NOT NULL,
    product TEXT NOT NULL,
    auth_time TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    used_at TEXT
);

-- One row per in-flight "link my Job Portal account" round trip. The row id
-- rides in a host only cookie so the callback can prove it is the browser that
-- started the flow (this is what defeats link CSRF).
CREATE TABLE IF NOT EXISTS link_flow (
    id TEXT PRIMARY KEY,
    identity_id TEXT NOT NULL REFERENCES flockara_identity(id) ON DELETE CASCADE,
    product TEXT NOT NULL,
    state_hash TEXT NOT NULL,
    code_verifier TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    used_at TEXT
);

CREATE TABLE IF NOT EXISTS auth_attempt (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bucket TEXT NOT NULL,
    key_hash TEXT NOT NULL,
    at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_auth_attempt ON auth_attempt(bucket, key_hash, at);

-- Structured audit trail. meta_json holds only short, whitelisted, non sensitive
-- fields (ids, statuses, method names). Never resume text, answers, passwords or tokens.
CREATE TABLE IF NOT EXISTS identity_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    occurred_at TEXT NOT NULL,
    event TEXT NOT NULL,
    identity_id TEXT,
    product TEXT,
    outcome TEXT NOT NULL DEFAULT 'ok',
    meta_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_identity_audit_event ON identity_audit(event, occurred_at);
CREATE INDEX IF NOT EXISTS idx_identity_audit_identity ON identity_audit(identity_id, occurred_at);

-- Best effort notices to a product (revoke sessions, delete a provisioned
-- account) that could not be delivered yet. Retried by the worker.
CREATE TABLE IF NOT EXISTS identity_cleanup (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product TEXT NOT NULL,
    action TEXT NOT NULL,
    legacy_user_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_attempt_at TEXT,
    done_at TEXT
);


-- ===========================================================================
-- Flockara Workspace (Phase 2, 2026-09-20): applications, job snapshots, the
-- append only timeline, the operation queue and the screening profile.
-- Additive. Rollback: scripts/rollback_workspace.sql.
-- ===========================================================================

-- Job data handed over by Job Portal, held briefly until the person confirms
-- which resume to use. Untrusted input, never rendered as HTML.
CREATE TABLE IF NOT EXISTS job_intake (
    id TEXT PRIMARY KEY,
    identity_id TEXT NOT NULL REFERENCES flockara_identity(id) ON DELETE CASCADE,
    source_product TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    consumed_at TEXT
);

-- Immutable record of what the person applied to.
CREATE TABLE IF NOT EXISTS job_snapshot (
    id TEXT PRIMARY KEY,
    identity_id TEXT NOT NULL REFERENCES flockara_identity(id) ON DELETE CASCADE,
    source_url TEXT NOT NULL,
    ats_provider TEXT,
    ats_job_id TEXT,
    employer TEXT NOT NULL,
    title TEXT NOT NULL,
    location TEXT,
    workplace_type TEXT,
    salary_text TEXT,
    original_description TEXT NOT NULL,
    normalized_description TEXT NOT NULL,
    form_schema_json TEXT,
    source_updated_at TEXT,
    snapshot_hash TEXT NOT NULL,
    dedupe_key TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    source_content_hash TEXT        -- Job Portal's content_hash of the captured posting version (fit intelligence)
);
CREATE INDEX IF NOT EXISTS idx_job_snapshot_identity ON job_snapshot(identity_id, dedupe_key);
CREATE TRIGGER IF NOT EXISTS job_snapshot_immutable BEFORE UPDATE ON job_snapshot
BEGIN SELECT RAISE(ABORT, 'job_snapshot is immutable'); END;

CREATE TABLE IF NOT EXISTS application (
    id TEXT PRIMARY KEY,
    identity_id TEXT NOT NULL REFERENCES flockara_identity(id) ON DELETE CASCADE,
    snapshot_id TEXT NOT NULL REFERENCES job_snapshot(id),
    base_resume_slug TEXT NOT NULL,
    base_resume_label TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,          -- optimistic concurrency: every change bumps it
    artifact_generation INTEGER NOT NULL DEFAULT 0,
    run_request_id TEXT,
    run_job_stem TEXT,
    tailored_pdf TEXT,
    fit_score INTEGER,
    fit_verdict TEXT,
    validation_warnings TEXT NOT NULL DEFAULT '',
    last_error_code TEXT,
    safe_message TEXT,
    archived_from_state TEXT,
    deadline TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    reviewed_at TEXT,
    reviewed_version INTEGER,
    duplicate_of TEXT,
    intake_id TEXT UNIQUE,
    source_ref TEXT                                -- the posting id in Job Portal, to report status back
);
CREATE INDEX IF NOT EXISTS idx_application_identity ON application(identity_id, state, updated_at);

-- Append only. Updates are refused; deletes are allowed only once the parent
-- application row is gone (the cascade of a real delete).
CREATE TABLE IF NOT EXISTS application_event (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id TEXT NOT NULL REFERENCES application(id) ON DELETE CASCADE,
    occurred_at TEXT NOT NULL,
    from_state TEXT,
    to_state TEXT,
    kind TEXT NOT NULL,
    actor TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_application_event ON application_event(application_id, id);
CREATE TRIGGER IF NOT EXISTS application_event_no_update BEFORE UPDATE ON application_event
BEGIN SELECT RAISE(ABORT, 'application_event is append only'); END;
CREATE TRIGGER IF NOT EXISTS application_event_no_delete BEFORE DELETE ON application_event
WHEN EXISTS (SELECT 1 FROM application WHERE id = OLD.application_id)
BEGIN SELECT RAISE(ABORT, 'application_event is append only'); END;

-- Outreach for an application (2026-11-03): who Soma contacted about the job, how, and
-- when the one follow-up is due. A row stops being due once the follow-up is sent or
-- the person replies (the playbook: one follow-up after 5-7 days, then stop).
CREATE TABLE IF NOT EXISTS application_outreach (
    id TEXT PRIMARY KEY,
    application_id TEXT NOT NULL REFERENCES application(id) ON DELETE CASCADE,
    identity_id TEXT NOT NULL REFERENCES flockara_identity(id) ON DELETE CASCADE,
    person TEXT NOT NULL,
    channel TEXT NOT NULL,                       -- linkedin | email | other
    note TEXT NOT NULL DEFAULT '',
    sent_on TEXT NOT NULL,                       -- YYYY-MM-DD, Pacific
    follow_up_due TEXT,                          -- YYYY-MM-DD; NULL once followed up or replied
    followed_up_on TEXT,
    replied_on TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_outreach_app ON application_outreach(application_id, sent_on);
CREATE INDEX IF NOT EXISTS idx_outreach_due ON application_outreach(identity_id, follow_up_due);

CREATE TABLE IF NOT EXISTS workspace_operation (
    id TEXT PRIMARY KEY,
    application_id TEXT NOT NULL REFERENCES application(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,                          -- tailor
    idempotency_key TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL,                        -- queued | running | succeeded | failed | cancelled
    attempt INTEGER NOT NULL DEFAULT 1,
    max_attempts INTEGER NOT NULL DEFAULT 5,
    next_attempt_at TEXT,
    failure_category TEXT,
    last_error_code TEXT,
    safe_message TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    completed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_workspace_operation_app ON workspace_operation(application_id, created_at);

-- The reusable screening profile. Answers are encrypted at rest (app/workspace/crypto.py).
CREATE TABLE IF NOT EXISTS screening_answer (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    identity_id TEXT NOT NULL REFERENCES flockara_identity(id) ON DELETE CASCADE,
    question_key TEXT NOT NULL,
    category TEXT NOT NULL,                      -- stable | review_required | role_specific | sensitive
    question_text TEXT NOT NULL,
    normalized_question TEXT NOT NULL,
    answer_enc TEXT NOT NULL,
    answer_type TEXT NOT NULL DEFAULT 'text',
    sensitivity TEXT NOT NULL DEFAULT 'normal',  -- normal | personal | sensitive
    source TEXT NOT NULL DEFAULT 'user',         -- user | ai_draft | import
    provenance TEXT NOT NULL DEFAULT '',
    autofill_permission INTEGER NOT NULL DEFAULT 0,
    requires_confirmation INTEGER NOT NULL DEFAULT 1,
    last_reviewed_at TEXT,
    jurisdiction TEXT NOT NULL DEFAULT '',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_screening_answer_live ON screening_answer(identity_id, question_key, jurisdiction)
    WHERE deleted_at IS NULL;

CREATE TABLE IF NOT EXISTS screening_answer_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    answer_id INTEGER NOT NULL REFERENCES screening_answer(id) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    answer_enc TEXT NOT NULL,
    changed_at TEXT NOT NULL,
    source TEXT NOT NULL
);

-- Answers for one application: role specific answers, and the per application
-- review of sensitive questions.
CREATE TABLE IF NOT EXISTS application_answer (
    application_id TEXT NOT NULL REFERENCES application(id) ON DELETE CASCADE,
    question_key TEXT NOT NULL,
    answer_enc TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'user',
    reviewed_at TEXT,
    version INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (application_id, question_key)
);


-- ===========================================================================
-- Flockara Workspace (Phase 3, 2026-09-20): ATS adapters and direct submission.
-- Additive. Rollback: scripts/rollback_ats.sql.
-- ===========================================================================

-- Employer controlled credentials. One row per (provider, employer key); a
-- credential is only ever used for exactly that employer. Secrets are encrypted.
CREATE TABLE IF NOT EXISTS ats_credential (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    provider TEXT NOT NULL,
    employer_key TEXT NOT NULL,                  -- greenhouse board token, lever site, ashby org
    secret_enc TEXT NOT NULL,
    webhook_secret_enc TEXT,
    status TEXT NOT NULL DEFAULT 'active',       -- active | rejected | revoked
    attested_form_complete INTEGER NOT NULL DEFAULT 0,   -- admin states the employer has no hidden custom questions
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    rotated_at TEXT,
    revoked_at TEXT,
    rejected_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_ats_credential_live ON ats_credential(provider, employer_key) WHERE status <> 'revoked';

-- The employer's form as last fetched for an application, and what was reviewed.
CREATE TABLE IF NOT EXISTS application_form (
    application_id TEXT PRIMARY KEY REFERENCES application(id) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    employer_key TEXT NOT NULL,
    job_id TEXT NOT NULL,
    form_json TEXT NOT NULL,
    form_version TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    reviewed_version TEXT,
    reviewed_at TEXT
);

-- Values the person approved or typed for form fields. Encrypted.
CREATE TABLE IF NOT EXISTS application_field_value (
    application_id TEXT NOT NULL REFERENCES application(id) ON DELETE CASCADE,
    field_id TEXT NOT NULL,
    value_enc TEXT NOT NULL,
    source TEXT NOT NULL,                        -- user | profile | application_answer
    approved INTEGER NOT NULL DEFAULT 0,
    field_fingerprint TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (application_id, field_id)
);

-- One use permission to send one exact payload.
CREATE TABLE IF NOT EXISTS submission_authorization (
    id TEXT PRIMARY KEY,
    application_id TEXT NOT NULL REFERENCES application(id) ON DELETE CASCADE,
    identity_id TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    provider TEXT NOT NULL,
    employer_key TEXT NOT NULL,
    employer_name TEXT NOT NULL,
    form_version TEXT NOT NULL,
    artifact_generation INTEGER NOT NULL,
    resume_sha256 TEXT NOT NULL,
    answers_digest TEXT NOT NULL,
    consent_version TEXT NOT NULL,
    consent_text_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    consumed_at TEXT
);

CREATE TABLE IF NOT EXISTS submission_attempt (
    id TEXT PRIMARY KEY,
    application_id TEXT NOT NULL REFERENCES application(id) ON DELETE CASCADE,
    authorization_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    provider TEXT NOT NULL,
    employer_key TEXT NOT NULL,
    status TEXT NOT NULL,                        -- sent | success | failed | uncertain | resolved_success | resolved_failed
    outcome TEXT,
    confirmation_id TEXT,
    receipt_ref TEXT,
    http_status INTEGER,
    created_at TEXT NOT NULL,
    completed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_submission_attempt_app ON submission_attempt(application_id, created_at);

CREATE TABLE IF NOT EXISTS ats_webhook_event (
    provider TEXT NOT NULL,
    event_id TEXT NOT NULL,
    received_at TEXT NOT NULL,
    PRIMARY KEY (provider, event_id)
);


-- ===========================================================================
-- Flockara Workspace (Phase 4, 2026-09-21): optional browser assisted apply.
-- Additive. Rollback: scripts/rollback_assist.sql.
-- ===========================================================================

-- A short lived, revocable permission for the browser extension to read ONE
-- application's prepared package. Only a hash of the token is stored.
CREATE TABLE IF NOT EXISTS assist_session (
    id TEXT PRIMARY KEY,
    identity_id TEXT NOT NULL REFERENCES flockara_identity(id) ON DELETE CASCADE,
    application_id TEXT NOT NULL REFERENCES application(id) ON DELETE CASCADE,
    allowed_hosts TEXT NOT NULL,                 -- JSON list of exact hostnames
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    revoked_at TEXT,
    last_used_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_assist_session_app ON assist_session(application_id);

-- What the extension reported. Counts, field keys and confidence buckets only:
-- never a value, never page content.
CREATE TABLE IF NOT EXISTS assist_event (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id TEXT NOT NULL REFERENCES application(id) ON DELETE CASCADE,
    identity_id TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    kind TEXT NOT NULL,
    host TEXT,
    detail_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_assist_event_kind ON assist_event(kind, occurred_at);

-- A correction the person made, remembered only for the same host and the same
-- normalised question (stored as a hash, not as the page's text).
-- A browser the person connected to Flockara for profile mode: the extension may read their stable,
-- reviewed profile answers (never sensitive or role specific ones) on any site they choose, until the link
-- expires or is revoked. Only the token's SHA-256 is stored.
CREATE TABLE IF NOT EXISTS assist_device (
    id TEXT PRIMARY KEY,
    identity_id TEXT NOT NULL REFERENCES flockara_identity(id) ON DELETE CASCADE,
    label TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    last_used_at TEXT,
    revoked_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_assist_device_identity ON assist_device(identity_id);

-- Profile mode reports (no application behind them). Same rule as assist_event: counts, keys and
-- confidence buckets, never values.
CREATE TABLE IF NOT EXISTS assist_profile_event (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    identity_id TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    kind TEXT NOT NULL,
    host TEXT,
    detail_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS assist_mapping (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    identity_id TEXT NOT NULL REFERENCES flockara_identity(id) ON DELETE CASCADE,
    host TEXT NOT NULL,
    question_hash TEXT NOT NULL,
    answer_key TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (identity_id, host, question_hash)
);

-- ===========================================================================
-- Shared fit intelligence (2026-09-21). docs/fit-intelligence.md.
-- One row per selective AI review of a canonical fit. The primary key is the
-- cache identity: account, resume version, job content hash, fit engine
-- versions, review schema and model. A repeat request with the same inputs
-- reads this row instead of calling the model; a changed resume or job text is
-- a different key. Queued and running rows double as the background task
-- dedupe (claimed with a guarded UPDATE). input_json holds the texts only
-- until the review finishes, then it is cleared.
-- Rollback: scripts/rollback_fit_intelligence.sql.
-- ===========================================================================

CREATE TABLE IF NOT EXISTS fit_ai_assessment (
    cache_key TEXT PRIMARY KEY,
    account_slug TEXT REFERENCES accounts(slug) ON DELETE CASCADE,
    trigger TEXT NOT NULL,          -- search | detail | tailor: the moment that first asked
    source TEXT NOT NULL,           -- jobportal | tailorbird
    source_ref TEXT,                -- Job Portal posting id, or a run job stem
    jp_user TEXT,                   -- Job Portal account to push the result back to, if any
    resume_version TEXT NOT NULL,
    job_hash TEXT NOT NULL,
    engine_version TEXT NOT NULL,
    schema_version TEXT NOT NULL,
    model TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',   -- queued | running | completed | failed
    input_json TEXT NOT NULL DEFAULT '{}',
    result_json TEXT,               -- canonical fit with the review merged (its `ai` block)
    error TEXT,
    cost_usd REAL,
    attempts INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    started_at TEXT,
    completed_at TEXT,
    priority TEXT,                 -- selected | search | tailor
    in_tokens INTEGER,
    out_tokens INTEGER,
    batch_id TEXT                  -- rows verified together in one request
);
CREATE INDEX IF NOT EXISTS idx_fit_ai_account ON fit_ai_assessment(account_slug, created_at);

-- An account's own API key, encrypted with the server data key (the same
-- workspace crypto the screening answers and ATS credentials use), stored
-- ONLY when the person turns on automatic fit checks while their key is
-- unlocked, and deleted when they turn them off. It lets background checks and
-- Workspace tailoring run without unlocking after every web restart. Never
-- plaintext, never logged, never returned to a page.
CREATE TABLE IF NOT EXISTS account_background_key (
    account_slug TEXT PRIMARY KEY REFERENCES accounts(slug) ON DELETE CASCADE,
    ciphertext TEXT NOT NULL,
    consented_at TEXT NOT NULL
);

-- Operational events for fit verification metrics (queue waits, cache hits,
-- budget skips, provider health). Counts and timings only, no content.
CREATE TABLE IF NOT EXISTS fit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    occurred_at TEXT NOT NULL,
    account_slug TEXT,
    kind TEXT NOT NULL,          -- cache_hit | queued | completed | failed | retry | skipped_budget | skipped_key | provider_ok | provider_fail | tailor_wait
    trigger TEXT,
    value REAL,
    detail TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_fit_events_kind ON fit_events(kind, occurred_at);
CREATE INDEX IF NOT EXISTS idx_fit_ai_status ON fit_ai_assessment(status, created_at);

-- Copies of the tailored-resume results email (owner request, 2026-11-24: "cc this email for all the tailored
-- resumes which go to owner@example.com"). One row per results address; cc is a comma-separated list.
-- Applied by app/worker.py's send wrapper to results emails only, never to failure notices.
CREATE TABLE IF NOT EXISTS results_email_cc (
    to_email TEXT PRIMARY KEY,
    cc TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
