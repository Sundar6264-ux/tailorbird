# Per-job add-ons: cover letters and interview prep

Both are optional, on-demand, own-key-only. Neither is part of the main
tailoring pipeline (`pipeline.md`).

## Cover letter generation (`app/cover_letter.py`, added 2026-08-30)

Optional, on-demand, per-job - a "Generate" button in the Applications
tracker's own Cover letter column (only shown for `outcome == 'succeeded'`
rows), not part of the main tailoring pipeline. Uses the fast model, not the main model - a
cover letter is a lighter, more mechanical task than tailoring against a fit
floor, and the fast model is already what this app uses for the (structurally
similar) keyword-match scoring step. No prompt caching: this is a one-off
ad-hoc call, not one of many jobs sharing a prefix in the same run.

**Always billed to the account's own key, with NO server-key fallback,
regardless of admin status** - a deliberate exception to the pattern
elsewhere in the dashboard (`account_resume_autofill` and other
`_resolve_own_key` callers DO let an admin fall back to the server's key).
`account_application_cover_letter` calls `_resolve_own_key` and refuses
outright with an inline error if it comes back empty, never passing `None`
into `cover_letter.generate()` - which itself also raises immediately if
`api_key` is falsy, a second, independent guard against ever reaching
`llm_service.build_client(None)` (which defaults to the server's key).
Verified directly: confirmed the refusal fires even for an `is_admin=1`
account, and confirmed (via a monkeypatched `build_client`) that a real key
is threaded through byte-for-byte, never substituted or dropped.

The cost shown before generating (`cover_letter_cost_fmt`, a Jinja global
set once in `account_routes.py` from `cover_letter.estimated_cost()`) is a
rough estimate from fixed token-shape constants - there's no batch to
amortize a shared prefix across here, so it isn't `cost_model.estimate()`'s
formula, just input/output token guesses at the fast model's real published rates.
The actual charge recorded afterward (`usage.record_cover_letter`, always
`cost_basis='actual'`) always comes from that specific response's own real
usage tokens, same as `resume_parser.py`'s `_cost()` - never the estimate.

Generated text is saved on `run_jobs.cover_letter_text` (regenerating
overwrites it, gated behind an `hx-confirm` since it bills again) and
survives page reloads - it isn't a session-only preview. The prompt is
app-owned (not one of the vendored `prompts/*.md` files), and repeats the
same "work only from the real resume, never invent experience" instruction
the vendored tailoring prompts already enforce, plus an explicit instruction
to write an honest letter emphasizing real transferable strengths rather
than overstating fit when the resume is a genuinely weak match.

The "chargeable to your own API key" notice next to the Generate button is
red (`var(--color-error)`, bold), not muted gray - a deliberate choice so a
real charge is never visually understated next to a free/informational
action. The same styling was applied to interview prep below when it was
built, for consistency.

**Real bug found by ultrareview, fixed 2026-08-30**: `_extract_text`'s
`next(b.text for b in response.content if b.type == "text")` had no
default - the exact `StopIteration` bug `app/legacy_patches.py`'s
`_fixed_response_json` exists to fix in the vendored pipeline, reintroduced
here in this app-owned copy of the same pattern. Not a crash in practice
(the caller in `account_routes.py` catches `except Exception`), but a
confusing blank error message instead of the clear `RuntimeError` the
`max_tokens`/`refusal` branches right above it already raise. Fixed the
same way, and the identical fix was applied to `interview_prep.py`'s own
copy below.

## Interview prep generation (`app/interview_prep.py`, added 2026-08-30)

Same on-demand, per-job, own-key-only pattern as cover letter generation
above (same refusal/threading guarantees, same verification approach - see
that section for the shared reasoning), triggered from its own Interview
prep column once a job's `application_status == 'interview'` (previously
generated prep stays visible regardless of later status changes, same as a
cover letter stays visible regardless of outcome after being generated).

Two tiers, picked via a `<select>` shown alongside the Generate button so
the choice is informed by both estimates at once, not just one number:

- **Quick** (the fast model, no extended thinking) - cheap, fast, a reasonable first pass.
- **Thorough** (the main model, `output_config={"effort": "high"}`) - the SAME
  mechanism `llm_service.py` uses for tailoring itself, confirmed by a
  real test call rather than assumed (the main model only supports capping
  thinking via this `effort` field, not the older `thinking`/`budget_tokens`
  shape - see `llm_service._output_config`'s own docstring). Real
  thinking tokens get billed as main-model output tokens, so this costs
  noticeably more than Quick - verified for real: a small test resume cost
  0.58c on Quick vs 2.7c on Thorough, roughly the ratio the two tiers'
  estimates predict. The Thorough estimate itself is a rougher guess than
  Quick's - there's no measured anchor run for this task's thinking-token
  shape the way `cost_model.py` has for actual resume tailoring.

Verified the "Thorough" output is genuinely more insightful, not just more
expensive: real test output correctly identified gaps between a sparse test
resume and the JD's stated requirements ("system design skills" not
evidenced in the resume) and stayed honest about what wasn't there ("this
is a gap you should address... if you have it") rather than inventing
supporting detail - the same anti-fabrication instinct as the cover letter
and tailoring prompts, just applied to interview-question generation.

Saved on `run_jobs.interview_prep_text` plus `interview_prep_tier` (which
tier produced it, shown next to the saved content and pre-selected if you
regenerate). `usage.record_interview_prep` records the tier in its `detail`
field too, so the Billing ledger shows which one you picked, not just that
you generated something.

