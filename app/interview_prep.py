"""Optional, on-demand interview-prep question generation for one tracked
application - triggered once a job reaches "Interview" status, a separate
opt-in call, not part of the main tailoring pipeline.

Two tiers, both billed to the account's OWN API key with no server-key
fallback regardless of admin status - same hard rule as app/cover_letter.py
(see its module docstring for the full reasoning):

- "quick": the fast model, no extended thinking - cheap, fast, a reasonable first
  pass at likely questions.
- "thorough": the main model at "high" effort - the SAME mechanism
  app/legacy/llm_service.py uses for tailoring itself. Confirmed by a
  real test call rather than assumed: `output_config={"effort": "high"}`
  works standalone, with no "format"/json_schema key required alongside it
  - the main model only supports capping thinking via this "effort" field, not
  the older thinking/budget_tokens shape (see llm_service._output_config's
  own docstring). More expensive than "quick", since real thinking tokens
  get billed as main-model output tokens - presumably more insightful, since
  more reasoning goes into connecting the JD's likely concerns to the
  resume's specific real experience.

The "thorough" cost estimate is a rougher guess than "quick" - there's no
measured anchor run for this task's thinking-token shape the way
cost_model.py has for actual resume tailoring (built from one fully-measured
real batch), so it carries a wider margin and is labeled as an estimate,
never presented as a measured figure.
"""

from __future__ import annotations

import json

import llm_service
import cost_model

from app import untrusted
from config import FAST_MODEL, MAIN_MODEL

# Rough token-shape estimates for what to show BEFORE the user picks a tier -
# not cost_model.estimate()'s batch-amortized formula (there's no batch to
# amortize a shared prefix across here, this is always a one-off call). The
# real charge shown afterward always comes from that response's own actual
# usage tokens, recorded as 'actual' - these constants only drive the
# up-front, honestly-labeled estimate.
_ESTIMATED_INPUT_TOKENS = 17_000  # full resume snapshot + JD text, roughly

_TIERS = {
    "quick": {
        "label": "Quick (the fast model)",
        "model": FAST_MODEL,
        "max_tokens": 2000,
        "estimated_output_tokens": 700,
        "input_rate": cost_model.FAST_INPUT,
        "output_rate": cost_model.FAST_OUTPUT,
        "effort": None,
    },
    "thorough": {
        "label": "Thorough (the main model, high effort)",
        "model": MAIN_MODEL,
        "max_tokens": 32000,
        # Real thinking tokens are billed as output - this is a guess, not a
        # measured figure (see module docstring), scaled well below the
        # 13,961-26,690 tokens cost_model.py measures for actual resume
        # tailoring, since predicting likely interview questions is a
        # lighter reasoning task than rewriting an entire resume against a
        # keyword-coverage checklist.
        "estimated_output_tokens": 5000,
        "input_rate": cost_model.MAIN_INPUT,
        "output_rate": cost_model.MAIN_OUTPUT,
        "effort": "high",
    },
}

DEFAULT_TIER = "quick"


def estimated_cost(tier: str) -> float:
    t = _TIERS.get(tier, _TIERS[DEFAULT_TIER])
    return (_ESTIMATED_INPUT_TOKENS * t["input_rate"] + t["estimated_output_tokens"] * t["output_rate"]) / 1e6


def estimated_costs() -> dict[str, dict]:
    """{tier: {"label", "cost_fmt"}} for every tier - what the UI shows
    before the user picks one, so the choice is an informed one."""
    return {
        tier: {"label": t["label"], "cost_fmt": cost_model.cents(estimated_cost(tier))}
        for tier, t in _TIERS.items()
    }


_PROMPT_TEMPLATE = """You are helping a candidate prepare for a job interview. Work ONLY from the \
candidate's real resume below - every talking point you suggest must be something the resume \
actually supports. Never invent experience, metrics, or projects that are not in it.

Generate 8-10 likely interview questions for this specific role, covering a realistic mix: a \
few behavioral questions, a few role-specific technical or domain questions drawn from what the \
job description actually asks for, and 1-2 questions probing the biggest gap between the \
resume and the job requirements (if there is one). For each question, briefly note WHY an \
interviewer would likely ask it, and 1-2 real talking points from the resume the candidate \
could use to answer it - if the resume has nothing directly relevant to a gap question, say so \
honestly rather than inventing something.

Plain text only, no markdown formatting. Number the questions.

Company: {company}
Role: {role}

Job description:
{jd_text}

Candidate's resume (JSON):
{resume_json}
"""


def _extract_text(response) -> str:
    if response.stop_reason == "max_tokens":
        raise RuntimeError("The model's response was truncated (hit max_tokens).")
    if response.stop_reason == "refusal":
        raise RuntimeError("The model declined the request (stop_reason: refusal).")
    # Real bug fixed 2026-08-30 (found by ultrareview): same fix as
    # cover_letter.py's _extract_text - see its own comment for the detail.
    text = next((b.text for b in response.content if b.type == "text"), None)
    if text is None:
        raise RuntimeError(f"The model's response had no text block (stop_reason: {response.stop_reason}).")
    return text.strip()


def generate(
    resume_json: dict, jd_text: str, company: str, role: str, api_key: str, tier: str = DEFAULT_TIER
) -> tuple[str, float]:
    """Returns (prep_text, real_cost_usd).

    api_key must be a real, non-empty string - this never falls back to the
    server's key, so callers must refuse before calling this at all if the
    account has no usable key of its own (see account_routes.py's
    _resolve_own_key, with no is_admin bypass for this route).
    """
    if not api_key:
        raise ValueError("interview_prep.generate() requires a real api_key - no server-key fallback here.")
    t = _TIERS.get(tier, _TIERS[DEFAULT_TIER])

    client = llm_service.build_client(api_key)
    prompt = _PROMPT_TEMPLATE.format(
        company=company or "the company",
        role=role or "this role",
        jd_text=untrusted.fence(jd_text),
        resume_json=json.dumps(resume_json, indent=2),
    )
    kwargs = {
        "model": t["model"],
        "max_tokens": t["max_tokens"],
        "messages": [{"role": "user", "content": prompt}],
    }
    if t["effort"]:
        kwargs["output_config"] = {"effort": t["effort"]}

    # Streamed, not messages.create. The SDK refuses a non-streaming request
    # whose max_tokens implies over 10 minutes of generation (3600 *
    # max_tokens / 128000, so the cliff is 21,333 tokens) - it raises before
    # sending anything, which would fail the whole Thorough tier. That is the
    # same wall llm_service.tailor_resume documents for its own 24,000, and
    # it is why raising this ceiling required moving to the streamed call.
    # get_final_message() blocks for the complete response, so nothing else
    # about this function changes.
    with client.messages.stream(**kwargs) as stream:
        response = stream.get_final_message()
    text = _extract_text(response)
    usage = response.usage
    cost = (usage.input_tokens * t["input_rate"] + usage.output_tokens * t["output_rate"]) / 1e6
    return text, cost
