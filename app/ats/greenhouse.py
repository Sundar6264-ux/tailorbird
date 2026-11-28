"""Greenhouse Job Board API adapter (the first direct submit provider).

Docs: https://docs.greenhouse.io/job-board.html
  read:   GET  https://boards-api.greenhouse.io/v1/boards/{token}/jobs/{id}?questions=true   (public)
  submit: POST https://boards-api.greenhouse.io/v1/boards/{token}/jobs/{id}
          HTTP Basic, the username is the employer's Job Board API key. multipart/form-data.

Why it goes first: stable, complete form discovery; direct resume upload in one call;
an explicit credential model; the most postings in Job Portal. What is unverified: the
response body of a successful submit is not specified in the docs, so a success is
recorded from the HTTP status and any unexpected shape is treated as an unknown
outcome, never retried. Submission needs the employer's key: without one this adapter
only reads, and applications finish on the employer site."""

from __future__ import annotations

import hashlib
import re
from urllib.parse import urlsplit

from app.ats import net
from app.ats.common import MAX_FIELDS, MAX_OPTIONS, NUMERIC_ID, TOKEN, basic_auth, clean, clean_block, validate_common
from app.ats.model import (Capabilities, FieldType, FormDefinition, FormField, JobRef, Outcome, ProviderAdapter,
                           SubmissionResult)

API = "https://boards-api.greenhouse.io/v1/boards"
_HOSTS = {"boards.greenhouse.io", "job-boards.greenhouse.io"}
_URLISH = re.compile(r"linkedin|website|portfolio|github|url|link", re.I)
_DUP = re.compile(r"already (applied|exists|submitted)|duplicate", re.I)
_CAPTCHA = re.compile(r"captcha|bot|automated", re.I)
_BLOCK = re.compile(r"blocked|banned|not eligible", re.I)


class GreenhouseAdapter(ProviderAdapter):
    provider = "greenhouse"
    capabilities = Capabilities(
        provider="greenhouse", read=["form_definition", "job"], submit=["application", "resume_upload"],
        credential_requirements="The employer's Greenhouse Job Board API key, per board. One employer's key never works for another.",
        rate_limits="Not documented; Flockara sends at most one application per second per provider and ten per person per hour.",
        question_types=["text", "long_text", "email", "phone", "url", "single_select", "multi_select", "file", "consent"],
        file_types=["pdf"], consent_requirements="Data compliance (GDPR) consent when the board requires it.",
        known_limitations=["Success response body is unspecified in the docs; success is taken from the HTTP status.",
                           "Demographic (EEOC) questions are voluntary and left for the employer site.",
                           "EU boards (boards.eu.greenhouse.io) are not supported.",
                           "No submission status endpoint, so an unclear result is resolved by the person."])

    # -- detection: parse only, never fetch ---------------------------------------------------
    @classmethod
    def detect_provider(cls, url: str) -> JobRef | None:
        p = urlsplit(url or "")
        if p.scheme not in ("http", "https") or (p.hostname or "").lower() not in _HOSTS:
            return None
        m = re.match(r"^/([^/]+)/jobs/([^/?#]+)/?$", p.path)
        if not m or not TOKEN.match(m.group(1)) or not NUMERIC_ID.match(m.group(2)):
            return None
        return JobRef("greenhouse", m.group(1).lower(), m.group(2))

    def can_fetch_form(self, job: JobRef) -> bool:
        return job.provider == "greenhouse" and bool(TOKEN.match(job.employer_key)) and bool(NUMERIC_ID.match(job.job_id))

    def _url(self, job: JobRef) -> str:
        return f"{API}/{job.employer_key}/jobs/{job.job_id}"

    async def fetch_form_definition(self, job: JobRef):
        r = await net.transport().request("greenhouse", "GET", self._url(job), params={"questions": "true"})
        if r.status != 200 or not isinstance(r.json(), dict):
            raise LookupError(f"greenhouse form fetch failed ({r.status})")
        return r.json()

    # -- normalisation -----------------------------------------------------------------------------
    def normalize_form(self, raw, job: JobRef, fetched_at: str) -> FormDefinition:
        fields: list[FormField] = []
        notes: list[str] = []

        def add(f: FormField):
            if len(fields) < MAX_FIELDS:
                f.order = len(fields)
                fields.append(f)

        def convert(q: dict, group: str, voluntary: bool = False):
            label = clean(q.get("label"), 200)
            required = bool(q.get("required")) and not voluntary
            help_ = clean_block(q.get("description"), 400)
            flds = q.get("fields")
            for fld in (flds if isinstance(flds, list) else []):
                if not isinstance(fld, dict):
                    continue
                fid = clean(fld.get("name"), 80)
                if not fid or fid in ("latitude", "longitude"):     # filled by the employer's map widget, never asked of a person
                    continue
                ptype = str(fld.get("type") or "")
                if fid.endswith("[]"):
                    fid = fid[:-2]                                   # multi selects are named question_1[]; the marker is added on send
                vals = fld.get("values")
                opts = [(clean(v.get("label"), 200), clean(v.get("value"), 80)) for v in (vals if isinstance(vals, list) else [])[:MAX_OPTIONS]
                        if isinstance(v, dict)]
                if ptype == "input_text":
                    t = FieldType.EMAIL if fid == "email" else FieldType.PHONE if fid == "phone" else \
                        FieldType.URL if _URLISH.search(label) else FieldType.TEXT
                elif ptype == "textarea":
                    t = FieldType.LONG_TEXT
                elif ptype == "input_file":
                    t = FieldType.FILE
                elif ptype == "multi_value_single_select":
                    t = FieldType.VOLUNTARY_DEMOGRAPHIC if voluntary else FieldType.SINGLE_SELECT
                elif ptype == "multi_value_multi_select":
                    t = FieldType.MULTI_SELECT
                    if len(opts) == 1 and re.search(r"acknowledge|agree|consent|privacy", label, re.I):
                        t = FieldType.CONSENT          # a single "I acknowledge" checkbox
                else:
                    t = FieldType.UNKNOWN
                if fid in ("first_name", "last_name", "email", "phone", "resume", "cover_letter", "location"):
                    grp = "standard"
                else:
                    grp = group
                if fid in ("resume_text", "cover_letter_text"):
                    required, help_ = False, "Instead of the file. Only the file is sent."      # the text box is an alternative to the upload
                add(FormField(id=fid, label=label or fid, type=t, required=required, help=help_, options=opts,
                              group=grp, voluntary=voluntary, provider_type=("acknowledge" if t == FieldType.CONSENT else ptype)[:40]))

        raw = raw if isinstance(raw, dict) else {}
        for q in (raw.get("questions") if isinstance(raw.get("questions"), list) else [])[:MAX_FIELDS]:
            if isinstance(q, dict):
                convert(q, "custom")
        for q in (raw.get("location_questions") if isinstance(raw.get("location_questions"), list) else [])[:20]:
            if isinstance(q, dict):
                convert(q, "standard")
        for block in (raw.get("compliance") if isinstance(raw.get("compliance"), list) else [])[:10]:
            if isinstance(block, dict):
                for q in (block.get("questions") if isinstance(block.get("questions"), list) else [])[:30]:
                    if isinstance(q, dict):
                        convert(q, "compliance", voluntary=True)
        demo = raw.get("demographic_questions")
        if isinstance(demo, dict) and demo.get("questions"):
            notes.append("This board asks demographic survey questions. They are voluntary and stay on the employer site.")
        for dc in (raw.get("data_compliance") if isinstance(raw.get("data_compliance"), list) else [])[:5]:
            if isinstance(dc, dict) and (dc.get("requires_consent") or dc.get("requires_processing_consent") or dc.get("requires_retention_consent")):
                add(FormField(id="data_compliance", label="I consent to the employer processing my personal data",
                              type=FieldType.CONSENT, required=True, group="consent",
                              help=clean_block(f"Retention: {dc.get('retention_period') or 'as stated by the employer'}", 200),
                              provider_type="data_compliance"))
        return FormDefinition("greenhouse", job.employer_key, job.job_id, fields, fetched_at, True, notes)

    def validate_application(self, form, values, resume):
        return validate_common(form, values, resume)

    def prepare_file_uploads(self, resume_bytes: bytes, filename: str) -> dict:
        if not resume_bytes.startswith(b"%PDF") or len(resume_bytes) > 5_000_000:
            raise ValueError("resume must be a PDF under 5 MB")
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", filename)[:80] or "resume.pdf"
        return {"resume": (safe if safe.lower().endswith(".pdf") else safe + ".pdf", resume_bytes, "application/pdf")}

    def _encode(self, form: FormDefinition, values: dict) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        for f in form.fields:
            v = values.get(f.id)
            if v in (None, "", []) or f.type in (FieldType.FILE, FieldType.UNKNOWN):
                continue
            if f.type == FieldType.CONSENT:
                if v and f.provider_type == "acknowledge" and f.options:
                    out.append((f"{f.id}[]", str(f.options[0][1])))
                elif v:
                    out += [("data_compliance[gdpr_processing_consent_given]", "true"),
                            ("data_compliance[gdpr_retention_consent_given]", "true")]
            elif f.type == FieldType.MULTI_SELECT:
                out += [(f"{f.id}[]", str(x)) for x in (v if isinstance(v, list) else [v])]
            elif f.type == FieldType.VOLUNTARY_DEMOGRAPHIC:
                out.append((f.id, str(v)))
            else:
                out.append((f.id, str(v)))
        return out

    async def submit_application(self, form, values, resume, idempotency_key, credential) -> SubmissionResult:
        problems = self.validate_application(form, values, resume)
        if problems:
            return SubmissionResult(Outcome.VALIDATION_FAILURE, message="; ".join(problems)[:300])
        job = JobRef("greenhouse", form.employer_key, form.job_id)
        files = self.prepare_file_uploads(resume["bytes"], resume["filename"]) if resume else None
        try:
            r = await net.transport().request(
                "greenhouse", "POST", self._url(job), headers={"Authorization": basic_auth(credential)},
                data=self._encode(form, values), files=files)
        except net.NotSent:
            return SubmissionResult(Outcome.PROVIDER_UNAVAILABLE, message="not sent")
        except net.MaybeSent:
            return SubmissionResult(Outcome.UNKNOWN_AFTER_TIMEOUT, message="no response")
        return self.parse_submission_receipt(r, idempotency_key)

    def parse_submission_receipt(self, r, idempotency_key: str = "") -> SubmissionResult:
        body = r.json() if isinstance(r.json(), dict) else {}
        msg = clean(body.get("error") or body.get("message") or "", 200)
        s = r.status
        if 200 <= s < 300:
            if body and ("error" in body or body.get("status") in (400, 401, 403, 404, 422, 500)):
                return SubmissionResult(Outcome.UNKNOWN_AFTER_TIMEOUT, s, message="unexpected body")
            ref = hashlib.sha256(f"{idempotency_key}|{s}|{r.text[:200]}".encode()).hexdigest()[:16]
            return SubmissionResult(Outcome.SUCCESS, s, confirmation_id=None, receipt_ref=ref)
        if s in (401,):
            return SubmissionResult(Outcome.AUTHENTICATION_FAILURE, s, message=msg)
        if s == 403:
            if _CAPTCHA.search(r.text):
                return SubmissionResult(Outcome.CAPTCHA_REQUIRED, s)
            if _BLOCK.search(r.text):
                return SubmissionResult(Outcome.CANDIDATE_BLOCKED, s)
            return SubmissionResult(Outcome.AUTHENTICATION_FAILURE, s, message=msg)
        if s in (404, 410):
            return SubmissionResult(Outcome.FORM_CHANGED, s, message="job not found")
        if s in (413, 415):
            return SubmissionResult(Outcome.FILE_UPLOAD_FAILURE, s)
        if s in (400, 422):
            if _DUP.search(r.text):
                return SubmissionResult(Outcome.DUPLICATE_APPLICATION, s)
            if re.search(r"resume|file|attachment", r.text, re.I):
                return SubmissionResult(Outcome.FILE_UPLOAD_FAILURE, s, message=msg)
            if re.search(r"survey|demographic|additional (form|questions)", r.text, re.I):
                return SubmissionResult(Outcome.ADDITIONAL_SURVEY_REQUIRED, s)
            return SubmissionResult(Outcome.VALIDATION_FAILURE, s, message=msg)
        if s == 429:
            ra = r.headers.get("retry-after", "")
            return SubmissionResult(Outcome.RATE_LIMITED, s, retry_after=int(ra) if ra.isdigit() else 60)
        if s == 503:
            return SubmissionResult(Outcome.PROVIDER_UNAVAILABLE, s)
        return SubmissionResult(Outcome.UNKNOWN_AFTER_TIMEOUT, s, message="unexpected status")

    def supports_direct_submit(self, job, credential) -> bool:
        return bool(credential) and credential["status"] == "active" and credential["employer_key"] == job.employer_key

    def requires_external_completion(self, job, credential) -> tuple[bool, str]:
        if not credential:
            return True, "Flockara has no authorization from this employer to submit for you."
        if credential["status"] != "active":
            return True, "The employer authorization for Greenhouse was withdrawn or rejected."
        if credential["employer_key"] != job.employer_key:
            return True, "The stored authorization belongs to a different employer."
        return False, ""
