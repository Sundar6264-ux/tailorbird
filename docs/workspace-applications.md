# Workspace applications and screening profile (Phase 2)

Job Portal finds jobs, Tailorbird tailors resumes, the Workspace joins them. Flags:
`workspace_navigation` (shell, resumes), `application_queue` (applications, the
Job Portal button, the intake API), `screening_profile` (Screening Q&A).
Rollback: turn the flags off; `scripts/rollback_workspace.sql` removes the data.

## Flow

1. **Job Portal**: "Tailor and add to queue" on a job card and in the job drawer posts
   to Job Portal's `/workspace/tailor`, which sends the posting to Flockara's
   `POST /api/workspace/intake`, signed with an HMAC over timestamp and body (derived
   secret `workspace`, 120 s window, 60 per user per hour). Only a Job Portal account
   that is linked to an active Flockara identity is accepted; otherwise the person is
   told to connect one. The browser is redirected to `/workspace/intake/<id>`.
2. **Confirm**: on Flockara the person sees the job and picks the base resume from their
   Tailorbird account, then confirms. That creates an immutable `job_snapshot` and an
   `application` in `draft_created`. Confirming twice returns the same application
   (unique `intake_id`); the same job with the same resume from a new intake is a
   duplicate and shows the existing application with an explicit "Create another
   version".
3. **Tailor**: `tailoring.start` creates an ordinary Tailorbird run for the one job and
   enqueues the existing `run_batch`, so billing, anti fabrication validation, ATS
   checks and PDF rendering are the existing code. It needs the person's own API key
   unlocked in their Tailorbird session (the server cannot decrypt it and never stores
   it). Without it the application waits in `draft_created` with a plain instruction.
   The request returns at once; `tailoring.reconcile` (on page view, and every three
   minutes from the worker) follows the run and moves the application.
4. **Answers**: missing profile answers, stale review-required answers, and the per job
   answers (why this company, why this role) keep it in `answers_needed`. Nothing else
   blocks readiness. Sensitive questions block only when the job's form schema asks.
5. **Review**: `ready_for_review` shows employer, title, destination host, resume file
   and every answer. "I have reviewed this" moves it to `reviewed`. Phase 2 has no direct
   submission: the person opens the employer page, applies, and presses "I submitted
   it", which is recorded as external completion and then submitted.

## Sending several jobs, and status back in Job Portal (2026-09-21)

* **Bulk.** Job Portal's selection bar has "Tailor N selected in Tailorbird" (up to 25). One signed call to
  `/api/workspace/intake` with `jobs`, one Flockara page (`/workspace/intake/bulk`) to pick the base resume and
  untick any job, one confirmation. Jobs already sent with that resume are skipped. `tailoring.start_many` makes
  ONE Tailorbird run with one job per application (unique stems), so it is one batch and one results email.
  Without an unlocked API key the drafts wait, and Applications shows "Start tailoring for N drafts".
* **Status back to Job Portal.** Each application remembers the Job Portal posting id (`application.source_ref`).
  Every state change is pushed over the signed back channel (`jp_sync`, retried through `identity_cleanup`) and shown
  as a badge on the job card and in its drawer: Sent to Tailorbird, In queue, Tailoring, Tailored, Tailoring failed,
  Applied. Archiving or deleting the application clears the badge.
* **Downloaded.** When Flockara accepts the hand-off, Job Portal also marks those jobs as downloaded (the description
  has left Job Portal). Remove `downloads.mark` in `flockara_web.tailor_and_queue` if that is not wanted.

## State machine

`app/workspace/states.py` holds the only transition table. The 16 states are
saved, draft_created, tailoring_queued, tailoring_in_progress, tailoring_failed,
resume_ready, answers_needed, ready_for_review, reviewed, submission_queued,
submission_in_progress, submitted, submission_uncertain, external_completion_required,
withdrawn, archived. `applications.transition` is the only writer: it checks the table,
compares the version the caller saw (optimistic concurrency, `StaleVersion`), and writes
the state and an `application_event` in one transaction. The timeline is append only
(triggers refuse UPDATE, and refuse DELETE unless the application row is gone).

## Working through the queue (2026-10-01)

- The Applications list defaults to the `ready` sort (`applications.SORTS`): resume ready
  and not sent (`READY_STATES`) first, then work still in Tailorbird, then drafts and
  failures, then everything finished, newest first within each group.
- "I submitted it" redirects to the next application in `READY_STATES`
  (`applications.next_ready`), with a notice naming the one just marked. With nothing
  left it returns to the list.
- A submitted application keeps its employer link and tailored PDF; only the
  "I submitted it" button goes.
- The tailored PDF downloads as `First_Middle_Last_Resume.pdf` (`tailoring.download_name`,
  `job_naming.send_filename`), from the Workspace page and the browser assist alike (2026-11-19). The
  stored file keeps `nice_pdf_filename`'s company and role, but the copy sent to employers names neither:
  a staffing firm forwards it to its client, and a reused file would carry the first company's name.
- "Copy description" copies the captured job description, from the action row and
  from "Job as captured".
- The list shows 20 a page (`routes.APPLICATIONS_PER_PAGE`), with Previous and Next
  links that keep the search, status and sort. `applications.count_for` counts every
  match, so search and filters cover all applications (the list used to stop at 100).
- Starting drafts asks first (owner report, 2026-10-01): "Start tailoring for N drafts" and a
  draft's own "Start tailoring" open `/workspace/applications/start` (registered before the
  `{app_id}` route), which lists the drafts with checkboxes and shows `_run_settings.html`
  expanded (`settings_open`). Only the ticked drafts start, with the chosen effort, scoring,
  processing mode and prompt cache. Before this both buttons started a paid run on the server
  defaults without showing them.
- Search updates as you type: the filter form fetches the same page with htmx
  (`hx-select="#ws-results"`) 300 ms after typing stops, swaps only the results, and
  pushes the URL so refresh and Back keep the search. Apply still works without JavaScript.

## Jobs added by hand (2026-10-19)

`GET/POST /workspace/applications/new` (`ws_add_jobs`, linked as "+ Add jobs by hand" on Applications). For jobs
found outside Job Portal: one card per job (apply link, company, role title, optional location, pasted
description), "+ Add another job" clones a card, up to `tailoring.MAX_BULK` per save, one base resume for all.
"Save as drafts" validates every card first (description at least 200 characters, then `snapshots.clean_job`);
any invalid card saves nothing and re-renders with the typed values and a per-card message. Valid cards go
through the same path as Job Portal jobs: `stage_intake(..., "workspace", job)` then `create_from_intake(...,
note="Added by hand in Workspace")`, so duplicates (same link and title with the same resume) are reported, not
created twice. Nothing is tailored on save; the drafts wait on the Start page. The routes are registered before
`/workspace/applications/{app_id}` so "new" is never read as an id. Tests: `tests/test_workspace_add_jobs.py`.

## Operations and retries

Each start writes a `workspace_operation` with a stable id, an idempotency key
(`tailor:<application>:<generation>`, unique), attempt number, max attempts (5), status,
failure category, last error code, a safe user message and created, started and
completed times. Failed operations get `next_attempt_at` with exponential backoff and
jitter (30 s doubling, capped at 30 min). Non retryable categories (poor fit skipped,
unsupported claim, invalid resume, short description) tell the person to change something
instead. No exception text or internal detail reaches a page.

## Screening profile

**44 questions since 2026-09-24**, up from 27. The additions are the ones real forms ask
over and over (how did you hear about us, highest education, visa status, security
clearance, GitHub, state or region, employment type, languages, non-compete, driver's
licence, current title, current employer, current pay, how you quote pay, pronouns, and
whether you are 18 or older), and 14 of the 44 are now a fixed list of choices rather than
a text box, so the common answer is one tap. Every added question is `needed=False` on
purpose: the readiness count and the apply gate are computed from the `needed` set, so
growing the catalogue can never flip a finished application back to not ready.

A question is only worth asking if a saved answer goes somewhere, so three things have to
agree and `tests/test_workspace_core.TheQuestionnaire` checks they do: the catalogue, the
ATS field mapping in `app/ats/mapping._RULES` (what a form read from the board can be
answered with), and `extension/rules.json` (what the page script can fill on any site).
`_RULES` order is load bearing in two places, both commented: `current_salary` before
`salary_expectation` ("current salary" contains "salary") and `github` before `portfolio`.
The same check found four older questions (years of experience, willingness to travel,
remote preference, management experience) that had page rules but no form mapping, so they
could never answer a field read from a board; they are mapped now.

Four kinds: stable, review_required (goes stale after 180 days, needs a "still correct"),
role_specific (written per application, never stored) and sensitive. Sensitive answers
(disability, veteran status, gender, race or ethnicity, demographic survey, background
disclosures) can be SAVED since 2026-09-23 (`screening.STORABLE_CATEGORIES`), because
retyping them on every application was the whole complaint; the rule that matters is
unchanged: they are not in `PROFILE_CATEGORIES`, so they are never reused on their own,
never counted for readiness, and never travel in `assist.package` or to the extension. The
application form offers a saved answer back for the person to confirm, and only what they
save there is used. Answers are Fernet encrypted at rest with `FLOCKARA_DATA_KEY`
or the generated `.data_key` (0600, gitignored, back it up with `.session_secret`; losing it
makes saved answers unreadable). Versions and edit history (metadata only), delete
(a real delete), JSON export. Audit events carry the question key, never the answer.

## Settings (Workspace)

`/workspace/settings` (`app/workspace/settings_routes.py`) is where account wide settings
live: the linked Tailorbird account's Anthropic API key (save with a passphrase, unlock for
this session, remove) and automatic job fit checks, plus links to Screening Q&A, Resumes,
the extension and `/access`. It is the same key, the same `account_keys` store and the same
rules as Tailorbird's dashboard card; before this the key could only be managed there, so a
person working in the Workspace had to leave it and come back. An unlocked key is held in
`session_store` in memory, keyed by a hash of the Workspace session token, never in a
cookie and never on disk. Removing the key also turns fit checks off and deletes the
consented background copy. Settings is in the side nav and, since it is hidden on a phone,
in the mobile tab bar as a fifth tab.

## Untrusted input

Job data is reduced to plain text (scripts and styles dropped with their content, tags and
entity encoded tags removed, control and bidi characters stripped, size capped), URLs must
be plain http(s) without credentials, and templates escape everything. The description is
handed to the tailoring pipeline only as the job description. Instructions inside it are
data: the existing pipeline's prompts separate them and its validator rejects any employer,
school or certification not in the master resume.

## Known limitations (Phase 2)

* **Claim provenance** is the existing validator's result (fabricated employers, schools,
  certifications fail the job and are shown as "not in your resume"). A per bullet
  provenance map is not built yet.
* **AI drafts** of role specific answers are not built; the person writes them.
* **Job removed or changed after capture** is detected only when the same job is sent again
  (the duplicate notice says whether it changed). Nothing polls Job Portal.
* **Resume artifacts** stay where Tailorbird already keeps them (its output folders) under
  its existing retention; only screening answers are newly encrypted.
* **Malicious PDF / file upload / malware scanning**: this phase adds no upload, resumes are
  the ones already in Tailorbird. The upload cheat sheet controls belong to Phase 3.
* **Notifications** are the count badge in the navigation and the state chips; no email is
  sent for "review required".
* **Timezones**: timestamps are UTC ISO and shown as dates.


## Deletes follow between the boards (2026-10-05)

Owner request: deleting a job in the Flockara Workspace left it in Tailorbird's tracker and the other way round.
`app/workspace/board_sync.py` now mirrors deletes, each to the other side's reversible form, so nothing is
destroyed by a sync:

* Workspace delete (`applications.delete`) moves the tracker row to Recently deleted (`run_jobs.deleted_at`),
  restorable for `runs.DELETED_RETENTION_DAYS` and then purged as usual. Billing rows are never touched.
* Tracker delete (`runs.soft_delete_application`) archives the Workspace application, recording
  `archived_from_state` and the actor `tracker`. A job still being tailored or mid-submission is left alone.
* Tracker restore (`runs.restore_application`) reopens the Workspace application, only when the last archive
  was made by the tracker; an application the person archived themselves stays archived.
* Archiving in the Workspace is not mirrored: an archive can last forever, while the tracker's only hide is a
  delete that purges after a week.

Status already synced since 2026-09-24 (submitted and applied, withdrawn). Tests: `BoardsStayInSync` in
`tests/test_workspace_core.py`. Both delete buttons say what happens on the other board.

## Outreach on an application (added 2026-11-03)

Who Soma contacted about a job, logged where he tracks the application rather than in a
separate file. The application page has an **Outreach** card under "What happens next":
each person with channel (LinkedIn, Email, Other), the date sent, an optional note, and a
status chip (Follow up <date>, Follow-up due, Followed up, Replied). "Log someone you
contacted" adds one; `?person=&channel=` on the application URL prefills the form, so an
outreach sheet can link straight to it.

- **The rule** (Soma's outreach playbook): one follow-up 5 to 7 days after the first
  message, then stop. `follow_up_due` is the send date plus 6 days, in Pacific time
  (`app/workspace/outreach.py`). "I sent the follow-up" or "They replied" clears it; a
  repeated tap records nothing new.
- **Where it shows:** the Home page says how many follow-ups are due, the Applications
  list marks each row (Follow-up due, Replied, Reached out (n)) and has a "Follow-up due"
  status filter (`state=followup`), and the nav badge adds the due count to the
  needs-you count, so the phone's tab bar shows it.
- **Data:** table `application_outreach` (schema.sql; cascades with the application).
  Every log, follow-up and reply also writes an `application_event` (kinds `outreach
  sent`, `follow-up sent`, `reply received`), so the timeline shows it. Outreach is not a
  state change: no version check, it never conflicts with tailoring or submitting.
- **Tests:** `tests/test_workspace_outreach.py`.

career-central's `reports/outreach-log.md` was the earlier record; it stays for the
pre-2026-11-03 notes and points here.
