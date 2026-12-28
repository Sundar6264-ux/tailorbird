# Shared fit intelligence (engine v2, 2026-09-22)

One candidate/job fit engine for both apps: a free local preliminary verdict for every result, a
bounded and batched LLM verification for the few jobs that matter, and tailoring that uses the
verified result. Flag: `fit_intelligence` (`off | internal | pct:N | on`) in `FLOCKARA_FLAGS`, read by
both apps. Everything is off with the flag off. Rollback: flag off, then `scripts/rollback_fit_intelligence.sql`.
Status: admin preview only (see "Not verified / limits"). Who "internal" covers is the same in
both apps since 2026-09-26: the preview cookie, an administrator, or an approved identity
(`FLOCKARA_INTERNAL_IDS`, or a verified email in `FLOCKARA_INTERNAL_EMAILS` as the temporary route).
Flockara decides for Job Portal and sends the list with the sign in token (see docs/identity.md).
Before that, Job Portal honoured only the 7 day preview cookie, so the chips vanished on any new
browser. Service versions (commit, prompt version, model, start time) are at /tailorbird/admin/versions.

## The shape, in one paragraph

Job Portal's `job_portal/matching/` is the only code that decides fit. Engine v2 (`engine_v2.py`)
classifies every job line (`classify.py`), matches it against a numbered evidence index of the resume
(`evidence.py`) under distinctive evidence rules, reads the job family and seniority (`families.py`) and
produces a **preliminary** verdict: `good_fit`, `needs_review`, `stretch` or `not_fit`. It is never
authoritative. For a small set of jobs (the top five of a search, a job the person opens, every job sent
to tailoring) Tailorbird asks the model to **verify** it: one request per batch of up to five jobs, compact
structured corrections only, merged back by Job Portal (`engine_v2.merge_verification`), which validates
every correction and recomputes the **final** verdict. The model can move a verdict either way; it never sets
one directly. Tailoring reads the final fit as guidance.

## Architecture decisions

1. **Job Portal owns the engine; Tailorbird pulls.** Signed `POST /flockara/fit` (`bridge.fit_request`,
   derived secret `fit`). Job Portal never calls a model and never imports Tailorbird. If Job Portal is
   unreachable, Tailorbird carries on exactly as before.
2. **Two stages.** Stage one is local and free for every result. Stage two (verification) is selective
   and paid, on the account's own key only.
3. **The model proposes, local code disposes.** Per job the verifier returns status changes citing
   evidence ids, confirmations or refutations of the listed possible conflicts, and `family_ok` /
   `seniority_ok`. The JSON schema pins job ids, statuses and evidence ids to the real values.
   `merge_verification` rejects unknown ids, unknown statuses, evidence ids not in the index, a raise
   without evidence, a raise backed only by a preference, and a "conflict" on an ordinary skill line; caps
   a years raise at partial when the cited evidence does not show the years; and recomputes the verdict
   with the same `decide()` the preliminary used.
4. **Hard and soft conflicts.** `not_fit` needs a verified HARD conflict: profession mismatch, missing
   required credential, expired credential, work authorization, location (from the Screening Profile),
   missing required degree, eligibility, a student only role. One exception at the gate (`gate._relocation_answers`,
   2026-10-03): a location conflict never blocks a run when the posting accepts relocation and the requirement's
   evidence shows the person's relocation answer is yes. The AI review had confirmed Varick Agents' "Based in SF
   or willing to relocate" as a conflict for a Sunnyvale candidate who relocates, and the job was dropped.
   Widened 2026-10-06 (Kaizen Labs, "must reside in New York or be able to commute"): the relocation answer is read
   from the saved Screening Q&A when the engine did not cite it (`gate.relocates_for_run`), and it settles any US
   location; a posting that wants people already there ("locals only", "must currently reside", "no relocation")
   or a place outside the US still blocks. Experience and seniority shortfalls are
   SOFT: verified, they cap the verdict at stretch and are shown as "Verified shortfalls", never not_fit.
   A possible profession mismatch makes the preliminary verdict not_fit (clearly marked preliminary) until
   verified; the verifier can refute it.
5. **Responsibilities never block.** Duties are weak supporting evidence only (5% of the score).
   Company copy, benefits, general prose and unknown lines never reach a verdict.
6. **Distinctive evidence.** A requirement is supported by a known skill in described work, two
   distinctive shared words, a shared two word phrase with a distinctive word ("paid search"), or a short
   exact term (an alternative such as "HubSpot") whose every word is rare. Distinctive means under 6% of
   the 75,710 corpus postings (`job_portal/matching/corpus/token_df.json`, rebuild with
   `python -m job_portal.matching build-token-df`; the file is deliberately NOT under a `data/` directory,
   which the repository ignores). One shared common word is `weak` and never counts. A single shared skill
   in a requirement that names three or more other distinctive things is only `partial`. Words are
   compared in singular form. Credentials match strictly: every naming term, acronyms included, must be on
   one resume line (an RN licence is not a Nurse Practitioner licence).
7. **Years only in an experience context** (`classify.years_required`): ages, company ages, plans,
   timelines and "over the past N years" are not asks. States: explicitly_met, inferred_met, uncertain,
   not_met (all roles dated and even together under 75% of the ask), not_applicable. A role counts toward
   a specific ask when its lines show the skill or its title is in the ask's own family.
8. **Fit aware ranking** (`rerank.py`, flag on, relevance sort): keyword relevance multiplied by family
   compatibility, seniority gap, work authorization (posting restrictions vs the profile's sponsorship
   need) and remote preference. Unrelated professions sink but stay visible.
9. **Guidance is appended to the uncached tail of the main-model prompt** by
   `legacy_patches._fixed_tailor_params`; the cached prefix stays byte identical (tested). No `app/legacy/*` edit.
10. **The fast model scoring is not removed.** `scripts/fit_parity.py` compares first.

## Flow

**Search (Job Portal).** Filters and TF-IDF ranking answer at once, then the fit aware re-rank. Cached
preliminary fits show inline. A background thread (`web._fit_background`) assesses the rest of the first
`JOBPORTAL_FIT_TOP_N` (20) and offers the pairs that are not verified or pending to Flockara with their
rank. The page polls `/fit/ai-status`, which reports pending while that background offer is still
running, so a page never stops polling early. Anything not completed or pending is offered again on the
next search: an "off" answer is the account's state at that time (cap, key, flag) and "ineligible" the
job's rank in that search. A stored result verified by an older engine version is treated as absent.

**Opening a job.** The drawer's "Fit for your resume" panel offers that one pair (trigger `detail`); it
is queued an hour ahead on the fit queue, so it is taken before search checks.

**Flockara's answer** (`POST /api/workspace/fit/enrich`): cache hits inline, queued or running as
pending, otherwise `eligibility.decide` by moment (search: rank within `FIT_ENRICH_TOP_N`, 5; detail and
tailor: always), the account's setting for search and detail, a usable own key, and the account state
(`access.health`): `ready | key_locked | daily_cap_reached | globally_capped | provider_unavailable |
disabled | degraded`. The state comes back with every answer and Job Portal shows it as a status banner
("verification paused ...") while search and the preliminary fits carry on.

**Fit worker.** Verifications run only on the separate arq queue `arq:fit` (`FitWorkerSettings`,
`./manage.sh start fitworker`, opt in with `.run/fitworker.enabled`), never on the tailoring worker, so
a search check can never take a tailoring slot. `verify_fits` claims each key atomically, groups by
candidate and calls `verify.run_batch`. The key is a live session key if one travelled with the task,
else the consented background key, never the server's.

**Tailoring.** `worker.run_batch` calls `tailor.prepare_run` before anything is queued: canonical fits
for every job, then every job without a cached verification is verified inline in one batch on the
run's own key (global cap only; the person started this run), guidance registered per job, and the final
fit recorded on `run_jobs`. Job Portal down, or verification failing, leaves tailoring on the preliminary
fit, exactly as before.

**Workspace confirm pages** show the cost before confirming: tailoring, verification for jobs not yet
verified, what cached verifications save, and the most it can cost, all labelled estimates.

## The tailoring gate (`app/intelligence/gate.py`, 2026-09-24)

Engine v2 decides what is worth tailoring. A job is skipped only when the final
verdict is `not_fit` AND a hard conflict is confirmed (a missing licence, a
profession mismatch, work authorization); a soft shortfall never skips, and
`not_fit` with nothing confirmed never skips. The vendored keyword-match floor is
handed `floor=0` so it can no longer reject on its own fast-model score, which is still
computed, still shown and still drives smart effort.

Why: the two systems disagreed. In run `v4du--b6cjY` (12 jobs, 2026-09-23) the old
floor of 60 rejected 8 jobs; engine v2 rated 5 of them stretch or good_fit,
including a role it scored 72 that the old pass scored 42. The person had picked
those jobs because the product told them they fit, and paid to score all 12.
`FIT_TAILOR_GATE=legacy` restores the old behaviour. The Workspace confirm page now
lists each job's verdict and names any job the gate will skip, before anything is spent.

## Keys (`app/intelligence/access.py`)

No plaintext key is stored. Turning automatic checks on while a key is unlocked (or with a legacy plain
key) stores that key encrypted with the Workspace data key (`app.workspace.crypto`, Fernet) in
`account_background_key`; turning them off deletes it. Nothing logs keys. Lookup order: live session key,
background key, legacy plain key.

## Cost controls (all in `config.py`, all overridable in `.env`)

| Setting | Default | Meaning |
|---|---|---|
| `FIT_ENRICH_TOP_N` | 5 | search ranks verified; 6 and below never are |
| `FIT_ENRICH_BATCH_SIZE` | 5 | uncached jobs of one candidate per request |
| `FIT_ENRICH_MAX_ATTEMPTS` | 2 | paid calls per job, ever (re-offers included) |
| `FIT_ENRICH_ACCOUNT_DAILY_USD_CAP` | 0.25 | per account, search and detail only |
| `FIT_ENRICH_GLOBAL_DAILY_USD_CAP` | 2.00 | whole server, every trigger |
| `FIT_ENRICH_MAX_INPUT_TOKENS` | 12000 | per request; uncited evidence trimmed to fit, cited never |
| `FIT_ENRICH_MAX_OUTPUT_TOKENS` | 1200 | per request, compact JSON |
| `FIT_ENRICH_MODEL` | the fast model | chosen by the model gate below |

**Reservation** (`budget.py`): before each call the worst case is reserved as a `fit_review` ledger row
(`cost_basis` reserved) inside `BEGIN IMMEDIATE`, after checking both caps; a call that would exceed a cap
is not sent. After the call it is settled to `actual`, or to `unknown_reserved` at the reserved amount
when the provider never reported usage (a timeout may still be billed). A refusal before sending releases it.

**Retries.** One paid retry at most per job: timeout, rate limit, provider error, truncation, a job
missing from the reply (retried alone), or one compact JSON correction request when local repair
(`repair_json`) fails. Never retried: auth failures, locked key, caps, validation failures. A failure that
did not spend (cap, locked key, Job Portal down) gives its attempt back.

**Cache key**: account, evidence index version (resume plus Screening Profile preferences), job content
hash, engine version string, verification prompt version, model. Any change is a new key.

## Measured (2026-09-22, sandbox, real fast-model calls)

Labelled set (46 pairs, `evaluate-v2`): batched in fives, 427 input and 89 output tokens a job,
$0.00087 a job, 3.0 s a call, 0 repairs, 0 retries, identical results on two runs. One job a request:
1,149 and 113 tokens, $0.0017 a job (twice the cost: the evidence index is sent once per request).
The main model batched: $0.0053 a job, truncated 8 of 19 calls at 1,200 to 1,500 output tokens, 15 jobs left
unverified, 3 labelled conflicts missed: fails the gate. **The fast model is the cheapest model that passes.**

Real postings and a real 142 line resume (evidence kept whole): 2,496 input and 158 output tokens a job,
$0.0033 a job, 3 jobs a call on average, median model latency 6.9 s, fit queue wait about 1.2 s, first
verified chips 6 to 9 s after a search, verification before tailoring 8.7 s for two jobs in one call and
0.06 s with no call when cached. Projections: about $1.32 per 100 searches when every search's top five
is new (repeats cost nothing), about $0.33 per 100 tailored jobs. The estimate constants in `enrich.py`
use the real posting figures.

## Release gates (`python -m job_portal.matching evaluate-v2`)

Dataset `job_portal/matching/eval_data/fit_v2/dataset.json` v2.1: 7 fictional profiles (backend, nurse,
accountant, marketing, data science, warehouse, junior frontend needing sponsorship), 22 jobs across 14
families, 46 labelled pairs, 13 years parsing cases. **Labels are `authored_pending_human_review`**: written
alongside the engine, two corrected after the first real model run (recorded in the file). Gates use an
oracle verifier derived from the labels, so they test the engine's verdict logic; the real model numbers
above are measured separately with the same labels. All gates pass on the oracle. With real fast model:
22/22 labelled hard conflicts give not_fit, no false not_fit, 100% of verdicts inside the labelled
acceptable set, good_fit precision 8/9 = 0.89 against the strict label (the one miss is labelled
acceptable), recall 0.89. Real corpus top five (7 profiles, 35 results, fit aware ranking): 0 profession
mismatches by the family classifier; keyword ranking alone had 1.

## Tests

Tailorbird `tests/test_fit_intelligence.py` runs the REAL Job Portal engine in process on an in memory
database behind the signed call, with a scripted model that reads the real prompt: eligibility,
reservation and both caps, one request per batch, partial failure, local repair, the correction request,
timeout billing, permanent errors, the attempt limit across re-offers, cap deferral, Job Portal down, the
push back, locked and background keys, health states, queue isolation, the endpoint (top five, selected
first, cache hits, cap state, locked key), preferences, saving a pasted resume, verification before
tailoring and its reuse, provider outage, guidance, the dashboard card, estimates, the Workspace pages.
Job Portal `job_portal/matching/tests/test_engine_v2.py` (classification, years, distinctive evidence,
families, ranking, verdicts, merge validation, credentials, phrases, student roles, soft conflicts, stale
results, the frequency table ships) plus `test_intelligence.py` and `job_portal/tests/test_fit_intelligence.py`.
Browser: `/home/sundar/flockara-ui-tests`, `npx playwright test -c playwright.sandbox.config.js`
(sandbox only; desktop and iPhone 13 viewport).

## Running the sandbox

`/home/sundar/fit-sandbox`: copied databases, Redis db 1, Tailorbird on 127.0.0.1:8732 (web, worker,
fit worker), Job Portal on 127.0.0.1:8812, mail captured by `run/smtp_sink.py` into `mail/`. Env files
`tb.env` and `jp.env`. Drivers in `run/`: `model_eval.py` (paid, labelled set), `e2e.py` (paid, searches,
opened job, verification before tailoring, metrics), `ui_fixture.py` (Playwright sessions).

## Not verified / limits

* Labels are the engine author's, pending human review; n is small (9 good_fit predictions). Treat every
  gate number as provisional.
* No full main-model tailoring run was repeated in round 3 (round 2's is the PDF factuality evidence);
  verification before tailoring was measured through the real `prepare_run` without starting the main model.
* Round 2's sandbox run sent its results email through the real SMTP server to the account owner's own
  address; round 3 captures all sandbox mail.
* No automated axe audit: the browser tests check roles, live regions, labels, text not colour alone and
  no sideways scroll on a phone viewport.
* A prompt or model change in Tailorbird re-verifies there, but Job Portal keeps showing its stored
  verified result until the engine version changes.
* Item 4 of the September list (real ATS submission) cannot be closed from here: it
  needs an employer authorized Greenhouse key and test board, a Lever key, and written
  confirmation from Ashby. `direct_apply` is absent from FLOCKARA_FLAGS, so the submit
  route refuses everything and nothing can be sent by accident.
* 31% of real postings raise a possible experience shortfall for a 4 year candidate (7+ year asks); these
  are soft and only lower the verdict to stretch when verified.
* `worker.py` tailoring wait metrics (`tailor_wait`) exist but no tailoring run was started this round.
