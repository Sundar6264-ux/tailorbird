"""Tell Job Portal what became of a job the person sent to Tailorbird, so the job card there
shows In queue, Tailoring, Tailored, Failed or Applied. Best effort over the signed back
channel: a failure is queued and retried, and never affects the application itself."""

from __future__ import annotations

import logging
import threading

from app.identity import backchannel, store as id_store

_log = logging.getLogger("tailorbird.jp_sync")
ASYNC = True          # tests switch this off so the call happens inline

STATE_TO_STATUS = {
    "draft_created": "queued", "tailoring_queued": "tailoring", "tailoring_in_progress": "tailoring",
    "tailoring_failed": "failed", "resume_ready": "ready", "answers_needed": "ready", "ready_for_review": "ready",
    "reviewed": "ready", "external_completion_required": "ready", "submission_queued": "ready",
    "submission_in_progress": "ready", "submission_uncertain": "ready", "submitted": "applied",
    "withdrawn": "removed", "archived": "removed",
}


def push(application: dict | None) -> None:
    try:
        if not application or not str(application.get("source_ref") or "").isdigit():
            return
        status = STATE_TO_STATUS.get(application["state"])
        link = id_store.get_link(application["identity_id"], "jobportal")
        if not status or not link:
            return
        payload = {"user": link["legacy_user_id"], "posting": int(application["source_ref"]), "status": status}
        if ASYNC:
            threading.Thread(target=backchannel.notify_jobportal, args=("job_status", payload), daemon=True, name="jp-sync").start()
        else:
            backchannel.notify_jobportal("job_status", payload)
    except Exception:  # noqa: BLE001 - never let a status push break the workflow
        _log.warning("job status push failed", exc_info=True)
