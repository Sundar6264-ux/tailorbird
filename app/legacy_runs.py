"""Read-only access to legacy_runs - the one-time backfill of the old app's
sessions/_requests/<id>.json files (see migrate_data.py). Column names match
app/runs.py's `runs` table so status_result.html can render either."""

from __future__ import annotations

from app.db import get_connection


def get(request_id: str) -> dict | None:
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT * FROM legacy_runs WHERE request_id = ?", (request_id,)
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()
