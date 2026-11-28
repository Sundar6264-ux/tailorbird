"""Operational metrics and alert conditions for the Workspace. Computed from the
tables that already exist, so there is nothing extra to keep in step, and nothing here
can contain a person's content: only counts, durations and provider names."""

from __future__ import annotations

from datetime import timedelta

from app.db import get_connection
from app.identity import security as sec


def _since(hours: float) -> str:
    return sec.iso(sec.now() - timedelta(hours=hours))


def _n(conn, sql: str, *args) -> int:
    return conn.execute(sql, args).fetchone()[0] or 0


def _rate(part: int, whole: int) -> float | None:
    return round(part / whole, 3) if whole else None


def snapshot(hours: int = 168) -> dict:
    since = _since(hours)
    conn = get_connection()
    try:
        ev = lambda name, outcome=None: _n(conn, "SELECT COUNT(*) FROM identity_audit WHERE event = ? AND occurred_at >= ?" + (" AND outcome = ?" if outcome else ""),
                                            *(name, since) + ((outcome,) if outcome else ()))
        durations = [r[0] for r in conn.execute(
            "SELECT (julianday(replace(replace(completed_at,'T',' '),'Z','')) - julianday(replace(replace(created_at,'T',' '),'Z',''))) * 86400 "
            "FROM workspace_operation WHERE status = 'succeeded' AND completed_at >= ?", (since,)) if r[0] is not None]
        ok_ops = _n(conn, "SELECT COUNT(*) FROM workspace_operation WHERE status = 'succeeded' AND completed_at >= ?", since)
        bad_ops = _n(conn, "SELECT COUNT(*) FROM workspace_operation WHERE status = 'failed' AND completed_at >= ?", since)
        oldest = conn.execute("SELECT MIN(updated_at) FROM application WHERE state = 'tailoring_queued'").fetchone()[0]
        reached = lambda st: _n(conn, "SELECT COUNT(DISTINCT application_id) FROM application_event WHERE to_state = ? AND occurred_at >= ?", st, since)
        attempts = [dict(r) for r in conn.execute(
            "SELECT provider, status, outcome, COUNT(*) n FROM submission_attempt WHERE created_at >= ? GROUP BY provider, status, outcome", (since,))]
        by_provider: dict[str, dict] = {}
        for a in attempts:
            d = by_provider.setdefault(a["provider"], {"success": 0, "failed": 0, "uncertain": 0, "outcomes": {}})
            bucket = "success" if a["status"] in ("success", "resolved_success") else "uncertain" if a["status"] in ("uncertain", "resolved_failed") else "failed"
            d[bucket] += a["n"]
            if a["outcome"]:
                d["outcomes"][a["outcome"]] = d["outcomes"].get(a["outcome"], 0) + a["n"]
        total_att = sum(a["n"] for a in attempts)
        uncertain = sum(a["n"] for a in attempts if a["status"] in ("uncertain", "resolved_success", "resolved_failed") and a["outcome"] == "unknown_after_timeout")
        reviewed, ready = reached("reviewed"), reached("ready_for_review")
        return {
            "window_hours": hours,
            "logins": {"success": ev("login_success"), "failure": ev("login_failure")},
            "account_links": {"success": ev("legacy_account_linked"), "failed": ev("legacy_link_failed"), "conflicts": ev("legacy_link_conflict")},
            "queue": {"waiting_now": _n(conn, "SELECT COUNT(*) FROM application WHERE state = 'tailoring_queued'"),
                      "oldest_wait_minutes": round((sec.now() - sec.parse(oldest)).total_seconds() / 60, 1) if oldest and sec.parse(oldest) else 0},
            "tailoring": {"succeeded": ok_ops, "failed": bad_ops, "failure_rate": _rate(bad_ops, ok_ops + bad_ops),
                          "avg_seconds": round(sum(durations) / len(durations)) if durations else None,
                          "resume_validation_failures": _n(conn, "SELECT COUNT(*) FROM workspace_operation WHERE failure_category = 'unsupported_claim' AND completed_at >= ?", since)},
            "answers_needed_rate": _rate(reached("answers_needed"), reached("resume_ready")),
            "review_completion_rate": _rate(reviewed, ready),
            "extension": _extension(conn, since),
            "submissions": {"attempts": total_att, "by_provider": by_provider, "uncertain_rate": _rate(uncertain, total_att),
                            "external_completion_rate": _rate(reached("external_completion_required"), reviewed)},
        }
    finally:
        conn.close()


def _extension(conn, since: str) -> dict:
    cnt = lambda kind: _n(conn, "SELECT COUNT(*) FROM assist_event WHERE kind = ? AND occurred_at >= ?", kind, since)
    conf = {"high": 0, "medium": 0, "low": 0}
    filled = uncertain = 0
    for (d,) in conn.execute("SELECT detail_json FROM assist_event WHERE kind = 'fill_report' AND occurred_at >= ?", (since,)):
        try:
            j = __import__("json").loads(d)
        except ValueError:
            continue
        for f in j.get("filled", []):
            conf[f.get("confidence", "low")] = conf.get(f.get("confidence", "low"), 0) + 1
            filled += 1
        uncertain += len(j.get("uncertain", []))
    return {"sessions": cnt("session_started"), "fill_runs": cnt("fill_report"), "permission_denied": cnt("permission_denied"),
            "permission_granted": cnt("permission_granted"), "permission_revoked": cnt("permission_revoked"),
            "confirmations_detected": cnt("confirmation_detected"), "fields_filled": filled, "fields_to_check": uncertain,
            "match_confidence": conf, "denial_rate": _rate(cnt("permission_denied"), cnt("permission_denied") + cnt("permission_granted"))}


def alerts() -> list[dict]:
    """Conditions that need a human. Each has a code, a severity and a plain sentence."""
    out: list[dict] = []
    conn = get_connection()
    try:
        s = snapshot(24 * 7)
        if s["queue"]["waiting_now"] >= 20 or s["queue"]["oldest_wait_minutes"] >= 30:
            out.append({"code": "queue_backlog", "severity": "warn", "message": f"{s['queue']['waiting_now']} applications waiting for tailoring, the oldest {s['queue']['oldest_wait_minutes']} minutes."})
        hour = _since(1)
        for r in conn.execute("SELECT provider, COUNT(*) n FROM submission_attempt WHERE created_at >= ? AND status = 'failed' GROUP BY provider HAVING n >= 3", (hour,)):
            out.append({"code": "provider_failures", "severity": "warn", "message": f"{r['n']} failed submissions to {r['provider']} in the last hour."})
        for r in conn.execute("SELECT provider, employer_key FROM ats_credential WHERE status = 'rejected'"):
            out.append({"code": "credential_rejected", "severity": "high", "message": f"{r['provider']} rejected the stored key for {r['employer_key']}. Direct submission to that employer is off."})
        bad = _n(conn, "SELECT COUNT(*) FROM identity_audit WHERE event IN ('legacy_link_failed', 'legacy_link_conflict') AND occurred_at >= ?", hour)
        if bad >= 5:
            out.append({"code": "unusual_link_activity", "severity": "high", "message": f"{bad} failed or conflicting account link attempts in the last hour."})
        dup = _n(conn, "SELECT COUNT(*) FROM (SELECT application_id FROM submission_attempt WHERE status IN ('success', 'resolved_success') GROUP BY application_id HAVING COUNT(*) > 1)")
        if dup:
            out.append({"code": "duplicate_submissions", "severity": "high", "message": f"{dup} application(s) recorded as sent more than once."})
        att, rate = s["submissions"]["attempts"], s["submissions"]["uncertain_rate"]
        if att >= 5 and rate is not None and rate >= 0.2:
            out.append({"code": "uncertain_submissions", "severity": "warn", "message": f"{int(rate * 100)}% of submissions ended with an unknown result this week."})
        if _n(conn, "SELECT COUNT(*) FROM submission_attempt WHERE status = 'sent' AND created_at < ?", _since(0.25)):
            out.append({"code": "stuck_submission", "severity": "warn", "message": "A submission has been in flight for over 15 minutes."})
    finally:
        conn.close()
    return out
