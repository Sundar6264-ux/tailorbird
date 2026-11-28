"""Persistence for AI reviews of canonical fits (`fit_ai_assessment`).

The row's primary key IS the cache identity, so "is there already a review for
these exact inputs" and "is one already queued or running" are the same
lookup. See the table comment in app/schema.sql.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone

from app.db import get_connection

REVIEW_SCHEMA_VERSION = "2"      # the verification prompt/output version (config.prompt_version); part of the cache key
TERMINAL = ("completed", "failed")


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def cache_key(account_slug: str, resume_version: str, job_hash: str, engine_version: str, model: str,
              schema_version: str = REVIEW_SCHEMA_VERSION) -> str:
    return hashlib.sha256("|".join((account_slug or "", resume_version, job_hash, engine_version, schema_version,
                                    model)).encode()).hexdigest()


def get(key: str) -> dict | None:
    conn = get_connection()
    try:
        r = conn.execute("SELECT * FROM fit_ai_assessment WHERE cache_key = ?", (key,)).fetchone()
        return dict(r) if r else None
    finally:
        conn.close()


def result(row: dict | None) -> dict | None:
    if not row or row.get("status") != "completed" or not row.get("result_json"):
        return None
    try:
        return json.loads(row["result_json"])
    except ValueError:
        return None


def enqueue(key: str, *, account_slug: str, trigger: str, source: str, source_ref: str | None,
            jp_user: str | None, resume_version: str, job_hash: str, engine_version: str, model: str,
            inputs: dict, priority: str | None = None) -> str:
    """Record that this review is wanted. Returns 'new' when this call queued it
    (a new row, or a failed one re-armed with fresh inputs); otherwise the
    existing row's status ('queued' / 'running' / 'completed', or 'failed' once
    its attempts are used up), in which case nothing new was queued and the
    caller must not start a second task for it."""
    conn = get_connection()
    try:
        cur = conn.execute(
            "INSERT INTO fit_ai_assessment (cache_key, account_slug, trigger, source, source_ref, jp_user, resume_version, "
            "job_hash, engine_version, schema_version, model, status, input_json, created_at, priority) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?) ON CONFLICT(cache_key) DO NOTHING",
            (key, account_slug, trigger, source, source_ref, jp_user, resume_version, job_hash, engine_version,
             REVIEW_SCHEMA_VERSION, model, json.dumps(inputs, ensure_ascii=False), _now(), priority or trigger))
        if cur.rowcount:
            conn.commit()
            return "new"
        # A failed review may be asked for again, a bounded number of times;
        # anything else stands. Past the bound the row stays 'failed' and the
        # caller keeps the rules' result (config.max_attempts explains why).
        from app.intelligence import config
        cur = conn.execute("UPDATE fit_ai_assessment SET status = 'queued', input_json = ?, error = NULL, "
                           "jp_user = COALESCE(?, jp_user), source_ref = COALESCE(?, source_ref) "
                           "WHERE cache_key = ? AND status = 'failed' AND attempts < ?",
                           (json.dumps(inputs, ensure_ascii=False), jp_user, source_ref, key, config.max_attempts()))
        conn.commit()
        if cur.rowcount:
            return "new"
        row = conn.execute("SELECT status FROM fit_ai_assessment WHERE cache_key = ?", (key,)).fetchone()
        return row["status"] if row else "missing"
    finally:
        conn.close()


def claim(key: str) -> dict | None:
    """queued -> running, atomically. Only the caller that wins this runs the
    model; a duplicate background task for the same key gets None and stops."""
    conn = get_connection()
    try:
        cur = conn.execute("UPDATE fit_ai_assessment SET status = 'running', started_at = ?, attempts = attempts + 1 "
                           "WHERE cache_key = ? AND status = 'queued'", (_now(), key))
        conn.commit()
        if not cur.rowcount:
            return None
        r = conn.execute("SELECT * FROM fit_ai_assessment WHERE cache_key = ?", (key,)).fetchone()
        return dict(r) if r else None
    finally:
        conn.close()


def complete(key: str, result_fit: dict, cost_usd: float) -> None:
    conn = get_connection()
    try:
        conn.execute("UPDATE fit_ai_assessment SET status = 'completed', result_json = ?, cost_usd = ?, error = NULL, "
                     "input_json = '{}', completed_at = ? WHERE cache_key = ?",
                     (json.dumps(result_fit, ensure_ascii=False), cost_usd, _now(), key))
        conn.commit()
    finally:
        conn.close()


def fail(key: str, error: str, cost_usd: float | None = None) -> None:
    conn = get_connection()
    try:
        conn.execute("UPDATE fit_ai_assessment SET status = 'failed', error = ?, cost_usd = COALESCE(?, cost_usd), "
                     "input_json = '{}', completed_at = ? WHERE cache_key = ?",
                     ((error or "")[:500], cost_usd, _now(), key))
        conn.commit()
    finally:
        conn.close()


def used_today(account_slug: str, triggers: tuple[str, ...]) -> int:
    """Reviews this account asked for today (UTC) through these triggers, queued
    or done: what the daily cap counts."""
    if not triggers:
        return 0
    day = datetime.now(timezone.utc).strftime("%Y-%m-%dT00:00:00Z")
    marks = ",".join("?" * len(triggers))
    conn = get_connection()
    try:
        return conn.execute(f"SELECT COUNT(*) FROM fit_ai_assessment WHERE account_slug = ? AND created_at >= ? "
                            f"AND trigger IN ({marks})", (account_slug, day, *triggers)).fetchone()[0]
    finally:
        conn.close()


def fail_stuck(older_than_seconds: int) -> int:
    """A row left 'running' by a worker that died is failed, so it can be asked
    for again (failed rows re-arm in enqueue). Never re-run automatically: a
    review may have been billed."""
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=older_than_seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn = get_connection()
    try:
        cur = conn.execute("UPDATE fit_ai_assessment SET status = 'failed', error = 'worker stopped mid review', "
                           "input_json = '{}', completed_at = ? WHERE status IN ('running', 'queued') AND "
                           "COALESCE(started_at, created_at) < ?", (_now(), cutoff))
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


def prune(keep_days: int) -> int:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=keep_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn = get_connection()
    try:
        cur = conn.execute("DELETE FROM fit_ai_assessment WHERE status IN ('completed', 'failed') AND created_at < ?",
                           (cutoff,))
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


# --- events and metrics ---------------------------------------------------------

def event(kind: str, *, account_slug: str | None = None, trigger: str | None = None, value: float | None = None,
          detail: str = "") -> None:
    conn = get_connection()
    try:
        conn.execute("INSERT INTO fit_events (occurred_at, account_slug, kind, trigger, value, detail) VALUES (?, ?, ?, ?, ?, ?)",
                     (_now(), account_slug, kind, trigger, value, detail[:200]))
        conn.commit()
    except Exception:  # noqa: BLE001 - metrics never break the work they measure
        pass
    finally:
        conn.close()


def provider_recent(window_minutes: int) -> list[bool]:
    """Provider call outcomes in the window, newest first (True = ok)."""
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=window_minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn = get_connection()
    try:
        return [r[0] == "provider_ok" for r in conn.execute(
            "SELECT kind FROM fit_events WHERE kind IN ('provider_ok', 'provider_fail') AND occurred_at >= ? "
            "ORDER BY id DESC LIMIT 50", (cutoff,))]
    finally:
        conn.close()


def set_fields(key: str, **fields) -> None:
    if not fields:
        return
    conn = get_connection()
    try:
        conn.execute(f"UPDATE fit_ai_assessment SET {', '.join(f'{k} = ?' for k in fields)} WHERE cache_key = ?",
                     (*fields.values(), key))
        conn.commit()
    finally:
        conn.close()
