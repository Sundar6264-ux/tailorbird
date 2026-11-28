"""Free (no API call) company/role cleanup for a job's stem - the pasted
"Company or role" field or an uploaded filename's stem, e.g. "google_swe" ->
("Google", "Software Engineer"). Used by app/worker.py to name output PDFs
and by the Applications tracker to display them.

This is a best-effort heuristic, not a parser of the job description itself -
it can't know a company's own stylized casing (IBM, JPMorgan) or expand an
abbreviation outside the dictionary below. That's the accepted tradeoff for
not spending an extra API call on every tailored job; see app/resume_parser.py
for the (paid) alternative this app uses when accuracy matters more than cost.
"""

from __future__ import annotations

import re

# Common tech-role shorthand, lowercased keys. Deliberately small and
# reviewable rather than exhaustive - add to it as real stems show up
# unexpanded, rather than guessing every possible abbreviation up front.
_ABBREVIATIONS = {
    "swe": "Software Engineer",
    "sde": "Software Development Engineer",
    "sre": "Site Reliability Engineer",
    "mle": "Machine Learning Engineer",
    "ml": "ML",
    "ds": "Data Scientist",
    "da": "Data Analyst",
    "de": "Data Engineer",
    "pm": "Product Manager",
    "tpm": "Technical Program Manager",
    "em": "Engineering Manager",
    "qa": "QA Engineer",
    "ux": "UX Designer",
    "ui": "UI Designer",
    "devops": "DevOps Engineer",
    "sysadmin": "Systems Administrator",
    "sr": "Senior",
    "jr": "Junior",
    "eng": "Engineer",
    "mgr": "Manager",
    "dev": "Developer",
    "assoc": "Associate",
    "hr": "HR",
    "vp": "VP",
    "cto": "CTO",
    "ceo": "CEO",
    "coo": "COO",
    "cfo": "CFO",
    "cpo": "CPO",
    "fe": "Frontend Engineer",
    "be": "Backend Engineer",
    "fs": "Full Stack Engineer",
}

# Tried in order, on the raw string, before falling back to filename-style
# separators - these read more naturally from a pasted free-text field
# ("Stripe - Backend Engineer") than an underscore/hyphen split would.
_NATURAL_SEPARATORS = (" - ", " @ ", " at ")

_WORD_RE = re.compile(r"[A-Za-z0-9]+")


def _title_token(token: str) -> str:
    lower = token.lower()
    return _ABBREVIATIONS.get(lower, token[:1].upper() + token[1:].lower())


def _clean_segment(segment: str) -> str:
    words = _WORD_RE.findall(segment)
    return " ".join(_title_token(w) for w in words) if words else ""


def parse_company_role(raw: str) -> tuple[str, str]:
    """Best-effort (company, role) from a job's stem. Either half may come
    back empty - callers should handle that (a bare company name, or a
    default "Job N" stem nobody bothered to relabel)."""
    raw = (raw or "").strip()
    if not raw:
        return "", ""

    for sep in _NATURAL_SEPARATORS:
        if sep in raw:
            company, role = raw.split(sep, 1)
            return _clean_segment(company), _clean_segment(role)

    # Filename convention: first underscore/hyphen splits company from role,
    # remaining separators just become word breaks within the role.
    parts = re.split(r"[_-]+", raw)
    parts = [p for p in parts if p]
    if len(parts) <= 1:
        return _clean_segment(raw), ""
    return _clean_segment(parts[0]), _clean_segment(" ".join(parts[1:]))


def send_filename(candidate_name: str) -> str:
    """'First_Middle_Last_Resume.pdf': the name a tailored PDF downloads as, the copy that goes to employers
    (owner request, 2026-11-19). The stored file keeps nice_pdf_filename's company and role so runs stay
    tellable apart, but the downloaded copy names neither: a staffing firm forwards the file to its client,
    and a reused file would carry the first company's name. Falls back to 'Resume.pdf'."""
    words = re.findall(r"[^\W_]+", candidate_name or "")   # letters and digits in any script: "María" stays whole
    return "_".join(words + ["Resume"]) + ".pdf"


def nice_pdf_filename(candidate_name: str, company: str, role: str) -> str:
    """'FirstLast_Company_Role.pdf', filesystem-safe (added 2026-09-03, at
    the account owner's request - several people's resumes can land in one
    inbox/Drive folder/Downloads directory, and a bare 'Company_Role.pdf'
    gives no way to tell whose it is at a glance).

    The name is flattened with no internal separator ('SomaSundarMamilla',
    not 'Soma_Sundar_Mamilla') to match how the vendored
    pdf_renderer.default_output_path names ITS OWN default filename, so the
    two places this app names a PDF agree on the convention. Falls back to
    'Company_Role.pdf' with no leading underscore if the candidate's name is
    missing, and to 'Resume.pdf' if everything comes back empty."""
    def _slug(value: str) -> str:
        return re.sub(r"[^A-Za-z0-9]+", "_", value).strip("_")

    def _name_slug(value: str) -> str:
        return re.sub(r"[^A-Za-z0-9]+", "", value or "")

    name = _name_slug(candidate_name)
    parts = [p for p in (_slug(company), _slug(role)) if p]
    company_role = "_".join(parts) if parts else "Resume"
    return (f"{name}_{company_role}" if name else company_role) + ".pdf"
