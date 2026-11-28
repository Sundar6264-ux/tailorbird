"""The run-settings panel's pure computation, ported from
app/legacy/run_settings.py's render() but without Streamlit's session_state
mirroring - every HTTP request carries the full current form state (HTMX
hx-include), so there's no rerun state to reconcile, just a function of the
submitted values.
"""

from __future__ import annotations

import claude_service
import config
import cost_model

SCORE_BOTH = "before_and_after"
SCORE_BEFORE_ONLY = "before_only"

PAGE_AUTO = "auto"
PAGE_CHOICES = {PAGE_AUTO: None, "1": 1, "2": 2}

# "Smart effort" never auto-selects below this - cost_model.EFFORT_NOTES
# itself flags "low" tailoring output as untested, so the automatic
# downgrade stops one tier short of it.
_SMART_EFFORT_FLOOR = "medium"


def smart_effort_tier(effort: str) -> str | None:
    """One effort tier below `effort`, floored at 'medium'. None means
    there's nothing to downgrade to (effort is already at or below
    'medium') - app/worker.py treats that as "smart effort has no effect
    this run" and skips the split entirely, so a run selected at medium or
    low behaves identically whether the checkbox is on or off."""
    levels = list(cost_model.EFFORT_LEVELS)
    if effort not in levels:
        effort = cost_model.DEFAULT_EFFORT
    idx = levels.index(effort)
    floor_idx = levels.index(_SMART_EFFORT_FLOOR)
    return levels[idx - 1] if idx > floor_idx else None


def defaults() -> dict:
    return {
        "floor": config.PRE_TAILOR_FLOOR,
        "scoring": SCORE_BOTH if config.SCORE_AFTER_TAILORING else SCORE_BEFORE_ONLY,
        "page_mode": PAGE_AUTO,
        "effort": config.TAILOR_EFFORT or cost_model.DEFAULT_EFFORT,
        "c2c_enabled": False,
        "c2c_pages": claude_service.C2C_DEFAULT_PAGES,
        "c2c_gate_optional": False,
        "smart_effort": False,
        "skip_poor_fit": False,
        "allow_duplicates": False,
    }


def _prefix_correction(resume_json: dict) -> float:
    """How much bigger or smaller this resume's cached prompt prefix is than
    the one cost_model was calibrated on.

    cost_model is anchored on a single measured run of a single resume
    (TAILOR_PREFIX_TOKENS = 14,458), so estimate() quotes the same figure for
    a 2KB resume and a 38KB one. Measured against the prompts actually built
    from the resumes in this database, the real prefix ranges from about
    5,700 tokens to about 15,100 - so the panel was overstating by up to ~80%
    for a light resume.

    Only the PREFIX term is corrected here, because it is the one that can be
    measured exactly and for free. The larger term (thinking plus regenerated
    resume output) also scales with resume size, but every high-effort run on
    record is contaminated by the truncation bug fixed in
    app/legacy_patches.py (TAILOR_MAX_TOKENS), so fitting an output curve to
    that data would bake the bug into the estimate. Re-fit it once clean runs
    accumulate.
    """
    try:
        static = claude_service.tailor_params(
            resume_json, "", {"match_score": 0, "matched_keywords": [],
                              "missing_keywords": [], "missing_must_haves": [],
                              "notes": "", "fit_verdict": "", "fit_rationale": ""},
        )["messages"][0]["content"][0]["text"]
    except Exception:  # noqa: BLE001 - a cost hint must never break the panel
        return 1.0
    # ~3.6 characters per token for dense JSON, the same rule of thumb used to
    # measure the range quoted above.
    return max(0.3, min(3.0, (len(static) / 3.6) / cost_model.TAILOR_PREFIX_TOKENS))


def _career_boundary_note(resume_json: dict) -> str | None:
    """Warn when this resume sits within a few months of the two-page tier
    boundary.

    claude_service picks the bullet budget from career length:
    DEEP_TWO_PAGE_YEARS = 5, i.e. exactly 61 months. At or above it the prompt
    asks for 28-31 bullets across 5-6 entries; below it, 24-27 across 4-5.
    Trimming a master resume for cost can quietly drop it under the line and
    produce a visibly thinner document, which is easy to mistake for the
    trimming itself having worked. Real example in this database: trimming
    soma-master (61 months) removed the two roles carrying it past five years
    and moved it to the smaller budget.
    """
    try:
        months = claude_service.experience_months(resume_json)
    except Exception:  # noqa: BLE001
        return None
    threshold = claude_service._months_for(claude_service.DEEP_TWO_PAGE_YEARS)
    if abs(months - threshold) > 4:
        return None
    side = "just above" if months >= threshold else "just below"
    return (
        f"This resume sits {side} the {claude_service.DEEP_TWO_PAGE_YEARS}-year mark "
        f"({months} months vs a {threshold}-month threshold), which is what picks the "
        "two-page bullet budget. Adding or removing a dated role can flip it between "
        "the 28-31 and 24-27 bullet tiers."
    )


def compute(
    resume_json: dict,
    floor: int,
    scoring: str,
    page_mode: str,
    effort: str,
    c2c_enabled: bool,
    c2c_pages: int,
    c2c_gate_optional: bool,
    smart_effort: bool = False,
    skip_poor_fit: bool = False,
    allow_duplicates: bool = False,
    jobs: int = 1,
    fit_checks: bool = False,
) -> dict:
    """Validate/clamp inputs the same way run_settings._settings_now did, then
    return everything the template needs: the cleaned settings plus a live
    cost estimate and notes.

    `jobs` is the caller's actual current job count (see routes.py's
    _current_job_count) - the estimate scales to the real batch size instead
    of always quoting a fixed "1 job / 10 jobs" reference that had nothing to
    do with what the user had actually added. Deliberately NOT a naive
    per-job-cost * jobs multiplication: cost_model.estimate()'s own formula
    is not linear (the shared resume+prompt prefix is written to cache once
    and read cheaply by every job after the first), so a real 16-job batch
    costs noticeably less than 16x the single-job figure - calling estimate()
    with the real job count directly is what actually reflects that."""
    if effort not in cost_model.EFFORT_LEVELS:
        effort = cost_model.DEFAULT_EFFORT
    if page_mode not in PAGE_CHOICES:
        page_mode = PAGE_AUTO
    if scoring not in (SCORE_BOTH, SCORE_BEFORE_ONLY):
        scoring = SCORE_BOTH
    if c2c_pages not in range(1, claude_service.C2C_MAX_PAGES + 1):
        c2c_pages = claude_service.C2C_DEFAULT_PAGES
    floor = max(0, min(90, floor))

    auto_pages = claude_service.auto_pages_for(resume_json)
    pages = PAGE_CHOICES[page_mode]
    effective_pages = c2c_pages if c2c_enabled else (pages or auto_pages)
    rescore = scoring == SCORE_BOTH

    jobs_n = max(1, jobs)
    # True when there is no real job yet and jobs_n is only the floor above
    # keeping the estimate math sane (a batch of 0 jobs isn't a real cost to
    # quote) - the template uses this to phrase the cost box as a reference
    # figure rather than claiming "your 1 job" exists when it doesn't. Real
    # bug found 2026-09-08 by actually looking at a Playwright visual-test
    # screenshot rather than just trusting it passed: the cost box said
    # "~13.4c total for your 1 job" in the exact same view as "Add a job
    # description above to get started," which read as a contradiction to a
    # real user - is there 1 job or 0?
    jobs_is_placeholder = jobs < 1
    current = cost_model.estimate(effort, jobs_n, True, rescore, effective_pages)
    # Correct the one term that can be measured exactly for THIS resume rather
    # than inherited from cost_model's single anchor run - see
    # _prefix_correction. The prefix is written once and read by every job
    # after the first, so the correction is applied to that whole component.
    correction = _prefix_correction(resume_json)
    if correction != 1.0:
        prefix_cost = (
            cost_model.TAILOR_PREFIX_TOKENS * cost_model.SONNET_INPUT / 1e6
            * (cost_model.CACHE_WRITE_MULTIPLIER
               + cost_model.CACHE_READ_MULTIPLIER * max(0, jobs_n - 1))
            * cost_model.BATCH_DISCOUNT
        )
        adjusted = current["total"] - prefix_cost + prefix_cost * correction
        current = dict(current, total=adjusted,
                       per_resume=adjusted / jobs_n if jobs_n else 0.0)
    basis = "measured" if current["measured"] else "estimated"

    notes = [cost_model.EFFORT_NOTES[effort]]
    easier_effort = smart_effort_tier(effort) if smart_effort else None
    if smart_effort:
        notes.append(
            f"Smart effort: strong/good-fit jobs tailor at '{easier_effort}' "
            f"instead; stretch/poor-fit jobs stay at '{effort}'."
            if easier_effort
            else f"Smart effort has no effect at '{effort}' - already the "
            "lowest tier it will use."
        )
    if skip_poor_fit:
        notes.append(
            "Skip poor-fit jobs: one extra fit read per job (about 1c) rejects "
            "jobs the model judges a poor fit before any tailoring call."
        )
    if allow_duplicates:
        notes.append(
            "Duplicate job descriptions will be tailored again instead of skipped."
        )
    boundary = _career_boundary_note(resume_json)
    if boundary and not c2c_enabled and effective_pages == 2:
        notes.append(boundary)
    if c2c_enabled:
        notes.append(
            "C2C mode includes the full engagement history and a technology "
            "line per entry."
        )
        if c2c_gate_optional:
            notes.append(
                "Fit floor is off - every job will be tailored, and the fit "
                "score won't appear in the report."
            )
    elif pages and pages != auto_pages:
        notes.append(
            f"Overriding the automatic {auto_pages}-page target: "
            + (
                "the model selects rather than trims, so most of this record "
                "won't appear."
                if pages == 1
                else "make sure there's enough real material to fill two pages."
            )
        )
    if not c2c_enabled and effective_pages == 2:
        notes.append(
            f"One page would be {cost_model.page_saving(effort, 10, rescore=rescore)} over 10 jobs."
        )

    # Job fit checks (app/intelligence) can run inside the tailoring run for jobs
    # whose fit the local rules left unsettled, billed separately as fit_review.
    # How many is not known until the run, so the estimate states the ceiling
    # rather than silently leaving it out.
    fit_check_per = fit_check_max = None
    if fit_checks:
        from app.intelligence import enrich as _enrich
        fit_check_per = _enrich.estimated_cost()
        fit_check_max = fit_check_per * max(1, jobs_n)
        notes.append(
            f"Job fit checks may add up to ~{cost_model.cents(fit_check_max)} "
            f"(about {cost_model.cents(fit_check_per)} per job, only for jobs whose fit is unclear), "
            "billed separately as a job fit check."
        )

    return {
        "fit_check_per": cost_model.cents(fit_check_per) if fit_check_per is not None else None,
        "fit_check_max": cost_model.cents(fit_check_max) if fit_check_max is not None else None,
        "floor": floor,
        "scoring": scoring,
        "page_mode": page_mode,
        "effort": effort,
        "c2c_enabled": c2c_enabled,
        "c2c_pages": c2c_pages,
        "c2c_gate_optional": c2c_gate_optional,
        "smart_effort": smart_effort,
        "skip_poor_fit": skip_poor_fit,
        "allow_duplicates": allow_duplicates,
        "rescore": rescore,
        "auto_pages": auto_pages,
        "pages": pages,
        "effective_pages": effective_pages,
        "jobs_n": jobs_n,
        "jobs_is_placeholder": jobs_is_placeholder,
        "cost_current": cost_model.cents(current["total"]),
        "cost_current_usd": current["total"],
        "cost_per_job": cost_model.cents(current["per_resume"]),
        "cost_basis": basis,
        "notes": notes,
        "effort_levels": cost_model.EFFORT_LEVELS,
        "c2c_max_pages": claude_service.C2C_MAX_PAGES,
    }
