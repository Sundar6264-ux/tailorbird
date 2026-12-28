# Planned work, superseded plans, and known gaps

## Planned: move to AWS + SQLite -> Postgres, together, when real traffic justifies it

Decision made 2026-08-30: stay on this server with SQLite as-is for now -
this deployment is being treated as a dev/low-traffic tool, not something
worth migrating speculatively. Both changes below happen TOGETHER, at the
same real inflection point, rather than as two separate cutovers:

- **Move to AWS** (real production hosting - EC2/ECS/Fargate, real
  networking/TLS, replacing the current Tailscale Funnel routing).
- **Migrate the database from SQLite to Postgres.** `app/db.py` is raw
  `sqlite3` with no ORM, 13 tables, ~118 query call sites across 13 files -
  a real, multi-day rewrite (placeholder syntax `?` -> `%s` everywhere,
  connection pooling, `PRAGMA table_info` -> `information_schema`, the
  `strftime()`-based date-bucketing queries in `usage.py`/`runs.py` need
  real logic changes, not just syntax swaps), plus a full regression pass
  since it touches nearly the entire app. See git history / conversation
  from 2026-08-30 for the fuller breakdown if this needs re-scoping later.

Bundling them is deliberate, not just convenient: doing both at once means
one real cutover/downtime window instead of two, and AWS's managed Postgres
(RDS) removes the "stand up a Postgres instance just to migrate onto it"
friction entirely - provisioning one there is trivial, versus doing it on
this single self-hosted server first. The real trigger to actually start
this is measurable, not a feeling - e.g. real concurrent-write contention,
needing the web app and worker on separate machines (SQLite can't be
shared across machines; Postgres can), or genuinely growing past what one
person operating a single server can keep up with. Until one of those is
real, this stays exactly as it is - see "Backups and server migration"
in `operations.md` for how this server is kept resilient in the meantime.


## Planned: pre-tailoring fit analysis (scoped 2026-09-02, not built)

**Update, same day**: the "one fast-model call per job" this section calls for
already exists - `llm_service.match_keywords`'s `fit_verdict`/
`fit_rationale` fields (see "Smart effort" in `costs.md`) are exactly the band +
reasons described below, just never persisted or shown before a run
starts. The "Do NOT auto-select effort silently" decision right below was
also revisited and reversed for effort specifically (not skip) - "Smart
effort" in `costs.md` auto-selects a cheaper tier for strong/good-fit jobs with no
manual step, the account owner decided the automation was worth it once
the real breakeven math showed it) - `TAILOR_EFFORT` staying globally unset
is unaffected, this only auto-picks per-job on top of whatever's selected.
The pre-submission triage UI itself (checkboxes before you hit "Send to
pipeline", persisted `run_jobs` columns so the verdict survives into the
tracker) is still not built - what shipped is the after-the-fact effort
branch, not the before-the-fact review screen. Rest of this section is the
original scoping, kept for whenever that UI is actually built.

An "Analyze fit" step on the intake page, run *before* "Send to pipeline",
so a large batch can be triaged down to the jobs worth tailoring (and
optionally split by effort band) instead of tailoring all of them blind.
Motivation is the cost finding in `costs.md`: on a heavy resume every tailored job
is ~$0.13-0.17, so skipping the weak matches is real money and also stops
weak applications going out.

Intended shape (mirrors `cover_letter.py` / `interview_prep.py`): new
app-owned `job_fit.py`, one fast-model call per job (~$0.01/job, so ~$0.15 for a
15-job batch - cheap enough to always run), own-key billing with no
server-key fallback, results persisted (a new `job_fit_analyses` table,
since an analysis can exist before any run row). Output per job: keyword
coverage split into must-have vs nice-to-have (reuse the vendored
`llm_service` keyword-coverage function for this half so the number
doesn't disagree with what a real run reports), a fit **band** (Strong /
Moderate / Weak / Skip) with 2-3 concrete reasons, and a suggested action
(skip / tailor-medium / tailor-high). Deliberately a band + reasons, not a
bare 0-100 - same false-precision caution as the `min_applied` guard on the
Overview stats. Honest-match prompt (no inventing resume content, an
honest "this is a reach" over a flattering score), same as the cover-letter
prompt. UI: a ranked table with checkboxes that carry the chosen jobs into
the real run; the Run Settings panel can pre-set effort per band.

Decisions already made in that discussion:

- **Do NOT branch effort on the batch-wide fit floor.** The floor is one
  threshold for the whole batch and says nothing about the distribution of
  the jobs that pass it. Branch on each job's own before-score instead.
- **Do NOT auto-select effort silently.** Only `effort=high` is measured;
  medium/low output quality is untested, and `TAILOR_EFFORT` was
  deliberately left unset so effort stays a conscious choice. Start as a
  *recommendation* shown next to the effort picker, keep the pick manual.
- **Stay single-provider (the LLM provider only).** Bringing in other providers for
  the fit read was considered and rejected: resume-JD fit judgment is not a
  task where another model clearly wins, ensembling buys marginal
  noise-reduction for 2-3x cost and integration, and this app's entire
  stack (vendored pipeline, BYOK = one LLM key, `cost_model.py`,
  `usage_report.fetch_actual_usage`, the "never fabricate a cost" rule)
  assumes one provider - a second one is a project, not a feature. If a
  confidence signal is ever wanted, run the same model prompt twice with
  different framings (or the fast model + the main model) and flag divergence. The real
  improvements are prompt/method: feed the structured resume JSON not raw
  text, separate must-have from nice-to-have, and calibrate the bands
  against real interview/offer outcomes from the tracker over time.

Rough effort: a medium feature, ~1 day with the QA pass, comparable to the
cover-letter and interview-prep additions.


## Known gaps versus the old app

Not migrated, real functional differences (as of this writing):

- **No in-browser single-job flow.** The old app's "Single job" tab tailors one
  job and shows the fit-score analysis plus a download button live in the
  browser, no email required. Every Tailorbird submission, single or batch,
  requires an email address and only ever delivers by email.
- **No interrupted-run recovery UI in the old app's sense** - the old app's
  Batch tab is synchronous-in-session with a recovery panel for picking a run
  back up after closing the tab mid-run, and Tailorbird only migrated the
  *other* old tab ("Bulk & Email" - background thread, page doesn't need to
  stay open, always emailed). What Tailorbird has instead (see "Batch
  Recovery tab" in `dashboard.md`) is a narrower, admin-only view of runs that look
  orphaned system-wide, not a per-session recovery flow.
- **No `batch_admin.py` equivalent** - the old app's CLI for pulling batch
  results straight from the Batches API for cost measurement has no port here.

Deliberately not migrated, by design: the shared/public password login tier
(retired here, intact in the old app); `logins.csv` (Tailorbird has its own,
separate `audit_log` table instead - not the same history); any of the old
app's historical usage/cost data (Tailorbird's Billing tab only reflects
activity from when Tailorbird itself started tracking it).
