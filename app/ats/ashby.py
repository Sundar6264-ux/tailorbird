"""Ashby adapter: read and normalise only. Direct submit is intentionally not enabled.

Docs: https://developers.ashbyhq.com/docs/creating-a-custom-careers-page
  jobPosting.info returns the form: fields with id, type (String, Email, File, Date, Number,
  Boolean, LongText, ValueSelect, MultiValueSelect, Phone, Score, SocialLink), path, title,
  isRequired. applicationForm.submit takes JSON or multipart, files use a presigned upload
  handle that expires after ten minutes.

The public documentation does not say whether applicationForm.submit needs an employer API
key, and does not give the exact request body. Sending a guessed body to a real employer would
risk a wrong or duplicate application, so submit is left unimplemented until it can be built
and tested against an authorized Ashby sandbox. Ashby applications finish on the employer site."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from app.ats.common import MAX_FIELDS, MAX_OPTIONS, TOKEN, UUID, clean, clean_block, validate_common
from app.ats.model import Capabilities, FieldType, FormDefinition, FormField, JobRef, ProviderAdapter

_TYPES = {"String": FieldType.TEXT, "Email": FieldType.EMAIL, "File": FieldType.FILE, "Date": FieldType.DATE,
          "Number": FieldType.NUMBER, "Boolean": FieldType.BOOLEAN, "LongText": FieldType.LONG_TEXT,
          "ValueSelect": FieldType.SINGLE_SELECT, "MultiValueSelect": FieldType.MULTI_SELECT, "Phone": FieldType.PHONE,
          "SocialLink": FieldType.URL}


class AshbyAdapter(ProviderAdapter):
    provider = "ashby"
    capabilities = Capabilities(
        provider="ashby", read=["form_definition"], submit=[],
        credential_requirements="Not established. Needs written confirmation from Ashby or the employer and a sandbox.",
        rate_limits="Not documented.", question_types=sorted(t.value for t in set(_TYPES.values())), file_types=["pdf"],
        consent_requirements="Unknown.",
        known_limitations=["Submit is not implemented: request body and authorization are not specified in the public docs.",
                           "Form fetch is implemented from the documented field types and tested with a mock only."])

    @classmethod
    def detect_provider(cls, url: str) -> JobRef | None:
        p = urlsplit(url or "")
        if p.scheme not in ("http", "https") or (p.hostname or "").lower() != "jobs.ashbyhq.com":
            return None
        m = re.match(r"^/([^/]+)/([^/?#]+)(/application)?/?$", p.path)
        if not m or not TOKEN.match(m.group(1)) or not UUID.match(m.group(2)):
            return None
        return JobRef("ashby", m.group(1).lower(), m.group(2).lower())

    def can_fetch_form(self, job): return False          # no verified, authorized read path yet

    async def fetch_form_definition(self, job): raise NotImplementedError("ashby form fetch is not enabled")

    def normalize_form(self, raw, job, fetched_at):
        fields = []
        for i, f in enumerate((raw.get("fields") or [])[:MAX_FIELDS]):
            if not isinstance(f, dict):
                continue
            t = _TYPES.get(str(f.get("type")), FieldType.UNKNOWN)
            opts = [(clean(o.get("label"), 200), clean(o.get("value"), 80)) for o in (f.get("selectableValues") or [])[:MAX_OPTIONS]
                    if isinstance(o, dict)]
            fields.append(FormField(id=clean(f.get("path") or f.get("id"), 80), label=clean(f.get("title"), 200), type=t,
                                    required=bool(f.get("isRequired")), options=opts, order=i, group="custom",
                                    provider_type=str(f.get("type"))[:40]))
        return FormDefinition("ashby", job.employer_key, job.job_id, fields, fetched_at, True,
                              ["Direct submission is not available for Ashby yet."])

    def validate_application(self, form, values, resume): return validate_common(form, values, resume)
    def prepare_file_uploads(self, resume_bytes, filename): raise NotImplementedError
    async def submit_application(self, *a, **k): raise NotImplementedError("ashby submit is not implemented")
    def parse_submission_receipt(self, response): raise NotImplementedError
    def supports_direct_submit(self, job, credential): return False

    def requires_external_completion(self, job, credential):
        return True, "Ashby applications are finished on the employer site."
