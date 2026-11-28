"""Server-side guard against double-submitted runs (Priority 0 reliability
fix). Before this, the only defence against a double-clicked submit button,
a browser retrying a slow POST, or a bfcache resume of the intake page was
client-side (intake.html's hx-disabled-elt plus a `submitted` Alpine flag),
which a slow network, a second tab, or a raw retried request bypasses
entirely - each bypass mints a fresh request_id and pays for the batch twice.

The intake form now generates one random token per page load and resends it
on every retry of the same click. `claim()` is a single atomic INSERT against
submission_tokens.token (PRIMARY KEY), so of two concurrent requests carrying
the same token, exactly one gets "claimed" and the other gets "duplicate" -
no read-then-write race.

Fails open: no token (an old cached page, or a direct script/curl call) means
"claimed", never a block. This is a reliability safety net for a form that
already requires a real session, not an authorization boundary.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta
from typing import Optional

from app.db import get_connection


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def payload_hash(*, account_slug: Optional[str], resume_slug: str, to_email: str,
                  instant: bool, cache_choice: Optional[str],
                  panel_values: dict, jobs: list[tuple[str, str]]) -> str:
    """A hash of everything that determines what the submission WOULD do, so
    a token accidentally reused for a genuinely different submission (a
    second real click after editing the form, on a page that somehow kept
    the same token) is detected as a mismatch rather than silently treated
    as the same request. jobs is (stem, jd_text) pairs in submitted order -
    not sorted, since job order is itself meaningful (naming, tracker rows)."""
    material = {
        "account_slug": account_slug,
        "resume_slug": resume_slug,
        "to_email": to_email,
        "instant": instant,
        "cache_choice": cache_choice,
        "panel_values": panel_values,
        "jobs": jobs,
    }
    blob = json.dumps(material, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def claim(token: str, account_slug: Optional[str], payload_hash_value: str) -> tuple[str, Optional[str]]:
    """Try to claim `token` for this submission attempt.

    Returns (status, request_id):
      "claimed"          - first time this token has been seen; proceed with
                            the submission, then call attach_request_id().
      "duplicate"        - this token was already claimed with the SAME
                            payload; request_id is the earlier attempt's run
                            if it has finished being created yet, else None
                            (a genuine near-simultaneous race - the original
                            request is still between claim() and
                            attach_request_id()).
      "payload_mismatch" - this token was already claimed with a DIFFERENT
                            payload (stale token reused for a new click);
                            the caller should ask for a page refresh rather
                            than either silently resubmit or silently block.
    """
    if not token:
        return ("claimed", None)
    conn = get_connection()
    try:
        cur = conn.execute(
            "INSERT INTO submission_tokens (token, account_slug, payload_hash, request_id, created_at) "
            "VALUES (?, ?, ?, NULL, ?) ON CONFLICT(token) DO NOTHING",
            (token, account_slug, payload_hash_value, _now()),
        )
        conn.commit()
        if cur.rowcount:
            return ("claimed", None)
        row = conn.execute(
            "SELECT payload_hash, request_id FROM submission_tokens WHERE token = ?",
            (token,),
        ).fetchone()
        if row is None:
            # Vanishingly unlikely (purged between the failed INSERT and this
            # SELECT) - treat as claimable rather than blocking a real submit.
            return ("claimed", None)
        if row["payload_hash"] != payload_hash_value:
            return ("payload_mismatch", None)
        return ("duplicate", row["request_id"])
    finally:
        conn.close()


def attach_request_id(token: str, request_id: str) -> None:
    """Record which run a claimed token produced, so a genuinely concurrent
    duplicate request (the "duplicate" / request_id=None race window) can be
    told to poll rather than told nothing at all. No-op for an empty token."""
    if not token:
        return
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE submission_tokens SET request_id = ? WHERE token = ?",
            (request_id, token),
        )
        conn.commit()
    finally:
        conn.close()


def purge_old(older_than_days: int = 7) -> int:
    """Bound the table's size, mirroring app/worker.py's purge_deleted_jobs
    cron pattern. A token is only ever needed for the few seconds between one
    page's submit attempts, so 7 days is generous, not load-bearing."""
    cutoff = (datetime.now() - timedelta(days=older_than_days)).strftime("%Y-%m-%d %H:%M:%S")
    conn = get_connection()
    try:
        cur = conn.execute("DELETE FROM submission_tokens WHERE created_at < ?", (cutoff,))
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()
