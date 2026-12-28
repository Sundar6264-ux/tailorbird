# Cost drivers, cost-saving defaults, and smart effort

## Cost-saving defaults

**Reversed 2026-09-02: `SCORE_AFTER_TAILORING=1` is now the setting** - see
"Run execution correctness and the 2026-09-02 review fixes" in `pipeline.md`
for why
(0.33c/job buys the only number describing the document actually sent). The
original reasoning is kept below for context.

`SCORE_AFTER_TAILORING=0` in `.env` (set 2026-08-29) made "Before only"
the default pre-selected scoring option on Run Settings instead of "Before
and after" - `config.SCORE_AFTER_TAILORING` (vendored, read from this env
var) feeds `panel.defaults()`'s `scoring` field. Real per-job cost impact is
small (~0.3c/job at a 12-job batch, verified against `cost_model.estimate`)
since the after-score is one extra uncached fast-model call, not a main-model one -
worth doing because it's free money either way (the tailored PDF itself is
identical regardless of this setting, only the after-score number is
missing), not because it's a big lever. Still overridable per-run on the
Run Settings tab. `TAILOR_EFFORT` (same file, same pattern) is NOT set -
effort stays a manual per-run choice ("medium" cuts real cost far more than
this, roughly 35-40% at the account's own settings, but changing the
default was deliberately left to the user rather than switched silently).

### Per-job cost scales with master-resume size (measured 2026-09-02)

The dominant driver of cost per tailored resume is how much content the
master resume carries, not the JD or the settings. Actual (Batches API)
per-resume cost across accounts tracks resume JSON size almost linearly:
`demo-account` (2KB, 2 jobs / 5 bullets) ~$0.04-0.06; `ashritha-banda`
(10KB, 3 jobs / 43 bullets) ~$0.07-0.09; `soma-master` (38KB, 6 jobs / 8
projects / 73 bullets) ~$0.13-0.17. A clean A/B on 2026-09-01 (same 6 JDs,
same settings, `batch` + `effort=high` + rescore on) put `soma-master` at
$0.168/resume vs the trimmed `soma-trimmed-abtest` (26KB, 4 jobs / 3
projects / 48 bullets) at $0.138 - ~18% off from cutting 2 experience
entries and 5 projects.

Why: the resume's *input* tokens are mostly absorbed by prompt caching
(the resume+prompt prefix is cache-written once per batch at 2x, then read
at 0.1x - `cost_model.py`'s `TAILOR_PREFIX_TOKENS`), but the model regenerates
the *entire tailored resume as output* on every job, uncached, at the main model's
$10/M output rate (5x input). More experience entries and bullets ->
bigger output document + more "which bullets matter" thinking (billed as
output too) + more likely a 2-page render (`page_mode: auto`), which
`cost_model.MEASURED_THINKING` puts at ~18,200 vs ~14,000 thinking tokens.
Levers for a heavy resume, in order: tailor from a trimmed / role-specific
master (the pipeline only keeps ~1 page anyway), drop effort to medium
(~35-40%), or both (~half). Role-specific masters are the "trim by role up
front" version and also unlock the per-resume `job_success_rate_by_resume`
card on Overview; run one batch per role family so each keeps its own
cache prefix, and keep `contact.name` identical across them (duplicate
detection keys on the resume owner's name).

### Smart effort (Run Settings checkbox, added 2026-09-02)

Per-job effort branching, off by default. `llm_service.match_keywords`
(the same fast-model call `PRE_TAILOR_FLOOR` already runs against every job's
master-resume-vs-JD match, see `keyword_match_prompt.md`) already returns a
`fit_verdict` - "strong fit" / "good fit" / "stretch" / "poor fit", a real
person-vs-role judgement, not just the keyword ratio. With the checkbox on,
`app/worker.py` calls that same function once per job up front to read the
verdict, buckets strong/good-fit jobs into an easier effort tier
(`panel.smart_effort_tier`, one level below the effort selected in Run
Settings, floored at "medium" - "low" tailoring output is untested per
`cost_model.EFFORT_NOTES`, so this never auto-selects it), and runs TWO
independent `batch_runner.process_queue()` calls, one per tier, instead of
one. Checkbox off (or effort already at/below "medium", nothing to
downgrade to): byte-identical to the original single-queue path, nothing
about `process_queue`'s own floor/duplicate/cache handling is touched
either way - it just runs twice instead of once when smart effort is live.

**This is not free** - the up-front verdict call is a second fast-model scoring
pass on top of the one `process_queue` already runs internally per job
(~$0.01/job extra), so it only nets a saving once enough of a batch turns
out to be a real match. Breakeven fraction (share of the batch that needs
to score strong/good fit before the checkbox pays for itself) is roughly
`scoring_cost / (0.375 x tailoring_cost)` - about 44% of a batch on a light
~$0.06/job resume, but only about 18% on a heavy ~$0.15/job resume (see
"Per-job cost scales with master-resume size" above).

**That formula is incomplete (corrected 2026-09-02):** it omits the fact that
splitting into two `process_queue` calls cache-WRITES the shared prefix twice,
for both models. Measured against the real `soma-master` prefix on a 10-job
run: the up-front verdict pass costs $0.0640 (interactive, no batch discount),
the extra main-model prefix write $0.0288 and the extra fast-model prefix write
$0.0104, so $0.1033 added against $0.0455 saved per downgraded job - a real
breakeven of 2.3 of 10 jobs (23%). The up-front pass is also now shared with
the "Skip poor-fit jobs" checkbox rather than being computed separately. Deliberately not
resume-size-aware or auto-suggested in the UI - the one-liner next to the
checkbox states the tradeoff, the account owner decides per batch.

Two real correctness issues found and fixed while building this, neither
ever hit `app/legacy/*`:

- **Custom-id collisions across the two queues.** `batch_runner._custom_id`
  dedupes filename-derived ids against a `taken` set that's fresh per
  `process_queue()` call - splitting into two independent queue directories
  and pre-computing `stem_to_custom_id` as one unified pass (the original
  single-queue pattern) would have produced ids that didn't match what each
  call actually assigns internally, risking one job's PDF/outcome silently
  landing under a different job's stem. Fixed by computing the mapping
  separately per sub-queue, exactly mirroring each call's own local scope.
- **Drive delivery would have silently dropped its JD attachments.**
  `email_service._build_results_zip` globs `queue_dir` recursively (fine
  with two sub-queues), but `_drive_files` (vendored, never edited) looks
  specifically at `queue_dir/"done"` - a direct, non-recursive lookup that
  would see nothing once `done` only ever existed under the two split
  sub-queues. Fixed with `_merge_smart_queue_dirs`: after both
  `process_queue()` calls finish, their `done`/`rejected`/`duplicate`
  subdirectories get moved back up into `queue_dir`'s own, restoring the
  exact tree shape a single call would have left - same
  "wrap/post-process a vendored function's result" pattern as the
  PDF-renaming step and the Drive-link email body fix elsewhere in this
  file, just applied to a directory tree instead of file contents.

Also handled: if one tier's `process_queue()` call raises but the other
already produced real, billed results, the run still completes and emails
whatever succeeded rather than discarding it - only a total loss (nothing
from either tier) takes the same hard-failure path a single call takes
today. Verified: `py_compile` clean, app restart clean, migration applied
(`runs.smart_effort`, defaults 0 so every existing run is unaffected), and
the checkbox/summary-line rendering confirmed via a direct Jinja render
with the box both on and off. **Not yet verified with a real paid run** -
that needs a live batch, which wasn't run this session.

