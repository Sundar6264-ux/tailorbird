"""Provider independent types: typed form fields, mapping states, outcomes, and the
adapter interface every provider implements."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from enum import Enum


class FieldType(str, Enum):
    TEXT = "text"; LONG_TEXT = "long_text"; EMAIL = "email"; PHONE = "phone"; URL = "url"; NUMBER = "number"
    DATE = "date"; BOOLEAN = "boolean"; SINGLE_SELECT = "single_select"; MULTI_SELECT = "multi_select"
    LOCATION = "location"; FILE = "file"; CONSENT = "consent"; VOLUNTARY_DEMOGRAPHIC = "voluntary_demographic"
    UNKNOWN = "unknown"


class Mapping(str, Enum):
    EXACT = "exact"; HIGH_CONFIDENCE = "high_confidence"; REVIEW_REQUIRED = "review_required"
    UNMAPPED = "unmapped"; UNSUPPORTED = "unsupported"


class Outcome(str, Enum):
    SUCCESS = "success"; VALIDATION_FAILURE = "validation_failure"; AUTHENTICATION_FAILURE = "authentication_failure"
    RATE_LIMITED = "rate_limited"; PROVIDER_UNAVAILABLE = "provider_unavailable"; FILE_UPLOAD_FAILURE = "file_upload_failure"
    FORM_CHANGED = "form_changed"; DUPLICATE_APPLICATION = "duplicate_application"; CANDIDATE_BLOCKED = "candidate_blocked"
    CAPTCHA_REQUIRED = "captcha_required"; ADDITIONAL_SURVEY_REQUIRED = "additional_survey_required"
    UNKNOWN_AFTER_TIMEOUT = "unknown_after_timeout"


@dataclass
class FormField:
    id: str                      # the provider's own field identifier
    label: str
    type: FieldType
    required: bool = False
    help: str = ""
    options: list = field(default_factory=list)      # [(label, value)]
    validation: dict = field(default_factory=dict)
    visible_if: dict | None = None
    order: int = 0
    group: str = "custom"        # standard | custom | compliance | consent
    voluntary: bool = False
    provider_type: str = ""

    def fingerprint(self) -> str:
        d = {"id": self.id, "label": self.label, "type": self.type.value, "required": self.required, "options": self.options,
             "validation": self.validation, "visible_if": self.visible_if, "voluntary": self.voluntary}
        return hashlib.sha256(json.dumps(d, sort_keys=True).encode()).hexdigest()[:16]

    def to_dict(self) -> dict:
        return {"id": self.id, "label": self.label, "type": self.type.value, "required": self.required, "help": self.help,
                "options": self.options, "validation": self.validation, "visible_if": self.visible_if, "order": self.order,
                "group": self.group, "voluntary": self.voluntary, "provider_type": self.provider_type}

    @staticmethod
    def from_dict(d: dict) -> "FormField":
        return FormField(id=d["id"], label=d["label"], type=FieldType(d["type"]), required=d["required"], help=d.get("help", ""),
                         options=[tuple(o) for o in d.get("options", [])], validation=d.get("validation", {}),
                         visible_if=d.get("visible_if"), order=d.get("order", 0), group=d.get("group", "custom"),
                         voluntary=d.get("voluntary", False), provider_type=d.get("provider_type", ""))


@dataclass
class FormDefinition:
    provider: str
    employer_key: str
    job_id: str
    fields: list[FormField]
    fetched_at: str
    complete: bool = True        # False when the provider does not expose every question (Lever)
    notes: list[str] = field(default_factory=list)

    @property
    def version(self) -> str:
        return hashlib.sha256("|".join(f.fingerprint() for f in self.fields).encode()).hexdigest()[:20]

    def to_json(self) -> str:
        return json.dumps({"provider": self.provider, "employer_key": self.employer_key, "job_id": self.job_id,
                           "fetched_at": self.fetched_at, "complete": self.complete, "notes": self.notes,
                           "fields": [f.to_dict() for f in self.fields]})

    @staticmethod
    def from_json(raw: str) -> "FormDefinition":
        d = json.loads(raw)
        return FormDefinition(d["provider"], d["employer_key"], d["job_id"], [FormField.from_dict(f) for f in d["fields"]],
                              d["fetched_at"], d.get("complete", True), d.get("notes", []))

    def by_id(self) -> dict[str, FormField]:
        return {f.id: f for f in self.fields}


@dataclass
class JobRef:
    provider: str
    employer_key: str
    job_id: str


@dataclass
class Capabilities:
    provider: str
    read: list[str]
    submit: list[str]
    credential_requirements: str
    rate_limits: str
    question_types: list[str]
    file_types: list[str]
    consent_requirements: str
    known_limitations: list[str]


@dataclass
class SubmissionResult:
    outcome: Outcome
    http_status: int | None = None
    confirmation_id: str | None = None
    receipt_ref: str | None = None
    message: str = ""                    # provider message, never shown raw; for the safe category text only
    retry_after: int | None = None


class ProviderAdapter:
    """What every provider implements. Names follow the Phase 3 brief."""

    provider = ""
    capabilities: Capabilities

    @classmethod
    def detect_provider(cls, url: str) -> JobRef | None: raise NotImplementedError
    def can_fetch_form(self, job: JobRef) -> bool: raise NotImplementedError
    async def fetch_form_definition(self, job: JobRef): raise NotImplementedError
    def normalize_form(self, raw, job: JobRef, fetched_at: str) -> FormDefinition: raise NotImplementedError
    def validate_application(self, form: FormDefinition, values: dict, resume: dict | None) -> list[str]: raise NotImplementedError
    def prepare_file_uploads(self, resume_bytes: bytes, filename: str) -> dict: raise NotImplementedError
    async def submit_application(self, form: FormDefinition, values: dict, resume: dict | None, idempotency_key: str,
                                 credential: str) -> SubmissionResult: raise NotImplementedError
    async def fetch_submission_status(self, receipt: dict, credential: str): return None
    def parse_submission_receipt(self, response) -> SubmissionResult: raise NotImplementedError
    def supports_direct_submit(self, job: JobRef, credential: dict | None) -> bool: raise NotImplementedError
    def requires_external_completion(self, job: JobRef, credential: dict | None) -> tuple[bool, str]: raise NotImplementedError
