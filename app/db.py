import sqlite3
from datetime import datetime
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent.parent / "tailorbird.db"
SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"


def get_connection() -> sqlite3.Connection:
    # timeout: how long to wait on a locked database before raising
    # "database is locked". The default is 5s, which was fine when the worker
    # ran one job at a time; with concurrent runs several short writes can
    # land together, and losing a run's bookkeeping to a lock timeout is far
    # worse than waiting a moment for it.
    conn = sqlite3.connect(DB_PATH, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # WAL: readers no longer block the writer and vice versa, which is what
    # makes concurrent runs practical (the dashboard is read-heavy while a run
    # writes). Persistent once set, but PRAGMAd on every connection because it
    # is a no-op when already in WAL and self-heals a database restored from a
    # backup taken in the old rollback-journal mode.
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
    except sqlite3.DatabaseError:
        pass  # a read-only or locked file must still be usable
    return conn


# Columns added to an already-existing table after its CREATE TABLE IF NOT
# EXISTS shipped - that statement is a no-op once the table exists, even if
# its text changes, so a real ALTER TABLE is needed to backfill it on a
# database created before the column was added. (table, column, ddl) tuples,
# applied in order; each is itself idempotent (checked via PRAGMA table_info).
_MIGRATIONS = [
    # Shared fit intelligence (2026-09-21, docs/fit-intelligence.md): the
    # canonical fit Job Portal computed for each job, stored next to the fast model
    # fit_verdict it is being compared against; whether guidance from it went
    # into the tailoring call; and the account's automatic AI review setting
    # (NULL = the default in app/intelligence/config.py).
    ("run_jobs", "canonical_fit_verdict", "ALTER TABLE run_jobs ADD COLUMN canonical_fit_verdict TEXT"),
    ("run_jobs", "canonical_fit_json", "ALTER TABLE run_jobs ADD COLUMN canonical_fit_json TEXT"),
    ("run_jobs", "fit_guidance_used", "ALTER TABLE run_jobs ADD COLUMN fit_guidance_used INTEGER NOT NULL DEFAULT 0"),
    ("accounts", "auto_fit_analysis", "ALTER TABLE accounts ADD COLUMN auto_fit_analysis INTEGER"),
    # Job Portal's posting version captured with a job snapshot, so tailoring can
    # ask for the same canonical fit (and reuse the same AI review) search did.
    ("job_snapshot", "source_content_hash", "ALTER TABLE job_snapshot ADD COLUMN source_content_hash TEXT"),
    # Fit verification v2 (2026-09-22): priority, token use and batch of each verification.
    ("fit_ai_assessment", "priority", "ALTER TABLE fit_ai_assessment ADD COLUMN priority TEXT"),
    ("fit_ai_assessment", "in_tokens", "ALTER TABLE fit_ai_assessment ADD COLUMN in_tokens INTEGER"),
    ("fit_ai_assessment", "out_tokens", "ALTER TABLE fit_ai_assessment ADD COLUMN out_tokens INTEGER"),
    ("fit_ai_assessment", "batch_id", "ALTER TABLE fit_ai_assessment ADD COLUMN batch_id TEXT"),
    # Which Job Portal posting an application came from, so its status can be reported back (2026-09-21).
    ("application", "source_ref", "ALTER TABLE application ADD COLUMN source_ref TEXT"),
    # Flockara unified identity (2026-09-20): marks an account created by Flockara
    # sign up so the legacy login lookup can skip it. See app/identity.
    ("accounts", "flockara_managed", "ALTER TABLE accounts ADD COLUMN flockara_managed INTEGER NOT NULL DEFAULT 0"),
    ("accounts", "email", "ALTER TABLE accounts ADD COLUMN email TEXT"),
    ("accounts", "is_admin", "ALTER TABLE accounts ADD COLUMN is_admin INTEGER NOT NULL DEFAULT 0"),
    # Per-job application tracker (app/account_routes.py's Applications tab) -
    # see app/job_naming.py for company/role, app/worker.py for outcome and
    # resume_pdf_filename, scripts/backfill_job_tracker.py for pre-existing rows.
    ("run_jobs", "company", "ALTER TABLE run_jobs ADD COLUMN company TEXT"),
    ("run_jobs", "role", "ALTER TABLE run_jobs ADD COLUMN role TEXT"),
    ("run_jobs", "outcome", "ALTER TABLE run_jobs ADD COLUMN outcome TEXT NOT NULL DEFAULT 'pending'"),
    ("run_jobs", "failure_reason", "ALTER TABLE run_jobs ADD COLUMN failure_reason TEXT"),
    ("run_jobs", "resume_pdf_filename", "ALTER TABLE run_jobs ADD COLUMN resume_pdf_filename TEXT"),
    ("run_jobs", "application_status", "ALTER TABLE run_jobs ADD COLUMN application_status TEXT NOT NULL DEFAULT 'not_applied'"),
    ("run_jobs", "status_updated_at", "ALTER TABLE run_jobs ADD COLUMN status_updated_at TEXT"),
    # Optional, on-demand cover letter (app/cover_letter.py) - generated per
    # job from the Applications tab, never as part of the main tailoring run.
    ("run_jobs", "cover_letter_text", "ALTER TABLE run_jobs ADD COLUMN cover_letter_text TEXT"),
    # Optional, on-demand interview prep (app/interview_prep.py) - same
    # pattern, plus which tier (quick/thorough) produced the saved text.
    ("run_jobs", "interview_prep_text", "ALTER TABLE run_jobs ADD COLUMN interview_prep_text TEXT"),
    ("run_jobs", "interview_prep_tier", "ALTER TABLE run_jobs ADD COLUMN interview_prep_tier TEXT"),
    # "Smart effort" Run Settings checkbox (app/worker.py) - auto-downgrades
    # the effort tier for strong/good-fit jobs instead of using one flat
    # effort for the whole run.
    ("runs", "smart_effort", "ALTER TABLE runs ADD COLUMN smart_effort INTEGER NOT NULL DEFAULT 0"),
    # What the pipeline judged about each job (added 2026-09-02). All of this
    # is already produced and paid for by every run - process_queue returns it
    # in match_results - and app/worker.py used to hand it to the results
    # email and then throw it away, so it could never be joined against the
    # real application outcome the tracker records. See app/runs.py's
    # record_job_scores and the Applications tab.
    ("run_jobs", "match_score_before", "ALTER TABLE run_jobs ADD COLUMN match_score_before INTEGER"),
    ("run_jobs", "match_score_after", "ALTER TABLE run_jobs ADD COLUMN match_score_after INTEGER"),
    ("run_jobs", "fit_verdict", "ALTER TABLE run_jobs ADD COLUMN fit_verdict TEXT"),
    ("run_jobs", "fit_rationale", "ALTER TABLE run_jobs ADD COLUMN fit_rationale TEXT"),
    ("run_jobs", "missing_must_haves", "ALTER TABLE run_jobs ADD COLUMN missing_must_haves TEXT"),
    ("run_jobs", "needs_review", "ALTER TABLE run_jobs ADD COLUMN needs_review INTEGER NOT NULL DEFAULT 0"),
    ("run_jobs", "effort_used", "ALTER TABLE run_jobs ADD COLUMN effort_used TEXT"),
    ("run_jobs", "pipeline_warnings", "ALTER TABLE run_jobs ADD COLUMN pipeline_warnings TEXT"),
    # "Skip poor-fit jobs" Run Settings checkbox (app/worker.py) and the
    # per-run duplicate override (app/routes.py submit).
    ("runs", "skip_poor_fit", "ALTER TABLE runs ADD COLUMN skip_poor_fit INTEGER NOT NULL DEFAULT 0"),
    ("runs", "allow_duplicates", "ALTER TABLE runs ADD COLUMN allow_duplicates INTEGER NOT NULL DEFAULT 0"),
    # Soft delete from the Applications tracker (app/runs.py, app/account_routes.py).
    # NULL = live; a timestamp = in the 7-day "Recently deleted" window before
    # app/worker.py's purge_deleted_jobs cron removes it for good.
    ("run_jobs", "deleted_at", "ALTER TABLE run_jobs ADD COLUMN deleted_at TEXT"),
    # Resume ownership (app/resumes.py's can_edit) - see
    # _backfill_resume_ownership for how existing rows get an owner.
    ("resumes", "owner_account_slug", "ALTER TABLE resumes ADD COLUMN owner_account_slug TEXT REFERENCES accounts(slug) ON DELETE SET NULL"),
    ("account_resumes", "permission", "ALTER TABLE account_resumes ADD COLUMN permission TEXT NOT NULL DEFAULT 'use'"),
]


def _dedupe_usage_events(conn: sqlite3.Connection) -> None:
    """Collapse pre-existing duplicate (request_id, kind) billing rows.

    schema.sql creates a UNIQUE index on those two columns. Creating a unique
    index over data that already violates it raises IntegrityError, and that
    happens inside init_db(), so the app would refuse to boot. Any database
    written before the duplicate-execution fix can contain such a pair - that
    is the exact bug WorkerSettings' docstring describes - so a restore from
    an older backup, or another deployment, would wedge on startup.

    Keeps the highest id per group, which is the last write and therefore the
    attempt that actually finished and delivered resumes.
    """
    try:
        dupes = conn.execute(
            "SELECT request_id, kind FROM usage_events WHERE request_id IS NOT NULL "
            "GROUP BY request_id, kind HAVING COUNT(*) > 1"
        ).fetchall()
    except sqlite3.OperationalError:
        return  # table does not exist yet (brand new database)
    for row in dupes:
        conn.execute(
            "DELETE FROM usage_events WHERE request_id = ? AND kind = ? AND id < "
            "(SELECT MAX(id) FROM usage_events WHERE request_id = ? AND kind = ?)",
            (row["request_id"], row["kind"], row["request_id"], row["kind"]),
        )
    if dupes:
        print(f"[db] collapsed {len(dupes)} duplicated billing row group(s) before "
              f"enforcing one charge per run", flush=True)


def _relax_usage_events_fk(conn: sqlite3.Connection) -> None:
    """Make usage_events.account_slug nullable with ON DELETE SET NULL.

    CREATE TABLE IF NOT EXISTS is a no-op once the table exists, and SQLite
    cannot ALTER a column's constraints, so an existing database needs the
    standard table rebuild to pick up the schema.sql change. Idempotent: it
    inspects PRAGMA table_info first and returns immediately once the column
    is already nullable, so this costs one PRAGMA on every normal startup.

    Why it matters: with the old ON DELETE CASCADE, deleting an account
    destroyed its entire billing ledger - see the comment in schema.sql.
    """
    info = list(conn.execute("PRAGMA table_info(usage_events)"))
    if not info:
        return  # brand new database; schema.sql already created it correctly
    if not any(r["name"] == "account_slug" and r["notnull"] for r in info):
        return  # already rebuilt
    conn.executescript(
        """
        PRAGMA foreign_keys = OFF;
        BEGIN;
        CREATE TABLE usage_events_new (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_slug TEXT REFERENCES accounts(slug) ON DELETE SET NULL,
            occurred_at TEXT NOT NULL,
            kind TEXT NOT NULL,
            request_id TEXT REFERENCES runs(request_id),
            cost_usd REAL NOT NULL,
            cost_basis TEXT NOT NULL,
            jobs_count INTEGER,
            detail TEXT NOT NULL DEFAULT ''
        );
        INSERT INTO usage_events_new
            SELECT id, account_slug, occurred_at, kind, request_id,
                   cost_usd, cost_basis, jobs_count, detail FROM usage_events;
        DROP TABLE usage_events;
        ALTER TABLE usage_events_new RENAME TO usage_events;
        COMMIT;
        PRAGMA foreign_keys = ON;
        """
    )


def _apply_migrations(conn: sqlite3.Connection) -> None:
    for table, column, ddl in _MIGRATIONS:
        existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
        if column not in existing:
            try:
                conn.execute(ddl)
            except sqlite3.OperationalError as e:
                # Real bug fixed 2026-08-30 (found by ultrareview): this
                # check-then-ALTER has no lock, so the web process and the
                # arq worker can both call init_db() at startup, both see
                # the column missing, and both try to add it - the second
                # ALTER TABLE ADD COLUMN raises "duplicate column name",
                # crashing that process's startup even though the schema
                # ends up correct either way. Harmless to ignore ONLY this
                # specific error; anything else (a real DDL problem) still
                # raises.
                if "duplicate column name" not in str(e):
                    raise


def init_db() -> None:
    conn = get_connection()
    try:
        # Before executescript, not after: the rebuild DROPs and recreates
        # usage_events, which would take schema.sql's own indexes on that
        # table down with it. Running it first means schema.sql's
        # CREATE INDEX IF NOT EXISTS statements land on the rebuilt table.
        _relax_usage_events_fk(conn)
        # Before executescript, which is what creates the UNIQUE index.
        _dedupe_usage_events(conn)
        conn.executescript(SCHEMA_PATH.read_text())
        _apply_migrations(conn)
        _migrate_not_applying_to_deleted(conn)
        _backfill_resume_ownership(conn)
        conn.commit()
    finally:
        conn.close()


def _migrate_not_applying_to_deleted(conn: sqlite3.Connection) -> None:
    """The 'not_applying' application status was replaced by a per-row Delete
    that soft-deletes into a 7-day "Recently deleted" window. A row that was
    set to 'not_applying' meant "I'm not applying to this," so move it into
    that window (restorable) rather than dropping the intent on the floor.
    Its real prior status was already lost when it became 'not_applying', so
    it resets to the default. Idempotent: after this runs no row carries
    'not_applying', so a second call matches nothing."""
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        "UPDATE run_jobs SET deleted_at = ?, application_status = 'not_applied', "
        "status_updated_at = ? WHERE application_status = 'not_applying'",
        (now, now),
    )


def _backfill_resume_ownership(conn: sqlite3.Connection) -> None:
    """Give every pre-existing resume an owner where one is unambiguous, per
    the reliability plan's Priority 0 fix: any account holding ANY grant on a
    shared resume could overwrite it for everyone, because there was no
    owner concept at all. Only touches resumes.owner_account_slug IS NULL,
    so this is idempotent and never overrides a deliberate admin assignment
    made after the column existed.

    Two deterministic signals, in order:
      1. A resume whose slug is itself a real account's slug is that
         account's personal resume (account_requests.approve() creates them
         with slug == account slug) - the strongest possible signal,
         checked first even if the resume also has other viewers.
      2. Otherwise, a resume granted to exactly one account has an
         unambiguous natural owner.
    Anything else (zero grants, or multiple grants with no slug match) is
    left NULL - "admin-owned until deliberately assigned," exactly as the
    plan specifies, rather than guessing.

    Whichever account is assigned owner also gets 'edit' on their own grant
    row (INSERT OR IGNORE first so a missing grant - the slug==account-slug
    case always has one, but a rare unlisted grant would not - never blocks
    the UPDATE).
    """
    candidates = conn.execute(
        "SELECT slug FROM resumes WHERE owner_account_slug IS NULL"
    ).fetchall()
    for row in candidates:
        slug = row["slug"]
        is_account = conn.execute(
            "SELECT 1 FROM accounts WHERE slug = ?", (slug,)
        ).fetchone()
        owner = None
        if is_account:
            owner = slug
        else:
            grantees = conn.execute(
                "SELECT account_slug FROM account_resumes WHERE resume_slug = ?", (slug,)
            ).fetchall()
            if len(grantees) == 1:
                owner = grantees[0]["account_slug"]
        if owner is None:
            continue
        conn.execute("UPDATE resumes SET owner_account_slug = ? WHERE slug = ?", (owner, slug))
        conn.execute(
            "INSERT OR IGNORE INTO account_resumes (account_slug, resume_slug, permission) "
            "VALUES (?, ?, 'edit')",
            (owner, slug),
        )
        conn.execute(
            "UPDATE account_resumes SET permission = 'edit' WHERE account_slug = ? AND resume_slug = ?",
            (owner, slug),
        )
