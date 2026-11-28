"""Decides between resume_ready, answers_needed and ready_for_review, and handles
the person's explicit review. Missing answers block readiness; an edit after review
sends the application back."""

from __future__ import annotations

from app.identity import events
from app.workspace import applications as apps, screening, states


def refresh(application: dict) -> dict:
    """Recompute readiness for one application and move it if the answer changed."""
    a = application
    if a["state"] not in ("resume_ready", "answers_needed", "ready_for_review", "reviewed"):
        return a
    missing = screening.missing_items(a["identity_id"], a)
    want = "answers_needed" if missing else "ready_for_review"
    if a["state"] == want:
        return a
    if a["state"] == "reviewed" and not missing:
        return a               # nothing changed that matters
    if a["state"] == "reviewed":
        want = "answers_needed"
    return apps.transition(a["id"], want, expected_version=None, actor="system",
                           kind="answers_needed" if missing else "ready_for_review",
                           note=f"{len(missing)} item(s) missing" if missing else "")


def refresh_identity(identity_id: str) -> None:
    for a in apps.list_for(identity_id, state="active", limit=200):
        refresh(a)


def mark_reviewed(application: dict, *, expected_version: int) -> dict:
    """The person confirms they looked at the resume, every answer and the
    destination. Only from ready_for_review, and only with nothing missing."""
    if application["state"] != "ready_for_review":
        raise states.IllegalTransition(application["state"])
    if screening.missing_items(application["identity_id"], application):
        raise states.IllegalTransition("answers missing")
    out = apps.transition(application["id"], "reviewed", expected_version=expected_version, actor="user",
                          kind="reviewed", reviewed_at=__import__("app.identity.security", fromlist=["iso"]).iso(),
                          reviewed_version=application["artifact_generation"])
    events.record(events.APPLICATION_REVIEWED, identity_id=application["identity_id"], application_id=application["id"])
    return out


def mark_submitted_elsewhere(application: dict, *, expected_version: int) -> dict:
    """The person applied on the employer's site and tells us. From "reviewed" it is
    recorded as external completion, then submitted; from the earlier ready states
    (resume ready, answers needed, ready for review) it goes straight to submitted."""
    a = application
    if a["state"] == "reviewed":
        a = apps.transition(a["id"], "external_completion_required", expected_version=expected_version, actor="user",
                            kind="external_completion")
        events.record(events.EXTERNAL_COMPLETION_REQUIRED, identity_id=a["identity_id"], application_id=a["id"])
        expected_version = a["version"]
    return apps.transition(a["id"], "submitted", expected_version=expected_version, actor="user", kind="marked_submitted",
                           note="Confirmed by you; submitted on the employer site")
