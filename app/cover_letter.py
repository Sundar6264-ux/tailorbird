"""Optional, on-demand cover letter generation for one tracked application -
a separate, opt-in the fast model call, not part of the main tailoring pipeline.
Triggered per job from the Applications tab, not per run.

Always billed to the account's OWN API key, with no server-key fallback,
regardless of admin status - unlike some other dashboard actions (see
account_routes._resolve_own_key's callers, which do let an admin fall back
to the server's key). This one refuses outright instead, since the whole
point is a small, disclosed, account-owned charge for a feature the account
explicitly opted into for one specific job, not something that should ever
quietly land on the server's own bill.

Uses the fast model, not the main model - a cover letter is a lighter, more mechanical
writing task than tailoring a resume against a fit floor, and the fast model is
already what this app uses for the (structurally similar) keyword-match
scoring step. No prompt caching: unlike the batch tailoring pipeline, this
is a one-off, ad-hoc call, not one of many jobs sharing a prefix in the same
run - caching machinery would add real complexity for a call this occasional.
"""

from __future__ import annotations

import json

import llm_service
import cost_model

from app import untrusted
from config import FAST_MODEL

# Rough token-shape estimate for what to show the user BEFORE they click -
# not a batch-amortized formula like cost_model.estimate() (there is no
# batch to amortize a shared prefix across here, every call pays full
# price). The real charge shown afterward always comes from the response's
# own actual usage tokens, recorded as 'actual' - this constant only drives
# the up-front, honestly-labeled "roughly" estimate.
_ESTIMATED_INPUT_TOKENS = 17_000  # full resume snapshot + JD text, roughly
_ESTIMATED_OUTPUT_TOKENS = 500  # a ~350-word cover letter


def estimated_cost() -> float:
    return (
        _ESTIMATED_INPUT_TOKENS * cost_model.FAST_INPUT
        + _ESTIMATED_OUTPUT_TOKENS * cost_model.FAST_OUTPUT
    ) / 1e6


_PROMPT_TEMPLATE = """You are writing a cover letter for a job application. Work ONLY from the \
candidate's real resume below - never invent experience, employers, titles, skills, or \
accomplishments that are not actually present in it. If the resume is a genuinely weak match \
for the job, write an honest letter that emphasizes real, transferable strengths rather than \
overstating fit.

Write 3-4 short paragraphs (250-350 words total): an opening naming the role and company, one \
or two paragraphs connecting specific real experience from the resume to what the job actually \
asks for, and a brief closing. Plain text only, no markdown formatting, no placeholder brackets \
like [Company Name] - use the real company/role given below. Do not include a date, address \
block, or "Dear Hiring Manager" salutation - start directly with the opening paragraph.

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
    # Real bug fixed 2026-08-30 (found by ultrareview): next() with no
    # default raises a bare StopIteration if a succeeded response somehow
    # has no text block at all - the exact bug legacy_patches.py's
    # _fixed_response_json exists to fix in the vendored pipeline, snuck
    # back in here via this app-owned copy of the same pattern. The caller
    # (account_routes.py) catches `except Exception`, so it wasn't a crash
    # here, just a confusing blank error message instead of a clear one.
    text = next((b.text for b in response.content if b.type == "text"), None)
    if text is None:
        raise RuntimeError(f"The model's response had no text block (stop_reason: {response.stop_reason}).")
    return text.strip()


def generate(resume_json: dict, jd_text: str, company: str, role: str, api_key: str) -> tuple[str, float]:
    """Returns (cover_letter_text, real_cost_usd).

    api_key must be a real, non-empty string - this never falls back to the
    server's key, so callers must refuse before calling this at all if the
    account has no usable key of its own (see account_routes.py's
    _resolve_own_key, with no is_admin bypass for this specific route).
    """
    if not api_key:
        raise ValueError("cover_letter.generate() requires a real api_key - no server-key fallback here.")

    client = llm_service.build_client(api_key)
    prompt = _PROMPT_TEMPLATE.format(
        company=company or "the company",
        role=role or "this role",
        jd_text=untrusted.fence(jd_text),
        resume_json=json.dumps(resume_json, indent=2),
    )
    response = client.messages.create(
        model=FAST_MODEL,
        max_tokens=1024,
        messages=[{"role": "user", "content": prompt}],
    )
    text = _extract_text(response)
    usage = response.usage
    cost = (
        usage.input_tokens * cost_model.FAST_INPUT
        + usage.output_tokens * cost_model.FAST_OUTPUT
    ) / 1e6
    return text, cost
