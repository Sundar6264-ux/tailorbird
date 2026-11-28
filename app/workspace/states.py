"""The application state machine. One table decides every legal move; nothing
else in the app assigns a state string."""

from __future__ import annotations

STATES = (
    "saved", "draft_created", "tailoring_queued", "tailoring_in_progress", "tailoring_failed", "resume_ready",
    "answers_needed", "ready_for_review", "reviewed", "submission_queued", "submission_in_progress", "submitted",
    "submission_uncertain", "external_completion_required", "withdrawn", "archived",
)

_TAILOR = {"tailoring_queued"}
# "I submitted it": the person applied on the employer's own site and tells us.
# Allowed as soon as the resume exists (owner request, 2026-09-30); the answers
# help but are not a gate. Flockara sending an application itself
# (submission_queued) still requires review.
_SELF_SUBMITTED = {"submitted"}
TRANSITIONS: dict[str, set[str]] = {
    "saved": {"draft_created", "archived", "withdrawn"},
    "draft_created": {"tailoring_queued", "archived", "withdrawn"},
    "tailoring_queued": {"tailoring_in_progress", "tailoring_failed", "resume_ready", "draft_created", "withdrawn"},
    "tailoring_in_progress": {"resume_ready", "tailoring_failed", "draft_created", "withdrawn"},
    "tailoring_failed": {"tailoring_queued", "draft_created", "archived", "withdrawn"},
    "resume_ready": {"answers_needed", "ready_for_review", "archived", "withdrawn"} | _TAILOR | _SELF_SUBMITTED,
    "answers_needed": {"ready_for_review", "archived", "withdrawn"} | _TAILOR | _SELF_SUBMITTED,
    "ready_for_review": {"answers_needed", "reviewed", "archived", "withdrawn"} | _TAILOR | _SELF_SUBMITTED,
    "reviewed": {"ready_for_review", "answers_needed", "external_completion_required", "submission_queued",
                 "archived", "withdrawn"} | _TAILOR,
    "submission_queued": {"submission_in_progress", "reviewed", "withdrawn"},
    "submission_in_progress": {"submitted", "submission_uncertain", "external_completion_required", "reviewed"},
    "submission_uncertain": {"submitted", "reviewed", "external_completion_required"},
    "external_completion_required": {"submitted", "reviewed", "archived", "withdrawn"},
    "submitted": {"archived"},
    "withdrawn": {"draft_created", "archived"},
    # Reopen an archived application at the state it was archived from, or at the
    # start. Never straight into a submission state.
    "archived": {"saved", "draft_created", "tailoring_failed", "resume_ready", "answers_needed", "ready_for_review",
                 "reviewed", "external_completion_required", "withdrawn", "submitted"},
}

TERMINAL_FOR_EDITS = {"submitted", "archived", "withdrawn"}
# The resume exists and the person can apply (owner request, 2026-10-06: a finished batch showed nowhere).
READY_TO_APPLY = ("resume_ready", "answers_needed", "ready_for_review", "reviewed", "external_completion_required")
IN_FLIGHT = {"tailoring_queued", "tailoring_in_progress", "submission_queued", "submission_in_progress"}

LABELS = {
    "saved": "Saved", "draft_created": "Draft", "tailoring_queued": "Tailoring queued",
    "tailoring_in_progress": "Tailoring", "tailoring_failed": "Tailoring failed", "resume_ready": "Resume ready",
    "answers_needed": "Answers needed", "ready_for_review": "Ready for review", "reviewed": "Reviewed",
    "submission_queued": "Submission queued", "submission_in_progress": "Submitting", "submitted": "Submitted",
    "submission_uncertain": "Submission unclear", "external_completion_required": "Finish on the employer site",
    "withdrawn": "Withdrawn", "archived": "Archived",
}
# Colour is never the only signal: every state has text, and a tone for the chip.
# One tone per family, so the stages read apart at a glance: grey not started,
# blue tailoring, teal ready, amber needs you, violet sending, green sent, red
# problem, dim finished without sending.
TONES = {
    "saved": "plain", "draft_created": "plain",
    "tailoring_queued": "progress", "tailoring_in_progress": "progress",
    "resume_ready": "ready", "ready_for_review": "ready", "reviewed": "ready",
    "answers_needed": "warn", "external_completion_required": "warn",
    "submission_queued": "info", "submission_in_progress": "info",
    "submitted": "ok",
    "tailoring_failed": "bad", "submission_uncertain": "bad",
    "withdrawn": "muted", "archived": "muted",
}

assert set(TRANSITIONS) == set(STATES) and all(t <= set(STATES) for t in TRANSITIONS.values())


class IllegalTransition(Exception):
    pass


def check(from_state: str, to_state: str) -> None:
    if to_state not in TRANSITIONS.get(from_state, ()):
        raise IllegalTransition(f"{from_state} -> {to_state}")
