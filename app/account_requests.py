"""Self-serve account requests - pending until an admin (is_admin account)
approves them. See app/schema.sql's account_requests table for why this is
kept separate from the live `accounts` table.
"""

from __future__ import annotations

from datetime import datetime

from app import accounts
from app.db import get_connection


def create(label: str, username: str, email: str, password: str,
           resume_filename: str | None, resume_content: bytes | None,
           resume_mimetype: str | None) -> int:
    salt_b64, password_hash_b64 = accounts.hash_password(password)
    conn = get_connection()
    try:
        cur = conn.execute(
            """INSERT INTO account_requests
               (label, username, email, salt_b64, password_hash_b64,
                resume_filename, resume_content, resume_mimetype, status, requested_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)""",
            (label, username, email, salt_b64, password_hash_b64,
             resume_filename, resume_content, resume_mimetype, datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
        )
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def identifier_taken(username: str, email: str) -> bool:
    """True if username or email is already a live account or a still-pending
    request - checked before accepting a new request, case-insensitively."""
    conn = get_connection()
    try:
        if conn.execute(
            "SELECT 1 FROM accounts WHERE LOWER(username) = LOWER(?) OR (flockara_managed = 0 AND LOWER(email) = LOWER(?))",
            (username, email),
        ).fetchone():
            return True
        return bool(conn.execute(
            "SELECT 1 FROM account_requests WHERE status = 'pending' "
            "AND (LOWER(username) = LOWER(?) OR LOWER(email) = LOWER(?))",
            (username, email),
        ).fetchone())
    finally:
        conn.close()


def list_pending() -> list[dict]:
    conn = get_connection()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT id, label, username, email, resume_filename, requested_at "
            "FROM account_requests WHERE status = 'pending' ORDER BY requested_at"
        )]
    finally:
        conn.close()


def count_pending() -> int:
    """Just the count, for the dashboard's attention badge - no need to load
    every pending row's data just to show a number."""
    conn = get_connection()
    try:
        return conn.execute("SELECT COUNT(*) FROM account_requests WHERE status = 'pending'").fetchone()[0]
    finally:
        conn.close()


def get(request_id: int) -> dict | None:
    conn = get_connection()
    try:
        row = conn.execute("SELECT * FROM account_requests WHERE id = ?", (request_id,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def approve(request_id: int, reviewed_by: str, resume_slug: str, resume_json: str) -> str | None:
    """Creates the live account + resume + grant, marks the request approved.
    resume_json is the raw JSON text the admin pasted/built by hand - nothing
    here parses the uploaded file into it. Returns an error string, or None
    on success."""
    conn = get_connection()
    try:
        req = conn.execute(
            "SELECT * FROM account_requests WHERE id = ? AND status = 'pending'", (request_id,)
        ).fetchone()
        if not req:
            return "This request is no longer pending."
        if conn.execute("SELECT 1 FROM resumes WHERE slug = ?", (resume_slug,)).fetchone():
            return f"A resume with slug '{resume_slug}' already exists - pick a different one."
        if conn.execute("SELECT 1 FROM accounts WHERE slug = ?", (resume_slug,)).fetchone():
            return f"An account with slug '{resume_slug}' already exists - pick a different one."

        now = _now()
        conn.execute(
            "INSERT INTO resumes (slug, data_json, updated_at) VALUES (?, ?, ?)",
            (resume_slug, resume_json, now),
        )
        conn.execute(
            "INSERT INTO accounts (slug, label, username, salt_b64, password_hash_b64, created_at, email, is_admin) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 0)",
            (resume_slug, req["label"], req["username"], req["salt_b64"], req["password_hash_b64"], now, req["email"]),
        )
        conn.execute(
            "INSERT INTO account_resumes (account_slug, resume_slug) VALUES (?, ?)",
            (resume_slug, resume_slug),
        )
        # Clear the uploaded resume bytes once the request is decided. They
        # were kept indefinitely, so every applicant's resume file stayed in
        # the database forever; the live resume now exists in `resumes` and
        # the raw upload has no further purpose.
        conn.execute(
            "UPDATE account_requests SET status = 'approved', reviewed_at = ?, reviewed_by = ?, "
            "resume_content = NULL WHERE id = ?",
            (now, reviewed_by, request_id),
        )
        conn.commit()
        return None
    finally:
        conn.close()


def reject(request_id: int, reviewed_by: str, note: str = "") -> None:
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE account_requests SET status = 'rejected', reviewed_at = ?, reviewed_by = ?, review_note = ?, "
            "resume_content = NULL WHERE id = ? AND status = 'pending'",
            (_now(), reviewed_by, note, request_id),
        )
        conn.commit()
    finally:
        conn.close()


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")
