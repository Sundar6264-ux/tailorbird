# Tailorbird - internal documentation

AI resume tailoring: pick a resume, paste or upload job descriptions, and the model
tailors a fit-scored PDF for each one, delivered by email with a live application
tracker on the account dashboard. FastAPI + HTMX + Alpine.js, SQLite, arq/Redis for
background runs. No frontend build step - vanilla CSS and two CDN scripts
(htmx.org, alpinejs) loaded in `app/templates/base.html`.

`HANDOFF_WORKSPACE.md` (repo root) is the state of the Flockara Workspace project: what is live, what is held, what is unproven, runbook and test commands. Read it before continuing that work.

This file is the index: the rules that apply to every change, and a pointer to
where each subject is documented in full. It is deliberately short because it is
loaded in full on every session, while `docs/*.md` is read only when the work
actually touches that subject. `START_HERE.md` is the original migration brief,
read-only, kept as historical context rather than living documentation.

## Where the rest of the documentation lives

Read the file that matches what you are changing. Each one is the complete,
up-to-date record for its subject, not a summary.

| File | Covers |
|---|---|
| `docs/legacy-patches.md` | `app/legacy/*`, and every runtime fix in `app/legacy_patches.py` with the reasoning for each |
| `docs/pipeline.md` | Run execution correctness: exactly-once runs, `max_tokens`, per-job scores, poor-fit skips, concurrency safety, surviving a network drop, `manage.sh` stop guards |
| `docs/accounts-auth.md` | Accounts, sessions, self-serve signup, admin privileges, past security bugs, and the API key flow (both stores) |
| `docs/dashboard.md` | The account dashboard tabs, the application tracker, needs-attention, batch recovery, and the two different success-rate stats |
| `docs/billing.md` | The usage ledger, estimated vs actual cost, the timezone rule, and duplicate-detection savings |
| `docs/costs.md` | What actually drives per-job cost, the cost-saving defaults, and smart effort |
| `docs/features.md` | Cover letter and interview prep generation (own-key-only, no server-key fallback) |
| `docs/ui.md` | Resume selection, the submit wizard, the live cost estimate, page navigation and view transitions, mobile layout traps, public legal pages, the Flockara kit and the public page redesign |
| `docs/chatbot.md` | `app/faq_bot.py`, the floating help widget, topic browsing, and the contact form |
| `docs/workspace.md` | The Flockara Workspace project: baseline, architecture decisions, feature flags, phase status, rollout |
| `docs/workspace-applications.md` | Phase 2: applications, job snapshots, state machine, tailoring bridge, screening profile |
| `docs/ats.md` | Phase 3: ATS inventory, provider choice, adapters, review before send, outcomes, credentials, what is still unverified |
| `docs/browser-assist.md` | Phase 4: the optional Chrome extension, assist sessions and API, matching rules, limits |
| `docs/fit-intelligence.md` | Shared fit intelligence: Job Portal's canonical fit and candidate profile, the selective AI review (eligibility, cache, billing), tailoring guidance, parity check |
| `docs/identity.md` | Phase 1 unified identity: turning it on, rollback, data model, routes, sessions, rate limits, known limits |
| `docs/portfolio-api.md` | The public API behind somasundar.dev's role-fit checker, ask-about-Soma assistant and contact form: routes, costs, limits, honesty rules |
| `docs/operations.md` | Drive OAuth upkeep, backups, and server migration |
| `docs/roadmap.md` | Planned work, superseded plans, and known gaps versus the old app |
| the private infrastructure notes | Box-level infrastructure shared with the other apps: flockara.com, the Cloudflare Tunnel, Tailscale routing, SSH, email, reboot autostart |

Two sibling projects share this server and keep their own documentation:
`/home/sundar/job-portal` (Job Portal) and `/home/sundar/resume-pipeline` (the
old Streamlit app this one was migrated from, never modified by anything here).

## The one rule that matters most: `app/legacy/*` is never edited

`app/legacy/` holds vendored, byte-for-byte copies of modules from the sibling
Streamlit app at `/home/sundar/resume-pipeline` (llm_service.py, batch_runner.py,
pdf_renderer.py, cost_model.py, resume_store.py, users.py, email_service.py,
drive_service.py, jd_index.py, login_log.py, config.py, activity_lock.py,
recover_batch.py, usage_report.py, plus their prompts/ and templates/ subdirs).
`app/__init__.py` bridges `app/legacy/` onto `sys.path` so these resolve as flat
imports (`import llm_service`, not `from app.legacy import llm_service`),
exactly as they do in the original app.

These files are **never modified**, not even for a one-line fix. If vendored
behavior needs to change, the fix goes in app-owned code that calls the vendored
function differently, or wraps/post-processes its result - see `app/job_naming.py`
and `app/worker.py`'s PDF-renaming step for a real example (renaming batch_runner's
output PDFs after the fact rather than touching pdf_renderer.py), and
`app/legacy_patches.py` (below) for the fullest example: seven real bugs found
by ultrareview, all fixed by replacing specific vendored functions at runtime,
zero lines of `app/legacy/*` itself ever touched. Calling a vendored module's
"private" (leading-underscore) functions from app-owned code is fine and
already done in several places (`worker.py` calls `batch_runner._custom_id` to
replicate its exact custom-id sanitization) - "never edited" means the file's
contents, not what app-owned code is allowed to call into or override.


## Directory structure

```
app/
  legacy/            vendored, read-only (see above)
  templates/         Jinja2 - base.html, per-page templates, partials/ for
                      htmx-swapped fragments
  static/            style.css (the whole design system, one file, ends with the
                      shared Flockara kit), favicons, vendor/ (self hosted htmx and
                      Alpine), og/ (share image), sample_resume.txt
  main.py            FastAPI app, mounts the three routers, session middleware
  routes.py          public router: login/logout/forgot-reset-password,
                      create-account, status lookup, the intake form, submit
  admin_routes.py    admin-only router: account requests, manage accounts
  account_routes.py  the self-serve account dashboard router
  db.py              SQLite connection + schema init + column migrations
  schema.sql         full table definitions
  worker.py           arq background task that actually runs a submitted batch
  queue.py           arq pool helper
  auth.py            session cookies, login, password-reset tokens
  accounts.py        account CRUD + scrypt password hashing (ported from
                      legacy/users.py's scheme)
  account_requests.py self-serve signup requests, pending admin approval
  resumes.py         saved master resumes (SQLite-backed)
  resume_parser.py   PDF/text -> structured resume JSON via the model (paid)
  job_naming.py       free heuristic: job stem -> (company, role) for PDF
                      naming and the application tracker
  legacy_patches.py   runtime fixes for real bugs found in app/legacy/*,
                      applied by app/__init__.py without editing app/legacy/*
  cover_letter.py    optional per-job cover letter via the fast model, billed only
                      to the account's own key, no server-key fallback
  interview_prep.py  optional per-job interview prep, quick (the fast model) or
                      thorough (the main model, high effort) tier, same own-key-only rule
  jd_similarity.py   free, local near-duplicate JD detection (word overlap)
  faq_bot.py         free, local, rule-based Help-tab chatbot (word overlap,
                      no API call, never costs anything)
  runs.py            run + per-job bookkeeping, application tracker queries
  usage.py           billing ledger (usage_events) and spend trend queries
  api_keys.py        resume-slug-scoped BYOK (the admin/shared intake page's
                      own-key flow - untouched, predates account_keys.py)
  account_keys.py    account-scoped BYOK (the dashboard's own-key flow)
  audit.py           audit_log writes
  panel.py           run-settings computation, ported from legacy/run_settings.py
  view_helpers.py    resume-picker option list, shared by the intake page and
                      submit()'s server-side re-validation
  jd_sync.py         mirrors legacy/jd_index.py's on-disk index into a SQL
                      table for browsability
  mailer.py          one-off transactional emails (reset, approve/reject,
                      request-received) - separate from legacy/email_service.py
docs/                the detailed documentation this file indexes - one file
                      per subject, read on demand rather than always loaded
migrate_data.py      one-time import from resume-pipeline (idempotent, re-run
                      clears and repopulates the migrated tables)
backfill_job_tracker.py  one-time backfill for run_jobs rows that predate the
                      application tracker columns
manage.sh            start/stop/restart/status for web + worker + a Redis check
scripts/backup_data.sh          daily data backup (cron), 7-day retention
scripts/migrate_to_new_server.sh  one-shot new-server setup from a backup -
                      see MIGRATION_SOP.md for the full human checklist
```


## Database

SQLite at `tailorbird.db`, one file, no ORM (raw `sqlite3`, `app/db.py`'s
`get_connection()` everywhere). Two ways a schema changes:

- **New table**: add `CREATE TABLE IF NOT EXISTS` to `schema.sql` - that's it,
  idempotent on every startup.
- **New column on an existing table**: `CREATE TABLE IF NOT EXISTS` is a no-op
  once the table exists, so this needs a real entry in `db.py`'s `_MIGRATIONS`
  list (`(table, column, ddl)` tuples, applied via a `PRAGMA table_info` check) -
  AND the same column added to `schema.sql`'s own `CREATE TABLE` so a brand-new
  database gets it natively too. Do both.

Tables: `accounts`, `resumes`, `account_resumes` (grants, many-to-many),
`api_keys` (resume-scoped BYOK), `account_api_keys` (account-scoped BYOK),
`jd_index` (duplicate-JD mirror), `audit_log`, `runs`, `run_jobs` (also the
application tracker: company/role/outcome/resume_pdf_filename/application_status),
`run_batches`, `legacy_runs` (one-time backfill of the old app's request IDs so
old links still resolve), `account_requests` (pending signups), `usage_events`
(the billing ledger - every entry's `cost_usd` is a real number derived from
`cost_model.py`'s published rates, `cost_basis` says `estimated` or `actual`,
never fabricated).


## Style rules

- **No em dashes or en dashes anywhere** in anything this app or its author
  writes - code, comments, templates, emails, commit messages. Use a comma, a
  colon, or split the sentence. This does NOT apply to `app/legacy/*` (vendored,
  never touched regardless).
- Dark theme only, no `prefers-color-scheme` conditional (deliberately removed -
  see `style.css`'s top comment for why).
- Reuse existing CSS classes/patterns before inventing new ones - `.card`,
  `.stat-card`/`.stat-grid`, `.data-table`, `.badge`, `.bar-chart`, `.sidenav`,
  `.btn-nav`/`.link-button`/`.top-link` cover most needs. Check `style.css`
  before adding a new class.
- Every route handler follows the same shape: check the session, 404/redirect
  if missing, do the thing, re-render the same template on error (so htmx has
  something 2xx to swap in - a non-2xx response is NOT swapped by default,
  which has caused a real bug here before).


## Running it

`./manage.sh {start|stop|restart|status|boot} [web|worker|fitworker]` - no
target affects web and worker, and `restart` also the fit worker when enabled.
Requires Redis running (the worker won't start meaningfully without it). Logs
in `logs/`. Whether every service runs the code on disk: `/tailorbird/admin/versions`
(see `docs/operations.md`).

See `docs/operations.md` for Drive auth upkeep, backups and server
migration, and the private infrastructure notes for autostart
after reboot and everything fronting this box.

## Testing discipline

The unified identity code (`app/identity/`, `app/flags.py`) has a stdlib unittest suite in
`tests/` (`./venv/bin/python -m unittest discover -s tests -t .`, temporary database, mail
captured); run it before touching that code. Everything else has no automated suite: every change gets a real functional pass with
throwaway `qa-*` accounts (created directly via `accounts.hash_password()` +
a raw INSERT, or through the real self-serve request/approve flow when that
path itself is what's being tested), verified with `curl` against the running
server, then fully cleaned up (`accounts`, `resumes`/`account_resumes`,
`runs`/`run_jobs`, `usage_events`, `audit_log`, and any session directories
under `app/legacy/sessions/`) before moving on. Before any commit-worthy
change: `python3 -m py_compile` every touched `.py` file, grep every touched
file for em/en-dashes, `./manage.sh restart`, then the functional pass above,
then confirm the public URL still loads.

One account is intentionally NOT throwaway: `demo` / slug `demo-account`
(label "Alex Rivera") is a persistent demo the user asked for, populated with
a real resume and seven application-tracker entries (two from an actual paid
run, five synthesized with real rendered PDFs) spanning several weeks so every
chart and tab has something real to show. Leave it alone unless asked to reset
it - it's not QA leftover to clean up.

