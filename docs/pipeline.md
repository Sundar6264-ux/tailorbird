# Run execution: correctness, concurrency, and the 2026-09-02 review

## Run execution correctness and the 2026-09-02 review fixes

A full read-only code review that day (`issues.txt`, kept in the repo root)
found 24 real issues. The load-bearing ones were all about a paid run being
executed more than once, or producing something other than what was asked
for. Everything below is fixed; nothing in `app/legacy/*` was edited.

### A run now executes exactly once

Three independent defects could each cause a paid batch to run twice:

- **`WorkerSettings` used arq's defaults.** `job_timeout` defaults to 300
  seconds and also sets the TTL on arq's Redis "this job is running" key
  (`in_progress_timeout_s = job_timeout + 10`). A tailoring run takes hours,
  so after five minutes the guard expired and any worker could re-claim the
  same run; `max_tries` defaults to 5, so it could happen up to five times.
  This really fired: request `bW57UavqOTs` ran its whole phase-1 twice on
  2026-09-02, visible as two full sets of batches under one `request_id` in
  `run_batches`, with `try=2` in the worker log. Now `job_timeout` is 26
  hours (raised from 12 on 2026-09-10, see "The safety timeout can orphan a
  finished run" below), `max_tries` is 1 (a paid batch must never
  auto-retry) and `max_jobs` is settings.MAX_CONCURRENT_RUNS (see below).

  `max_jobs` comes from `settings.MAX_CONCURRENT_RUNS`
  (`TAILORBIRD_MAX_CONCURRENT_RUNS` in `.env`, default 5). It is a single
  semaphore over the whole worker: one limit for the ENTIRE app, not per
  account and not per API key. There is one arq queue with no partitioning,
  so every run in the system shares it. See "Making concurrent runs safe"
  below for what had to be fixed before raising it was safe.

- **`process_queue` blocked the event loop.** It is fully synchronous (a
  `while True: ... time.sleep(30)` poll) and was called straight from
  `async def run_batch`, so the loop was blocked for the entire run. That
  stopped arq's health check and Redis keepalive (the connection was dropped
  by the server) and made asyncio cancellation undeliverable, so arq's
  graceful SIGTERM shutdown could never complete and `manage.sh stop` left the
  worker alive. Now wrapped in `asyncio.to_thread`.
- **`sync_jd_index_to_db()` was unguarded.** It is the last statement of
  `run_batch`, after the resumes are delivered, the email is sent and the cost
  is recorded, and it indexes with direct key access. A `KeyError` from one
  malformed `jd_index.json` entry made arq treat a finished, billed run as
  failed and retry the whole thing. Now wrapped, same shape as `audit.record`.

Belt and braces around the same failure: `submit()` passes
`_job_id=request_id` so a double form submit cannot enqueue one run twice,
`usage_events` has a `UNIQUE(request_id, kind)` index, and
`usage.record_tailor_run` / `record_duplicate_saved` are upserts. Verified:
three writes of the same run produce exactly one ledger row.

`manage.sh` was the fourth link. `stop_one()` killed, deleted the pid file and
printed "stopped" unconditionally, so a worker that had not actually died was
forgotten and the next start launched a second one alongside it. It now waits
for a real exit, escalates to SIGKILL after 30s, and `start_worker` refuses to
start when an untracked arq worker for this repo is already running. The
detection deliberately does not use `pgrep -f "arq app.worker.WorkerSettings"`,
because `-f` matches the whole command line of every process including the
shell running the pgrep, which reports a phantom worker every time.

### The safety timeout can orphan a finished run (2026-09-10)

`job_timeout` cancels `run_batch`'s coroutine, but `process_queue` polls on
the `asyncio.to_thread` worker thread, which Python cannot interrupt. During
an LLM Batch API backlog that thread can keep going and genuinely
finish, writing every tailored PDF into the session dir, well after the run
was marked `error` and with nothing left to send the results email or record
the cost. Request `zlmevahFd4Q` (2026-09-09) did exactly this: its third of
four sequential batches sat queued past the old 12h ceiling, the run was
failed at 12h, the batch cleared at ~13.5h and all 8 PDFs rendered, and none
of it was delivered. `run_batch`'s `_timeout_message` already anticipated
this ("recover_batch.py ... is the way to actually collect whatever it
produced"), but `recover_batch.py` writes PDFs and nothing else, so the
tracker, `usage_events`, and the email still needed a human.

Two changes close the gap:

- **`job_timeout` raised 12h -> 26h.** The LLM provider's batch SLA is "within 24h"
  *per batch*, and a cache-split run fires up to four sequential batches, so
  a run still making normal progress can pass 12h in a backlog. 26h lets one
  batch sit at its full SLA while the other three run normally, without
  pinning a worker slot for the four days a literal 4x24h ceiling would
  allow. The wait itself is an await-sleep poll, so a higher ceiling costs
  nothing while it holds; a genuinely wedged run is still surfaced early by
  `runs.stuck_runs()` and the admin recovery page.

- **`recover_orphaned_runs`, a cron in `WorkerSettings.cron_jobs`** (every 20
  minutes, `unique=True`, `max_tries=1`). It finds a batch run stuck at
  `error`, or at `running` with no activity for 27h, whose tailored PDFs are
  on disk and whose output dir has been idle for 20+ minutes (the orphaned
  thread has stopped writing). It confirms every LLM batch reports
  `ended` when the server key can see them; an own-key run, whose batches the
  server key cannot retrieve, instead has to be 27h+ old. It then runs the
  same reconciliation the normal finish tail does: rename each PDF to its
  `Company_Role.pdf` name and mark the tracker row `succeeded`, mark the rest
  `failed` (fit-floor skip or no output), record the cost
  (`usage_report.fetch_actual_usage`, else `cost_model.estimate`), and send
  the results email with the Drive link and `report.txt`. Per-job fit scores
  are gone by then (they lived only in the keyword-phase batch results, which
  expire), so `match_results` is `{}` and the report shows `?` for those;
  everything else is real. It only ever advances a run from error/running to
  done/mail_failed, so a run it has handled is skipped next tick, and a
  genuine failure with no PDFs on disk (a bad key, a broken master resume) is
  left untouched.

### `max_tokens` was set inside the working range (the expensive one)

`llm_service.tailor_params` hardcodes `max_tokens=24000`, while
`cost_model.MEASURED_THINKING` puts high-effort two-page thinking at 18,204
tokens. That is a ceiling roughly 30% above the measured average, which is a
cap inside the working range rather than a guard against runaway thinking.

Measured across every high-effort run on `soma-master`: **6 of 14 jobs (43%)
hit `stop_reason=max_tokens`**, versus 0 of 4 at medium effort. Each one is
billed in full for 24,000 output tokens ($0.1200 batched), the resume is
discarded, and `batch_runner`'s truncation retry re-runs the job one tier
DOWN. So the user paid a high-effort premium plus a wasted call and received a
**medium-effort resume**, with nothing anywhere saying so.

Raising the ceiling is cheaper, because you are billed for tokens generated
and never for the ceiling:

    today   24,000 burned + discarded          $0.1200
          + retry at medium (12,302 output)    $0.0615
          = $0.1815, and the resume is MEDIUM
    raised  completes at 26,000 output         $0.1300   28% cheaper
            completes at 32,000 output         $0.1600   12% cheaper
            and the resume is the HIGH one that was asked for

`app/legacy_patches.py` now wraps `tailor_params` to set
`TAILOR_MAX_TOKENS = 48_000`. The main model supports up to 128,000 output
tokens; both execution paths already stream and the Batches API has no
long-request restriction, so this is safe on both. The truncation retry is
left in place as a backstop and should simply stop firing. **If it does not,
the thinking genuinely is runaway and the master resume is the problem, not
this number.**

The same defect existed in `app/interview_prep.py` (`max_tokens=12000` at
`effort="high"` on the main model, under its own measured thinking range); raised to
32,000.

### Per-job scores are persisted instead of discarded

`process_queue` returns a per-job record carrying before-score, after-score,
`fit_verdict`, `fit_rationale`, `missing_must_haves`, `needs_review`,
warnings and trimmed content. `worker.py` handed it to
`email_service.send_bulk_results` and then dropped it, so the only surviving
copy of the fit read was a `report.txt` attachment on one email, and it could
never be joined against the real application outcome recorded on the very
same tracker row.

Eight new `run_jobs` columns (`match_score_before`, `match_score_after`,
`fit_verdict`, `fit_rationale`, `missing_must_haves`, `needs_review`,
`effort_used`, `pipeline_warnings`) are now written by `runs.record_job_scores`
and shown in a new **Fit** column on the Applications tab.
`runs.score_outcome_correlation()` compares the mean score of jobs that
reached an interview or offer against those that did not, and is surfaced as a
"Does a higher score actually get you the call?" card on the Overview tab
(shown only once both buckets have data, same "say nothing until it means
something" rule as the other stats). This is the calibration loop the tracker
exists to make possible: the tracker already knows which jobs reached an
interview, so it can finally be asked whether a higher ATS score correlates
with getting one. Only jobs tailored from 2026-09-02 carry these scores, so it
fills in over time.

`effort_used` is how a silent downgrade becomes visible:
`legacy_patches` wraps `batch_runner._run_batch`/`_run_instant` and records the
`custom_id`s of any batch whose label contains "retry", so the exact jobs that
were re-run at a lower tier are known rather than guessed.

Two free local checks were added in `worker.py` at the same time, both of
which the vendored pipeline cannot do for itself:

- **`_coverage_recheck`**: `validate_tailored` runs BEFORE
  `render_fitted_resume` trims the document, so a keyword whose only
  supporting bullet was cut for space was still reported as "covered in the
  bullet". The check is re-run against the fitted resume already written next
  to each PDF, and only genuinely new warnings are added.
- **`_page_fill_warning`**: `prompts/length/two_page_tail.md` is explicit that
  undershooting is the one failure the pipeline cannot repair ("the fitter can
  only cut, never extend"), and nothing measured it: `batch_runner` warns only
  when a resume runs LONG. Character count per page is a proxy, not a layout
  measurement, so the threshold is deliberately generous.

### Skip poor-fit jobs (Run Settings checkbox)

`llm_service.match_keywords` already returns `fit_verdict`, and
`prompts/keyword_match_prompt.md` is explicit that it is a judgement about the
PERSON versus the ROLE rather than a restatement of the keyword score ("a
resume can score 90 on keywords and still be a stretch"). Until now it gated
nothing: `process_queue` rejects only on `score < floor`.

With the box ticked, `worker.py` runs one up-front fast-model fit read per job
(`_fit_verdicts`) and drops anything the model calls a poor fit before any
the main model call. Costs about 1c per job and saves a full 11-17c tailoring call on
every rejection. The verdict pass is computed **once** and shared with Smart
effort, so ticking both boxes costs the same as ticking one - previously
`_smart_effort_bucket` made its own call per job.

A poor-fit job is reported exactly like a floor rejection: `outcome='failed'`
with a plain-language reason, counted in `jobs_failed`, and listed in the
emailed report so the tracker and the email agree.

### Tailor duplicate job descriptions anyway (Run Settings checkbox)

`jd_index` keys its cross-run duplicate guard on the resume OWNER'S NAME
(`owner_of` returns `contact.name` verbatim, unnormalised). In this database
`soma-master`, `soma-master-trimmed` and `default-old` all carry
`'Soma Sundar Mamilla'`, so a JD tailored with one is permanently blocked on
the other two - which is exactly the role-specific-master-resume strategy this
file recommends elsewhere. `soma-trimmed-abtest` avoids the collision only
because its `contact.name` has a **trailing space**.

Re-keying the index was deliberately NOT done: it would invalidate about 40
existing entries and make already-delivered JDs re-tailorable, i.e.
re-billable. Instead `skip_duplicates` (which `process_queue` has always
supported) is now exposed per run, along with the fuzzy near-duplicate layer,
so a deliberate re-run is a checkbox rather than an impossibility. The
vendored failure message already told users to tick a box that did not exist
in this app; now it does.

### Security fixes

- **The LLM API key was written to `logs/worker.log` in cleartext.** arq
  logs every job argument through `arq.utils.args_to_string`, which calls
  `repr()`, and the key was passed as a positional job argument - so roughly
  the first 46 characters of a live key landed on disk on every run, in a
  world-readable file. `app/queue.py` now defines `Secret`, whose `__repr__`
  redacts, with `reveal()` on the worker side (it also accepts a plain string,
  so a job enqueued by the previous build and still in Redis across a deploy
  does not break).
- **Privileges came from the cookie.** `is_admin` was written at login and
  never re-read, and the middleware re-issues that payload on every request,
  so an actively browsing user could never be demoted and a deleted account
  kept a fully working session. `auth.get_session` now re-reads the account on
  every request: the cookie carries identity, the database carries authority.
- **Deleting an account destroyed its billing ledger.** `accounts.delete()`
  carefully nulls `runs.account_slug` to preserve history, then
  `usage_events` cascaded the whole ledger away anyway. The FK is now
  `ON DELETE SET NULL`, applied to existing databases by
  `db._relax_usage_events_fk` (a standard SQLite table rebuild, idempotent,
  run before `executescript` so `schema.sql`'s own indexes land on the rebuilt
  table).
- **Login leaked account existence by timing.** `accounts.verify` returned
  immediately when no row matched, skipping the ~100ms scrypt cost, a 100x
  difference. It now hashes against a fixed dummy salt on that path; measured
  1.00x afterward.
- **Uploaded resumes were retained forever** in `account_requests`; approve and
  reject now clear `resume_content`.
- `.env`, `.session_secret` and `tailorbird.db` were mode 0644; now 0600.

### Master resumes are validated before a run is paid for

`batch_runner.main()` has always run `resume_store.check_master_resume` as a
pre-flight, and its docstring explains why: a master missing
`experience[].company` contributes zero known employers, so
`_validate_no_fabricated_credentials` reads EVERY real company as invented and
every job in the batch dies after the tailoring is paid for. The web path
never ran it. Both `routes.submit()` and `admin_routes.admin_request_approve`
now do. The stored `jordan` resume is in exactly that broken state today and
is now refused with a clear message instead of failing mid-batch.

### Smaller fixes

- `SCORE_AFTER_TAILORING=1` in `.env` (was 0). Measured cost: 0.33c per job,
  +2.8%. It restores the ATS score of the document actually sent, plus
  `needs_review` and the "Unmet must-haves" warning, none of which existed with
  the after-score off. This reverses the 2026-08-29 default; the reasoning
  there was that the saving was free money, which is true, but it was buying
  the saving with the only quality signal the pipeline produces.
- `resume_parser.parse_resume` ran the main model at the default (high) effort to
  transcribe a page, costing about 4.8c per parse. Now `effort="low"` with
  `max_tokens` raised 8192 -> 16000 (that budget covers thinking AND output on
  an adaptive-thinking model).
- The CSV export in `account_applications.html` used
  `row.querySelector('select')`, which returns the FIRST select in the row -
  the interview-prep tier picker, which precedes the status select in DOM
  order. Any row with interview prep showing exported its prep tier as its
  application status. Now `.status-select`.
- `_keyword_coverage_warnings` counted must-haves twice
  (`missing_must_haves` is a documented SUBSET of `missing_keywords`), so the
  "gap analysis listed N missing keyword(s)" figure was overstated. The same
  double-listing is asked for by `prompts/tailor_prompt.md` itself, which is
  vendored and was left alone.
- `jd_sync` upserted but never deleted, so the SQL mirror only ever grew and
  could disagree with the file it mirrors. It now prunes.
- `audit.record` swallowed every exception silently; it still never breaks a
  login but now logs the failure.
- Six indexes added (`schema.sql` previously had exactly one across the whole
  file) and log rotation added to `manage.sh` at 20MB.
- `panel.compute` corrects the cost estimate's prompt-prefix term using the
  real prefix for the selected resume (`cost_model` is anchored on one run of
  one resume, so it overstated by up to 82% on a light one). The output-side
  term was deliberately NOT re-fitted: every high-effort run on record is
  contaminated by the truncation bug above, so fitting now would bake it in.
- `panel.compute` also warns when a resume sits within four months of the
  61-month `DEEP_TWO_PAGE_YEARS` boundary, because trimming a master for cost
  can silently move it to the smaller bullet budget. `soma-master` sits at
  exactly 61 months; trimming it to `soma-master-trimmed` (58 months) moved it
  from the 28-31 bullet tier to 24-27, so part of that A/B's measured "saving"
  was a thinner delivered resume rather than efficiency.

### Making concurrent runs safe (2026-09-02)

Runs execute concurrently (default 5, `TAILORBIRD_MAX_CONCURRENT_RUNS`).
Before this they were effectively serialised, but by accident rather than
policy: `process_queue` blocked the event loop, so a second job could not
start. Once that moved off the loop (`asyncio.to_thread`), five pieces of
shared state had to be fixed before concurrency was actually safe. Sharing one
API key across runs is NOT one of them: two batches billed to one key run fine
in parallel.

- **`jd_index.record` had no lock at all.** This was the real blocker, and the
  cost of ignoring it is money: a lost entry means an already-DELIVERED job
  description is no longer recognised, so the next time it is queued it gets
  tailored and billed again. Measured with 8 concurrent writers against a
  throwaway index, **177 of 200 entries were lost**. `legacy_patches` now
  wraps it in `jd_index_lock()`: a `threading.Lock` for threads inside the
  worker plus an `fcntl.flock` for separate processes (a second worker, the
  vendored CLI, or the old Streamlit app if ever pointed at the same output
  directory). flock is advisory and per open-file-description, so both layers
  are needed and neither subsumes the other. Re-measured: 200/200 survive.
- **`app/jd_sync.py` deletes rows absent from the snapshot it loaded**, so it
  now holds that same lock across load AND reconcile. Without it, an entry
  written by another run between the load and the delete would be pruned
  straight back out.
- **SQLite was in `delete` (rollback journal) mode.** Now `WAL` with
  `synchronous=NORMAL` and a 30 second busy timeout, set on every connection
  in `db.get_connection` (a no-op when already WAL, and it self-heals a
  database restored from an older backup). Verified with 5 concurrent runs
  doing 60 real writes each: 0.1s, no "database is locked".
- **`session_dir` was `{resume_slug}_{YYYYmmdd-HHMMSS}`**, unique only to the
  second, so two runs of the same resume submitted in the same second shared
  one queue directory and would consume each other's job files. It now carries
  the `request_id`, which is already unique and makes a session directory
  trivial to tie back to its run by eye.
- **Truncation-retry tracking** was a process-global set cleared at the start
  of each run, so one run's reset could wipe another's flags. Now thread-local
  via `legacy_patches.reset_retried()`.
- **WeasyPrint is not thread-safe.** It sits on Pango/cairo/GObject, C
  libraries with process-global state, and moving runs into threads put
  concurrent renders in one process for the first time. Measured, not assumed:
  10 concurrent renders across 5 real master resumes **segfaulted the
  interpreter** (SIGSEGV, core dumped). That is not catchable - it kills the
  worker outright and takes every in-flight run with it, mid-batch, after
  their main-model calls are paid for. `legacy_patches` now serialises it with a
  reentrant lock around BOTH `_render_document` (which covers `page_count` and
  the `fit_to_pages` trim loop) and `render_resume_to_pdf` (which additionally
  covers `Document.write_pdf`, cairo work happening outside
  `_render_document`). Reentrant because the second calls the first. The cost
  is negligible: a resume renders in under a second while its batch waits
  minutes to hours on the LLM provider, so the network wait stays fully parallel.
  Re-tested after the fix: 10 concurrent renders, no crash, extracted text
  identical across threads (raw bytes differ only by the embedded PDF
  timestamp).

Billing is never shared across concurrent runs: each run builds its own
LLM client from the key it was submitted with, and `jd_index` is keyed
per resume owner. "Double billing" in this file always means ONE submission
charged twice to its own key, never one account paying for another.

**WAL changes backup semantics, so `scripts/backup_data.sh` changed too.** It
archives `tailorbird.db` directly, and in WAL mode a committed transaction can
still be sitting in `tailorbird.db-wal` rather than in the main file, so a
backup taken during a live run would silently omit recent commits and look
perfectly healthy. The script now runs `PRAGMA wal_checkpoint(TRUNCATE)` first
(best effort: a busy database logs a warning rather than aborting the backup)
and includes the `-wal`/`-shm` sidecars only when a checkpoint could not
remove them, so a clean run emits no tar warnings into the cron log. Verified
end to end by restoring a real archive.

### Traps found reviewing the fixes themselves (2026-09-02)

A `/code-review high` pass over the whole change set caught ten issues,
three of them introduced BY the fixes above. They are recorded because each
one is a trap the next person can fall into the same way:

- **`CREATE INDEX IF NOT EXISTS` still fails if the TABLE does not exist.**
  The new indexes were written above `CREATE TABLE usage_events` in
  schema.sql, which broke every brand-new database (`no such table:
  main.usage_events`) while looking perfectly fine on this one, because the
  table already existed here. Fresh installs and
  `scripts/migrate_to_new_server.sh` were the only things affected, so
  nothing local would ever have shown it. Indexes now live at the END of
  schema.sql, after every CREATE TABLE, and that ordering must be preserved.
- **`threading.local` is the wrong tool once work moves to `to_thread`.**
  The truncation-retry tracking was made thread-local to stop concurrent runs
  clobbering each other, which broke it outright: it is WRITTEN inside
  `batch_runner.process_queue` (worker thread) and was being READ from
  `run_batch` (event loop), so it was always empty and `run_jobs.effort_used`
  was silently wrong for every job. Both the reset and the read must happen
  on the same thread as the work - `worker._process` does both inside the
  thread and returns the ids out.
- **Raising `max_tokens` requires checking whether the call streams.** The
  SDK refuses a non-streaming request whose max_tokens implies over 10
  minutes of generation (3600 * max_tokens / 128000, cliff at 21,333).
  `interview_prep` was raised to 32,000 while still using
  `client.messages.create`, which would have failed the entire Thorough tier
  before sending. It streams now. `llm_service.tailor_resume`'s own
  docstring documents this wall; it is easy to raise a ceiling elsewhere and
  not re-read it.
- **A "mirror" that prunes must distinguish "empty" from "failed to load".**
  `jd_index.load()` deliberately returns an empty index for a missing OR
  corrupt file, so `jd_sync`'s new prune deleted every row precisely when the
  SQL table was the last surviving copy. This really happened to the live
  database during testing (the source of truth, jd_index.json, was untouched,
  so dedup and billing were never at risk, and the mirror was rebuilt from
  it). The prune now no-ops on an empty load and logs why.
- **A UNIQUE index cannot be added to data that already violates it.**
  `usage_events(request_id, kind)` would raise inside `init_db()` on any
  database carrying the very double-billing it exists to prevent, refusing to
  boot. `db._dedupe_usage_events` collapses those groups first, keeping the
  highest id (the attempt that actually finished).
- **Do not delete the pid file before confirming the process died** -
  `manage.sh` did, which in the one case the guard exists for discarded the
  only record of a survivor. The SIGKILL grace period also went from 30s to
  120s (`TAILORBIRD_STOP_GRACE`), because a batch legitimately runs for hours
  and `max_tries=1` means a killed run is never retried.
- **A free, intentional skip is not a failure.** Poor-fit skips were being
  recorded as `outcome='failed'` and counted in `jobs_failed`, so turning the
  checkbox on made the Tailoring success rate KPI look worse. They now use
  `outcome='skipped'` with its own badge, mirroring the existing treatment of
  duplicates, and carry the verdict that caused the skip.

### Dashboard numbers must come from run_jobs.outcome (2026-09-02)

An accuracy audit of every Overview metric against ground truth found three
places where a deliberate, free, unbilled SKIP was being counted as a failure
or as spend. All three are fixed, and the pattern behind them is the thing to
remember: **`runs.jobs_succeeded`/`jobs_failed` are denormalized counters sized
from batch_runner's `failures` dict, and that dict reports a skipped duplicate
as a failure** (it is how `process_queue` signals "moved to
queue/duplicate/"). Anything deriving a rate from those columns inherits the
error. `run_jobs.outcome` is the ground truth and already distinguishes
`succeeded` / `failed` / `duplicate` / `skipped` / `pending`.

- **Tailoring success rate counted duplicates as failures.** `stats_for_account`
  summed the denormalized columns, so `sai-krishna-banda` read **33% when the
  truth was 100%** - every job that actually reached a tailoring call had
  succeeded; the other two were free duplicate skips. `ashritha-banda` read
  58% instead of 69%. It now counts `run_jobs.outcome` directly, which also
  self-corrects every run already on record, and returns a separate
  `jobs_skipped` so skips can be shown as what they are.
- **Job success rate counted jobs that never produced a resume.**
  `job_application_success_rate` and `job_success_rate_by_resume` grouped by
  `application_status` with no outcome filter, and the tracker lets a status
  be set on any row - in real data 5 duplicate and 4 failed jobs had been
  marked `withdrawn`, putting them in the denominator of a rate about jobs
  actually applied to. Both now filter `outcome = 'succeeded'`, matching
  `score_outcome_correlation`, which already did.
- **The spend trend chart charted money that was never spent.**
  `usage.spend_totals` summed every `usage_events` row including
  `duplicate_saved`, which records AVOIDED cost. The "Spent this month" KPI
  directly above the chart already excluded it, so the two numbers on one page
  disagreed: `sai-krishna-banda`'s chart read **$0.3868 against $0.0925 of
  real spend, a 4.2x overstatement**. Commit 50b513d had fixed
  `summary_for_account` and missed this one. Duplicate savings remain visible
  on their own clearly-labelled stat card, which is where avoided cost
  belongs.

Verified afterwards by rendering the Overview tab for every real account,
including accounts whose runs all errored and accounts with zero successful
jobs: all render 200 with no template errors, and rates correctly show `-`
rather than a fabricated 0% when there is nothing to measure.

### Surviving a network drop mid-run (2026-09-02)

`batch_runner._run_batch` polls `messages.batches.retrieve()` every 30 seconds
for the whole life of a batch, which is minutes to hours. The LLM SDK
retries a connection error twice and then raises; the exception unwound out of
`process_queue` and `worker._fail_run` marked the run errored. With
`max_tries=1` nothing picked it up again.

What that abandoned is the point: **the batch is still running on the LLM provider's
side and will be billed**. So a few seconds of lost connectivity during an
hours-long run threw away a paid batch and delivered nothing - no PDFs, no
email, no tracker rows. Observed for real on 2026-09-02, a run died with
`error_message = "Connection error."` while its batch carried on.

`legacy_patches._resilient_run_batch` replaces `_run_batch` with a poll loop
that rides out transient faults. Three rules keep it safe:

1. **`batches.create` is never retried.** Retrying a create would submit a
   SECOND batch and bill twice, the exact failure the rest of that file exists
   to prevent. If create fails no batch exists, so the error propagates.
2. **Only transient faults are tolerated** - connection errors, timeouts, 408,
   409, 429 and 5xx. An auth error or a 400 is permanent and still raises
   immediately rather than spinning (verified: a 401 raises in 0.00s after one
   attempt).
3. **The tolerance is bounded.** After `TRANSIENT_GRACE_SECONDS` (1 hour) of
   CONTINUOUS failure it gives up; any success resets the budget. Verified it
   still calls `create` exactly once on the give-up path.

`_with_retry` reads `TRANSIENT_GRACE_SECONDS` at CALL time rather than binding
it as a default argument, because a default argument freezes the constant at
import and makes it untunable (which is also what made the first version of
the test hang).

The other drop vectors were already safe and were re-checked:

- **SMTP drops on delivery**: caught, run becomes `mail_failed`, and the PDFs
  stay on disk and downloadable from the Applications tracker.
- **Redis drops**: everything the user cares about (PDFs, DB rows, email)
  happens INSIDE `run_batch`; arq only writes its own bookkeeping after the
  function returns, so a drop there loses arq's result record, not the
  results. The event loop is also no longer blocked, so arq's keepalive and
  health check actually run now.
- **Enqueue fails at submit**: caught, the run is marked `error` with the
  reason, and nothing has been billed at that point.
- **SQLite contention**: WAL plus a 30 second busy timeout.

### `manage.sh` refuses to stop the worker mid-batch (2026-09-03)

`stop_one`/`restart` used to send SIGTERM, wait up to `TAILORBIRD_STOP_GRACE`
(120s), then SIGKILL regardless, with only a printed warning. That is not
real protection: a tailoring batch runs for hours, so 120s never covers a
real one, and `max_tries=1` means a killed run is never retried - it stays
`running` forever with no PDFs, no email and no billing row, after its
the main model calls are already paid for.

`stop_one` now checks `runs.status = 'running'` in the database *before*
sending any signal, for the worker target only (the FastAPI process never
runs a batch itself, so stopping/restarting `web` is always safe regardless
of what the worker is doing). If any run is in progress it refuses outright,
printing which request(s) and lists an explicit override:
`FORCE_STOP=1 ./manage.sh stop worker`. `restart` inherits this for free -
it shells out to `stop` first under `set -e`, so a refusal there aborts
before `start` is ever reached. The no-target `stop`/`restart` order was
also swapped to check worker first, so a refusal leaves `web` untouched too
instead of stopping web and then failing halfway through.

The old wait-then-SIGKILL logic (`_kill_and_wait`, `STOP_GRACE`) is kept as
the fallback once a stop is actually authorized (normal exit, or an explicit
`FORCE_STOP=1`) - a graceful SIGTERM should still be given a real chance to
finish cleanly before anything is killed outright.

### Server-side submission idempotency (2026-09-11)

Priority 0 fix from the end-to-end reliability review. `submit()` used to
mint a fresh `request_id = secrets.token_urlsafe(8)` on every single call,
with no server-side link back to the click that produced it. The only guard
against a double submission was client-side (`intake.html`'s
`hx-disabled-elt` plus a `submitted` Alpine flag set from the response) -
a slow network causing a browser-level retry, a second open tab, a bfcache
resume of the page, or a direct POST all bypassed it completely, each one
producing a second `runs` row, a second arq job, and a second real charge
for the same batch. `_job_id=request_id` on the arq enqueue call looked like
a dedupe guard but never was one: it only stops arq re-running one job that
already exists, and `request_id` was minted fresh per call, so two clicks
always produced two different job IDs.

The fix is `app/idempotency.py` plus a new `submission_tokens` table.
`intake.html` now generates one random token per page load
(`crypto.randomUUID()`, with a fallback for older browsers) and resends it
as a hidden `idempotency_token` field on every submit of that same form -
nothing on the page ever resets it, so a genuinely new attempt only exists
after a real reload. `submit()` claims the token with a single atomic
`INSERT ... ON CONFLICT(token) DO NOTHING` against `submission_tokens.token`
(the primary key) right after authorization and before `request_id` is
minted: of two concurrent requests carrying the same token, exactly one gets
`"claimed"` and proceeds; the other gets `"duplicate"` and is handed back the
first request's actual result (the same `submit_result.html`, so the retry
looks and behaves like success) instead of creating a second run. A token
reused with a different payload hash (built from account, resume, email,
processing mode and the exact job list) is a `"payload_mismatch"`, refused
with a message to refresh the page, rather than either silently resubmitting
or silently blocking a real second click. An empty token (an old cached page
still open, or a raw script/curl call) always fails open as `"claimed"` -
this is a reliability safety net for a form that already requires a real
session, not an authorization boundary.

`app/worker.py` gained a `purge_submission_tokens` cron (hourly, minute 17,
alongside the existing `purge_deleted_jobs`) since a claimed token is only
ever needed for the few seconds between one page's own retries.

Verified with a 45+22-assertion pair of tests against a copy of the live
database: the module-level test covers `payload_hash` stability and order
sensitivity, the claim/duplicate/mismatch/fail-open state machine, and
`ON DELETE CASCADE` when an account is removed; the route-level test posts
to the real `/submit` route twice with the same token (with `app.queue.
get_pool` stubbed so nothing reaches the real Redis/worker) and confirms
exactly one `runs` row and one arq enqueue happen, that both HTTP responses
name the same `request_id`, that a new token still enqueues normally, that a
reused token with different content is refused rather than duplicated, and
that an omitted token still succeeds.

### A '/' in a job's "Company or role" label crashed the batch instantly and left it stuck forever (2026-09-19)

Real incident, request `Bmm3z8_G3YA` (account `soma`, submitted 2026-09-19
00:18:47 UTC): pasted a job with the "Company or role" field set to
`Turing_Senior Software Engineer - AI Evaluation / Coding Agents`. `submit()`
already runs this field through `_validate_stem()` ("it names a PDF and a
tracker row, so it has to be real"), but that function only checked for
`\r`/`\n`, length, and at least one alphanumeric character - it never
rejected `/`. The stem is stored as-is in `run_jobs.stem` and later used
directly by `app/worker.py`'s `run_batch()` at
`(queue_dir / f"{job['stem']}.txt").write_text(job["jd"])`. `pathlib` reads
the `/` as a directory separator, so this tried to write into a `queue_dir`
subdirectory that was never created, raising `FileNotFoundError` 0.03
seconds after the task started - before a single fast-model or main-model call, so
nothing was billed.

The bigger problem was what happened *after* the crash: nothing. The
exception happened above every piece of code that could have called
`runs.update_status(status="error", ...)` or sent a failure email (both live
inside `run_batch()`, after this point), so arq just logged the traceback
and stopped. Per `max_tries=1` (deliberate, to never double-bill a paid
batch) it never ran again. The `runs` row sat at
`status='running'` with `error_message=NULL` indefinitely - not "still
processing", just silently abandoned, invisible to `recover_orphaned_runs`
too (that only reconciles a run once a *later* run for the same account has
since finished, which hadn't happened here).

Fixed at the actual point of failure: `_validate_stem()` now rejects `/` and
`\` in the "Company or role" label with a clear message, the same way it
already rejects a line break, so a stem that would break a filesystem path
is refused at submission - before anything is queued or billed - instead of
crashing deep inside `run_batch()` with no user-visible error. The upload
path (`Path(filename).stem` for a `.txt` upload) was already safe: `pathlib`
strips any `/` in an uploaded filename as part of parsing the path itself,
so only the free-text paste field could ever carry one through.

Verified by importing the real `app.routes._validate_stem` post-fix and
confirming it rejects the exact crashing string (`Turing_Senior Software
Engineer - AI Evaluation / Coding Agents`) and a backslash variant, while
still accepting a normal label and preserving the existing empty-label
message. `grep`'d `logs/worker.log` for the same `FileNotFoundError` pattern
across its full history - this was the only occurrence, not a recurring
pattern. The stuck `Bmm3z8_G3YA` row was repaired directly via `runs.
update_status()` (the same function `run_batch()` itself calls on a caught
failure) to `status='error'` with an `error_message` explaining what
happened and that the job needs resubmitting with the `/` removed.


## Results email copies (2026-11-24)

`results_email_cc` (one row per results address, `cc` a comma-separated list) adds a Cc to the tailored-resume
results email, in `app/worker.py`'s send wrapper (`_add_results_cc`), never to the failure notice. The owner's row:
owner@example.com, cc cc@example.com. Results links to Drive work for the Cc too, since run
folders are shared "anyone with the link can view". Change or remove it with a plain UPDATE or DELETE on that table.
