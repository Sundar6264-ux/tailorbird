"""Applications: creation from a Job Portal intake, listing, the guarded state
transition, the timeline and the user actions. Every write that changes an
application bumps its version, and callers pass the version they saw, so two tabs
cannot silently overwrite each other."""

from __future__ import annotations

import re

import json
import sqlite3
import uuid

from app.db import get_connection
from app.identity import events, security as sec
from app.workspace import board_sync, jp_sync, snapshots, states

INTAKE_TTL = 1800


class StaleVersion(Exception):
    """The application changed since the caller loaded it."""


class NotFound(Exception):
    pass


# --- intake staging -----------------------------------------------------------------

def stage_intake(identity_id: str, source_product: str, job: dict) -> str:
    iid = "in_" + uuid.uuid4().hex
    conn = get_connection()
    try:
        conn.execute("INSERT INTO job_intake (id, identity_id, source_product, payload_json, created_at, expires_at) "
                     "VALUES (?, ?, ?, ?, ?, ?)",
                     (iid, identity_id, source_product, json.dumps(job), sec.iso(), sec.in_seconds(INTAKE_TTL)))
        conn.execute("DELETE FROM job_intake WHERE expires_at < ?", (sec.iso(sec.now().replace(year=sec.now().year - 1)),))
        conn.commit()
    finally:
        conn.close()
    return iid


def get_intake(intake_id: str, identity_id: str) -> dict | None:
    """The staged job, only for the identity it was staged for and only while fresh."""
    conn = get_connection()
    try:
        r = conn.execute("SELECT * FROM job_intake WHERE id = ? AND identity_id = ?", (intake_id, identity_id)).fetchone()
    finally:
        conn.close()
    if r is None:
        return None
    d = dict(r)
    d["job"] = json.loads(d["payload_json"])
    d["expired"] = d["expires_at"] <= sec.iso()
    return d


# --- reads --------------------------------------------------------------------------------

_SELECT = ("SELECT a.*, s.employer, s.title, s.location, s.workplace_type, s.salary_text, s.source_url, s.ats_provider, "
           "s.dedupe_key, s.snapshot_hash, s.captured_at, s.form_schema_json, s.normalized_description FROM application a JOIN job_snapshot s ON s.id = a.snapshot_id ")

# What is waiting on the person comes first (owner request, 2026-09-30): a
# resume is ready and the application is not sent yet, then work still in
# Tailorbird, then drafts and failures, then everything already finished.
READY_STATES = ("resume_ready", "answers_needed", "ready_for_review", "reviewed", "external_completion_required")
_READY_RANK = ("CASE WHEN a.state IN ('" + "', '".join(READY_STATES) + "') THEN 0"
               " WHEN a.state IN ('tailoring_queued', 'tailoring_in_progress', 'submission_queued',"
               " 'submission_in_progress', 'submission_uncertain') THEN 1"
               " WHEN a.state IN ('saved', 'draft_created', 'tailoring_failed') THEN 2 ELSE 3 END")

SORTS = {
    "ready": _READY_RANK + ", a.created_at DESC",
    "newest": "a.created_at DESC",
    "deadline": "(a.deadline IS NULL), a.deadline ASC, a.created_at DESC",
    "fit": "(a.fit_score IS NULL), a.fit_score DESC, a.created_at DESC",
    "status": "a.state ASC, a.updated_at DESC",
}


def get(app_id: str, identity_id: str) -> dict | None:
    conn = get_connection()
    try:
        r = conn.execute(_SELECT + "WHERE a.id = ? AND a.identity_id = ?", (app_id, identity_id)).fetchone()
        return dict(r) if r else None
    finally:
        conn.close()


def _list_where(identity_id: str, state: str, q: str) -> tuple[list[str], list]:
    where, args = ["a.identity_id = ?"], [identity_id]
    if state == "active":
        where.append("a.state NOT IN ('archived', 'withdrawn', 'submitted')")
    elif state == "ready":
        where.append("a.state IN (" + ",".join("?" * len(states.READY_TO_APPLY)) + ")"); args.extend(states.READY_TO_APPLY)
    elif state == "followup":
        # Outreach with its one follow-up due today or earlier (2026-11-03).
        from app.workspace import outreach
        where.append("a.id IN (SELECT application_id FROM application_outreach WHERE follow_up_due IS NOT NULL "
                     "AND follow_up_due <= ?)"); args.append(outreach.today().isoformat())
    elif state in states.STATES:
        where.append("a.state = ?"); args.append(state)
    elif not state:
        where.append("a.state <> 'archived'")
    # Word by word, in any order, punctuation ignored (2026-09-30): "backend ai"
    # finds "Backend Engineer, AI" at any employer, and "full stack" finds
    # "Full-Stack". Each word must appear in the employer or the title.
    for word in re.findall(r"[a-z0-9+#]+", q.lower())[:8]:
        like = "% " + word + "%"                # a word that starts with it: "ai" is not "detail"
        where.append("(' ' || LOWER(REPLACE(REPLACE(REPLACE(REPLACE(s.employer || ' ' || s.title, '-', ' '), ',', ' '),"
                     " '(', ' '), '/', ' ')) LIKE ?)")
        args.append(like)
    return where, args


def list_for(identity_id: str, *, state: str = "", q: str = "", sort: str = "newest", limit: int = 100,
             offset: int = 0) -> list[dict]:
    where, args = _list_where(identity_id, state, q)
    conn = get_connection()
    try:
        rows = conn.execute(_SELECT + "WHERE " + " AND ".join(where) + " ORDER BY " + SORTS.get(sort, SORTS["newest"])
                            + " LIMIT ? OFFSET ?", args + [limit, max(0, offset)]).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def count_for(identity_id: str, *, state: str = "", q: str = "") -> int:
    """How many applications list_for would return with no limit, for paging."""
    where, args = _list_where(identity_id, state, q)
    conn = get_connection()
    try:
        return conn.execute("SELECT COUNT(*) FROM application a JOIN job_snapshot s ON s.id = a.snapshot_id WHERE "
                            + " AND ".join(where), args).fetchone()[0]
    finally:
        conn.close()


def next_ready(identity_id: str, exclude_id: str) -> dict | None:
    """The next application whose resume is ready and that is not sent yet, in
    the list's own "ready" order, for moving on after "I submitted it"."""
    conn = get_connection()
    try:
        r = conn.execute(_SELECT + "WHERE a.identity_id = ? AND a.id <> ? AND a.state IN ("
                         + ", ".join("?" * len(READY_STATES)) + ") ORDER BY a.created_at DESC LIMIT 1",
                         (identity_id, exclude_id, *READY_STATES)).fetchone()
        return dict(r) if r else None
    finally:
        conn.close()


def counts(identity_id: str) -> dict[str, int]:
    conn = get_connection()
    try:
        return {r["state"]: r["n"] for r in conn.execute(
            "SELECT state, COUNT(*) n FROM application WHERE identity_id = ? GROUP BY state", (identity_id,))}
    finally:
        conn.close()


def timeline(app_id: str) -> list[dict]:
    conn = get_connection()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT occurred_at, from_state, to_state, kind, actor, note FROM application_event "
            "WHERE application_id = ? ORDER BY id DESC", (app_id,))]
    finally:
        conn.close()


def find_duplicate(identity_id: str, dedupe_key: str, resume_slug: str) -> dict | None:
    conn = get_connection()
    try:
        r = conn.execute(_SELECT + "WHERE a.identity_id = ? AND s.dedupe_key = ? AND a.base_resume_slug = ? "
                         "ORDER BY a.created_at DESC LIMIT 1", (identity_id, dedupe_key, resume_slug)).fetchone()
        return dict(r) if r else None
    finally:
        conn.close()


# --- writes ---------------------------------------------------------------------------------

def _event(conn, app_id, from_state, to_state, kind, actor, note=""):
    conn.execute("INSERT INTO application_event (application_id, occurred_at, from_state, to_state, kind, actor, note) "
                 "VALUES (?, ?, ?, ?, ?, ?, ?)", (app_id, sec.iso(), from_state, to_state, kind, actor, note[:200]))


def _source_ref(job: dict) -> str | None:
    v = str(job.get("source_ref") or "").strip()
    return v if v.isdigit() and len(v) <= 12 else None


def create_from_intake(identity_id: str, intake_id: str, resume_slug: str, resume_label: str,
                       *, force_new: bool = False, note: str = "Sent from Job Portal") -> dict:
    """Returns {"application": dict, "status": "created" | "existing" | "duplicate"}.

    Idempotent: confirming the same intake twice (a double click, a refresh) returns
    the application the first confirmation made. A repeat of the same job with the
    same resume, from a different intake, is reported as a duplicate unless the person
    explicitly asks for another version."""
    intake = get_intake(intake_id, identity_id)
    if intake is None:
        raise NotFound("intake")
    conn = get_connection()
    try:
        prior = conn.execute("SELECT id FROM application WHERE intake_id = ?", (intake_id,)).fetchone()
    finally:
        conn.close()
    if prior:
        return {"application": get(prior["id"], identity_id), "status": "existing"}
    if intake["expired"]:
        raise NotFound("expired")
    job, reason = snapshots.clean_job(intake["job"])
    if job is None:
        raise ValueError(reason)
    dup = find_duplicate(identity_id, snapshots.dedupe_key(identity_id, job), resume_slug)
    if dup and not force_new:
        return {"application": dup, "status": "duplicate", "job_changed": dup["snapshot_hash"] != snapshots.content_hash(job)}
    snapshot_id = snapshots.create(identity_id, job)
    app_id = "app_" + uuid.uuid4().hex
    now = sec.iso()
    conn = get_connection()
    try:
        try:
            conn.execute(
                "INSERT INTO application (id, identity_id, snapshot_id, base_resume_slug, base_resume_label, state, "
                "created_at, updated_at, duplicate_of, intake_id, source_ref) VALUES (?, ?, ?, ?, ?, 'draft_created', ?, ?, ?, ?, ?)",
                (app_id, identity_id, snapshot_id, resume_slug, resume_label[:120], now, now,
                 dup["id"] if dup else None, intake_id, _source_ref(intake["job"])))
        except sqlite3.IntegrityError:
            conn.rollback()      # a simultaneous confirmation of the same intake won
            r = conn.execute("SELECT id FROM application WHERE intake_id = ?", (intake_id,)).fetchone()
            return {"application": get(r["id"], identity_id), "status": "existing"}
        _event(conn, app_id, None, "draft_created", "created", "user", note)
        conn.execute("UPDATE job_intake SET consumed_at = ? WHERE id = ?", (now, intake_id))
        conn.commit()
    finally:
        conn.close()
    events.record(events.APPLICATION_DRAFT_CREATED, identity_id=identity_id, application_id=app_id)
    events.record(events.JOB_SENT_TO_TAILORBIRD, identity_id=identity_id, application_id=app_id)
    created = get(app_id, identity_id)
    jp_sync.push(created)
    return {"application": created, "status": "created"}


def transition(app_id: str, to_state: str, *, expected_version: int | None, actor: str = "system",
               kind: str = "state_change", note: str = "", **fields) -> dict:
    """Move an application, atomically, if the move is legal and nobody else got
    there first. `fields` are extra columns to set in the same write."""
    allowed = {"run_request_id", "run_job_stem", "tailored_pdf", "fit_score", "fit_verdict", "validation_warnings",
               "last_error_code", "safe_message", "archived_from_state", "reviewed_at", "reviewed_version",
               "artifact_generation", "deadline"}
    if set(fields) - allowed:
        raise ValueError("unknown field")
    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT state, version, identity_id FROM application WHERE id = ?", (app_id,)).fetchone()
        if row is None:
            raise NotFound(app_id)
        if expected_version is not None and row["version"] != expected_version:
            raise StaleVersion(app_id)
        states.check(row["state"], to_state)
        sets = ", ".join(f"{k} = ?" for k in fields)
        conn.execute(f"UPDATE application SET state = ?, version = version + 1, updated_at = ?"
                     f"{', ' + sets if sets else ''} WHERE id = ?", [to_state, sec.iso(), *fields.values(), app_id])
        _event(conn, app_id, row["state"], to_state, kind, actor, note)
        conn.commit()
        out = get(app_id, row["identity_id"])
        if row["state"] != to_state:
            jp_sync.push(out)
            # Tailorbird's own tracker shows the same job; keep the two boards
            # telling the same story (app/workspace/board_sync.py).
            board_sync.tracker_from_workspace(out)
        return out
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def set_deadline(app_id: str, identity_id: str, expected_version: int, deadline: str | None) -> dict:
    conn = get_connection()
    try:
        cur = conn.execute("UPDATE application SET deadline = ?, version = version + 1, updated_at = ? "
                           "WHERE id = ? AND identity_id = ? AND version = ?",
                           (deadline, sec.iso(), app_id, identity_id, expected_version))
        if cur.rowcount != 1:
            raise StaleVersion(app_id)
        _event(conn, app_id, None, None, "deadline_set", "user", deadline or "cleared")
        conn.commit()
    finally:
        conn.close()
    return get(app_id, identity_id)


def archive(app_id: str, identity_id: str, expected_version: int) -> dict:
    a = get(app_id, identity_id)
    if a is None:
        raise NotFound(app_id)
    return transition(app_id, "archived", expected_version=expected_version, actor="user", kind="archived",
                      archived_from_state=a["state"])


def reopen(app_id: str, identity_id: str, expected_version: int) -> dict:
    """From archived: back to where it was archived from, else the draft. From
    withdrawn: back to a draft."""
    a = get(app_id, identity_id)
    if a is None:
        raise NotFound(app_id)
    if a["state"] == "withdrawn":
        return transition(app_id, "draft_created", expected_version=expected_version, actor="user", kind="reopened")
    target = a["archived_from_state"] if a["archived_from_state"] in states.TRANSITIONS["archived"] else "draft_created"
    if target in ("submitted",):
        target = "submitted"
    return transition(app_id, target, expected_version=expected_version, actor="user", kind="reopened")


def delete(app_id: str, identity_id: str) -> bool:
    """Real delete: the application, its timeline and answers go; the snapshot goes
    too when nothing else uses it. Tailorbird's own run record is left alone."""
    a = get(app_id, identity_id)
    if a is None:
        return False
    conn = get_connection()
    try:
        conn.execute("DELETE FROM application WHERE id = ? AND identity_id = ?", (app_id, identity_id))
        if not conn.execute("SELECT 1 FROM application WHERE snapshot_id = ?", (a["snapshot_id"],)).fetchone():
            conn.execute("DELETE FROM job_snapshot WHERE id = ?", (a["snapshot_id"],))
        conn.commit()
    finally:
        conn.close()
    jp_sync.push({**a, "state": "archived"})          # the job card in Job Portal drops its badge
    board_sync.tracker_deleted_from_workspace(a)      # and Tailorbird's tracker row goes to Recently deleted
    return True
