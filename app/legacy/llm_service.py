"""Wraps the two LLM API calls used by both app.py (interactive) and
batch_runner.py (bulk): the fast model keyword-match, the main model tailor.

Both calls use structured outputs (output_config.format with a JSON schema) so
the API guarantees valid, schema-conforming JSON back — no fence-stripping or
retry-parsing needed.

Prompt templates are split at DYNAMIC_SPLIT_MARKER: everything before it
(instructions + master resume) is identical across calls and sent as a
cache_control block, so repeated calls only pay full input cost for the
per-job content after the marker.
"""

import datetime
import json
import re

import anthropic

import activity_lock
import config
from config import ANTHROPIC_API_KEY, FAST_MODEL, MAIN_MODEL, PROMPTS_DIR

client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)


def build_client(api_key: str | None) -> anthropic.Anthropic:
    """Build a client for a specific API key, or fall back to the server default.

    Lets a session (e.g. a friend using their own key in the Streamlit
    sidebar) bill to their own account instead of the server's .env key.
    """
    return anthropic.Anthropic(api_key=api_key) if api_key else client


# Auth/billing failures — invalid key (401) or no credits/no permission (403).
# Both should show a clean message instead of a raw traceback; RateLimitError
# and 5xx are deliberately excluded since the SDK already retries those.
CREDENTIAL_ERRORS = (anthropic.AuthenticationError, anthropic.PermissionDeniedError)


def credential_error_message(e: Exception) -> str:
    if isinstance(e, anthropic.AuthenticationError):
        return "Invalid API key — check the key and try again."
    return (
        "This API key has run out of credits or lacks permission for this "
        "request — add credits or check the account, then try again."
    )


DYNAMIC_SPLIT_MARKER = "<!-- DYNAMIC_SPLIT -->"

FAST_STATIC_TEMPLATE, FAST_DYNAMIC_TEMPLATE = (
    (PROMPTS_DIR / "keyword_match_prompt.md").read_text().split(DYNAMIC_SPLIT_MARKER)
)
MAIN_STATIC_TEMPLATE, MAIN_DYNAMIC_TEMPLATE = (
    (PROMPTS_DIR / "tailor_prompt.md").read_text().split(DYNAMIC_SPLIT_MARKER)
)


def _cached_content(
    static_text: str, dynamic_text: str, ttl: str | None = None, cache: bool = True
) -> list[dict]:
    """Split the prompt into a cacheable prefix and a per-call suffix.

    cache=False skips the cache_control block entirely — used when the "static"
    prefix isn't actually reused across calls (e.g. scoring a freshly tailored
    resume, which differs every time), where a cache write would cost 25% extra
    and never be read back.
    """
    if not cache:
        return [{"type": "text", "text": static_text + dynamic_text}]
    cache_control = {"type": "ephemeral"}
    if ttl:
        cache_control["ttl"] = ttl
    return [
        {
            "type": "text",
            "text": static_text,
            "cache_control": cache_control,
        },
        {"type": "text", "text": dynamic_text},
    ]

KEYWORD_MATCH_SCHEMA = {
    "type": "object",
    "properties": {
        "match_score": {"type": "integer"},
        "matched_keywords": {"type": "array", "items": {"type": "string"}},
        "missing_keywords": {"type": "array", "items": {"type": "string"}},
        "missing_must_haves": {"type": "array", "items": {"type": "string"}},
        "notes": {"type": "string"},
        # Human-facing "should I bother applying" judgement, distinct from the
        # keyword ratio. Free to produce: this call already has the master resume
        # and the JD in context, so it costs a few output tokens and no extra
        # request. Plain strings rather than an enum - the structured-outputs
        # validator's keyword support isn't something to discover in production.
        "fit_verdict": {"type": "string"},
        "fit_rationale": {"type": "string"},
    },
    "required": [
        "match_score",
        "matched_keywords",
        "missing_keywords",
        "missing_must_haves",
        "notes",
        "fit_verdict",
        "fit_rationale",
    ],
    "additionalProperties": False,
}


def _string_array() -> dict:
    return {"type": "array", "items": {"type": "string"}}


def _object(properties: dict) -> dict:
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


# Mirrors resume.json's shape, plus target_title (a per-job headline the master
# resume doesn't have — the main model generates it fresh for each JD).
RESUME_SCHEMA = _object({
    "contact": _object({
        "name": {"type": "string"},
        "email": {"type": "string"},
        "phone": {"type": "string"},
        "location": {"type": "string"},
        "linkedin": {"type": "string"},
        "github": {"type": "string"},
        "website": {"type": "string"},
    }),
    "target_title": {"type": "string"},
    "summary": {"type": "string"},
    "skills": _object({
        "languages": _string_array(),
        "tools": _string_array(),
        "dynamic_categories": {
            "type": "array",
            "items": _object({
                "category": {"type": "string"},
                "entries": _string_array(),
            }),
        },
    }),
    "experience": {
        "type": "array",
        "items": _object({
            "company": {"type": "string"},
            "title": {"type": "string"},
            "location": {"type": "string"},
            "start_date": {"type": "string"},
            "end_date": {"type": "string"},
            # 1 = most relevant to THIS job description. Not displayed anywhere -
            # entries always render reverse-chronologically. It exists so the page
            # fitter knows which job to cut from when the resume runs long, rather
            # than blindly trimming whichever entry happens to have most bullets.
            "relevance_rank": {"type": "integer"},
            "bullets": _string_array(),
        }),
    },
    "projects": {
        "type": "array",
        "items": _object({
            "name": {"type": "string"},
            "description": {"type": "string"},
            "technologies": _string_array(),
            "bullets": _string_array(),
        }),
    },
    "education": {
        "type": "array",
        "items": _object({
            "institution": {"type": "string"},
            "degree": {"type": "string"},
            "field_of_study": {"type": "string"},
            "location": {"type": "string"},
            "start_date": {"type": "string"},
            "end_date": {"type": "string"},
            "details": _string_array(),
        }),
    },
    "certifications": {
        "type": "array",
        "items": _object({
            "name": {"type": "string"},
            "issuer": {"type": "string"},
            "date": {"type": "string"},
        }),
    },
    "adjacent_skills_added": {
        "type": "array",
        "items": _object({
            "skill": {"type": "string"},
            "basis": {"type": "string"},
        }),
    },
    # One entry per keyword the gap analysis reported as missing, with where it
    # ended up. Not resume content — it is a forcing function. Before this field
    # existed the model read missing_keywords as advisory and acted on almost
    # none of it: across the 4-resume run of 2026-08-16, 2 of 42 missing keywords
    # were added and both landed in the skills list rather than a bullet, even
    # where the master resume plainly supported them. Requiring a verdict on
    # every keyword makes each one a question that has to be answered.
    # Flat delimited strings, "keyword | placement | evidence", NOT an array of
    # objects. That is not a style choice - it is forced. Structured output
    # compiles the schema to a grammar, and this schema already defines eight
    # nested object types; a ninth is rejected outright with "The compiled
    # grammar is too large" and the whole tailoring call fails at validation.
    #
    # Measured 2026-08-16 by probing variants against the live API: an array of
    # 3-field objects (3,596 chars) was REJECTED, an array of 2-field objects
    # (3,552) was also REJECTED, and an array of plain strings (3,403) COMPILED.
    # Byte size is not the limit - object nesting depth and count is. Anything
    # added to this schema later should prefer a flat type for the same reason.
    "keyword_coverage": {"type": "array", "items": {"type": "string"}},
    "bullet_budget_check": _object({
        "experience_entry_count": {"type": "integer"},
        "total_experience_bullets": {"type": "integer"},
        "total_project_bullets": {"type": "integer"},
        "total_combined_bullets": {"type": "integer"},
    }),
})

# Bullet guideline for a one-page resume. The two-page tiers set their own
# ceilings in bullet_ceiling_for(), since they differ from each other by more
# than a page multiplier would capture.
BULLET_CEILING_PER_PAGE = 14


def _prompt_json(payload: dict) -> str:
    """Serialize a payload for embedding in a prompt, non-ASCII left intact.

    ensure_ascii=False is the point. The default escapes an em dash to the six
    literal characters \\u2014, so the model never sees a dash — it sees an
    escape sequence inside a JSON string and has to guess whether that is an
    encoded character or literal text. Guessing "literal" makes it re-escape
    the backslash in its own reply, which parses back as the six characters
    rather than a dash, and the fabrication check then reads a copied
    certification name as invented. Handing it the real character removes the
    ambiguity at the source. (Measured 2026-08-15: 1 of 7 tailored resumes in
    one run guessed wrong and was destroyed after being paid for.)
    """
    return json.dumps(payload, separators=(",", ":"), sort_keys=True, ensure_ascii=False)


def _response_json(response) -> dict:
    if response.stop_reason == "max_tokens":
        raise RuntimeError(
            "The model response was truncated (hit max_tokens) — raise the limit."
        )
    if response.stop_reason == "refusal":
        raise RuntimeError("The model declined the request (stop_reason: refusal).")
    text = next(b.text for b in response.content if b.type == "text")
    return json.loads(text)


def keyword_match_params(
    resume_json: dict, job_description: str, ttl: str | None = None, cache: bool = True
) -> dict:
    """Build the full messages.create kwargs for a fast-model keyword-match call.

    Shared by the interactive path (match_keywords) and batch_runner, so the
    two can't drift apart. ttl (e.g. "1h") extends the prompt-cache TTL beyond
    the 5-minute default — batch_runner passes "1h" for large batches, where
    the cached prefix would otherwise expire before every request reads it.

    cache=False disables prompt caching for this call — pass it when scoring a
    tailored resume, since each one is unique and the cache entry would never
    be read (see _cached_content).
    """
    static = FAST_STATIC_TEMPLATE.replace(
        "{{RESUME_JSON}}", _prompt_json(_for_model(resume_json))
    )
    dynamic = FAST_DYNAMIC_TEMPLATE.replace("{{JOB_DESCRIPTION}}", job_description)
    return {
        "model": FAST_MODEL,
        "max_tokens": 2048,
        # The prompt promises a "direct, reproducible weighted ratio" - that only
        # holds at temperature 0. At the default temperature the same resume+JD
        # pair scores differently run to run, which also makes the before/after
        # delta noise rather than signal.
        "temperature": 0,
        "messages": [{"role": "user", "content": _cached_content(static, dynamic, ttl, cache)}],
        "output_config": {"format": {"type": "json_schema", "schema": KEYWORD_MATCH_SCHEMA}},
    }


def match_keywords(
    resume_json: dict,
    job_description: str,
    api_client: anthropic.Anthropic | None = None,
    cache: bool = True,
) -> dict:
    """Call the fast model to score the resume against the job description and find gaps.

    api_client overrides which LLM client (and therefore which API key)
    the call bills to — pass build_client(session_api_key) for a per-session key.

    Returns {match_score, matched_keywords, missing_keywords,
    missing_must_haves, notes}.
    """
    api_client = api_client or client
    with activity_lock.mark("match_keywords"):
        response = api_client.messages.create(
            **keyword_match_params(resume_json, job_description, cache=cache)
        )
    return _response_json(response)


# Scoring runs twice per job: once on the master resume (before tailoring) and
# once on the tailored output that actually goes into the PDF.
#
# This is ADVISORY, not a gate. It used to block PDF generation, which meant a
# job could consume a main-model call and then produce nothing at all - the tailored
# resume was discarded unread. Two reasons that was wrong:
#   - The comparison is structurally unfair to the tailored resume. "Before" is
#     the full master (6 jobs, 33 bullets, 47 skills - an enormous keyword
#     surface); "after" is a deliberately trimmed one-pager. Trimming can only
#     remove keywords, so a lower after-score is expected and does not mean the
#     resume got worse. Real ATS scoring weighs density and placement; this
#     scorer only asks "is the keyword present".
#   - The point of the tool is to hand back a resume you can send. A number
#     below the bar is a reason to review the output, not to throw it away.
# So: every job that clears PRE_TAILOR_FLOOR now gets a PDF, and anything under
# this score is flagged for review instead of rejected.
# Advisory review bar, applied to the post-tailoring score. Lowered from 85 on
# 2026-08-16: at 85 the flag fired on essentially every resume (the Aug 16 batch
# scored 62-88, the one-page test 73 and 82), which makes it noise rather than a
# signal - a warning that always fires is one nobody reads. 78 sits above the
# observed cluster of weak matches and below the strong ones.
MATCH_SCORE_THRESHOLD = 78

# Applied to the pre-tailoring score purely to avoid burning a main-model call on a
# hopeless fit. No longer a guess: config sets it from the measured score
# distribution, .env can override the default, and the sidebar overrides it per
# run — so tuning it never means editing code. Re-exported here because every
# call site already reads it from this module.
PRE_TAILOR_FLOOR = config.PRE_TAILOR_FLOOR

# Hard cap on inferred adjacent skills (see tailor_prompt.md). Raised from 2 on
# 2026-08-16: a cap of 2 was the binding constraint on keyword coverage, not the
# page budget. Adjacent skills are the only route by which a JD term the master
# resume never names can appear at all, so a ceiling of 2 meant no resume could
# ever close more than two gaps however much space it had. Measured on the
# Aug 16 run, every resume hit the cap or sat at zero.
MAX_ADJACENT_SKILLS = 5

# C2C-only, additive on top of MAX_ADJACENT_SKILLS above. A genuinely weaker
# evidence bar (no bullet/project/usage evidence required anywhere in the
# master resume — only that the tool is a standard companion to something the
# master resume DOES show) exists only for this pool, and only in the skills
# list — see prompts/length_c2c/c2c.md's "COMMONLY-PAIRED TOOLS" section. Kept
# as a separate constant, not folded into MAX_ADJACENT_SKILLS, so the stricter
# evidence-based cap for every other flow (including non-C2C) is untouched by
# this one's existence.
C2C_PAIRED_TOOL_MAX = 3


BANNED_SKILL_CATEGORY_WORDS = {
    "misc", "miscellaneous", "other", "others", "additional",
    "adjacent", "various", "general", "assorted", "etc",
}

# Languages and Tools are fixed buckets; dynamic_categories lets the main model name
# domain-specific groups per job. 4 rather than 3 because the master resume
# carries two large free-form skill groups (frameworks, other) whose contents
# are often the strongest keywords for a given JD - three buckets was too tight
# to place them without dropping good terms.
MAX_DYNAMIC_CATEGORIES = 4


def _repair_skill_categories(tailored: dict) -> list[str]:
    """Fold vague or over-cap dynamic skill categories into `tools`.

    Previously a category named "Other" raised and killed the entire job - a
    cosmetic labelling choice costing a paid the main model call and producing no
    resume. The entries themselves are real, JD-relevant skills, so the repair
    is to keep them (moved into the Tools & Platforms line) and drop only the
    bad label. Returns a list of human-readable warnings.
    """
    skills = tailored.get("skills")
    if not isinstance(skills, dict):
        return []

    categories = skills.get("dynamic_categories") or []
    kept, folded, warnings = [], [], []

    for entry in categories:
        name = (entry.get("category") or "").strip()
        words = set(re.findall(r"[a-z]+", name.lower()))
        if not name or words & BANNED_SKILL_CATEGORY_WORDS:
            folded.extend(entry.get("entries") or [])
            warnings.append(
                f"Vague skill category '{name or '(unnamed)'}' was removed; its "
                "entries were folded into Tools & Platforms."
            )
        elif len(kept) >= MAX_DYNAMIC_CATEGORIES:
            folded.extend(entry.get("entries") or [])
            warnings.append(
                f"Skill category '{name}' exceeded the {MAX_DYNAMIC_CATEGORIES}-"
                "category cap; its entries were folded into Tools & Platforms."
            )
        else:
            kept.append(entry)

    if folded:
        tools = list(skills.get("tools") or [])
        seen = {t.strip().lower() for t in tools}
        tools.extend(f for f in folded if f.strip().lower() not in seen)
        skills["tools"] = tools

    skills["dynamic_categories"] = kept
    return warnings


_COVERAGE_PLACEMENTS = ("bullet", "summary", "skills", "adjacent_skill", "not_covered")


def coverage_entries(tailored: dict) -> list[dict]:
    """Parse keyword_coverage into dicts, whatever shape the model returned.

    The wire format is "keyword | placement | evidence" (see RESUME_SCHEMA for
    why it cannot be an array of objects). Dicts are still accepted because a
    resume tailored before the format changed may carry them, and a malformed
    entry yields a dict with empty fields rather than raising - this feeds
    warnings and a UI panel, neither of which is worth losing a paid resume over.
    """
    parsed: list[dict] = []
    for raw in tailored.get("keyword_coverage") or []:
        if isinstance(raw, dict):
            parsed.append(raw)
            continue
        if not isinstance(raw, str):
            continue
        parts = [p.strip() for p in raw.split("|")]
        parsed.append({
            "keyword": parts[0] if parts else "",
            "placement": parts[1] if len(parts) > 1 else "",
            # Evidence may itself contain a pipe; keep everything after the
            # second field rather than silently truncating the justification.
            "evidence": " | ".join(parts[2:]) if len(parts) > 2 else "",
        })
    return parsed


def keyword_coverage_summary(tailored: dict) -> dict:
    """Count the model's own keyword-coverage report, by placement.

    Returns {"total": n, "covered": n, "not_covered": n, "by_placement": {...}}.
    The UI shows this so the user can see at a glance how much of the gap the
    tailoring actually closed, rather than having to diff two keyword lists.
    """
    by_placement: dict[str, int] = {}
    for entry in coverage_entries(tailored):
        placement = (entry.get("placement") or "").strip().lower()
        by_placement[placement] = by_placement.get(placement, 0) + 1
    not_covered = by_placement.get("not_covered", 0)
    total = sum(by_placement.values())
    return {
        "total": total,
        "covered": total - not_covered,
        "not_covered": not_covered,
        "by_placement": by_placement,
    }


def _keyword_coverage_warnings(tailored: dict, keyword_match_result: dict | None) -> list[str]:
    """Advisory checks on the coverage report. Never fatal.

    The report is a forcing function, not a contract — a resume with a malformed
    or missing coverage array is still a perfectly good resume, and failing here
    would throw away a paid tailoring call over bookkeeping. What matters is that
    a silently-empty report gets noticed rather than read as "nothing was missing".
    """
    warnings: list[str] = []
    entries = coverage_entries(tailored)
    expected = []
    if keyword_match_result:
        expected = list(keyword_match_result.get("missing_keywords") or [])
        expected += list(keyword_match_result.get("missing_must_haves") or [])

    if not entries:
        if expected:
            warnings.append(
                f"The tailored resume reported no keyword coverage at all, but the gap "
                f"analysis listed {len(expected)} missing keyword(s) — check the resume "
                "against the JD by hand before sending."
            )
        return warnings

    for entry in entries:
        placement = (entry.get("placement") or "").strip().lower()
        keyword = (entry.get("keyword") or "?").strip()
        if placement not in _COVERAGE_PLACEMENTS:
            warnings.append(
                f"Keyword '{keyword}' reported an unrecognized placement "
                f"'{entry.get('placement')}' — verify where it actually landed."
            )
        elif placement != "not_covered" and not (entry.get("evidence") or "").strip():
            warnings.append(
                f"Keyword '{keyword}' is reported as covered in the {placement} but "
                "cites no master-resume evidence — verify it before sending."
            )

    # A keyword claimed as covered that appears nowhere in the rendered resume is
    # the failure this check exists for: it means the report and the document
    # disagree, and the report is what the user would otherwise trust.
    body = _searchable_text(tailored)
    for entry in entries:
        placement = (entry.get("placement") or "").strip().lower()
        keyword = (entry.get("keyword") or "").strip()
        if not keyword or placement in ("", "not_covered"):
            continue
        if _normalize_for_search(keyword) not in body:
            warnings.append(
                f"Keyword '{keyword}' is reported as covered in the {placement}, but "
                "the term does not appear in the resume text — it may have been "
                "paraphrased, or the report may be wrong."
            )
    return warnings


def _normalize_for_search(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def _searchable_text(tailored: dict) -> str:
    """Every piece of rendered resume text, normalized for substring matching."""
    parts: list[str] = [tailored.get("summary") or "", tailored.get("target_title") or ""]
    skills = tailored.get("skills") or {}
    parts += list(skills.get("languages") or []) + list(skills.get("tools") or [])
    for category in skills.get("dynamic_categories") or []:
        if isinstance(category, dict):
            parts.append(category.get("category") or "")
            parts += list(category.get("entries") or [])
    for entry in tailored.get("experience") or []:
        if isinstance(entry, dict):
            parts += [entry.get("title") or "", entry.get("company") or ""]
            parts += list(entry.get("bullets") or [])
    for project in tailored.get("projects") or []:
        if isinstance(project, dict):
            parts += [project.get("name") or "", project.get("description") or ""]
            parts += list(project.get("technologies") or []) + list(project.get("bullets") or [])
    for cert in tailored.get("certifications") or []:
        if isinstance(cert, dict):
            parts += [cert.get("name") or "", cert.get("issuer") or ""]
    return _normalize_for_search(" ".join(parts))


def _adjacent_skill_warnings(tailored: dict, master: dict) -> list[str]:
    """Report inferred adjacent skills, and flag any overage or missing evidence.

    Deliberately non-fatal. These are declared in the output and surfaced to the
    user before they send anything, so an over-cap result is something to review
    rather than a reason to destroy the resume. Fabricated employers and
    certifications stay fatal (see _validate_no_fabricated_credentials) because
    those are trivially verifiable, disqualifying if wrong, and easy to miss on
    a skim.

    The cap is higher for C2C: MAX_ADJACENT_SKILLS plus C2C_PAIRED_TOOL_MAX, the
    latter being the additive, weaker-evidence pool c2c.md's "COMMONLY-PAIRED
    TOOLS" section allows. master (not tailored) decides this, since C2C mode is
    a pipeline key stripped before the model ever sees it — see is_c2c.
    """
    added = tailored.get("adjacent_skills_added") or []
    warnings = []

    cap = MAX_ADJACENT_SKILLS + (C2C_PAIRED_TOOL_MAX if is_c2c(master) else 0)
    if len(added) > cap:
        warnings.append(
            f"{len(added)} adjacent skills were inferred, over the cap of "
            f"{cap} — review each one before sending."
        )
    for entry in added:
        if not (entry.get("skill") or "").strip():
            warnings.append(f"Adjacent skill entry has no skill name: {entry!r}")
        elif not (entry.get("basis") or "").strip():
            warnings.append(
                f"Adjacent skill '{entry['skill']}' was added with no stated "
                "basis in the master resume — verify it before sending."
            )
    return warnings


# Typographic characters a model may substitute into otherwise-preserved text.
# Folded before comparing names so that rewriting "Ltd — NSE" as "Ltd - NSE"
# doesn't read as a fabricated employer.
_NAME_FOLD = str.maketrans({"—": "-", "–": "-", "−": "-", "’": "'", "‘": "'", " ": " "})


# Literal escape sequences a model may echo back instead of the character they
# encode (e.g. the six characters \\u2014 in place of an em dash). _prompt_json
# stops us from ever showing it one, but the model can still produce them on its
# own, and the cost of missing it is a paid-for resume thrown away.
_ESCAPE_RE = re.compile(r"\\+u([0-9a-fA-F]{4})")


def _decode_literal_escapes(value: str) -> str:
    """Turn any literal \\uXXXX sequences in a string into the characters they name."""
    return _ESCAPE_RE.sub(lambda m: chr(int(m.group(1), 16)), value or "")


def _normalize_name(value: str) -> str:
    """Case/whitespace/dash-insensitive form used to compare names against the master."""
    decoded = _decode_literal_escapes(value or "")
    return re.sub(r"\s+", " ", decoded.translate(_NAME_FOLD)).strip().lower()


def _names(entries, key: str) -> set[str]:
    return {
        _normalize_name(e.get(key) or "")
        for e in (entries or [])
        if _normalize_name(e.get(key) or "")
    }


def _repair_literal_escapes(tailored: dict) -> list[str]:
    """Decode literal \\uXXXX sequences anywhere in the tailored resume, in place.

    _normalize_name folding is enough to stop a spurious fabrication error, but
    it only touches the strings being compared — the sequence would survive into
    every bullet and land in the PDF as visible junk. Repaired rather than
    raised on: the text is right, only its encoding is wrong.
    """
    repaired = 0

    def walk(node):
        nonlocal repaired
        if isinstance(node, dict):
            for k, v in node.items():
                if isinstance(v, str):
                    fixed = _decode_literal_escapes(v)
                    if fixed != v:
                        node[k] = fixed
                        repaired += 1
                else:
                    walk(v)
        elif isinstance(node, list):
            for i, v in enumerate(node):
                if isinstance(v, str):
                    fixed = _decode_literal_escapes(v)
                    if fixed != v:
                        node[i] = fixed
                        repaired += 1
                else:
                    walk(v)

    walk(tailored)
    if repaired:
        return [
            f"{repaired} field(s) came back with literal escape sequences "
            "(e.g. \\u2014 instead of an em dash) and were decoded."
        ]
    return []


def _validate_no_fabricated_credentials(master: dict, tailored: dict) -> None:
    """Reject any certification or employer in the output that isn't in the master.

    The adjacent-skills exception deliberately allows inferred *skills*; it
    never allows inferred credentials or employment history. Those are the
    highest-risk fabrications (trivially verifiable, disqualifying if false),
    so they get a programmatic guarantee rather than relying on the prompt.
    """
    for label, key, section in (
        ("certification", "name", "certifications"),
        ("employer", "company", "experience"),
    ):
        invented = _names(tailored.get(section), key) - _names(master.get(section), key)
        if invented:
            raise RuntimeError(
                f"Tailored resume contains {label}(s) not present in the master "
                f"resume: {', '.join(sorted(invented))}."
            )


def _bullet_budget_warnings(tailored: dict, bullet_ceiling: int) -> list[str]:
    """Cross-check the model's self-reported bullet_budget_check against reality.

    Advisory only. This used to raise on any mismatch, which meant a model
    writing "8" where it output 9 destroyed an otherwise-perfect resume - and
    counting is one of the things language models are least reliable at. The
    length constraint that actually matters is page count, and that is now
    enforced for real by pdf_renderer.fit_to_pages() measuring the rendered
    document. This check survives only as a signal that the model lost track of
    its own output.
    """
    experience = tailored.get("experience", [])
    projects = tailored.get("projects", [])

    actual = {
        "experience_entry_count": len(experience),
        "total_experience_bullets": sum(len(j.get("bullets", [])) for j in experience),
        "total_project_bullets": sum(len(p.get("bullets", [])) for p in projects),
    }
    actual["total_combined_bullets"] = (
        actual["total_experience_bullets"] + actual["total_project_bullets"]
    )

    # Nothing to cross-check against if the model didn't report counts at all -
    # that isn't a miscount, and reporting it as one is just noise.
    reported = tailored.get("bullet_budget_check") or {}
    mismatches = [
        f"{field}: reported {reported.get(field)}, actual {value}"
        for field, value in actual.items()
        if field in reported and reported[field] != value
    ]

    warnings = []
    if mismatches:
        warnings.append(
            "the main model miscounted its own output (" + "; ".join(mismatches) + ")"
        )
    if actual["total_combined_bullets"] > bullet_ceiling:
        warnings.append(
            f"{actual['total_combined_bullets']} combined bullets is over the "
            f"{bullet_ceiling} guideline — the page fitter will trim it down."
        )
    return warnings


_MONTHS = {
    m: i
    for i, m in enumerate(
        ["jan", "feb", "mar", "apr", "may", "jun",
         "jul", "aug", "sep", "oct", "nov", "dec"],
        start=1,
    )
}


def _date_key(value: str) -> tuple[int, int]:
    """Sortable (year, month) for resume date strings like "Dec 2025" or "Present".

    "Present" (and anything currently ongoing) sorts above every real date;
    unparseable or empty values sort to the bottom so they don't jump the queue.
    """
    text = (value or "").strip().lower()
    if not text:
        return (0, 0)
    if text in {"present", "current", "now", "ongoing"}:
        return (9999, 12)
    year = re.search(r"(19|20)\d{2}", text)
    if not year:
        return (0, 0)
    month = next((n for m, n in _MONTHS.items() if m in text), 1)
    return (int(year.group()), month)


def _month_index(key: tuple[int, int]) -> int:
    return key[0] * 12 + key[1]


def experience_months(master: dict) -> int:
    """Total months of career history in a master resume, overlaps counted once.

    Union rather than sum: a volunteer role running alongside a full-time job is
    not two jobs' worth of seniority, and summing would inflate a candidate onto
    a longer resume than their record supports.
    """
    today = datetime.date.today()
    spans: list[tuple[int, int]] = []

    for entry in master.get("experience") or []:
        if not isinstance(entry, dict):
            continue
        start = _date_key(entry.get("start_date"))
        if start == (0, 0):
            continue  # undated entry - can't place it on a timeline
        end = _date_key(entry.get("end_date"))
        if end == (9999, 12):  # "Present"
            end = (today.year, today.month)
        elif end == (0, 0):
            end = start
        first, last = sorted((_month_index(start), _month_index(end)))
        spans.append((first, last))

    if not spans:
        return 0

    spans.sort()
    total = 0
    current_start, current_end = spans[0]
    for start, end in spans[1:]:
        if start <= current_end + 1:  # overlapping or directly adjacent
            current_end = max(current_end, end)
        else:
            total += current_end - current_start + 1
            current_start, current_end = start, end
    return total + current_end - current_start + 1


# Career-length tiers deciding page target and how much content fills it.
#
# The old line was a single threshold at ten years: under it one page, over it
# two. Measured against 66 delivered resumes that was cutting far too hard - the
# master resume carries 38 real bullets and one page was shipping 7 of them, so
# 31 verified achievements were being discarded for space. ATS platforms scanned
# those outputs as recruiter-friendly but consistently short on hard and soft
# skills, and the post-tailor score reflected it.
#
# So the one-page tier now covers only genuinely early careers, and everyone
# else gets two pages. The two tiers above it differ in how much content is
# expected to fill those pages: a two-year candidate does not have 16-19
# distinct achievements and would pad, restating one project three ways.
# The bullet ranges in the two-page budgets below are not guesses. Rendering
# against a corpus of 439 real delivered bullets (median 22 words) showed two
# pages holding 27 combined bullets across 3 experience entries and 31 across
# 4-5. A budget of 13-16, which is where this started, left the second page
# roughly half empty - the exact failure the tail below warns against.
#
# The first correction, to 18-22, was still too low. The Aug 16 batch obeyed it
# exactly - 18, 19, 19, 21 bullets - and all four resumes came back with 6-10
# bullets of unused room on page two, measured by re-rendering each delivered
# resume with bullets appended until it spilled to a third page. The ranges
# below sit just under those measured ceilings so the page fills and the fitter
# still has somewhere to trim from if a particular resume runs long.
ONE_PAGE_MAX_YEARS = 1   # under this, a second page really would be padding
DEEP_TWO_PAGE_YEARS = 5  # at or above this, the full two-page budget applies

# The length-specific half of the tailoring prompt. These live in prompts/length/
# rather than as strings here for one concrete reason: prompt text kept in Python
# is invisible to a review of the prompts. A change to the bullet budget altered
# what the model was told while `git diff prompts/` showed nothing and
# tailor_prompt.md's mtime never moved, which is exactly the kind of silent edit
# a resume pipeline must not have. Everything the model reads now lives under
# prompts/, and the whole prompt is reviewable in one place.
#
# Only the length-varying 11% is split out. The other 89% - the truthfulness
# rule, the adjacent-skills cap, selection, employment-gap protection, the output
# schema - is shared by every page target and stays in one file, so a change to
# the fabrication rules cannot be applied at one length and missed at another.
LENGTH_PROMPTS_DIR = PROMPTS_DIR / "length"


def _length_prompt(name: str) -> str:
    """Load a length-budget fragment, trailing newline stripped.

    Read at call time rather than at import so editing a budget takes effect on
    the next run. The rest of the prompts are read once at import; these are the
    ones actually being tuned, and a Streamlit process can stay up for days.
    """
    return (LENGTH_PROMPTS_DIR / name).read_text().rstrip("\n")


# Page length the user picked, stored on the master resume dict rather than
# threaded through every call site. target_pages_for() is consulted from six
# places (app, batch_runner, recover_batch, effort_test, pdf_renderer's caller,
# the skill's check.py) and every one of them already holds the master dict, so
# hanging the choice off it reaches all six without a signature change — and it
# lands in the session's resume.json snapshot, which records what was actually
# asked for. Stripped before the resume reaches any model (see _for_model).
PAGE_PREFERENCE_KEY = "page_preference"

# Practices the pipeline treats as true of every candidate unless their master
# resume overrides the list. These are deliberately universal: they describe how
# essentially all professional software work is done, they are what JDs mean by
# "soft skills", and no master resume lists them because nobody writes them down.
#
# This is an assertion the CANDIDATE makes, not an inference the model draws —
# which is the entire reason it is a fixed list here rather than something the
# model is invited to guess at. Override per person by setting `common_practices`
# on their master resume (a list of strings, or an empty list to disable).
COMMON_PRACTICES = [
    "Collaborated with cross-functional teammates and non-engineering stakeholders",
    "Participated in code review, both giving and receiving feedback",
    "Worked in agile/scrum delivery with sprints, standups, and iterative releases",
    "Wrote and maintained technical documentation for the systems they built",
    "Debugged and troubleshot production issues, including incident response",
    "Onboarded, guided, or supported less experienced teammates",
    "Communicated technical work and tradeoffs to non-technical audiences",
]


def common_practices_for(master: dict) -> list[str]:
    """The baseline-practice list for this candidate.

    An explicit `common_practices: []` on the master resume disables the feature
    for someone who wants nothing asserted on their behalf, which is why this
    checks for the key's presence rather than for a truthy value.
    """
    if "common_practices" not in master:
        return list(COMMON_PRACTICES)
    declared = master.get("common_practices")
    if not isinstance(declared, list):
        return list(COMMON_PRACTICES)
    return [str(p).strip() for p in declared if str(p).strip()]


def _common_practices_block(master: dict) -> str:
    practices = common_practices_for(master)
    if not practices:
        # The prompt section still renders, but says plainly that there is
        # nothing to draw on — better than leaving a dangling header that reads
        # like content failed to load.
        return ("(None declared for this candidate — do not assert any professional "
                "practice that the master resume does not itself describe.)")
    return "\n".join(f"- {p}" for p in practices)


def _months_for(years: int) -> int:
    """Tier threshold in months, as a strict "more than N years".

    experience_months() counts inclusively - Jan 2000 to Dec 2000 is 12, a full
    year - so a bare `>= 12` would trip on someone with exactly one year of work.
    The +1 makes each tier mean "past this many years", not "reaching it".
    """
    return years * 12 + 1


def with_page_preference(master: dict, pages: int | None) -> dict:
    """A copy of the master resume carrying an explicit page choice.

    Returns a copy rather than mutating: the caller's dict is often the one held
    in Streamlit session state and written to the session's resume.json, and a
    setting toggled mid-session must not retroactively rewrite either.
    """
    updated = dict(master)
    if pages in (1, 2):
        updated[PAGE_PREFERENCE_KEY] = int(pages)
    else:
        updated.pop(PAGE_PREFERENCE_KEY, None)
    return updated


# --- C2C (Corp-to-Corp / consulting / staffing) mode ---------------------
#
# Deliberately kept entirely separate from the 1-2 page tiers above rather
# than folded into them as a new branch of the same logic: a C2C submission
# runs longer (up to C2C_MAX_PAGES) and lists the FULL engagement history
# with a technology-stack line per entry — a different document philosophy
# from the tiers above ("select the strongest few"), not just a bigger
# number on the same budget. Every function below guards on is_c2c() FIRST
# and returns before touching the existing logic, so a resume that never
# opts into C2C executes the exact same code path as before this existed.
# See prompts/length_c2c/c2c.md — its own file, its own directory, on
# purpose, so tuning one flow can never silently affect the other.
C2C_MODE_KEY = "c2c_mode"
C2C_PAGES_KEY = "c2c_pages"
C2C_GATE_OPTIONAL_KEY = "c2c_gate_optional"
C2C_MAX_PAGES = 4
C2C_DEFAULT_PAGES = 3
C2C_LENGTH_PROMPTS_DIR = PROMPTS_DIR / "length_c2c"

# Roughly the two-page-deep tier's bullet density (28-31 bullets / 2 pages =
# ~14-15/page), extended to a C2C-length resume. C2C entries additionally
# carry a technology line the direct-hire tiers don't, so this runs a touch
# more generous per page rather than a flat carry-over of that number.
C2C_BULLETS_PER_PAGE = 15


def with_c2c_preference(
    master: dict, c2c: bool, pages: int | None, gate_optional: bool = False
) -> dict:
    """A copy of the master resume carrying C2C mode on/off, a page count, and
    whether the pre-tailoring fit score gates spending for this run.

    Mirrors with_page_preference's copy-not-mutate contract for the same
    reason (session_state / resume.json snapshot safety). pages is clamped
    into [1, C2C_MAX_PAGES], defaulting to C2C_DEFAULT_PAGES when c2c=True
    and pages is missing or out of range, rather than silently accepting an
    unbounded value.

    gate_optional, when True, does NOT skip the pre-tailoring fast-model call — its
    missing_keywords still feed the rewrite exactly as always (see
    run_settings.py's module docstring for why that call itself stays
    mandatory). What it skips is the FLOOR REJECTION: every job gets tailored
    regardless of fit score, and the fit score is left out of the batch
    report. C2C-only; non-C2C runs have no way to set this.
    """
    updated = dict(master)
    if c2c:
        updated[C2C_MODE_KEY] = True
        try:
            pages_int = int(pages)
        except (TypeError, ValueError):
            pages_int = C2C_DEFAULT_PAGES
        updated[C2C_PAGES_KEY] = min(max(pages_int, 1), C2C_MAX_PAGES)
        if gate_optional:
            updated[C2C_GATE_OPTIONAL_KEY] = True
        else:
            updated.pop(C2C_GATE_OPTIONAL_KEY, None)
    else:
        updated.pop(C2C_MODE_KEY, None)
        updated.pop(C2C_PAGES_KEY, None)
        updated.pop(C2C_GATE_OPTIONAL_KEY, None)
    return updated


def is_c2c(master: dict) -> bool:
    return bool(master.get(C2C_MODE_KEY))


def c2c_gate_optional(master: dict) -> bool:
    """Whether this C2C run's pre-tailoring score should gate spending.

    False (the default) for non-C2C resumes and for C2C resumes that never
    opted in — meaning every caller can check this unconditionally without
    first checking is_c2c.
    """
    return is_c2c(master) and bool(master.get(C2C_GATE_OPTIONAL_KEY))


def _c2c_length_prompt(name: str) -> str:
    """Load a C2C length-budget fragment — see _length_prompt's docstring
    for why these are files under prompts/ rather than strings in code.
    """
    return (C2C_LENGTH_PROMPTS_DIR / name).read_text().rstrip("\n")


def _c2c_length_budget(master: dict) -> str:
    pages = target_pages_for(master)
    total_bullets = pages * C2C_BULLETS_PER_PAGE
    return _c2c_length_prompt("c2c.md").format(
        pages=pages, bullets_per_page=C2C_BULLETS_PER_PAGE, total_bullets=total_bullets,
    )


# Keys the pipeline hangs off a master resume that are not resume content. They
# must never reach a model: page_preference would read as an instruction hidden
# in the data, and common_practices is already rendered into its own prompt
# section, so leaving it in the JSON too would state it twice with different
# framing and invite the model to treat it as master-resume achievements.
# c2c_mode/c2c_pages are the same idea for C2C mode.
_PIPELINE_KEYS = (
    PAGE_PREFERENCE_KEY, "common_practices", C2C_MODE_KEY, C2C_PAGES_KEY, C2C_GATE_OPTIONAL_KEY,
)


def _for_model(master: dict) -> dict:
    return {k: v for k, v in master.items() if k not in _PIPELINE_KEYS}


def auto_pages_for(master: dict) -> int:
    """The page count this candidate's career length implies, ignoring any choice."""
    return 1 if experience_months(master) < _months_for(ONE_PAGE_MAX_YEARS) else 2


def target_pages_for(master: dict) -> int:
    """How many pages this resume should be — the user's choice, else automatic.

    An explicit choice always wins, including the case where it is shorter than
    the career length suggests. A candidate who wants one page has a reason for
    it (a referral, a form that only accepts one page, a market that expects
    one), and overriding them produces a document they will not send.

    C2C mode (see is_c2c) is checked first and returns its own page count
    unconditionally — it is a distinct submission format, not a value on this
    same scale, so it does not participate in the auto/chosen logic below.
    """
    if is_c2c(master):
        return int(master.get(C2C_PAGES_KEY) or C2C_DEFAULT_PAGES)
    chosen = master.get(PAGE_PREFERENCE_KEY)
    if chosen in (1, 2, "1", "2"):
        return int(chosen)
    return auto_pages_for(master)


def _length_budget(master: dict) -> str:
    if is_c2c(master):
        return _c2c_length_budget(master)
    months = experience_months(master)
    # Report whole years the way a candidate would say them, never "1 years".
    years = max(1, months // 12)
    if target_pages_for(master) == 1:
        # Two different one-page budgets. The automatic tier tells an early-career
        # candidate a second page would be padding, which is true for them and
        # false for anyone who chose one page over a longer record - telling a
        # six-year candidate their history "fits on one page" invites the model
        # to keep everything and overflow, and the fitter then cuts by position
        # rather than by relevance. The chosen tier says the opposite: you are
        # over budget by construction, so cut hard and deliberately.
        if auto_pages_for(master) == 1:
            return _length_prompt("one_page_auto.md")
        return _length_prompt("one_page_chosen.md").format(years=years)
    tail = "\n\n" + _length_prompt("two_page_tail.md")
    if months >= _months_for(DEEP_TWO_PAGE_YEARS):
        return _length_prompt("two_page_deep.md").format(years=years) + tail
    span = "a year" if years < 2 else f"{years} years"
    return _length_prompt("two_page_mid.md").format(years=span) + tail


def bullet_ceiling_for(master: dict) -> int:
    """Advisory bullet ceiling for the miscount warning, matched to the tier.

    A flat per-page number can't tell the two two-page tiers apart. These sit a
    little above each tier's stated range so the warning fires on a real overrun
    rather than on the model landing one bullet past its target.

    C2C mode gets its own scaling (see _c2c_length_budget) rather than reusing
    either two-page tier's fixed number, since it targets up to C2C_MAX_PAGES.
    """
    if is_c2c(master):
        pages = target_pages_for(master)
        # A little above C2C_BULLETS_PER_PAGE * pages for the same reason the
        # two-page tiers sit above their own stated range — headroom before
        # the miscount warning fires on a near-target resume.
        return pages * C2C_BULLETS_PER_PAGE + 4
    months = experience_months(master)
    if target_pages_for(master) == 1:
        return BULLET_CEILING_PER_PAGE
    return 34 if months >= _months_for(DEEP_TWO_PAGE_YEARS) else 30


# A break shorter than this between two jobs is normal (notice periods, moving,
# a term break) and nobody asks about it. Longer than this and a recruiter reads
# it as a gap that needs explaining.
GAP_MONTHS_THRESHOLD = 5

# Only warn when restoring the dropped role would shrink the gap by at least
# this much. Below it the role wasn't really covering the gap, and the gap is
# the candidate's actual history rather than something tailoring invented.
GAP_MATERIAL_MONTHS = 6


def _timeline_gap_warnings(master: dict, tailored: dict) -> list[str]:
    """Flag roles whose omission manufactures an employment gap.

    Cutting the least relevant job is normal and correct when it sits at either
    END of the timeline. Cutting one from the MIDDLE is different: the reader is
    left staring at a hole in continuous employment that the candidate never
    actually had. A real run kept Dec 2025-Present and Jul 2021-Aug 2023 while
    dropping the Jul 2024-Apr 2025 role between them, inventing a two-year gap
    out of unbroken work.

    The tailoring prompt forbids this, but a prompt is not a guarantee, so the
    result is checked here. It warns rather than restores: putting a role back
    would mean inventing bullets for it and blowing the page budget, and only the
    candidate can judge whether the gap or the omission matters more.
    """
    kept = [
        (_date_key(j.get("start_date")), _date_key(j.get("end_date")), j)
        for j in tailored.get("experience") or []
        if _date_key(j.get("start_date")) != (0, 0)
    ]
    if len(kept) < 2:
        return []

    kept_names = {
        (_normalize_name(j.get("company")), _normalize_name(j.get("title")))
        for _, _, j in kept
    }
    dropped = [
        j for j in master.get("experience") or []
        if isinstance(j, dict)
        and (_normalize_name(j.get("company")), _normalize_name(j.get("title"))) not in kept_names
        and _date_key(j.get("start_date")) != (0, 0)
    ]
    if not dropped:
        return []

    kept.sort(key=lambda item: _month_index(item[0]))
    warnings = []
    for (_, earlier_end, earlier), (later_start, _, later) in zip(kept, kept[1:]):
        gap_start, gap_end = _month_index(earlier_end), _month_index(later_start)
        gap = gap_end - gap_start
        if gap <= GAP_MONTHS_THRESHOLD:
            continue

        # Score each dropped role by how much of this hole it would actually
        # close. Two things this rules out, both of which made the first version
        # of this check unusable noise:
        #   - Reporting the same gap once per candidate role. Only the best
        #     filler is worth naming.
        #   - Flagging a gap the candidate genuinely has. A short volunteer stint
        #     overlapping a real break between jobs barely moves the number, and
        #     warning about it on every single run trains the user to ignore
        #     warnings entirely.
        best, best_remaining = None, gap
        for role in dropped:
            start = _month_index(_date_key(role.get("start_date")))
            end = _month_index(_date_key(role.get("end_date")))
            if end <= gap_start or start >= gap_end:
                continue  # doesn't overlap this hole at all
            # Largest hole still left once this role is slotted back in.
            remaining = max(max(start, gap_start) - gap_start, gap_end - min(end, gap_end))
            if remaining < best_remaining:
                best, best_remaining = role, remaining

        if best is None or (gap - best_remaining) < GAP_MATERIAL_MONTHS:
            continue

        warnings.append(
            f"Dropping '{best.get('title')} @ {best.get('company')}' "
            f"({best.get('start_date')} - {best.get('end_date')}) opens a "
            f"{gap}-month gap between '{earlier.get('title')}' and "
            f"'{later.get('title')}' — keeping it would cut that to "
            f"{best_remaining} months. Consider adding it back with one bullet."
        )
    return warnings


def _sort_experience_reverse_chronological(tailored: dict) -> list[str]:
    """Reorder experience newest-first.

    The tailoring prompt asks the main model to RANK entries by relevance in order to
    decide what to keep. That is a selection instruction, but it sits right next
    to the output schema and can just as easily be read as an ordering one -
    which would produce a resume with a 2021 job above a 2025 one. Reverse
    chronological is what every ATS date-parser and every recruiter expects, so
    the order is imposed here rather than left to interpretation.
    """
    experience = tailored.get("experience")
    if not isinstance(experience, list) or len(experience) < 2:
        return []

    original = list(experience)
    experience.sort(
        key=lambda j: (_date_key(j.get("end_date")), _date_key(j.get("start_date"))),
        reverse=True,
    )
    if experience != original:
        return ["Experience entries were reordered to reverse-chronological."]
    return []


def tailor_resume(
    resume_json: dict,
    job_description: str,
    keyword_match_result: dict,
    api_client: anthropic.Anthropic | None = None,
    effort: str | None = None,
) -> tuple[dict, list[str]]:
    """Call the main model to rewrite the resume for this job, using the keyword gap analysis.

    api_client overrides which LLM client (and therefore which API key)
    the call bills to — pass build_client(session_api_key) for a per-session key.

    Returns (tailored_resume, warnings) — the resume in the same shape as
    resume.json, plus any advisory notes from validate_tailored (which also
    repairs what it can, in place). Raises RuntimeError only if a certification
    or employer appears that isn't in the master resume.
    """
    api_client = api_client or client
    # Streamed, not because the tokens are consumed incrementally — they aren't,
    # get_final_message() blocks until the whole resume is back — but because the
    # SDK refuses a non-streaming request whose max_tokens implies over 10 minutes
    # of generation (3600 * max_tokens / 128000; the cliff sits at 21,333 tokens).
    # tailor_params asks for 24,000, so messages.create raises ValueError before
    # sending anything. The guard is real: a plain HTTP request held open that
    # long gets dropped by intermediaries and the output is billed but lost.
    # batch_runner is unaffected — batches.create has no such check — which is
    # exactly why this only ever surfaces on the interactive single-JD path.
    with activity_lock.mark("tailor_resume"):
        with api_client.messages.stream(
            **tailor_params(
                resume_json, job_description, keyword_match_result, effort=effort
            )
        ) as stream:
            response = stream.get_final_message()
    tailored = _response_json(response)
    warnings = validate_tailored(tailored, resume_json, keyword_match_result)
    return tailored, warnings


def validate_tailored(
    tailored: dict, master: dict, keyword_match_result: dict | None = None
) -> list[str]:
    """Check and repair a tailored resume in place; return advisory warnings.

    Shared by the interactive and batch paths so neither can silently skip a
    check. The split is deliberate:

      - RAISES only for fabricated employers or certifications. Those are
        verifiable, disqualifying if wrong, and easy to miss when skimming, so
        they must never reach a PDF.
      - REPAIRS anything fixable (vague skill categories, non-chronological
        experience) and returns a warning describing what changed.
      - WARNS about everything else (bullet miscounts, adjacent-skill overage).
        These leave a usable resume that the user reviews before sending, so
        they are not worth destroying a paid tailoring call over.
    """
    # Before the fabrication check, not after: it compares strings, and an
    # undecoded escape sequence makes a copied name look invented.
    escape_warnings = _repair_literal_escapes(tailored)
    _validate_no_fabricated_credentials(master, tailored)

    warnings: list[str] = escape_warnings
    warnings += _repair_skill_categories(tailored)
    warnings += _sort_experience_reverse_chronological(tailored)
    warnings += _timeline_gap_warnings(master, tailored)
    warnings += _adjacent_skill_warnings(tailored, master)
    warnings += _keyword_coverage_warnings(tailored, keyword_match_result)
    warnings += _bullet_budget_warnings(tailored, bullet_ceiling_for(master))
    return warnings


# Bookkeeping fields the main model emits for validation — not resume content, so they
# are stripped before the tailored resume is re-scored.
_NON_RESUME_FIELDS = ("bullet_budget_check", "adjacent_skills_added", "keyword_coverage")


def score_tailored_resume(
    tailored: dict,
    job_description: str,
    api_client: anthropic.Anthropic | None = None,
) -> dict:
    """Re-score a tailored resume against the same job description.

    Same fast-model prompt as the pre-tailoring pass, so the before/after numbers are
    directly comparable. Caching is off: every tailored resume is unique, so a
    cache write here would cost extra and never be read.
    """
    return match_keywords(
        scoreable_resume(tailored), job_description, api_client, cache=False
    )


def scoreable_resume(tailored: dict) -> dict:
    return {k: v for k, v in tailored.items() if k not in _NON_RESUME_FIELDS}


def tailor_params(
    resume_json: dict,
    job_description: str,
    keyword_match_result: dict,
    ttl: str | None = None,
    cache: bool = True,
    effort: str | None = None,
) -> dict:
    """Build the full messages.create kwargs for a main-model tailoring call.

    Shared by the interactive path (tailor_resume) and batch_runner. ttl (e.g.
    "1h") extends the prompt-cache TTL beyond the 5-minute default — see
    keyword_match_params for why batch_runner passes it. cache=False skips
    caching entirely, for runs too small for the write premium to pay back.
    """
    # The length budget scales with the candidate's career length, so it lives in
    # the cacheable static prefix alongside the master resume — constant for a
    # given person, varying only between people.
    static = (
        MAIN_STATIC_TEMPLATE
        .replace("{{LENGTH_BUDGET}}", _length_budget(resume_json))
        .replace("{{COMMON_PRACTICES}}", _common_practices_block(resume_json))
        .replace("{{RESUME_JSON}}", _prompt_json(_for_model(resume_json)))
    )
    dynamic = (
        MAIN_DYNAMIC_TEMPLATE
        .replace("{{JOB_DESCRIPTION}}", job_description)
        .replace("{{KEYWORD_MATCH_RESULT}}", _prompt_json(keyword_match_result))
    )
    return {
        "model": MAIN_MODEL,
        # Headroom, not a budget: you are billed for tokens generated, never for
        # the ceiling, so raising this costs nothing. It has to clear the worst
        # case because adaptive thinking scales with how far the JD sits from the
        # master resume - a well-aligned job spends ~8k output tokens, a distant
        # one nearly twice that (measured 2026-08-10: Axiox 7,898 vs NYT Games
        # 15,565, which came within 435 tokens of the old 16,000 cap). Hitting
        # the cap is not a soft degradation: _response_json raises, so the
        # full output cost is paid and the resume is lost.
        "max_tokens": 24000,
        "messages": [{"role": "user", "content": _cached_content(static, dynamic, ttl, cache)}],
        "output_config": _output_config(effort),
    }


def _output_config(effort: str | None) -> dict:
    """Response format, plus a thinking-effort hint when one is configured.

    The effort field is omitted entirely rather than sent as "high" when unset.
    Sending it explicitly would be equivalent - "high" is the API default - but
    an absent field keeps the cached prompt prefix byte-identical to every run
    before this existed, so turning the experiment on and off doesn't churn the
    cache. The main model rejects the older budget_tokens form outright; effort is the
    only supported way to cap thinking on this model.
    """
    active = config.TAILOR_EFFORT if effort is None else effort
    config_block: dict = {"format": {"type": "json_schema", "schema": RESUME_SCHEMA}}
    if active:
        config_block["effort"] = active
    return config_block
