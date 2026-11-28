"""Keep the Workspace board and Tailorbird's application tracker telling the
same story about one job.

They are two views of the same application with two different vocabularies, and
until 2026-09-24 neither told the other anything: marking a job applied in
Tailorbird left the Workspace showing "Ready to review", and submitting it in
the Workspace left the tracker showing "Not applied" (owner report).

They only overlap at one point. The Workspace tracks the work up to sending
(`states.STATES`, ending at `submitted`); the tracker continues afterwards
(`not_applied` -> `applied` -> `interview` -> `offer` -> `rejected`). So the rule
is simple in both directions and never destructive:

  Workspace `submitted`  -> tracker `applied`, but only while the tracker still
                            says `not_applied`, so a later stage is never undone
  Workspace `withdrawn`  -> tracker `withdrawn`, same rule
  tracker applied or any
  stage after it         -> Workspace `submitted`, when that transition is legal

Deletes follow too (owner request, 2026-10-05: "can you pls make them sync"), each to the other side's
reversible form, so a delete on one board never destroys anything on the other:

  Workspace delete       -> tracker row moves to Recently deleted (restorable for
                            runs.DELETED_RETENTION_DAYS, then purged as usual)
  tracker delete         -> Workspace application archived (Reopen brings it back)
  tracker restore        -> Workspace application reopened, if the tracker archived it

Archiving in the Workspace is not mirrored: it can last forever, and the tracker's
only hide is a delete that purges after a week.

A sync failure never breaks the thing that triggered it: every entry point is
best effort and logs rather than raises.
"""

from __future__ import annotations

import logging

from app.db import get_connection

_log = logging.getLogger("tailorbird.workspace.board_sync")

# A tracker status that means the person has applied.
APPLIED_STATUSES = ("applied", "interview", "offer", "rejected")
_FROM_STATE = {"submitted": "applied", "withdrawn": "withdrawn"}


def tracker_from_workspace(application: dict) -> bool:
    """The Workspace moved; tell the tracker. Returns True when a row changed."""
    status = _FROM_STATE.get(application.get("state") or "")
    if not status or not application.get("run_request_id") or not application.get("run_job_stem"):
        return False
    try:
        conn = get_connection()
        try:
            cur = conn.execute(
                "UPDATE run_jobs SET application_status = ?, status_updated_at = datetime('now') "
                "WHERE request_id = ? AND stem = ? AND application_status = 'not_applied' AND deleted_at IS NULL",
                (status, application["run_request_id"], application["run_job_stem"]))
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - a status mirror never breaks a transition
        _log.warning("could not mirror %s to the tracker", application.get("id"), exc_info=True)
        return False


def workspace_from_tracker(job_id: int, status: str) -> bool:
    """The tracker moved; tell the Workspace. Returns True when an application moved."""
    if status not in APPLIED_STATUSES:
        return False
    try:
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT a.id, a.state, a.version FROM run_jobs j "
                "JOIN application a ON a.run_request_id = j.request_id AND a.run_job_stem = j.stem "
                "WHERE j.id = ?", (job_id,)).fetchone()
        finally:
            conn.close()
        if row is None or row["state"] == "submitted":
            return False
        from app.workspace import applications as apps, states
        # The legal way in. From "reviewed" the machine goes through
        # external_completion_required, which is exactly what happened: the
        # person finished the application on the employer's own site.
        path = ["submitted"]
        if "submitted" not in states.TRANSITIONS.get(row["state"], set()):
            if "external_completion_required" in states.TRANSITIONS.get(row["state"], set()):
                path = ["external_completion_required", "submitted"]
            else:
                # Still being tailored, or archived: there is no honest step from
                # here, so leave it alone rather than force one.
                return False
        app = {"id": row["id"], "version": row["version"]}
        for state in path:
            moved = apps.transition(app["id"], state, expected_version=app["version"], actor="tracker",
                                    kind="state_change", note="marked applied in the Tailorbird tracker")
            app = {"id": moved["id"], "version": moved["version"]}
        return True
    except Exception:  # noqa: BLE001
        _log.warning("could not mirror job %s to the Workspace", job_id, exc_info=True)
        return False


_ARCHIVED_BY = "tracker"          # the actor on an archive this module made, so a restore can undo only that


def tracker_deleted_from_workspace(application: dict) -> bool:
    """The Workspace deleted the application; move its tracker row to Recently deleted."""
    if not application or not application.get("run_request_id") or not application.get("run_job_stem"):
        return False
    try:
        conn = get_connection()
        try:
            cur = conn.execute(
                "UPDATE run_jobs SET deleted_at = datetime('now') "
                "WHERE request_id = ? AND stem = ? AND deleted_at IS NULL",
                (application["run_request_id"], application["run_job_stem"]))
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - the Workspace delete already happened
        _log.warning("could not mirror the delete of %s to the tracker", application.get("id"), exc_info=True)
        return False


def _application_for(job_id: int):
    conn = get_connection()
    try:
        return conn.execute(
            "SELECT a.id, a.state, a.version FROM run_jobs j "
            "JOIN application a ON a.run_request_id = j.request_id AND a.run_job_stem = j.stem "
            "WHERE j.id = ?", (job_id,)).fetchone()
    finally:
        conn.close()


def workspace_archived_from_tracker(job_id: int) -> bool:
    """The tracker deleted a job; archive its Workspace application (reversible)."""
    try:
        row = _application_for(job_id)
        if row is None or row["state"] == "archived":
            return False
        from app.workspace import applications as apps, states
        if "archived" not in states.TRANSITIONS.get(row["state"], set()):
            return False          # still tailoring or mid-submission: no honest archive from here
        apps.transition(row["id"], "archived", expected_version=row["version"], actor=_ARCHIVED_BY, kind="archived",
                        note="deleted in the Tailorbird tracker", archived_from_state=row["state"])
        return True
    except Exception:  # noqa: BLE001
        _log.warning("could not archive the Workspace application of job %s", job_id, exc_info=True)
        return False


def workspace_reopened_from_tracker(job_id: int) -> bool:
    """The tracker restored a job; reopen its Workspace application if the tracker archived it."""
    try:
        row = _application_for(job_id)
        if row is None or row["state"] != "archived":
            return False
        conn = get_connection()
        try:
            last = conn.execute("SELECT actor FROM application_event WHERE application_id = ? AND to_state = 'archived' "
                                "ORDER BY id DESC LIMIT 1", (row["id"],)).fetchone()
            identity = conn.execute("SELECT identity_id FROM application WHERE id = ?", (row["id"],)).fetchone()
        finally:
            conn.close()
        if not last or last["actor"] != _ARCHIVED_BY:
            return False          # archived by the person in the Workspace: theirs to reopen
        from app.workspace import applications as apps
        apps.reopen(row["id"], identity["identity_id"], row["version"])
        return True
    except Exception:  # noqa: BLE001
        _log.warning("could not reopen the Workspace application of job %s", job_id, exc_info=True)
        return False
