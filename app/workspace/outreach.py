"""Outreach logged against an application (added 2026-11-03).

Who Soma contacted about a job, on which channel, and when the one follow-up is due.
The outreach playbook allows one follow-up 5 to 7 days after the first message, then
stop, so a row is "due" from day 6 until the follow-up is sent or the person replies.
Every change also lands on the application's timeline. Dates are calendar days in
Pacific time, where Soma lives.
"""

from __future__ import annotations

import secrets
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from app.db import get_connection

CHANNELS = {"linkedin": "LinkedIn", "email": "Email", "other": "Other"}
FOLLOW_UP_AFTER_DAYS = 6
_TZ = ZoneInfo("America/Los_Angeles")


def today() -> date:
    return datetime.now(_TZ).date()


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _event(conn, app_id: str, kind: str, note: str) -> None:
    conn.execute("INSERT INTO application_event (application_id, occurred_at, from_state, to_state, kind, actor, note) "
                 "VALUES (?, ?, NULL, NULL, ?, 'user', ?)", (app_id, _now(), kind, note))


def log(application: dict, identity_id: str, person: str, channel: str, note: str = "",
        sent_on: date | None = None) -> dict:
    person, note = person.strip()[:120], note.strip()[:2000]
    if not person:
        raise ValueError("Say who you contacted.")
    if channel not in CHANNELS:
        raise ValueError("Pick LinkedIn, Email or Other.")
    sent = sent_on or today()
    if sent > today():
        raise ValueError("The date sent can't be in the future.")
    row = {"id": "out_" + secrets.token_hex(8), "application_id": application["id"], "identity_id": identity_id,
           "person": person, "channel": channel, "note": note, "sent_on": sent.isoformat(),
           "follow_up_due": (sent + timedelta(days=FOLLOW_UP_AFTER_DAYS)).isoformat(), "created_at": _now()}
    conn = get_connection()
    try:
        conn.execute("INSERT INTO application_outreach (id, application_id, identity_id, person, channel, note, sent_on, "
                     "follow_up_due, created_at) VALUES (:id, :application_id, :identity_id, :person, :channel, :note, "
                     ":sent_on, :follow_up_due, :created_at)", row)
        _event(conn, application["id"], "outreach sent", f"{CHANNELS[channel]} to {person}")
        conn.commit()
    finally:
        conn.close()
    return row


def _get(outreach_id: str, application_id: str, identity_id: str) -> dict | None:
    conn = get_connection()
    try:
        r = conn.execute("SELECT * FROM application_outreach WHERE id = ? AND application_id = ? AND identity_id = ?",
                         (outreach_id, application_id, identity_id)).fetchone()
        return dict(r) if r else None
    finally:
        conn.close()


def _close(outreach_id: str, application_id: str, identity_id: str, column: str, kind: str) -> dict | None:
    """Mark the follow-up sent or the reply received. Either one ends the follow-up."""
    o = _get(outreach_id, application_id, identity_id)
    if o is None:
        return None
    if o[column]:
        return o                                   # already recorded: a double tap changes nothing
    conn = get_connection()
    try:
        conn.execute(f"UPDATE application_outreach SET {column} = ?, follow_up_due = NULL WHERE id = ?",
                     (today().isoformat(), outreach_id))
        _event(conn, application_id, kind, f"{CHANNELS.get(o['channel'], o['channel'])}, {o['person']}")
        conn.commit()
    finally:
        conn.close()
    return _get(outreach_id, application_id, identity_id)


def followed_up(outreach_id: str, application_id: str, identity_id: str) -> dict | None:
    return _close(outreach_id, application_id, identity_id, "followed_up_on", "follow-up sent")


def replied(outreach_id: str, application_id: str, identity_id: str) -> dict | None:
    return _close(outreach_id, application_id, identity_id, "replied_on", "reply received")


def for_application(application_id: str) -> list[dict]:
    conn = get_connection()
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM application_outreach WHERE application_id = ? ORDER BY sent_on, created_at", (application_id,))]
    finally:
        conn.close()
    t = today().isoformat()
    for r in rows:
        r["due_now"] = bool(r["follow_up_due"]) and r["follow_up_due"] <= t
        r["channel_label"] = CHANNELS.get(r["channel"], r["channel"])
    return rows


def summary(identity_id: str) -> dict[str, dict]:
    """Per application id: how many people were contacted, and whether a follow-up is due today."""
    t = today().isoformat()
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT application_id, COUNT(*) n, SUM(CASE WHEN follow_up_due IS NOT NULL AND follow_up_due <= ? THEN 1 ELSE 0 END) due, "
            "SUM(CASE WHEN replied_on IS NOT NULL THEN 1 ELSE 0 END) replies "
            "FROM application_outreach WHERE identity_id = ? GROUP BY application_id", (t, identity_id)).fetchall()
    finally:
        conn.close()
    return {r["application_id"]: {"sent": r["n"], "due": r["due"], "replies": r["replies"]} for r in rows}


def due_count(identity_id: str) -> int:
    conn = get_connection()
    try:
        return conn.execute("SELECT COUNT(DISTINCT application_id) FROM application_outreach "
                            "WHERE identity_id = ? AND follow_up_due IS NOT NULL AND follow_up_due <= ?",
                            (identity_id, today().isoformat())).fetchone()[0]
    finally:
        conn.close()
