# The account dashboard and the application tracker

## The account dashboard (`app/account_routes.py`, `GET /account`)

Every signed-in account's own page (admins included) - distinct from
`admin_routes.py`'s "Manage accounts," which manages *other* people. Tabs, left
to right: **Overview** (KPIs, spend and tailored-resume trend charts with
Daily/Weekly/Monthly toggles), **Profile**, **API Key** (account-scoped BYOK -
everything the dashboard does bills to this key; non-admins have no
server-key fallback), **Resumes** (multiple named resumes, upload + the model
auto-fill with same-person duplicate detection, or free hand-edit of the JSON),
**Applications** (the tracker - see below), **Billing** (the usage ledger),
**Help** (in-app usage guide, `partials/account_help.html`).

### Batch Recovery tab (admin-only, added 2026-09-03)

`GET /admin/recovery` (`app/admin_routes.py`), linked from the dashboard's
admin action row next to Pending requests and Manage accounts, with the same
solid-badge-when-nonzero treatment. Lists every run system-wide (not scoped
to one account, since a stuck run's cause - a worker crash, a host reboot -
is an operational fact about the server, not something any one account
caused) that is `status = 'running'` with no `run_batches` activity in the
last 2 hours - `runs.stuck_runs()`. A run legitimately mid-batch keeps
getting fresh `run_batches` rows as each phase (keyword-match, tailor,
rescore) submits, so this only flags a run that has genuinely gone quiet,
not one that's simply taking hours, which tailoring batches routinely do.

**Deliberately view-only, not a "Recover" button** - `app/legacy/recover_batch.py`
(vendored, see its own docstring) fetches real, already-billed batch results
from the LLM provider and writes PDFs to disk, but it was built for the OLD app's
session/JSON layout: it knows nothing about `run_jobs` tracker rows, the
results email, or `usage_events` billing rows, all of which are Tailorbird-
specific and postdate it. A one-click button here would either need a real
rewrite of `recover_batch.py`'s output path to drive Tailorbird's own
`worker.py`-shaped completion (a bigger feature, not built), or would
silently produce PDFs that never show up anywhere a user looks - both worse
than being honest that this is a manual, SSH-driven step. Each listed run
shows the exact command to run (`scripts/recover_batch.py`, a small
app-owned wrapper - see its own docstring for why `app/legacy/recover_batch.py`
can't be invoked directly: it's a flat-import CLI that only resolves once
`app/__init__.py`'s sys.path bridge has run, which importing `app` triggers
as a side effect), pre-filled with that run's real `session_dir` and any
batch ids already recorded for it. The page itself never calls the
LLM API, never touches `queue/`, and never writes anything - `runs.stuck_runs()`
is a plain read query. Verified end to end: empty state renders correctly
with zero stuck runs, and a real synthetic stuck run (created 5 hours ago,
one stale `run_batches` row) rendered with the correct command, then both
the run and its QA admin account were deleted with `demo-account` confirmed
untouched.

### "N batches running" notification (added 2026-09-03)

Above the Needs attention nudge on Overview: an amber banner while any of
this account's runs are `status = 'running'`, one line per run naming its
job count, start time and current phase (reuses `runs.run_phase()`, moved
out of `app/routes.py`'s `status_lookup` into `app/runs.py` so both places
share the exact same wording instead of two copies drifting apart), plus a
green/amber/red completion notice for anything that finished in the last 24
hours (`done` green - "check your email or Drive folder", `mail_failed`
amber with the real `mail_error`, `error` red with the real
`error_message`) - `runs.active_and_recent_runs()`. The 24-hour window is
deliberate: there's no dismiss button here (unlike Needs attention, which
gained one via the row-level Delete described below), so a fixed recency cutoff
is what keeps a months-old completed run from cluttering Overview forever,
same "say nothing once it's stale" instinct as the rest of this page.

**Real bug fixed 2026-09-04**: the completion notice originally rendered one
full-size box PER FINISHED RUN, above Needs attention. A real account
(`sai-krishna-banda`) had 8 runs finish in one day, so its dashboard showed
8 stacked green boxes before Needs attention even came into view - reported
as "the batch success message overwrote the not applied notification, I
can't see it, maybe it's sitting behind it" (not literally an overlap - the
alerts are plain block-flow divs, no CSS position tricks anywhere near
them - just enough vertical stacking to read that way). Fixed by grouping
the completion notices by outcome (one box for done, one for mail_failed,
one for error, each shown only if that group is non-empty) and moving the
whole group BELOW Needs attention instead of above it, since a "here's what
finished" FYI is less actionable than a genuine nudge and shouldn't push it
out of view. Each group is capped to its 3 most recent runs with a "...and
N more." tail, the same truncation pattern `needs_attention`'s own company
list already uses two blocks up. Verified with the real `sai-krishna-banda`
data (8 done runs -> one green box, 3 named, "...and 5 more.") and confirmed
Needs attention now renders directly beneath it, not buried under 8 boxes.

Verified end to end with three real synthetic runs (one running, one done,
one mail_failed) rendered on the dashboard, each showing the correct
color/wording, then cleaned up with `demo-account` confirmed untouched.

### "Needs attention" nudge (added 2026-08-29)

An amber alert at the top of Overview, shown only when there's something to
say - `runs.needs_attention()` returns two lists, both computed with
Python-side cutoff timestamps (same reasoning as `usage.py`'s "this month"
fix - these columns are stamped in local time, SQLite's own `'now'` isn't):
**stale_applied** (sitting at Applied/Interview with no status change in 10+
days - a follow-up nudge, or a reminder to update the real outcome if you
already heard back) and **forgotten_to_apply** (tailored successfully 5+
days ago but still at the default `not_applied` - a nudge that it may have
been tailored and never actually sent). Purely internal - no new external
dependency, no new cost, just a query against data already being collected
by the tracker. Links straight to the Applications tab via
`?section=applications`.

**stale_applied only counts delivered jobs (2026-09-20).** Its query was the
one place in `runs.py` missing `rj.outcome = 'succeeded'` (`forgotten_to_apply`
and every stat already had it). The tracker lets you set a status on any row,
including Failed, Skipped and Duplicate ones that never produced a PDF, and
real failed and duplicate jobs had already been marked Withdrawn (which is why
the stats got the filter on 2026-09-02). A failed job marked Applied would
have shown "follow up on this" forever. No live row was in that state, so
nobody saw it; found in an audit. Verified with a throwaway account holding
four Applied jobs 30 days old (succeeded, failed, skipped, duplicate): all
four listed before the fix, only the succeeded one after.

**Clearing it (2026-09-03, reworked 2026-09-10)**: a job you genuinely
decided not to send never stops being `not_applied` on its own, so it nagged
here forever with no way to silence it - a real complaint, since a fit-floor
pass doesn't mean every screened job gets applied to. The first fix was a
seventh application status, `not_applying`. That was replaced on 2026-09-10
by a per-row delete: a quiet trash icon (`button.row-delete-btn`, greyed
until hovered) sitting beside the status pill in the same cell
(`.status-cell` flex row in `account_application_row.html`), at the row's
right edge. A job you don't want is gone from the tracker entirely rather
than parked in a status you never look at.

Delete is a **soft delete** - `run_jobs.deleted_at` is set (add-only column,
`db._MIGRATIONS`). Every account-facing query in `app/runs.py` filters
`rj.deleted_at IS NULL`, so a deleted job leaves the tracker list, the
status chips, all four Overview stats (`stats_for_account`,
`job_application_success_rate`, `job_success_rate_by_resume`,
`score_outcome_correlation`), the "Resumes tailored" trend, and both
`needs_attention` lists at once - one filter, not a whitelist to keep in
sync. `usage_events` is never touched: the job really was billed and Billing
stays truthful. `get_application`/`get_application_row` also exclude deleted
rows, so a stale tab can't POST a status change or a cover-letter request
against one.

The row then sits in a **"Recently deleted (N)"** `<details>` panel below
the table (`partials/account_deleted_panel.html`, wrapper id
`account-deleted-panel`) for `runs.DELETED_RETENTION_DAYS` (7). From there,
**Restore** clears `deleted_at` (the previous `application_status` is intact,
so an accidentally-deleted "Applied" job comes back as Applied) and **Delete
permanently** hard-deletes the row and unlinks its PDF now. After 7 days
`app/worker.py`'s `purge_deleted_jobs` cron (`WorkerSettings.cron_jobs`,
`minute=37`) hard-deletes the row and unlinks
`output_dir/resume_pdf_filename` (path-confined to the run's own dir).

htmx wiring: **Delete** from the main table does a surgical
`hx-swap="outerHTML"` on `closest tr` (the response is only an OOB refresh of
the deleted panel, so the row vanishes and the panel count updates without
disturbing other rows' expanded `<details>` - same care as the status swap).
**Restore** and **Delete permanently** from the panel re-render the whole
`#account-applications` partial, since "row moves between two lists" has no
surgical single-swap and you're not mid-triage in the main table when you
click them.

The 27 rows that were `not_applying` at migration time (`soma` 18,
`saibanda` 9) were moved into this 7-day window by
`db._migrate_not_applying_to_deleted` - "not applying" meant "I'm not
applying to this," and Restore is there for any the owner wants back.
Verified end to end (throwaway account, synthetic run): delete leaves the
tracker + drops the tailoring-success stat, restore brings it back with its
status and the stat, delete-permanently and the backdated purge cron both
remove the row and the PDF, ownership is enforced on all three, and the
27-row real migration landed exactly as counted with `demo-account`
untouched.

## The application tracker

One row per job, in `run_jobs`, populated by `app/worker.py` after
`batch_runner.process_queue()` returns - works identically for a single pasted
job or a whole batch upload, instant or batch processing mode, since they all
go through the same `run_jobs` rows. For each job: `job_naming.parse_company_role()`
turns the stem (a pasted "Company or role" label, or an uploaded filename) into
a clean company/role split for free (no API call) - split on the first
underscore/hyphen or a natural separator like " - "/" @ ", title-case, expand a
small built-in abbreviation dictionary (swe -> Software Engineer, and similar).
That same (company, role) names the output PDF
(`FirstLastName_Company_Role.pdf`, e.g. `SomaSundarMamilla_Google_Software_
Engineer.pdf` - candidate name added 2026-09-03 at the account owner's
request, since several people's resumes land in one inbox/Drive folder and a
bare `Company_Role.pdf` gives no way to tell whose it is at a glance; the
name is flattened with no internal separator, matching how the vendored
`pdf_renderer.default_output_path` already names its own default file) - the
file is copied alongside the vendor-named original under this nice name, and
*that* renamed dict is what gets passed into `email_service.send_bulk_results()`,
so the emailed/zipped/Drive-uploaded PDF gets the nice name too, not just the
tracker's download link. See `app/worker.py` for the exact sequence, and
`app/job_naming.py`'s module docstring for what the heuristic can't do (won't
fix a company's own stylized casing like IBM or JPMorgan, won't expand an
abbreviation outside the built-in list) - an accepted tradeoff for not spending
an extra API call naming every job.

Recommended upload filename convention (documented in-app on the intake page
and the dashboard's Help tab): `Company_Role.txt`, e.g.
`Google_Software_Engineer.txt` or `google_swe.txt`.

A job that fails to tailor still gets a `run_jobs` row (`outcome='failed'`,
`failure_reason` set) instead of silently vanishing - the full reason sits
behind a collapsed "Why?" `<details>` (same pattern as the JD's own "View"
toggle), not dumped inline, since a real fit-floor rejection reason runs to
several sentences. Status (not_applied/applied/interview/offer/rejected/
withdrawn) is user-edited from the tracker, ownership-checked on every write,
and color-coded (`.status-select.status-*`, `style.css`) - blue for Applied,
purple for Interview, green for Offer, red for Rejected, amber for
Withdrawn, muted for Not yet applied.

**A `table-layout: fixed` column table needs its width rule updated every
time a column is added or removed, or the last one silently collapses.**
`.applications-table` (`style.css`) hardcodes a percentage width per column
by `nth-child` position so every column - Status included - fits without
horizontal scroll. Adding the Fit column earlier without updating this table
left 9 real columns sharing 8 percentages that summed to 100%, so the 9th
(Status, no rule at all) got squeezed to almost nothing: its header text
wrapped one letter per line and the colored `.status-select` shrank to just
its native arrow, hiding the label - and the missing width is also what
forced scrolling to reach it at all. Fixed 2026-09-03 by adding a 9th
percentage and rebalancing all nine so they still sum to 100%, with Status
kept deliberately the widest column after Role. Any future column added to this
table must update this same list, and the percentages must still sum to 100.

One row, `partials/account_application_row.html`, is shared between the full
table (`account_applications.html` includes it once per row) and a single
status change (`account_application_status` re-renders just that one `<tr>`,
`hx-target="closest tr"`) - fixed 2026-08-28 after the status `<select>`
originally targeted `#account-applications` and swapped the ENTIRE table's
`outerHTML` on every change, which reset every other row's expanded "View"/
"Why?" `<details>` and the table's scroll position on each edit, reading as
the whole page refreshing even though it was only ever a partial swap.
`runs.get_application_row()` (mirrors `list_applications_for_account`'s own
column list via a shared `_APPLICATION_ROW_COLUMNS` constant, so the two
can't drift apart) fetches the one updated row, ownership-checked the same
way `get_application` already was.

### Job description download, and the slow AI buttons (2026-09-20)

The "Job description" cell now has a Download link under "View"
(`GET /account/applications/{job_id}/jd`, `account_application_jd`): the JD
exactly as stored in `run_jobs.jd_text`, as a `text/plain` attachment named
`company-role-job-description.txt` (slugified, so a "/" or other odd character
in a title cannot end up in a header or filename). Same ownership check as the
resume download: another account's job id, a deleted row, or an empty JD all
redirect back to the Applications tab, and a signed-out request to the login
page.

"Interview prep" (and the cover letter button, same shape) felt like the click
was not registering. Two causes, both fixed:

1. **The handlers blocked the whole web process.** `interview_prep.generate()`
   and `cover_letter.generate()` are synchronous LLM calls, and were
   called directly inside `async def` routes. The thorough interview prep tier
   is the main model at high effort and takes a minute or more; for that whole time the
   single event loop served nothing else, so every other click and page load
   queued behind it. Both calls now run in `asyncio.to_thread`. Measured on a
   real uvicorn server with a 4 second stubbed generate: an unrelated request
   made 1 second in took 3.08s before the fix and 0.03s after.
2. **No feedback while waiting.** The four Generate/Regenerate buttons now have
   `hx-disabled-elt="this"` plus an idle and a busy label (`.gen-btn`,
   `.gen-idle`, `.gen-busy`, `.gen-spinner` in `style.css`). htmx adds
   `.htmx-request` to the button the instant it is clicked, CSS swaps to a
   spinner and "Generating, can take up to a minute...", and the disabled
   state stops a second click double-billing the same key. The response swaps
   the whole row, so the busy state clears itself.

### Search, filter, sort and pages (server side since 2026-10-01)

The tab shows 20 applications a page, and search, filters, sort and paging all
run on the server over every live application (owner request, 2026-10-01).
It used to load the newest 200 whole, with every row carrying its full job
description in a `data-search` attribute for an Alpine filter, so search never
reached older applications and the dashboard page was 1.7 MB for 108 of them
(374 KB now, most of it the 20 rows' own JD and generated text).

- `runs.search_applications_for_account()` reads light columns for the
  account, filters in Python with the word rule (each search word must start
  a word in company, role, fit or date, any order, punctuation ignored, so
  "ai" finds "Engineer, AI" and not "detail"; job descriptions only when
  "Also search job descriptions" is ticked), sorts (newest, oldest,
  company), clamps the page, and loads only that page's rows in full. It also
  returns the status counts over every application, so the chips still sum to
  the total.
- `GET /account/applications/list` returns `partials/account_applications_results.html`
  (count line, table, pager). The controls form `#app-filters` sends to it on
  typing (300 ms pause), on a filter or checkbox change and on Enter, and swaps
  only `#app-results`, so the search box keeps focus. The search box's own
  `change` is filtered out of the trigger (`change[target.id != 'app-q']`): it
  fires when the box loses focus, which the first click on a row's status
  dropdown causes, and the re-sent search then replaced the table and closed
  that dropdown in a flash (fixed 2026-11-18). Pager buttons carry the whole
  query string; `account_routes._app_filters()` validates every value and falls
  back to the default for anything unexpected.
- Row actions are unchanged (a status change, cover letter or interview prep
  swaps its own `<tr>`, delete removes it). Restore and Delete permanently in
  Recently deleted re-render the whole tab and send `#app-filters` along
  (`hx-include`), so the search and filters survive.

The status-count chips: a status with zero matches gets no chip. **Real bug
fixed 2026-09-04**: `not_applied` (the default) was never counted, so the chips
could add up to less than the total; it is counted and labelled "Not yet
applied" like the tracker's own dropdown.

**Real bug fixed 2026-09-30**: a comment inside the old Alpine `x-data="..."`
attribute contained double quotes, which ended the attribute early and broke
the tab's search, filters, sort and export. The same class of bug had happened
twice before (intake.html, and the CSV quoting below). The tab no longer has
that large inline script at all, and `tests/test_dashboard_applications.py`
parses the rendered page and fails on any junk attribute names, which is what a
cut-short attribute leaves behind.

### CSV export

`GET /account/applications/export.csv` with the same query string as the
results: every application matching the current search and filters, across
all pages, in the current sort (not just the 20 on screen). Columns Date,
Company, Role, Fit, Result, Status, with Result and Status as their on-screen
labels; a UTF-8 byte order mark so Excel reads it correctly. The JD text is
deliberately left out, as before.

## Two different "success rate" stats on the Overview tab, deliberately

`stats_for_account()` (Tailoring success rate, green card) and
`job_application_success_rate()` (Job success rate, indigo card) - both in
`app/runs.py` - measure genuinely different things and were originally a
single, misleadingly-named "Job success rate" card that actually measured
tailoring, not job outcomes (renamed 2026-08-28). The green card was itself
renamed again 2026-09-03, from "Resume success rate" to "Tailoring success
rate" - the account owner pointed out the old name read like a real-world
application conversion rate ("84% resume success rate" sounding like "84% of
my applications succeeded"), when it has nothing to do with outcomes at all.
Only the display label changed; `stats_for_account`'s function name and the
`success_rate` field it returns were left alone.

- **Tailoring success rate**: `jobs_succeeded / (jobs_succeeded + jobs_failed)`,
  counted from `run_jobs.outcome` directly (fixed 2026-09-02 - see "Dashboard
  numbers must come from run_jobs.outcome" in `pipeline.md` for why the denormalized
  `runs.jobs_succeeded`/`jobs_failed` columns used to give the wrong answer).
  About whether the model could produce a tailored resume at all - a job landing
  below the fit-score floor counts against it here even though nothing
  actually broke, and a real example on record is exactly that: soma's own
  84% is 43 succeeded against 8 fit-floor rejections, zero real failures.
  `outcome='duplicate'` and `outcome='skipped'` (a free, intentional
  non-attempt either way) are excluded from both sides of the fraction, not
  counted as failures.
- **Job success rate**: an Interview or Offer, divided by every job whose
  `application_status` is no longer `'not_applied'` (Applied + Interview +
  Offer + Rejected + Withdrawn) - a job still sitting as "Not yet applied"
  isn't a real attempt yet, so it's excluded from both sides rather than
  silently dragging the rate down. About real-world outcomes on jobs you
  actually applied to, entirely independent of whether the tailoring itself
  succeeded. Shows `-` (like the resume rate) until at least one job has been
  moved off "Not yet applied" in the tracker.

`job_success_rate_by_resume()` (added 2026-08-29) is the same Interview-or-
Offer / applied-or-later formula, broken out per saved RESUME (the small
handful in the `resumes` table - "Technical" vs "Leadership", say) rather
than per individual tailored PDF, of which there could be hundreds - a
"Which resume performs best" card on Overview, shown only when at least two
resumes each qualify. Sorted best rate first, ties broken by more data
first. This is the kind of stat a "done for you" competitor structurally
can't offer - it needs the real-outcome tracking loop this app already has
(which resume, which real interview/offer), not just the tailoring step
itself.

A resume needs at least 5 real applied-or-later jobs before it's included
at all (`min_applied` param) - without this, a resume used only a handful
of times could show a headline rate (e.g. "25%" off one lucky interview in
4 tries) sitting right next to a resume with real sample size behind it,
reading as an equally-trustworthy signal when it's actually just noise.
Excluded resumes simply don't appear, same "not enough data, so say
nothing" instinct as the account-wide stat showing `-` until it has any
data at all.

