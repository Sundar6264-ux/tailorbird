"""Best-effort resume text -> structured JSON extraction, used by the admin
account-request review page's "Auto-fill from resume" action.

This is extraction, not tailoring - the prompt is instructed to copy what's
actually on the page, never invent or infer. The result is always handed
back to the admin to review and edit before anything is saved; nothing here
writes to the database directly. Uses claude_service.build_client() and
claude_service._response_json() from the vendored module as-is, but defines
its own JSON schema rather than reusing claude_service.RESUME_SCHEMA - that
one is shaped for tailored OUTPUT (relevance_rank, keyword_coverage,
bullet_budget_check, and friends), none of which makes sense for a plain
master resume with no job description in play.
"""

from __future__ import annotations

import io

import claude_service
import config
import cost_model

_SCHEMA = {
    "type": "object",
    "properties": {
        "contact": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "email": {"type": "string"},
                "phone": {"type": "string"},
                "location": {"type": "string"},
                "linkedin": {"type": "string"},
                "github": {"type": "string"},
                "website": {"type": "string"},
            },
            "required": ["name", "email", "phone", "location", "linkedin", "github", "website"],
            "additionalProperties": False,
        },
        "summary": {"type": "string"},
        "skills": {
            "type": "object",
            "properties": {
                "languages": {"type": "array", "items": {"type": "string"}},
                "tools": {"type": "array", "items": {"type": "string"}},
                "other": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["languages", "tools", "other"],
            "additionalProperties": False,
        },
        "experience": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "company": {"type": "string"},
                    "title": {"type": "string"},
                    "location": {"type": "string"},
                    "start_date": {"type": "string"},
                    "end_date": {"type": "string"},
                    "bullets": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["company", "title", "location", "start_date", "end_date", "bullets"],
                "additionalProperties": False,
            },
        },
        "education": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "institution": {"type": "string"},
                    "degree": {"type": "string"},
                    "field_of_study": {"type": "string"},
                    "location": {"type": "string"},
                    "start_date": {"type": "string"},
                    "end_date": {"type": "string"},
                },
                "required": ["institution", "degree", "field_of_study", "location", "start_date", "end_date"],
                "additionalProperties": False,
            },
        },
        "certifications": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "issuer": {"type": "string"},
                    "date": {"type": "string"},
                },
                "required": ["name", "issuer", "date"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["contact", "summary", "skills", "experience", "education", "certifications"],
    "additionalProperties": False,
}

_PROMPT_TEMPLATE = """You are extracting structured data from a resume. Read the resume text below \
and output the JSON object described by the schema.

Rules:
- Extract only what is actually written in the resume. Never invent, guess, or infer information \
that is not explicitly present.
- If a field is not present (no LinkedIn URL, no phone number, etc.), use an empty string for text \
fields or an empty array for list fields - never omit a required field or make something up to fill it.
- Preserve the resume's own wording for bullets rather than rewriting or summarizing them.
- Copy dates exactly as they appear (e.g. "2020-06", "June 2020", "Present") - do not reformat or \
guess a date that is not stated.
- Sort skills into "languages" (programming or spoken languages), "tools" (frameworks, platforms, \
software), and "other" (methodologies, soft skills, anything else) as best fits the context.

RESUME TEXT:
{resume_text}"""


def extract_text(content: bytes, filename: str | None, mimetype: str | None) -> str:
    """Best-effort text extraction from an uploaded resume file."""
    is_pdf = (mimetype == "application/pdf") or (filename or "").lower().endswith(".pdf")
    if is_pdf:
        import pypdf

        reader = pypdf.PdfReader(io.BytesIO(content))
        return "\n".join(page.extract_text() or "" for page in reader.pages).strip()
    return content.decode("utf-8", errors="replace").strip()


def _cost(response) -> float:
    """Real dollar cost of one parse call, from the response's actual token
    usage - this is a synchronous call, not a batch, so no BATCH_DISCOUNT
    applies (see cost_model.py's own SONNET_INPUT/SONNET_OUTPUT rates)."""
    usage = getattr(response, "usage", None)
    if usage is None:
        return 0.0
    input_tokens = getattr(usage, "input_tokens", 0) or 0
    output_tokens = getattr(usage, "output_tokens", 0) or 0
    return (input_tokens * cost_model.SONNET_INPUT + output_tokens * cost_model.SONNET_OUTPUT) / 1e6


def parse_resume(text: str, api_key: str | None = None) -> tuple[dict, float]:
    """Structures raw resume text into the app's resume JSON shape via Claude.
    Returns (parsed_dict, cost_usd) - the real cost of this call, for callers
    that bill it to an account's usage ledger (app/usage.py). Raises on
    failure - callers should show the error and fall back to the blank
    skeleton rather than save a half-filled result silently."""
    if not text.strip():
        raise ValueError("No text could be extracted from that file.")
    client = claude_service.build_client(api_key)
    response = client.messages.create(
        model=config.SONNET_MODEL,
        # No temperature here: SONNET_MODEL is an adaptive-thinking model and
        # the API rejects a fixed temperature for it (see claude_service.py's
        # sonnet call, which omits it for the same reason).
        # Raised from 8192: this budget covers thinking AND the output JSON on
        # an adaptive-thinking model, and a dense multi-page resume could
        # exhaust it, raising "response was truncated" after being billed in
        # full. Headroom is free - you are billed for tokens generated, never
        # for the ceiling.
        max_tokens=16000,
        messages=[{"role": "user", "content": _PROMPT_TEMPLATE.format(resume_text=text)}],
        # effort=low: this is mechanical extraction ("copy what is written,
        # never infer" - see _PROMPT_TEMPLATE), not a task with anything to
        # deliberate about. Without this the call gets the API default of
        # "high", i.e. maximum thinking, to transcribe a page. Two real
        # parses cost ~4.8c each at the default.
        output_config={"format": {"type": "json_schema", "schema": _SCHEMA},
                       "effort": "low"},
    )
    return claude_service._response_json(response), _cost(response)
