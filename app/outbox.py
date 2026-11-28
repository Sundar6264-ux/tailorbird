"""Durable outbox for account-lifecycle emails (Priority 0 reliability fix).

app/mailer.py's send_soon() fires a plain daemon thread with no record
anywhere: a brief SMTP outage, a bad password rotation, or the web process
restarting mid-send all silently lose the notification for good, with only
a log line (if that thread even got far enough to log one) to show it was
ever attempted. That is exactly the class of bug this closes - a signup
receipt, the admin alert for a new request, an approve/reject notice, or a
password reset link could all vanish while every screen the applicant or
admin sees implies the email went out.

enqueue_and_send_soon() is a drop-in replacement for mailer.send_soon() at
every account-lifecycle call site: a notification is written to
notification_outbox as 'pending' BEFORE anything tries to send it, so it
survives either failure mode above. It still fires an immediate background
attempt for the same snappy feel the old fire-and-forget call had; the
difference is that losing that attempt no longer loses the notification -
app/worker.py's retry_failed_notifications cron finds anything still
pending and keeps trying, with backoff, until it succeeds or MAX_ATTEMPTS
is exhausted.

Idempotent by construction: the atomic claim in _claim() (the same
UPDATE-then-check-rowcount idiom as app/idempotency.py's claim()) means the
immediate send attempt and a cron tick that happens to land in the same
window can never both actually call mailer.send() for the same row - one
wins the claim, the other sees rowcount 0 and does nothing.
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta

from app import mailer
from app.db import get_connection

_log = logging.getLogger("tailorbird.outbox")

MAX_ATTEMPTS = 8
# A row can only be stuck in 'sending' if the process died between _claim()
# and _finish() (a hard kill mid-SMTP-call - _finish always runs for a plain
# exception). Anything claimed longer ago than this is safe to hand back to
# the pending queue rather than left stuck forever.
_STALE_SENDING_MINUTES = 15


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def enqueue(to_email: str, subject: str, body: str, *, reply_to: str | None = None,
            brand: str = "tailorbird") -> int:
    """Persist a notification as 'pending', ready to send immediately. This
    is the durability this whole module exists for - call it (or
    enqueue_and_send_soon) BEFORE any other code assumes the email is on its
    way. Returns the outbox row id."""
    now = _now()
    conn = get_connection()
    try:
        cur = conn.execute(
            "INSERT INTO notification_outbox "
            "(to_email, subject, body, reply_to, brand, created_at, status, attempts, next_attempt_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, ?)",
            (to_email, subject, body, reply_to, brand, now, now),
        )
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def _claim(conn, row_id: int) -> bool:
    cur = conn.execute(
        "UPDATE notification_outbox SET status = 'sending', claimed_at = ? "
        "WHERE id = ? AND status = 'pending'",
        (_now(), row_id),
    )
    conn.commit()
    return cur.rowcount > 0


def _finish(row_id: int, ok: bool, error: str | None) -> str:
    conn = get_connection()
    try:
        if ok:
            conn.execute(
                "UPDATE notification_outbox SET status = 'sent', sent_at = ?, last_error = NULL WHERE id = ?",
                (_now(), row_id),
            )
            conn.commit()
            return "sent"
        row = conn.execute("SELECT attempts FROM notification_outbox WHERE id = ?", (row_id,)).fetchone()
        attempts = (row["attempts"] if row else 0) + 1
        # Backoff: 2, 4, 8, 16... minutes, capped at 3 hours - fast enough to
        # ride out a brief SMTP hiccup, patient enough not to hammer a real
        # outage every few seconds. MAX_ATTEMPTS failures (roughly 4 hours of
        # retrying) and it's marked 'dead' rather than retried forever.
        delay_minutes = min(2 ** attempts, 180)
        next_attempt = (datetime.now() + timedelta(minutes=delay_minutes)).strftime("%Y-%m-%d %H:%M:%S")
        status = "dead" if attempts >= MAX_ATTEMPTS else "pending"
        conn.execute(
            "UPDATE notification_outbox SET status = ?, attempts = ?, last_error = ?, "
            "next_attempt_at = ? WHERE id = ?",
            (status, attempts, error, next_attempt, row_id),
        )
        conn.commit()
        return status
    finally:
        conn.close()


def _send_one(row_id: int, to_email: str, subject: str, body: str,
              reply_to: str | None, brand: str) -> str:
    conn = get_connection()
    try:
        claimed = _claim(conn, row_id)
    finally:
        conn.close()
    if not claimed:
        return "skipped"  # already sending, already sent, or already dead
    try:
        mailer.send(to_email, subject, body, reply_to=reply_to, brand=brand)
    except Exception as e:  # noqa: BLE001 - recorded, never silently swallowed
        _log.warning("outbox: send failed for row %s (%r): %r", row_id, subject, e)
        return _finish(row_id, False, str(e)[:500])
    return _finish(row_id, True, None)


def enqueue_and_send_soon(to_email: str, subject: str, body: str,
                           reply_to: str | None = None, brand: str = "tailorbird") -> int:
    """Drop-in replacement for mailer.send_soon() at every account-lifecycle
    call site: same instant return and background delivery, but durable -
    see the module docstring."""
    row_id = enqueue(to_email, subject, body, reply_to=reply_to, brand=brand)
    threading.Thread(
        target=_send_one, args=(row_id, to_email, subject, body, reply_to, brand),
        name="outbox-send", daemon=True,
    ).start()
    return row_id


def _reclaim_stale_sending(conn) -> int:
    cutoff = (datetime.now() - timedelta(minutes=_STALE_SENDING_MINUTES)).strftime("%Y-%m-%d %H:%M:%S")
    cur = conn.execute(
        "UPDATE notification_outbox SET status = 'pending', next_attempt_at = ?, claimed_at = NULL "
        "WHERE status = 'sending' AND claimed_at < ?",
        (_now(), cutoff),
    )
    conn.commit()
    return cur.rowcount


def sweep_pending(limit: int = 50) -> dict:
    """Retry every due notification - called by app/worker.py's
    retry_failed_notifications cron. Reclaims anything stuck in 'sending'
    from a dead process first, then attempts anything 'pending' whose
    next_attempt_at has arrived, oldest first, capped at `limit` per tick so
    one large backlog can't make the cron tick run long."""
    conn = get_connection()
    try:
        reclaimed = _reclaim_stale_sending(conn)
        rows = conn.execute(
            "SELECT id, to_email, subject, body, reply_to, brand FROM notification_outbox "
            "WHERE status = 'pending' AND next_attempt_at <= ? ORDER BY next_attempt_at LIMIT ?",
            (_now(), limit),
        ).fetchall()
    finally:
        conn.close()
    result = {"reclaimed": reclaimed, "checked": len(rows), "sent": 0, "retrying": 0, "dead": 0}
    for row in rows:
        outcome = _send_one(row["id"], row["to_email"], row["subject"], row["body"],
                             row["reply_to"], row["brand"])
        if outcome == "sent":
            result["sent"] += 1
        elif outcome == "dead":
            result["dead"] += 1
        elif outcome == "pending":
            result["retrying"] += 1
    return result
