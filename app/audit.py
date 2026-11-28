"""Append-only login/submission audit trail, backed by the `audit_log` table
instead of resume-pipeline's login_log.py CSV (the old app keeps writing its
own logins.csv, untouched - see app/schema.sql).
"""

from __future__ import annotations

import datetime as _dt

from app.db import get_connection


def record(login_kind: str, identity: str, detail: str = "", location: str = "") -> None:
    """Never let a logging failure break a login or submission."""
    try:
        conn = get_connection()
        try:
            conn.execute(
                "INSERT INTO audit_log (occurred_at, login_kind, identity, detail, location) "
                "VALUES (?, ?, ?, ?, ?)",
                (_dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), login_kind, identity, detail, location),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001 - never break a login over logging
        # Still swallowed, but no longer silent: an audit trail that quietly
        # stops recording is worse than one that fails loudly in the log.
        print(f"[audit] failed to record {login_kind!r} event: {e}", flush=True)
