"""Job snapshots. Everything here treats job data as untrusted: HTML is reduced
to plain text, sizes are capped, URLs are checked, and nothing produced here is
ever rendered unescaped or allowed to steer a prompt (the text is passed to the
tailoring pipeline strictly as the job description)."""

from __future__ import annotations

import hashlib
import html
import json
import re
import uuid
from urllib.parse import urlsplit

from app.db import get_connection
from app.identity import security as sec

MAX_DESCRIPTION = 60_000
MIN_DESCRIPTION = 200          # the tailoring pipeline rejects anything shorter
_BLOCK = re.compile(r"(?is)<(script|style|iframe|object|embed|noscript|template)\b.*?</\1\s*>")
_BREAKS = re.compile(r"(?i)<\s*(br|/p|/div|/li|/h[1-6]|/tr)\b[^>]*>")
_LI = re.compile(r"(?i)<\s*li\b[^>]*>")
_TAG = re.compile(r"(?s)<[^>]*>")
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f‪-‮⁦-⁩]")
_ALLOWED_SCHEMES = ("https", "http")
KNOWN_ATS = {"greenhouse", "lever", "ashby", "workday", "smartrecruiters", "workable", "icims", "bamboohr", "recruitee",
             "personio", "jobvite", "teamtailor", "rippling", "other"}


def to_plain_text(raw: str) -> str:
    """HTML (or text) to safe plain text. Scripts and styles are dropped with their
    content, tags with their markup, entities decoded, control and bidi override
    characters removed."""
    t = raw or ""
    for _ in range(3):                   # entities can hide tags (&lt;script&gt;) one layer deep
        t = _BLOCK.sub(" ", t)
        t = _LI.sub("\n- ", t)
        t = _BREAKS.sub("\n", t)
        t = _TAG.sub(" ", t)
        decoded = html.unescape(t)
        if decoded == t:
            break
        t = decoded
    t = _CTRL.sub("", t)
    t = re.sub(r"[ \t\r\f\v ]+", " ", t)
    t = re.sub(r" ?\n ?", "\n", t)
    t = re.sub(r"\n{3,}", "\n\n", t).strip()
    return t[:MAX_DESCRIPTION]


def clean_line(value, limit: int = 200) -> str:
    return re.sub(r"\s+", " ", _CTRL.sub("", to_plain_text(str(value or "")))).strip()[:limit]


def safe_url(value: str) -> str | None:
    v = (value or "").strip()
    if len(v) > 2000 or any(ord(c) < 33 for c in v):
        return None
    p = urlsplit(v)
    if p.scheme not in _ALLOWED_SCHEMES or not p.hostname or p.username or p.password:
        return None
    return v


def normalize_url(url: str) -> str:
    p = urlsplit(url)
    return f"{p.scheme}://{(p.hostname or '').lower()}{p.path.rstrip('/')}"


def clean_job(raw: dict) -> tuple[dict | None, str | None]:
    """Validated, sanitised job dict from an untrusted payload, or (None, reason)."""
    url = safe_url(str(raw.get("source_url", "")))
    if not url:
        return None, "The job link is not a valid web address."
    employer, title = clean_line(raw.get("employer"), 160), clean_line(raw.get("title"), 200)
    if not employer or not title:
        return None, "The job is missing its employer or title."
    original = str(raw.get("description", ""))[:MAX_DESCRIPTION * 2]
    normalized = to_plain_text(original)
    ats = clean_line(raw.get("ats_provider"), 40).lower() or None
    return {
        "source_url": url, "ats_provider": ats if ats in KNOWN_ATS else ("other" if ats else None),
        "ats_job_id": clean_line(raw.get("ats_job_id"), 120) or None, "employer": employer, "title": title,
        "location": clean_line(raw.get("location"), 200) or None,
        "workplace_type": clean_line(raw.get("workplace_type"), 30).lower() or None,
        "salary_text": clean_line(raw.get("salary_text"), 120) or None,
        "original_description": original[:MAX_DESCRIPTION * 2], "normalized_description": normalized,
        "source_updated_at": clean_line(raw.get("source_updated_at"), 40) or None,
        # Job Portal's content_hash of the posting version captured (hex only), so
        # fit intelligence can ask for that exact version's canonical fit.
        "source_content_hash": (lambda h: h if re.fullmatch(r"[0-9a-f]{16,128}", h) else None)(
            str(raw.get("source_content_hash") or "").strip().lower()),
        "form_schema_json": json.dumps(raw["form_schema"])[:50_000] if isinstance(raw.get("form_schema"), (dict, list)) else None,
    }, None


def dedupe_key(identity_id: str, job: dict) -> str:
    ident = job.get("ats_job_id") or f"{job['employer'].lower()}|{job['title'].lower()}"
    return hashlib.sha256(f"{identity_id}|{normalize_url(job['source_url'])}|{ident}".encode()).hexdigest()


def content_hash(job: dict) -> str:
    keys = ("source_url", "employer", "title", "location", "workplace_type", "salary_text", "normalized_description")
    return hashlib.sha256(json.dumps({k: job.get(k) for k in keys}, sort_keys=True).encode()).hexdigest()


def create(identity_id: str, job: dict) -> str:
    sid = "js_" + uuid.uuid4().hex
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO job_snapshot (id, identity_id, source_url, ats_provider, ats_job_id, employer, title, location, "
            "workplace_type, salary_text, original_description, normalized_description, form_schema_json, "
            "source_updated_at, snapshot_hash, dedupe_key, captured_at, source_content_hash) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (sid, identity_id, job["source_url"], job["ats_provider"], job["ats_job_id"], job["employer"], job["title"],
             job["location"], job["workplace_type"], job["salary_text"], job["original_description"],
             job["normalized_description"], job["form_schema_json"], job["source_updated_at"], content_hash(job),
             dedupe_key(identity_id, job), sec.iso(), job.get("source_content_hash")))
        conn.commit()
    finally:
        conn.close()
    return sid


def get(snapshot_id: str) -> dict | None:
    conn = get_connection()
    try:
        r = conn.execute("SELECT * FROM job_snapshot WHERE id = ?", (snapshot_id,)).fetchone()
        return dict(r) if r else None
    finally:
        conn.close()
