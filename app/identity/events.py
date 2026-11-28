"""Structured audit events for the Workspace project.

Every event lands in identity_audit with an id, an outcome and a small whitelist
of non sensitive fields. Resume text, screening answers, passwords, tokens and
email addresses are never accepted here: unknown keys are dropped, values are
clipped, and an email shaped value is refused outright.
"""

from __future__ import annotations

import json
import logging
import re

from app.db import get_connection
from app.identity import security as sec

_log = logging.getLogger("tailorbird.identity.audit")

# Phase 1
IDENTITY_CREATED = "identity_created"
IDENTITY_DELETED = "identity_deleted"
IDENTITY_UPDATED = "identity_updated"
IDENTITY_SUSPENDED = "identity_suspended"
IDENTITY_REINSTATED = "identity_reinstated"
ADMIN_PASSWORD_LINK_SENT = "admin_password_link_sent"
EMAIL_VERIFIED = "email_verified"
LOGIN_SUCCESS = "login_success"
LOGIN_FAILURE = "login_failure"
LOGOUT = "logout"
PASSWORD_CHANGED = "password_changed"
SESSIONS_REVOKED = "sessions_revoked"
LEGACY_LINKED = "legacy_account_linked"
LEGACY_UNLINKED = "legacy_account_unlinked"
LINK_FAILED = "legacy_link_failed"
LINK_CONFLICT = "legacy_link_conflict"
ACCESS_REQUESTED = "product_access_requested"
ACCESS_GRANTED = "product_access_granted"
ACCESS_DENIED = "product_access_denied"
ACCESS_SUSPENDED = "product_access_suspended"
OAUTH_CODE_ISSUED = "oauth_code_issued"
OAUTH_CODE_REUSED = "oauth_code_reused"
OAUTH_TOKEN_REJECTED = "oauth_token_rejected"
SSO_SESSION_ISSUED = "sso_session_issued"
RATE_LIMITED = "rate_limited"
# Phase 2 and later (declared now so the vocabulary is fixed in one place)
APPLICATION_DRAFT_CREATED = "application_draft_created"
JOB_SENT_TO_TAILORBIRD = "job_sent_to_tailorbird"
TAILORING_STARTED = "tailoring_started"
TAILORING_COMPLETED = "tailoring_completed"
TAILORING_FAILED = "tailoring_failed"
SCREENING_ANSWER_CHANGED = "screening_answer_changed"
APPLICATION_REVIEWED = "application_reviewed"
SUBMISSION_ATTEMPTED = "submission_attempted"
SUBMISSION_SUCCEEDED = "submission_succeeded"
SUBMISSION_FAILED = "submission_failed"
EXTERNAL_COMPLETION_REQUIRED = "external_completion_required"
CREDENTIAL_ADDED = "ats_credential_added"
CREDENTIAL_ROTATED = "ats_credential_rotated"
CREDENTIAL_REVOKED = "ats_credential_revoked"
CREDENTIAL_REJECTED = "ats_credential_rejected"
SUBMISSION_UNCERTAIN = "submission_uncertain"
SUBMISSION_RESOLVED = "submission_resolved"
WEBHOOK_REJECTED = "ats_webhook_rejected"
WEBHOOK_DUPLICATE = "ats_webhook_duplicate"

_ALLOWED = {"method", "reason", "actor", "from_status", "to_status", "client", "count",
            "code", "operation_id", "application_id", "provider", "source"}
_EMAILISH = re.compile(r"\S+@\S+")


def record(event: str, *, identity_id: str | None = None, product: str | None = None,
           outcome: str = "ok", **meta) -> None:
    """Never lets an audit failure break the request that triggered it."""
    clean = {}
    for k, v in meta.items():
        if k not in _ALLOWED or v is None:
            continue
        s = str(v)
        if _EMAILISH.search(s):
            continue
        clean[k] = s[:80]
    try:
        conn = get_connection()
        try:
            conn.execute(
                "INSERT INTO identity_audit (occurred_at, event, identity_id, product, outcome, meta_json) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (sec.iso(), event, identity_id, product, outcome, json.dumps(clean, sort_keys=True)),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - an audit hiccup must not break a login
        _log.exception("could not record audit event %s", event)
