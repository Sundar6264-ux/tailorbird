"""Rough per-run cost estimates, so the effort picker isn't a blind choice.

Everything here is derived from one real, fully-measured run: the four-resume
batch of 2026-08-16 (session somaaug16_20260816-021032), pulled back from the
Batches API with batch_admin.py. That run is the anchor. Only the `high` row of
EFFORT_THINKING is measured; the others are scaled guesses, and the UI says so
rather than presenting five confident numbers.

The estimate exists to make the difference between effort levels legible - "this
one is roughly twice that one" - not to predict a bill to the cent. Actual cost
swings with how far each JD sits from the master resume: within that single
measured run, output ranged 13,053-17,248 tokens for the same person and the
same settings, a 32% spread at identical effort. Treat every number here as
plus or minus a third.

Update MEASURED_THINKING as real numbers arrive - effort_test.py prints exactly
the figure this needs.
"""

from __future__ import annotations

# the main model prices, dollars per million tokens. These began as a promotional rate
# with a 2026-08-31 end date; that rate was made permanent, so there is no expiry
# to track here any more.
MAIN_INPUT = 2.00
MAIN_OUTPUT = 10.00
# the fast model, used for the keyword scoring and the optional re-score.
FAST_INPUT = 1.00
FAST_OUTPUT = 5.00

BATCH_DISCOUNT = 0.50  # Batches API is half price
CACHE_WRITE_MULTIPLIER = 2.0  # 1h TTL write costs 2x base input
CACHE_READ_MULTIPLIER = 0.1  # a read costs 0.1x base input

# Measured token shapes, averaged over the four resumes of the anchor run.
TAILOR_PREFIX_TOKENS = 14_458  # master resume + prompt: written once, then read
TAILOR_FRESH_INPUT = 2_600  # the JD, fresh per request

# The resume JSON itself, by page target. 1 and 2 are measured, from batch
# results pulled back on 2026-08-16: the two-page figure from the 4-resume
# Aug 16 run, the one-page figure averaged over 16 resumes across the Aug 11
# and Aug 14 runs (which predate the two-page change, so every one of them is
# a real one-pager). 3 and 4 (C2C mode only — see llm_service.is_c2c) are
# UNMEASURED: linearly extrapolated from the 1->2 delta (775 tokens/page),
# which is likely an undercount since a C2C entry also carries a technology
# line neither measured tier has. Re-measure once real C2C runs exist.
TAILOR_RESUME_TOKENS = {1: 1_975, 2: 2_750, 3: 3_525, 4: 4_300}

# The keyword_coverage array added on 2026-08-16. Not measured yet - it is one
# entry per missing keyword, and the anchor run averaged 11.5 of those, each
# carrying a short evidence string. Estimated, and small either way next to
# thinking.
COVERAGE_REPORT_TOKENS = 450

KEYWORD_PREFIX_TOKENS = 6_846
KEYWORD_FRESH_INPUT = 1_200
KEYWORD_OUTPUT = 470
RESCORE_INPUT = 4_450  # uncached today - the re-score prompt isn't cached
RESCORE_OUTPUT = 430

# Thinking tokens per tailoring request, by effort level and page target.
#
# THE PROMPT DRIVES THIS MORE THAN THE PAGE COUNT DOES. Measured, at effort=high:
#
#   old prompt, 1 page   8,280   n=16  (Aug 11 + Aug 14 runs)
#   old prompt, 2 pages 12,523   n=4   (Aug 16 run)
#   new prompt, 1 page  13,961   n=2   (Aug 16 one-page test, 13,847 + 14,075)
#
# The keyword_coverage checklist added on 2026-08-16 raised one-page thinking by
# 69%, to more than the OLD two-page figure. Requiring a verdict on every missing
# keyword is reasoning work, and it is the reason coverage improved - but it also
# means the earlier "one page is 27% cheaper" claim did not survive the prompt
# change, and any figure here is only valid for the prompt it was measured under.
# Re-measure after changing prompts/tailor_prompt.md or prompts/length/*.md.
#
# The 2-page entry has NOT been re-measured under the new prompt. It is the old
# 12,523 plus the +5,681 the checklist cost at one page, on the assumption that
# the work scales with the NUMBER OF MISSING KEYWORDS (identical at both lengths)
# rather than with page count. Plausible, unverified, and flagged as estimated so
# the UI does not present it as fact.
#
# 3 and 4 (C2C mode only) are pure linear extrapolation from the 1->2 delta
# (4,243 tokens/page) — no C2C run has ever been measured, and the C2C prompt
# (prompts/length_c2c/c2c.md) asks for meaningfully more content per page
# (the full engagement history plus a technology line per entry) than either
# measured tier, so real thinking cost at this length could easily run higher
# than this extrapolation suggests. Re-measure once real C2C runs exist.
MEASURED_THINKING = {1: 13_961, 2: 18_204, 3: 22_447, 4: 26_690}

# Which page targets rest on a real measurement under the CURRENT prompt. Drives
# the measured/estimated tag in the UI, alongside the effort level.
MEASURED_PAGES = {1}
_EFFORT_SCALE = {"low": 0.25, "medium": 0.5, "high": 1.0, "xhigh": 1.5, "max": 2.0}
EFFORT_THINKING = {
    level: (scale, level == "high") for level, scale in _EFFORT_SCALE.items()
}


def thinking_tokens(effort: str, pages: int) -> float:
    return MEASURED_THINKING[pages] * _EFFORT_SCALE[effort]
EFFORT_LEVELS = tuple(EFFORT_THINKING)
DEFAULT_EFFORT = "high"

EFFORT_NOTES = {
    "low": "Fastest and cheapest. Bullet selection may get shallower - untested here.",
    "medium": "Half the thinking of the default. The cost lever, if 'high' feels expensive.",
    "high": "The default, and what produced every resume you've shipped so far.",
    "xhigh": "More deliberation on which bullets matter. Costs more; unproven gain.",
    "max": "Diminishing returns and prone to overthinking. Not recommended here.",
}


def _tailor_cost(effort: str, jobs: int, batched: bool, pages: int) -> float:
    """Cost of the main-model tailoring calls for `jobs` resumes."""
    rate = BATCH_DISCOUNT if batched else 1.0
    output_per_job = (
        thinking_tokens(effort, pages)
        + TAILOR_RESUME_TOKENS[pages]
        + COVERAGE_REPORT_TOKENS
    )

    # Request one writes the shared prefix; the rest read it. That warm-up is
    # why the per-resume cost falls as the queue grows.
    prefix = TAILOR_PREFIX_TOKENS * MAIN_INPUT / 1e6
    cost = prefix * CACHE_WRITE_MULTIPLIER
    cost += prefix * CACHE_READ_MULTIPLIER * max(0, jobs - 1)
    cost += jobs * TAILOR_FRESH_INPUT * MAIN_INPUT / 1e6
    cost += jobs * output_per_job * MAIN_OUTPUT / 1e6
    return cost * rate


def _scoring_cost(jobs: int, batched: bool, rescore: bool) -> float:
    """the fast model keyword-match, plus the optional post-tailor re-score."""
    rate = BATCH_DISCOUNT if batched else 1.0
    prefix = KEYWORD_PREFIX_TOKENS * FAST_INPUT / 1e6
    cost = prefix * CACHE_WRITE_MULTIPLIER
    cost += prefix * CACHE_READ_MULTIPLIER * max(0, jobs - 1)
    cost += jobs * KEYWORD_FRESH_INPUT * FAST_INPUT / 1e6
    cost += jobs * KEYWORD_OUTPUT * FAST_OUTPUT / 1e6
    if rescore:
        cost += jobs * RESCORE_INPUT * FAST_INPUT / 1e6
        cost += jobs * RESCORE_OUTPUT * FAST_OUTPUT / 1e6
    return cost * rate


def estimate(
    effort: str,
    jobs: int = 1,
    batched: bool = True,
    rescore: bool = True,
    pages: int = 2,
) -> dict:
    """Total estimated cost for a run, and whether it rests on measured data."""
    if effort not in EFFORT_THINKING:
        raise ValueError(f"unknown effort {effort!r}; expected one of {EFFORT_LEVELS}")
    if pages not in MEASURED_THINKING:
        raise ValueError(
            f"unknown page target {pages!r}; expected one of {sorted(MEASURED_THINKING)}"
        )
    total = _tailor_cost(effort, jobs, batched, pages) + _scoring_cost(jobs, batched, rescore)
    # Both dimensions have to be measured for the total to count as measured:
    # a real effort figure against an extrapolated page figure is still a guess.
    _, effort_measured = EFFORT_THINKING[effort]
    measured = effort_measured and pages in MEASURED_PAGES
    return {
        "effort": effort,
        "pages": pages,
        "jobs": jobs,
        "total": total,
        "per_resume": total / jobs if jobs else 0.0,
        "measured": measured,
        # Real spread at fixed effort was 32% within the anchor run; a third
        # either way is the honest band to quote.
        "low": total * 0.67,
        "high": total * 1.33,
    }


def cents(dollars: float) -> str:
    return f"{dollars * 100:.1f}c" if dollars < 1 else f"${dollars:.2f}"


def table(
    batched: bool = True, rescore: bool = True, jobs=(1, 10), pages: int = 2
) -> list[dict]:
    """One row per effort level, for the UI to render."""
    rows = []
    for level in EFFORT_LEVELS:
        row = {
            "effort": level,
            "measured": EFFORT_THINKING[level][1] and pages in MEASURED_PAGES,
            "note": EFFORT_NOTES[level],
        }
        for n in jobs:
            row[f"jobs_{n}"] = estimate(level, n, batched, rescore, pages)["total"]
        rows.append(row)
    return rows


def summary_line(
    effort: str, batched: bool = True, rescore: bool = True, pages: int = 2
) -> str:
    """One-line 'what this will cost you' for the picker."""
    one = estimate(effort, 1, batched, rescore, pages)
    ten = estimate(effort, 10, batched, rescore, pages)
    tag = "measured" if one["measured"] else "estimated"
    return (
        f"~{cents(one['total'])} for 1 job, ~{cents(ten['total'])} for 10 "
        f"({tag}, give or take a third)"
    )


def page_saving(effort: str, jobs: int = 1, batched: bool = True, rescore: bool = True) -> str:
    """How much picking one page saves over two, at the same effort."""
    two = estimate(effort, jobs, batched, rescore, 2)["total"]
    one = estimate(effort, jobs, batched, rescore, 1)["total"]
    return f"{cents(two - one)} cheaper than 2 pages ({(1 - one / two) * 100:.0f}% less)"


def page_saving_pct(effort: str = DEFAULT_EFFORT, rescore: bool = True) -> int:
    """One-page saving as a bare percentage, for help text.

    Computed rather than written into the copy. The previous hardcoded "27%"
    went stale the moment the prompt changed and then sat in the UI contradicting
    this module - a number quoted to the user has to come from the model that
    produces it, or it will drift again.
    """
    two = estimate(effort, 10, True, rescore, 2)["total"]
    one = estimate(effort, 10, True, rescore, 1)["total"]
    return round((1 - one / two) * 100)


if __name__ == "__main__":
    for mode, batched in (("batch / cheap", True), ("instant single", False)):
        print(f"\n=== {mode} ===")
        print(
            f"{'effort':<8}{'1pg/1job':>10}{'2pg/1job':>10}"
            f"{'1pg/10':>10}{'2pg/10':>10}  basis"
        )
        for level in EFFORT_LEVELS:
            cells = [
                estimate(level, n, batched, True, pages)["total"]
                for pages in (1, 2)
                for n in (1, 10)
            ]
            basis = "measured" if EFFORT_THINKING[level][1] else "estimated"
            print(
                f"{level:<8}{cents(cells[0]):>10}{cents(cells[2]):>10}"
                f"{cents(cells[1]):>10}{cents(cells[3]):>10}  {basis}"
            )
        print(f"\none page at high effort, 10 jobs: {page_saving('high', 10, batched)}")
