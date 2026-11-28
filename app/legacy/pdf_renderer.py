"""Renders a tailored resume (dict, same shape as resume.json) to an ATS-safe PDF.

Uses WeasyPrint to render templates/resume_template.html to PDF. Single-column,
no tables, no headers/footers - safe for ATS parsers like Workday/Taleo.

Two guarantees are enforced here rather than in the prompt, because a model
following an instruction is not a guarantee:

  1. ASCII output. ascii_fold() rewrites smart quotes, en/em dashes, ellipses and
     non-breaking spaces to plain ASCII before rendering. This lets the tailoring
     prompt say "preserve company names exactly" without also asking the model to
     ASCII-fold them - the two instructions used to contradict each other, and a
     model that normalized an em-dash in an employer name tripped the
     anti-fabrication validator and killed the whole job.
  2. Page count. fit_to_pages() renders, counts real pages, and trims the
     lowest-priority bullets until the resume actually fits, instead of trusting
     a bullet-count proxy. Every output before this existed came out at two pages.
"""

import copy
import re
from pathlib import Path

import weasyprint
from jinja2 import Environment, FileSystemLoader
from markupsafe import Markup, escape

from config import OUTPUT_DIR, BASE_DIR

TEMPLATE_DIR = BASE_DIR / "templates"
TEMPLATE_PATH = TEMPLATE_DIR / "resume_template.html"
# Separate file, not a conditional block in the same template: the C2C layout
# (title/dates on one line, company+location on its own line below, bold
# keywords) deliberately breaks the ATS-safe inline-reading-order rule this
# base template is built around (see the .entry-head comment below) — the
# same "keep it totally separate" reasoning as prompts/length_c2c/c2c.md.
# Editing one can never silently change the other.
TEMPLATE_PATH_C2C = TEMPLATE_DIR / "resume_template_c2c.html"

# autoescape=True: every {{ }} in resume_template.html is text content or an
# href, never markup, so escaping is free correctness. The resume dict is model
# output, and a job description that contains "<" or "&" can survive into a
# bullet; unescaped, WeasyPrint would parse it as a tag and silently swallow the
# rest of the line. Nothing in the template renders data as HTML, so there is no
# |safe to add back.
_env = Environment(loader=FileSystemLoader(TEMPLATE_DIR), autoescape=True)


def short_url(value: str) -> str:
    """Trim a profile URL to its recognisable short form for the contact line.

    "https://www.linkedin.com/in/jane-doe/" -> "linkedin.com/in/jane-doe"

    Kept as a readable domain+path rather than a bare label like "LinkedIn":
    the contact line is plain text in the PDF, so a human copying it needs the
    domain, and a recruiter scanning it recognises the shape instantly.
    """
    trimmed = re.sub(r"^https?://", "", (value or "").strip(), flags=re.I)
    trimmed = re.sub(r"^www\.", "", trimmed, flags=re.I)
    return trimmed.rstrip("/")


def link_href(value: str) -> str:
    """Absolute href for a contact URL, adding https:// when the stored value
    omits it. A bare "github.com/x" in an href would otherwise be treated as a
    relative path and the link would be dead in the PDF."""
    trimmed = (value or "").strip()
    if not trimmed or re.match(r"^[a-z][a-z0-9+.-]*:", trimmed, flags=re.I):
        return trimmed
    return "https://" + trimmed


def tel_href(value: str) -> str:
    """tel: href from a formatted phone number ("555-010-0199" -> "tel:5550100199")."""
    digits = re.sub(r"[^\d+]", "", value or "")
    return f"tel:{digits}" if digits else ""


def bold_keywords(text: str, terms: list[str]) -> Markup:
    """C2C-only bullet filter: wraps each JD keyword actually present in the
    text in <strong>. Longest terms matched first, so "REST API" doesn't get
    partially wrapped by a shorter "API" match sitting inside it.

    Escapes the text itself here rather than relying on autoescape, then
    returns Markup so Jinja renders the <strong> tags it just added instead
    of re-escaping them — the same "escape untrusted data, then deliberately
    inject known-safe markup" pattern autoescape exists to make hard to get
    wrong by accident. terms come from this candidate's own keyword_coverage,
    so nothing here is attacker-controlled JD text.
    """
    escaped = str(escape(text or ""))
    for term in sorted({t for t in terms if t}, key=len, reverse=True):
        pattern = re.compile(re.escape(str(escape(term))), re.IGNORECASE)
        escaped = pattern.sub(lambda m: f"<strong>{m.group(0)}</strong>", escaped)
    return Markup(escaped)


def _bullet_keyword_terms(resume_data: dict) -> list[str]:
    """Keywords worth bolding: the ones keyword_coverage says actually landed
    in a bullet (placement == "bullet"), parsed from its "keyword | placement
    | evidence" wire format (see claude_service.py's RESUME_SCHEMA comment
    for why that's a flat string rather than a nested object). Anything with
    a different placement (summary, skills, adjacent_skill, not_covered)
    isn't in bullet text at all, so bolding it here would find nothing.
    """
    terms = []
    for entry in resume_data.get("keyword_coverage") or []:
        parts = [p.strip() for p in str(entry).split("|")]
        if len(parts) >= 2 and parts[1] == "bullet" and parts[0]:
            terms.append(parts[0])
    return terms


_env.filters["bold_keywords"] = bold_keywords
_env.filters["short_url"] = short_url
_env.filters["link_href"] = link_href
_env.filters["tel_href"] = tel_href

# Fallback page target, used only when a caller doesn't pass one. The real target
# is per-candidate and comes from claude_service.target_pages_for(master), which
# derives it from career length (1 page under 10 years, 2 at or above). Both the
# app and batch_runner pass it explicitly; this default just keeps the renderer
# usable standalone.
TARGET_PAGES = 1

# Never trim an experience entry below this many bullets - an entry with a single
# bullet reads worse than not including the entry at all.
MIN_BULLETS_PER_ENTRY = 2

# Safety valve on the trim loop so a pathological input can't spin forever.
_MAX_TRIM_ROUNDS = 40

# Characters that survive a JSON round-trip but degrade in ATS text extraction.
_ASCII_REPLACEMENTS = {
    "—": "-",   # em dash
    "–": "-",   # en dash
    "−": "-",   # minus sign
    "‘": "'",   # left single quote
    "’": "'",   # right single quote / apostrophe
    "“": '"',   # left double quote
    "”": '"',   # right double quote
    "…": "...",  # ellipsis
    " ": " ",   # non-breaking space
    "•": "-",   # bullet
    "­": "",    # soft hyphen
}

_ASCII_PATTERN = re.compile("|".join(map(re.escape, _ASCII_REPLACEMENTS)))


def ascii_fold(value):
    """Recursively replace typographic characters with ASCII equivalents.

    Applied to the whole resume dict immediately before rendering, so the PDF
    text layer is plain ASCII no matter what the model emitted. Anything not in
    the replacement table is left alone (accented names, for instance, are real
    content and must not be mangled).
    """
    if isinstance(value, str):
        return _ASCII_PATTERN.sub(lambda m: _ASCII_REPLACEMENTS[m.group()], value)
    if isinstance(value, dict):
        return {k: ascii_fold(v) for k, v in value.items()}
    if isinstance(value, list):
        return [ascii_fold(v) for v in value]
    return value


def _render_document(resume_data: dict, c2c: bool = False):
    """Render to a WeasyPrint Document (not yet written to disk) so the caller
    can inspect page count before committing to a file.

    c2c picks the template file, not a flag inside one template — see
    TEMPLATE_PATH_C2C. When True, also computes bold_terms from this resume's
    own keyword_coverage and passes it as an extra template variable; the
    base template never references bold_terms, so it's simply unused there.
    """
    folded = ascii_fold(resume_data)
    template = _env.get_template((TEMPLATE_PATH_C2C if c2c else TEMPLATE_PATH).name)
    extra = {"bold_terms": _bullet_keyword_terms(folded)} if c2c else {}
    html = template.render(**folded, **extra)
    return weasyprint.HTML(string=html, base_url=str(TEMPLATE_DIR)).render()


def page_count(resume_data: dict, c2c: bool = False) -> int:
    """How many pages this resume renders to right now."""
    return len(_render_document(resume_data, c2c).pages)


def _trim_projects(resume_data: dict) -> str | None:
    """Drop the last project bullet, then the project itself once it's empty.

    Projects are supplementary, and the tailoring prompt orders bullets by
    descending relevance, so the tail of a list is always its least useful item.
    """
    projects = resume_data.get("projects") or []
    if not projects:
        return None
    last = projects[-1]
    bullets = last.get("bullets") or []
    if bullets:
        dropped = bullets.pop()
        return f"project bullet from '{last.get('name', 'project')}': {dropped[:60]}..."
    projects.pop()
    return f"project '{last.get('name', 'project')}' (no bullets left)"


def _trim_experience_bullets(resume_data: dict, floor: int) -> str | None:
    """Drop one bullet from the LEAST JD-relevant experience entry.

    Uses the `relevance_rank` the tailoring step assigns (1 = most relevant).
    This matters: entries render reverse-chronologically, so without the rank the
    fitter has no idea which job earns its space - it would cut hardest into
    whichever role has the most bullets, which is precisely the one the model
    judged most relevant. Falls back to "most bullets" when no ranks are present.
    """
    experience = resume_data.get("experience") or []
    trimmable = [
        idx for idx, job in enumerate(experience)
        if len(job.get("bullets") or []) > floor
    ]
    if not trimmable:
        return None

    def _cut_priority(idx: int) -> tuple[int, int, int]:
        job = experience[idx]
        rank = job.get("relevance_rank")
        rank = len(experience) + 1 if not isinstance(rank, int) else rank
        return (rank, len(job.get("bullets") or []), idx)

    job = experience[max(trimmable, key=_cut_priority)]
    dropped = job["bullets"].pop()
    return f"bullet from '{job.get('title', '?')} @ {job.get('company', '?')}': {dropped[:60]}..."


def _trim_skills(resume_data: dict) -> str | None:
    """Shorten the skills block from the tail of the last dynamic category.

    Skill lines are dense and wrap to two or three rendered lines each, so this
    is often the cheapest page space available - and the tailoring prompt orders
    both categories and their entries most-relevant-first, so the tail is the
    least valuable keyword on the page. Languages and Tools are left alone: they
    are the two lines a recruiter scans first.
    """
    skills = resume_data.get("skills")
    if not isinstance(skills, dict):
        return None
    categories = skills.get("dynamic_categories") or []
    if not categories:
        return None

    last = categories[-1]
    entries = last.get("entries") or []
    if len(entries) > 1:
        dropped = entries.pop()
        return f"skill '{dropped}' from '{last.get('category', '?')}'"
    categories.pop()
    name = last.get("category", "?")
    return f"skill category '{name}'" + (f" (last entry: {entries[0]})" if entries else "")


def _trim_certifications(resume_data: dict) -> str | None:
    """Drop the least relevant certification (the tailoring prompt orders them
    most-relevant-first). Cheap: one line each, plus the section heading once the
    list empties."""
    certs = resume_data.get("certifications") or []
    if not certs:
        return None
    dropped = certs.pop()
    return f"certification '{dropped.get('name', '?')}'"


def _trim_one(resume_data: dict) -> str | None:
    """Remove the single lowest-value item, in place. None when nothing is left.

    The order below is the whole design. An earlier version could only delete
    experience and project bullets, which meant a resume whose overflow came from
    a long summary, six skill lines and a certifications block simply could not be
    fitted: bullets hit their floor, every strategy returned None, and the tool
    gave up at two pages with an inch of content on the second. Real output looked
    exactly like that - 5 bullets total, page 2 holding nothing but Education and
    Certifications. Bullets were never what was overflowing.

    Cheapest-to-lose first:
      1. Project bullets, then whole projects.
      2. Experience bullets, down to MIN_BULLETS_PER_ENTRY.
      3. Certifications, from the tail.
      4. Skills, from the tail of the least relevant category.
      5. Experience bullets again, now down to a single bullet per entry - a last
         resort, since a one-bullet job reads thin, but far better than spilling
         onto a second page that is 90% white space.

    Certifications come before skills deliberately. Each certification is one
    rendered line carrying almost no keyword weight, while a skills line is three
    or four keywords per line and is exactly what ATS keyword matching reads. An
    earlier ordering drained skills first and cut "REST APIs" and "ETL/ELT
    Pipelines" - terms the scorer had just counted as matched - while leaving an
    academy-level certification in place.
    """
    for strategy in (
        _trim_projects,
        lambda d: _trim_experience_bullets(d, MIN_BULLETS_PER_ENTRY),
        _trim_certifications,
        _trim_skills,
        lambda d: _trim_experience_bullets(d, 1),
    ):
        cut = strategy(resume_data)
        if cut is not None:
            return cut
    return None


def fit_to_pages(
    resume_data: dict, target_pages: int = TARGET_PAGES, c2c: bool = False
) -> tuple[dict, int, list[str]]:
    """Trim the resume until it renders to at most target_pages.

    Returns (fitted_resume, final_page_count, trimmed) where trimmed lists what
    was cut, in order. The input dict is not modified.

    If the resume still overflows once every entry is at MIN_BULLETS_PER_ENTRY,
    it gives up and returns the best it managed - the caller decides what to do
    with an over-length resume rather than losing the work entirely.

    c2c must match whatever the caller will actually render with afterward —
    measuring against one template while rendering with the other would trim
    to the wrong page count, since the two layouts are not the same height.
    """
    fitted = copy.deepcopy(resume_data)
    trimmed: list[str] = []

    pages = page_count(fitted, c2c)
    for _ in range(_MAX_TRIM_ROUNDS):
        if pages <= target_pages:
            break
        cut = _trim_one(fitted)
        if cut is None:
            break
        trimmed.append(cut)
        pages = page_count(fitted, c2c)

    return fitted, pages, trimmed


def render_resume_to_pdf(resume_data: dict, output_path: Path, c2c: bool = False) -> Path:
    """Render `resume_data` (matching resume.json's schema) to a PDF at `output_path`.

    Renders exactly what it is given - call fit_to_pages() first if the page
    count matters.
    """
    _render_document(resume_data, c2c).write_pdf(output_path)
    return output_path


def render_fitted_resume(
    resume_data: dict, output_path: Path, target_pages: int = TARGET_PAGES, c2c: bool = False
) -> tuple[dict, Path, int, list[str]]:
    """Fit to target_pages, then write the PDF.

    Returns (fitted_resume, path, page_count, trimmed). The fitted resume is
    returned so callers can score and archive the content that actually went
    into the PDF, rather than the pre-trim version.

    c2c switches to the C2C-only layout (title/dates row, company+location
    below, bolded JD keywords — see TEMPLATE_PATH_C2C) — pass
    claude_service.is_c2c(resume_json) from the master resume that produced
    this tailored one, not anything read off resume_data itself: c2c_mode
    lives on the master resume as a pipeline key and is stripped before the
    model ever sees it, so it never appears in resume_data (the model's own
    output) at all.
    """
    fitted, pages, trimmed = fit_to_pages(resume_data, target_pages, c2c)
    render_resume_to_pdf(fitted, output_path, c2c)
    return fitted, output_path, pages, trimmed


def _normalized_pdf_text(pdf_path: Path) -> str:
    """Extracted PDF text, whitespace-collapsed and lowercased.

    Collapsing whitespace matters: a skill can wrap across a line break, and the
    raw extraction would then contain a newline mid-phrase.
    """
    from pypdf import PdfReader

    text = " ".join(page.extract_text() or "" for page in PdfReader(pdf_path).pages)
    return re.sub(r"\s+", " ", text).lower()


def unextractable_skills(resume_data: dict, pdf_path: Path) -> list[str]:
    """Skills present in the resume data but NOT recoverable from the PDF's text.

    This is the regression guard for the worst bug this pipeline has had: Arial
    applies a negative kern after a capital "T", and PDF text extractors read
    that offset as a word break, so "TypeScript" came out of the PDF as
    "T ypeScript". Every T-keyword was invisible to ATS software while looking
    perfect on screen. Nothing caught it, because the match score is computed
    from the resume JSON - the scorer never looks at the rendered document.

    Checking the skills section specifically (rather than all prose) keeps this
    free of false positives: skill entries are short, discrete, and rendered
    verbatim, whereas bullet text is reflowed and contact URLs are rewritten by
    the template.

    Returns [] when everything survives, which is the expected result.
    """
    skills = resume_data.get("skills")
    if not isinstance(skills, dict):
        return []

    terms = list(skills.get("languages") or []) + list(skills.get("tools") or [])
    for category in skills.get("dynamic_categories") or []:
        terms.extend(category.get("entries") or [])

    try:
        haystack = _normalized_pdf_text(pdf_path)
    except Exception:  # noqa: BLE001 - a diagnostic must never break the run
        return []

    missing = []
    for term in terms:
        needle = re.sub(r"\s+", " ", ascii_fold(term)).strip().lower()
        if needle and needle not in haystack:
            missing.append(term)
    return missing


def default_output_path(candidate_name: str, company: str, output_dir: Path = OUTPUT_DIR) -> Path:
    """Build a filename like 'FirstLast_Company_Resume.pdf' under output_dir.

    output_dir defaults to the shared OUTPUT_DIR (CLI/cron use), but callers
    serving multiple concurrent users (e.g. the Streamlit batch tab) should
    pass a per-session subdirectory so PDFs never collide across sessions.
    """
    def _slug(value: str) -> str:
        return re.sub(r"[^A-Za-z0-9]+", "", value) or "Unknown"

    filename = f"{_slug(candidate_name)}_{_slug(company)}_Resume.pdf"
    return output_dir / filename
