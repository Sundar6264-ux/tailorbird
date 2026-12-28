# Billing, the usage ledger, and duplicate savings

## Billing

Every cost shown anywhere in the app is real, never fabricated. A
tailoring run's cost is recorded ONCE, by `worker.py` AFTER the run
finishes, and only if it produced at least one tailored resume
(`usage.record_tailor_run`, "Option B", changed 2026-08-31 - there is no
longer a submit-time estimate row). For a batch run the value is
`usage_report.fetch_actual_usage()`'s real post-batch token counts, labeled
`actual`; for an instant run (no batch to query) or a failed usage fetch it
is `cost_model.py`'s published-rate estimate at that run's real settings,
honestly labeled `estimated`. A submitted run that never completes, or one
where every job fell below the fit floor, leaves NO billing line at all -
the dashboard only ever shows a cost for a run that really ran. A
resume-parse call's cost comes straight from that response's own `usage`
tokens (synchronous, always `actual`) - see `resume_parser.py`'s `_cost()`.

`jobs_count` on a `tailor_run` row (and therefore the "Jobs tailored" KPI
and `avg_cost_per_job`, `usage.summary_for_account`) is jobs actually
TAILORED, not jobs submitted - a fit-floor rejection contributes neither a
cost nor a count. (This reversed the pre-2026-08-31 behavior, where the
submit-time estimate row counted every submitted job; that estimate row no
longer exists.)

**Timezone bug fixed 2026-08-28**: three queries compared a locally-stamped
column (`occurred_at`/`created_at`, both written via Python's `datetime.now()`
in the server's own EDT) against SQLite's `'now'`, which is always UTC -
`usage.py`'s `summary_for_account` ("this month" total) and `spend_totals`
(day/week/month cutoff), and `runs.py`'s `tailored_counts` (same cutoff). EDT
is 4 hours behind UTC, so anything logged in the last ~4 hours of a month's
final EDT day already read as next month to SQLite's clock and silently fell
out of "Spent this month" - a real, if narrow, undercount. Fixed by computing
the comparison value in Python (`datetime.now()`) and passing it as a bound
parameter instead of letting SQLite resolve `'now'` itself. Any future query
comparing against one of these columns needs the same treatment - grep for
`'now'` before adding a new one.

The Billing ledger's "What" column and cost color both come from
`account_routes._formatted_events()`, not repeated per-template logic -
`kind_label` (a real bug: a two-way `tailor_run`/else ternary duplicated in
both ledger tables mislabeled every `duplicate_saved` row as "Resume parsed"
until fixed alongside the timezone issue) and `cost_class` (`cost-actual`
green / `cost-estimated` amber / `cost-saved` cyan, `style.css`) both derive
from the event's real `kind`/`cost_basis` rather than being decided twice in
Jinja. `cost-saved` is its own color specifically so a `duplicate_saved` row
(money NOT spent) never visually reads as a charge next to real spend.


## Duplicate detection savings

`batch_runner.process_queue()` skips a job whose JD text is byte-identical to
another job in the same batch, or to one already tailored for this resume
owner before (see `jd_index.py`) - `skip_duplicates=True`, always passed from
`worker.py`. It reports this as a "failure" whose message names exactly
where the file went (`... moved to queue/duplicate/)`), which is misleading
in the tracker - it never cost anything and was skipped on purpose, not a
real tailoring failure. `worker.py` matches on that `moved to
queue/duplicate/` marker (found by testing against the real vendored
behavior, not by reading the docstring - the first attempt at this assumed
duplicates landed in neither `succeeded` nor `failures`, which turned out to
be wrong) to reclassify it as `run_jobs.outcome = 'duplicate'` instead of
`'failed'`, and totals up an avoided-cost estimate via `cost_model.estimate()`
at that run's own settings, recorded through `usage.record_duplicate_saved()`
(`usage_events.kind = 'duplicate_saved'`, always `estimated` since the job
never actually ran). Surfaced on the Overview tab as a stat card ("Saved by
skipping N duplicates") and in the Applications tracker as a `Duplicate`
badge with a plain-language explanation instead of a false "Failed".

### Fuzzy near-duplicate detection (app/jd_similarity.py, added 2026-08-29)

`batch_runner`'s own dedup (above) only catches byte-identical JD text after
whitespace/case normalization (`jd_index.fingerprint()`) - it misses the
same job reposted across different job boards with different surrounding
boilerplate (a LinkedIn listing and the same role on the company's own
careers page often share the real JD text but wrap it in different headers/
footers). `app/jd_similarity.py` adds a free, local, no-API-call layer on
top: word-overlap (Jaccard) similarity between a new job and (a) every job
already accepted earlier in the same batch, plus (b) this account's own
recent history (`runs.recent_jd_texts_for_account()`, capped at 200 jobs).
Runs in `worker.py` BEFORE anything is written to `queue_dir`, so a caught
near-duplicate never reaches `batch_runner` at all - same "never billed"
treatment as an exact duplicate, just caught one step earlier, and folded
into the exact same `outcome='duplicate'` / `duplicate_saved` accounting
(`worker.py`'s classification loop checks `fuzzy_duplicate_stems` before
`succeeded`/`failures`, and `jobs_failed` adds `len(fuzzy_duplicate_stems)`
for the same reason an exact duplicate already counts there - see above).

The similarity threshold (0.90) is deliberately conservative, chosen after
real testing exposed a genuine risk: two DIFFERENT companies' similarly-
worded postings ("Senior Backend Engineer, Python, 5+ years, remote") can
score 55-85% word overlap depending on the exact metric, uncomfortably
close to what an actual cross-posted duplicate scores (~62% Jaccard in the
same test). A false positive here would silently drop a real, distinct job
from a run with no resume produced - far worse than the small cost of
occasionally missing a real cross-post. At 0.90, neither of those tested
cases gets flagged - it reliably catches near-verbatim repeats (the same
paste with trivial formatting differences) but will NOT reliably catch a
job reposted elsewhere with real boilerplate differences, a known, accepted
narrower scope than the "different job board" pitch this started from.
Lowering the threshold to catch more would need a smarter metric (TF-IDF
weighting, or n-gram/phrase matching instead of a bare word set) to keep
the same safety margin - not just a lower number - if this is ever revisited.


## Cache write prices by TTL (checked 2026-10-01)

The LLM provider bills a 5-minute cache write at 1.25x base input and a 1-hour write at
2x; reads at 0.1x for the main model and the fast model; the Batches API halves every token
type. The batches price every write at `cost_model.CACHE_WRITE_MULTIPLIER` (2x),
which is right: keyword match and tailoring always write with `ttl="1h"`, and the
rescore batch does not cache. The direct fit read (`llm_service.match_keywords`,
used only with skip poor fit or smart effort) writes with the 5-minute default, so
`run_cost.Meter` now prices writes by the `usage.cache_creation` TTL split (a
response without the split keeps the 1-hour price). Fit verification sends no
cache markers and is priced on input and output at full price. Base rates in
`cost_model.py` (the main model $2/$10, the fast model $1/$5 per million) match the
published list.
