"""Lever Postings API adapter. Declared, tested against a mock, off by default.

Docs: https://github.com/lever/postings-api
  read:   GET  https://api.lever.co/v0/postings/{site}/{id}        (public, no custom questions)
  submit: POST https://api.lever.co/v0/postings/{site}/{id}?key=API_KEY   (a Super Admin generates the key)
          200 {"ok": true, "applicationId": "..."}, 429 above 2 applications per second.

The public posting does not expose the employer's custom questions, so Flockara cannot
show the person everything that will be sent. Direct submit therefore also needs an
administrator to attest that this employer's form has no custom required questions
(credential.attested_form_complete). Otherwise the application finishes on the site."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from app.ats import net
from app.ats.common import TOKEN, UUID, clean, validate_common
from app.ats.model import (Capabilities, FieldType, FormDefinition, FormField, JobRef, Outcome, ProviderAdapter,
                           SubmissionResult)

API = "https://api.lever.co/v0/postings"


class LeverAdapter(ProviderAdapter):
    provider = "lever"
    capabilities = Capabilities(
        provider="lever", read=["job"], submit=["application", "resume_upload"],
        credential_requirements="The employer's Lever API key (a Super Admin creates it) and an administrator attestation that the form has no custom required questions.",
        rate_limits="429 above 2 application posts per second; Flockara paces to one per second.",
        question_types=["text", "email", "phone", "url", "long_text", "file"], file_types=["pdf"],
        consent_requirements="consent.store and consent.marketing are sent as false unless the person agrees.",
        known_limitations=["Custom questions are not exposed by the public API, so the form shown may be incomplete.",
                           "The API key travels in the query string; Flockara never logs request URLs.",
                           "Not validated against a live employer account."])

    @classmethod
    def detect_provider(cls, url: str) -> JobRef | None:
        p = urlsplit(url or "")
        if p.scheme not in ("http", "https") or (p.hostname or "").lower() != "jobs.lever.co":
            return None
        m = re.match(r"^/([^/]+)/([^/?#]+)(/apply)?/?$", p.path)
        if not m or not TOKEN.match(m.group(1)) or not UUID.match(m.group(2)):
            return None
        return JobRef("lever", m.group(1).lower(), m.group(2).lower())

    def can_fetch_form(self, job): return job.provider == "lever"

    async def fetch_form_definition(self, job: JobRef):
        r = await net.transport().request("lever", "GET", f"{API}/{job.employer_key}/{job.job_id}")
        if r.status != 200 or not isinstance(r.json(), dict):
            raise LookupError(f"lever fetch failed ({r.status})")
        return r.json()

    def normalize_form(self, raw, job, fetched_at):
        std = [("name", "Full name", FieldType.TEXT, True), ("email", "Email", FieldType.EMAIL, True),
               ("phone", "Phone", FieldType.PHONE, False), ("org", "Current company", FieldType.TEXT, False),
               ("urls[LinkedIn]", "LinkedIn", FieldType.URL, False), ("resume", "Resume", FieldType.FILE, True),
               ("comments", "Additional information", FieldType.LONG_TEXT, False)]
        fields = [FormField(id=i, label=l, type=t, required=r, group="standard", order=n) for n, (i, l, t, r) in enumerate(std)]
        return FormDefinition("lever", job.employer_key, job.job_id, fields, fetched_at, complete=False,
                              notes=["Lever does not publish this employer's custom questions. Ask your administrator to attest the form is complete before sending."])

    def validate_application(self, form, values, resume): return validate_common(form, values, resume)

    def prepare_file_uploads(self, resume_bytes, filename):
        if not resume_bytes.startswith(b"%PDF") or len(resume_bytes) > 5_000_000:
            raise ValueError("resume must be a PDF under 5 MB")
        return {"resume": (re.sub(r"[^A-Za-z0-9._-]+", "_", filename)[:80] or "resume.pdf", resume_bytes, "application/pdf")}

    async def submit_application(self, form, values, resume, idempotency_key, credential):
        problems = self.validate_application(form, values, resume)
        if problems:
            return SubmissionResult(Outcome.VALIDATION_FAILURE, message="; ".join(problems)[:300])
        data = [(k, str(v)) for k, v in values.items() if k not in ("resume",) and v not in (None, "")]
        data += [("consent.store", "false"), ("consent.marketing", "false"), ("silent", "true")]
        files = self.prepare_file_uploads(resume["bytes"], resume["filename"]) if resume else None
        try:
            r = await net.transport().request("lever", "POST", f"{API}/{form.employer_key}/{form.job_id}",
                                              params={"key": credential}, data=data, files=files)
        except net.NotSent:
            return SubmissionResult(Outcome.PROVIDER_UNAVAILABLE, message="not sent")
        except net.MaybeSent:
            return SubmissionResult(Outcome.UNKNOWN_AFTER_TIMEOUT, message="no response")
        return self.parse_submission_receipt(r)

    def parse_submission_receipt(self, r, idempotency_key: str = ""):
        body = r.json() if isinstance(r.json(), dict) else {}
        s = r.status
        if s == 200 and body.get("ok") is True and body.get("applicationId"):
            return SubmissionResult(Outcome.SUCCESS, s, confirmation_id=clean(body["applicationId"], 80),
                                    receipt_ref=clean(body["applicationId"], 80))
        if s == 200:
            return SubmissionResult(Outcome.UNKNOWN_AFTER_TIMEOUT, s, message="unexpected body")
        if s in (401, 403):
            return SubmissionResult(Outcome.AUTHENTICATION_FAILURE, s)
        if s == 429:
            return SubmissionResult(Outcome.RATE_LIMITED, s, retry_after=int(r.headers.get("retry-after", "2") or 2))
        if s in (400, 422):
            return SubmissionResult(Outcome.VALIDATION_FAILURE, s, message=clean(body.get("error"), 200))
        if s in (404, 410):
            return SubmissionResult(Outcome.FORM_CHANGED, s)
        if s == 503:
            return SubmissionResult(Outcome.PROVIDER_UNAVAILABLE, s)
        return SubmissionResult(Outcome.UNKNOWN_AFTER_TIMEOUT, s)

    def supports_direct_submit(self, job, credential):
        return bool(credential) and credential["status"] == "active" and credential["employer_key"] == job.employer_key \
            and bool(credential.get("attested_form_complete"))

    def requires_external_completion(self, job, credential):
        if not credential:
            return True, "Flockara has no authorization from this employer to submit for you."
        if not credential.get("attested_form_complete"):
            return True, "Lever does not publish this employer's custom questions, so the form cannot be reviewed in full here."
        return False, ""
