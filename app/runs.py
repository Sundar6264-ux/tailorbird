"""Run bookkeeping backed by the `runs`/`run_jobs`/`run_batches` tables,
replacing bulk_runner.py's bulk_status.json / sessions/_requests/<id>.json
files with queryable rows the arq task (app/worker.py) updates as a run
progresses.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

from app import resumes
from app.db import get_connection

ACTIVE_STATUSES = ("running",)


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def create_run(
    request_id: str,
    login_kind: str,
    account_slug: str | None,
    resume_slug: str,
    resume_snapshot: dict,
    to_email: str,
    processing_mode: str,
    cache_choice: str | None,
    cache_split: bool,
    fit_floor: int,
    rescore: bool,
    page_mode: str | None,
    c2c_enabled: bool,
    c2c_pages: int | None,
    c2c_gate_optional: bool,
    thinking_effort: str,
    api_key_source: str,
    session_dir: str,
    jobs: list[dict],
    smart_effort: bool = False,
    skip_poor_fit: bool = False,
    allow_duplicates: bool = False,
) -> None:
    now = _now()
    conn = get_connection()
    try:
        conn.execute(
            """INSERT INTO runs (
                request_id, created_at, updated_at, login_kind, account_slug,
                resume_slug, resume_snapshot_json, to_email, processing_mode,
                cache_choice, cache_split, fit_floor, rescore, page_mode,
                c2c_enabled, c2c_pages, c2c_gate_optional, thinking_effort,
                smart_effort, skip_poor_fit, allow_duplicates,
                api_key_source, session_dir, status, jobs_total
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                request_id, now, now, login_kind, account_slug,
                resume_slug, json.dumps(resume_snapshot), to_email, processing_mode,
                cache_choice, int(cache_split), fit_floor, int(rescore), page_mode,
                int(c2c_enabled), c2c_pages, int(c2c_gate_optional), thinking_effort,
                int(smart_effort), int(skip_poor_fit), int(allow_duplicates),
                api_key_source, session_dir, "running", len(jobs),
            ),
        )
        conn.executemany(
            "INSERT INTO run_jobs (request_id, stem, jd_text, source) VALUES (?, ?, ?, ?)",
            [(request_id, j["stem"], j["jd"], j["source"]) for j in jobs],
        )
        conn.commit()
    finally:
        conn.close()


def stats_for_account(account_slug: str) -> dict:
    """Aggregate run counts for the dashboard's Overview KPIs - success rate
    across every job this account has ever submitted, not just the most
    recent runs list_for_account() returns."""
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT COUNT(*) AS runs_count, "
            "COALESCE(SUM(jobs_total), 0) AS jobs_total, "
            "MAX(created_at) AS last_run_at "
            "FROM runs WHERE account_slug = ?",
            (account_slug,),
        ).fetchone()
        # Counted from run_jobs.outcome rather than the denormalized
        # runs.jobs_succeeded/jobs_failed columns (fixed 2026-09-02).
        #
        # Those columns are sized from batch_runner's `failures` dict, which
        # reports a SKIPPED DUPLICATE as a failure - it is how process_queue
        # signals "moved to queue/duplicate/". A duplicate cost nothing, was
        # skipped on purpose, and is already tagged outcome='duplicate' for
        # the tracker, so counting it against a "success rate" was simply
        # wrong: sai-krishna-banda read 33% when every job that actually got
        # tailored had succeeded, i.e. 100%.
        #
        # Reading the per-job outcomes instead makes this self-correcting for
        # every run already on record, and keeps one source of truth. Only
        # 'succeeded' and 'failed' participate: 'duplicate' and 'skipped' are
        # deliberate, free non-attempts, and 'pending' belongs to a run that
        # never finished classifying.
        outcomes = {
            r["outcome"]: r["n"]
            for r in conn.execute(
                "SELECT rj.outcome, COUNT(*) AS n FROM run_jobs rj "
                "JOIN runs r ON r.request_id = rj.request_id "
                "WHERE r.account_slug = ? AND rj.deleted_at IS NULL GROUP BY rj.outcome",
                (account_slug,),
            )
        }
        jobs_succeeded = outcomes.get("succeeded", 0)
        jobs_failed = outcomes.get("failed", 0)
        attempted = jobs_succeeded + jobs_failed
        success_rate = round(100 * jobs_succeeded / attempted) if attempted else None
        return {
            "runs_count": row["runs_count"], "jobs_total": row["jobs_total"],
            "jobs_succeeded": jobs_succeeded, "jobs_failed": jobs_failed,
            "jobs_skipped": outcomes.get("duplicate", 0) + outcomes.get("skipped", 0),
            "success_rate": success_rate, "last_run_at": row["last_run_at"],
        }
    finally:
        conn.close()


def recent_job_applications(account_slug: str, limit: int = 8) -> list[dict]:
    """The company names an account has actually tailored for, newest first -
    for the Overview tab's small recent-activity table (see
    list_applications_for_account for the full Applications tracker).
    Prefers the cleaned-up company column; falls back to the raw stem for
    rows a run in progress hasn't been named yet."""
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT COALESCE(NULLIF(rj.company, ''), rj.stem) AS company, "
            "r.request_id, r.created_at, r.status "
            "FROM run_jobs rj JOIN runs r ON r.request_id = rj.request_id "
            "WHERE r.account_slug = ? AND rj.deleted_at IS NULL ORDER BY r.created_at DESC LIMIT ?",
            (account_slug, limit),
        )
        return [dict(r) for r in rows]
    finally:
        conn.close()


# --- application tracker (app/account_routes.py's Applications tab) -------

def snapshot_names(request_id: str) -> dict[str, tuple[str, str]]:
    """{stem: (employer, title)} for the jobs of this run that came through the
    Workspace, where both are recorded exactly as the posting stated them.

    The tracker used to name every job with job_naming.parse_company_role(),
    which guesses where the company ends and the role begins in one run together
    string ("Stripe Machine Learning Engineer Link"). It guessed badly: real rows
    ended up with the whole title inside the company column and an empty role
    (owner report, 2026-09-24). A job that arrived from Job Portal never needed
    guessing, because job_snapshot holds the employer and the title separately.
    Pasted jobs have no snapshot and still fall back to the heuristic."""
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT a.run_job_stem stem, s.employer, s.title FROM application a "
            "JOIN job_snapshot s ON s.id = a.snapshot_id "
            "WHERE a.run_request_id = ? AND a.run_job_stem IS NOT NULL", (request_id,)).fetchall()
    except sqlite3.OperationalError:          # Workspace tables absent (old database)
        return {}
    finally:
        conn.close()
    return {r["stem"]: ((r["employer"] or "").strip(), (r["title"] or "").strip())
            for r in rows if (r["employer"] or "").strip()}


def update_job_outcome(request_id: str, stem: str, outcome: str, company: str, role: str,
                        resume_pdf_filename: str | None = None, failure_reason: str | None = None) -> None:
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE run_jobs SET outcome = ?, company = ?, role = ?, "
            "resume_pdf_filename = ?, failure_reason = ? "
            "WHERE request_id = ? AND stem = ?",
            (outcome, company, role, resume_pdf_filename, failure_reason, request_id, stem),
        )
        conn.commit()
    finally:
        conn.close()


def record_canonical_fit(request_id: str, stem: str, fit: dict, guidance_used: bool) -> None:
    """The canonical fit Job Portal computed for one job (with any AI review
    merged in), stored next to the fast-model fit_verdict so the two can be compared
    (scripts/fit_parity.py) before either is retired. See docs/fit-intelligence.md."""
    import json
    conn = get_connection()
    try:
        conn.execute("UPDATE run_jobs SET canonical_fit_verdict = ?, canonical_fit_json = ?, fit_guidance_used = ? "
                     "WHERE request_id = ? AND stem = ?",
                     (fit.get("verdict"), json.dumps(fit, ensure_ascii=False), 1 if guidance_used else 0, request_id, stem))
        conn.commit()
    finally:
        conn.close()


def fit_parity(account_slug: str | None = None) -> dict:
    """How the canonical verdict lines up with the fast-model fit_verdict on every job
    that has both: {"pairs": {(canonical, fast): n}, "total": n}. Read only."""
    conn = get_connection()
    try:
        q = ("SELECT j.canonical_fit_verdict c, LOWER(TRIM(j.fit_verdict)) h, COUNT(*) n FROM run_jobs j "
             "JOIN runs r ON r.request_id = j.request_id WHERE j.canonical_fit_verdict IS NOT NULL "
             "AND j.fit_verdict IS NOT NULL" + (" AND r.account_slug = ?" if account_slug else "") + " GROUP BY c, h")
        rows = conn.execute(q, (account_slug,) if account_slug else ()).fetchall()
    finally:
        conn.close()
    pairs = {(r["c"], r["h"]): r["n"] for r in rows}
    return {"pairs": pairs, "total": sum(pairs.values())}


def record_job_scores(request_id: str, stem: str, scores: dict, effort_used: str | None = None) -> None:
    """Persist what the pipeline actually judged about one job.

    batch_runner.process_queue returns all of this per job in its
    match_results record, and app/worker.py used to pass it straight to the
    results email and then discard it - so the only surviving copy of the fit
    read was a report.txt attachment, and it could never be joined against
    the real application outcome the tracker records right alongside it.

    Deliberately separate from update_job_outcome rather than folded into it:
    a job can have scores and no outcome (rejected below the floor still
    produces a before-score and a fit verdict worth reading) and the two are
    written at different points in the run.
    """
    before = scores.get("before") or {}
    after = scores.get("after") or {}
    must_haves = (after or before).get("missing_must_haves") or []
    warnings = scores.get("warnings") or []
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE run_jobs SET match_score_before = ?, match_score_after = ?, "
            "fit_verdict = ?, fit_rationale = ?, missing_must_haves = ?, "
            "needs_review = ?, effort_used = ?, pipeline_warnings = ? "
            "WHERE request_id = ? AND stem = ?",
            (
                before.get("match_score"),
                after.get("match_score"),
                (before.get("fit_verdict") or "").strip() or None,
                (before.get("fit_rationale") or "").strip() or None,
                ", ".join(str(m) for m in must_haves) or None,
                # A "REVIEW:" warning (legacy_patches._claim_review_flags) is a sentence
                # no rule can safely rewrite, so it needs a human just like a low score.
                1 if scores.get("needs_review") or any(str(w).startswith("REVIEW:") for w in warnings) else 0,
                effort_used,
                "\n".join(str(w) for w in warnings) or None,
                request_id, stem,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def score_outcome_correlation(account_slug: str) -> list[dict]:
    """Mean ATS/fit score of jobs that DID reach an interview or offer versus
    those that did not - the calibration loop the tracker exists to make
    possible. Only counts jobs actually applied to (anything past
    'not_applied') and not deleted, same denominator rule as
    job_application_success_rate, and only jobs that carry a real score.

    Returns [] until there is something to compare, rather than a table of
    nulls - same "not enough data, so say nothing" instinct as the rest of
    the Overview stats.
    """
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT CASE WHEN rj.application_status IN ('interview','offer') "
            "            THEN 'reached_interview' ELSE 'did_not' END AS bucket, "
            "       COUNT(*) AS n, "
            "       ROUND(AVG(rj.match_score_before), 1) AS avg_before, "
            "       ROUND(AVG(rj.match_score_after), 1) AS avg_after "
            "FROM run_jobs rj JOIN runs r ON r.request_id = rj.request_id "
            "WHERE r.account_slug = ? AND rj.deleted_at IS NULL "
            "  AND rj.application_status <> 'not_applied' "
            "  AND rj.outcome = 'succeeded' "
            "  AND (rj.match_score_before IS NOT NULL OR rj.match_score_after IS NOT NULL) "
            "GROUP BY bucket",
            (account_slug,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


# Shared by list_applications_for_account and get_application_row so a single
# row, fetched after a status update, has exactly the same shape as a row
# from the full list - both feed the same partials/account_application_row.html.
_APPLICATION_ROW_COLUMNS = (
    "rj.id, r.created_at, "
    "COALESCE(NULLIF(rj.company, ''), rj.stem) AS company, rj.role, rj.jd_text, "
    "rj.outcome, rj.failure_reason, rj.resume_pdf_filename, r.output_dir, "
    "rj.application_status, rj.status_updated_at, r.request_id, rj.cover_letter_text, "
    "rj.interview_prep_text, rj.interview_prep_tier, "
    "rj.match_score_before, rj.match_score_after, rj.fit_verdict, rj.fit_rationale, "
    "rj.missing_must_haves, rj.needs_review, rj.effort_used, rj.pipeline_warnings, "
    "r.thinking_effort"
)


def list_applications_for_account(account_slug: str, limit: int = 200) -> list[dict]:
    conn = get_connection()
    try:
        rows = conn.execute(
            f"SELECT {_APPLICATION_ROW_COLUMNS} "
            "FROM run_jobs rj JOIN runs r ON r.request_id = rj.request_id "
            "WHERE r.account_slug = ? AND rj.deleted_at IS NULL "
            "ORDER BY r.created_at DESC LIMIT ?",
            (account_slug, limit),
        )
        return [dict(r) for r in rows]
    finally:
        conn.close()


APPLICATION_STATUSES = ("not_applied", "applied", "interview", "offer", "rejected", "withdrawn")
APPLICATION_SORTS = ("newest", "oldest", "company")
APPLICATIONS_PER_PAGE = 20


def _search_norm(text) -> str:
    """Lowercase, punctuation to spaces, padded: ' backend engineer ai '. A
    search word matches when ' ' + word appears, i.e. at the start of a word,
    so 'ai' finds 'Engineer, AI' but not 'detail' (same rule the dashboard's
    in-page search used, 2026-09-30)."""
    return " " + " ".join(re.findall(r"[a-z0-9+#]+", str(text or "").lower())) + " "


def search_applications_for_account(account_slug: str, *, q: str = "", search_jd: bool = False,
                                    status: str = "", outcome: str = "", sort: str = "newest",
                                    page: int = 1, per_page: int = APPLICATIONS_PER_PAGE) -> dict:
    """One page of the Applications tab, searched across every live application
    (owner request, 2026-10-01: page by page, 20 to a page, search over
    everything; the tab used to load the newest 200 whole, job descriptions
    included, and search only what was on screen).

    Filtering runs in Python over light columns so the word rule is exactly
    the one above; only the page's own rows are loaded in full."""
    words = _search_norm(q).split()[:12]
    conn = get_connection()
    try:
        light = conn.execute(
            "SELECT rj.id, r.created_at, COALESCE(NULLIF(rj.company, ''), rj.stem) AS company, rj.role, "
            "rj.fit_verdict, rj.application_status, rj.outcome"
            + (", rj.jd_text" if search_jd and words else "")
            + " FROM run_jobs rj JOIN runs r ON r.request_id = rj.request_id "
            "WHERE r.account_slug = ? AND rj.deleted_at IS NULL",
            (account_slug,),
        ).fetchall()
        counts = {s: 0 for s in APPLICATION_STATUSES}
        for r in light:
            counts[r["application_status"]] = counts.get(r["application_status"], 0) + 1

        def keep(r) -> bool:
            if status and r["application_status"] != status:
                return False
            if outcome and r["outcome"] != outcome:
                return False
            if words:
                hay = _search_norm(f"{r['company']} {r['role']} {r['fit_verdict'] or ''} {str(r['created_at'])[:10]}")
                if search_jd:
                    hay += _search_norm(r["jd_text"])
                return all(" " + w in hay for w in words)
            return True

        matched = [r for r in light if keep(r)]
        if sort == "company":
            matched.sort(key=lambda r: (str(r["company"] or "").lower(), str(r["created_at"])), reverse=False)
        else:
            matched.sort(key=lambda r: (str(r["created_at"]), r["id"]), reverse=(sort != "oldest"))
        total = len(matched)
        pages = max(1, -(-total // per_page))
        page = min(max(1, page), pages)
        ids = [r["id"] for r in matched[(page - 1) * per_page: page * per_page]]
        rows = []
        if ids:
            full = {r["id"]: dict(r) for r in conn.execute(
                f"SELECT {_APPLICATION_ROW_COLUMNS} FROM run_jobs rj JOIN runs r ON r.request_id = rj.request_id "
                f"WHERE r.account_slug = ? AND rj.id IN ({', '.join('?' * len(ids))})",
                (account_slug, *ids))}
            rows = [full[i] for i in ids if i in full]
        return {"rows": rows, "total": total, "all_total": len(light), "status_counts": counts,
                "page": page, "pages": pages, "per_page": per_page,
                "first": (page - 1) * per_page + 1 if total else 0, "last": (page - 1) * per_page + len(rows)}
    finally:
        conn.close()


def get_application_row(job_id: int, account_slug: str) -> dict | None:
    """One application row, same shape as list_applications_for_account's -
    used to re-render a single <tr> after a status update instead of the
    whole table (see account_routes.account_application_status), so other
    rows' expanded JD/failure-reason <details> and the table's scroll
    position survive a status change instead of resetting."""
    conn = get_connection()
    try:
        row = conn.execute(
            f"SELECT {_APPLICATION_ROW_COLUMNS} "
            "FROM run_jobs rj JOIN runs r ON r.request_id = rj.request_id "
            "WHERE rj.id = ? AND r.account_slug = ? AND rj.deleted_at IS NULL",
            (job_id, account_slug),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def get_application(job_id: int, account_slug: str) -> dict | None:
    """A single LIVE run_jobs row, but only if it belongs to a run owned by
    account_slug - the ownership check the status-update, cover-letter,
    interview-prep and resume-download routes rely on. Soft-deleted rows are
    excluded here; restore has its own query in restore_application."""
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT rj.id, rj.request_id, rj.stem, rj.outcome, rj.resume_pdf_filename, "
            "rj.application_status, r.output_dir, r.account_slug "
            "FROM run_jobs rj JOIN runs r ON r.request_id = rj.request_id "
            "WHERE rj.id = ? AND r.account_slug = ? AND rj.deleted_at IS NULL",
            (job_id, account_slug),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def get_application_for_cover_letter(job_id: int, account_slug: str) -> dict | None:
    """Everything app/cover_letter.py needs for one tracked application - JD
    text, company/role, and the resume snapshot the run actually used (not
    whatever the master resume looks like today, which may have changed
    since) - ownership-checked the same way get_application already is."""
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT rj.id, COALESCE(NULLIF(rj.company, ''), rj.stem) AS company, rj.role, "
            "rj.jd_text, rj.cover_letter_text, r.resume_snapshot_json "
            "FROM run_jobs rj JOIN runs r ON r.request_id = rj.request_id "
            "WHERE rj.id = ? AND r.account_slug = ? AND rj.deleted_at IS NULL",
            (job_id, account_slug),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def save_cover_letter(job_id: int, account_slug: str, text: str) -> bool:
    """Ownership-checked write of a generated cover letter - returns False
    (no write) if the job doesn't belong to this account."""
    if not get_application(job_id, account_slug):
        return False
    conn = get_connection()
    try:
        conn.execute("UPDATE run_jobs SET cover_letter_text = ? WHERE id = ?", (text, job_id))
        conn.commit()
        return True
    finally:
        conn.close()


def get_application_for_interview_prep(job_id: int, account_slug: str) -> dict | None:
    """Same shape as get_application_for_cover_letter, plus the previously
    saved interview_prep_text/tier if there is one - ownership-checked the
    same way."""
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT rj.id, COALESCE(NULLIF(rj.company, ''), rj.stem) AS company, rj.role, "
            "rj.jd_text, rj.interview_prep_text, rj.interview_prep_tier, r.resume_snapshot_json "
            "FROM run_jobs rj JOIN runs r ON r.request_id = rj.request_id "
            "WHERE rj.id = ? AND r.account_slug = ? AND rj.deleted_at IS NULL",
            (job_id, account_slug),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def save_interview_prep(job_id: int, account_slug: str, text: str, tier: str) -> bool:
    """Ownership-checked write of generated interview prep - returns False
    (no write) if the job doesn't belong to this account."""
    if not get_application(job_id, account_slug):
        return False
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE run_jobs SET interview_prep_text = ?, interview_prep_tier = ? WHERE id = ?",
            (text, tier, job_id),
        )
        conn.commit()
        return True
    finally:
        conn.close()


_APPLICATION_STATUSES = ("not_applied", "applied", "interview", "offer", "rejected", "withdrawn")


def update_application_status(job_id: int, account_slug: str, status: str) -> bool:
    """Returns False (no write) if the status isn't recognized or the job
    doesn't belong to this account (or has been deleted - get_application
    filters those out) - callers should treat that as a no-op error, not
    raise."""
    if status not in _APPLICATION_STATUSES or not get_application(job_id, account_slug):
        return False
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE run_jobs SET application_status = ?, status_updated_at = ? WHERE id = ?",
            (status, _now(), job_id),
        )
        conn.commit()
    finally:
        conn.close()
    # The same job may be on the Workspace board; saying "applied" here should
    # not leave it sitting at "Ready to review" there (app/workspace/board_sync.py).
    try:
        from app.workspace import board_sync
        board_sync.workspace_from_tracker(job_id, status)
    except Exception:  # noqa: BLE001 - the tracker write already succeeded
        pass
    return True


# --- soft delete + 7-day "Recently deleted" window ----------------------
#
# The per-row Delete on the Applications tab (replaced the old 'not_applying'
# status). A deleted job leaves every tracker view and Overview stat at once
# (every query above filters `rj.deleted_at IS NULL`) but the row stays in the
# database, restorable, until app/worker.py's purge_deleted_jobs cron removes
# it and its PDF `DELETED_RETENTION_DAYS` later. `usage_events` billing rows
# are never touched - the job was really billed, and Billing stays truthful.

DELETED_RETENTION_DAYS = 7


def soft_delete_application(job_id: int, account_slug: str) -> bool:
    """Move a live, owned job into the Recently deleted window. False if it
    isn't this account's or is already deleted."""
    if not get_application(job_id, account_slug):
        return False
    conn = get_connection()
    try:
        conn.execute("UPDATE run_jobs SET deleted_at = ? WHERE id = ?", (_now(), job_id))
        conn.commit()
    finally:
        conn.close()
    try:          # the same job on the Workspace board is archived, reversibly (app/workspace/board_sync.py)
        from app.workspace import board_sync
        board_sync.workspace_archived_from_tracker(job_id)
    except Exception:  # noqa: BLE001 - the tracker delete already happened
        pass
    return True


def restore_application(job_id: int, account_slug: str) -> bool:
    """Bring a soft-deleted job back into the tracker with its previous
    application_status intact. False if it isn't this account's or isn't
    currently deleted."""
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT rj.id FROM run_jobs rj JOIN runs r ON r.request_id = rj.request_id "
            "WHERE rj.id = ? AND r.account_slug = ? AND rj.deleted_at IS NOT NULL",
            (job_id, account_slug),
        ).fetchone()
        if row is None:
            return False
        conn.execute("UPDATE run_jobs SET deleted_at = NULL WHERE id = ?", (job_id,))
        conn.commit()
    finally:
        conn.close()
    try:          # reopen the Workspace application if the delete above archived it
        from app.workspace import board_sync
        board_sync.workspace_reopened_from_tracker(job_id)
    except Exception:  # noqa: BLE001
        pass
    return True


def hard_delete_application(job_id: int, account_slug: str) -> dict | None:
    """Permanently remove one soft-deleted, owned job now (the "Delete
    permanently" button). Returns {output_dir, resume_pdf_filename} for the
    caller to unlink the PDF, or None if nothing matched."""
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT rj.id, rj.resume_pdf_filename, r.output_dir "
            "FROM run_jobs rj JOIN runs r ON r.request_id = rj.request_id "
            "WHERE rj.id = ? AND r.account_slug = ? AND rj.deleted_at IS NOT NULL",
            (job_id, account_slug),
        ).fetchone()
        if row is None:
            return None
        conn.execute("DELETE FROM run_jobs WHERE id = ?", (job_id,))
        conn.commit()
        return {"output_dir": row["output_dir"], "resume_pdf_filename": row["resume_pdf_filename"]}
    finally:
        conn.close()


def list_deleted_applications_for_account(account_slug: str, limit: int = 200) -> list[dict]:
    """The Recently deleted panel's rows - newest deletion first."""
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT rj.id, r.created_at, rj.deleted_at, "
            "COALESCE(NULLIF(rj.company, ''), rj.stem) AS company, rj.role, rj.outcome "
            "FROM run_jobs rj JOIN runs r ON r.request_id = rj.request_id "
            "WHERE r.account_slug = ? AND rj.deleted_at IS NOT NULL "
            "ORDER BY rj.deleted_at DESC LIMIT ?",
            (account_slug, limit),
        )
        return [dict(r) for r in rows]
    finally:
        conn.close()


def purge_expired_deleted(older_than_days: int = DELETED_RETENTION_DAYS) -> dict:
    """System-wide: drop every run_jobs row soft-deleted more than
    `older_than_days` ago, and unlink each one's tailored PDF. Called from
    app/worker.py's purge_deleted_jobs cron. deleted_at is server-local
    "YYYY-MM-DD HH:MM:SS" (see _now), so a string compare is a time compare."""
    cutoff = (datetime.now() - timedelta(days=older_than_days)).strftime("%Y-%m-%d %H:%M:%S")
    conn = get_connection()
    try:
        doomed = conn.execute(
            "SELECT rj.id, rj.resume_pdf_filename, r.output_dir "
            "FROM run_jobs rj JOIN runs r ON r.request_id = rj.request_id "
            "WHERE rj.deleted_at IS NOT NULL AND rj.deleted_at < ?",
            (cutoff,),
        ).fetchall()
        if doomed:
            conn.executemany(
                "DELETE FROM run_jobs WHERE id = ?", [(r["id"],) for r in doomed]
            )
            conn.commit()
    finally:
        conn.close()

    pdfs_deleted = 0
    pdf_errors = 0
    for r in doomed:
        name, out_dir = r["resume_pdf_filename"], r["output_dir"]
        if not name or not out_dir:
            continue
        try:
            path = (Path(out_dir) / name).resolve()
            # Stay inside the run's own output dir - never follow "name" out of it.
            if Path(out_dir).resolve() in path.parents and path.is_file():
                path.unlink()
                pdfs_deleted += 1
        except OSError:
            pdf_errors += 1
    return {"rows": len(doomed), "pdfs_deleted": pdfs_deleted, "pdf_errors": pdf_errors}


def needs_attention(
    account_slug: str, applied_stale_days: int = 10, tailored_stale_days: int = 5
) -> dict:
    """Two short lists for the dashboard's "Needs attention" nudge - jobs the
    tracker has gone quiet on, surfaced instead of silently aging:

    - stale_applied: sitting at 'applied' or 'interview' with no status
      change in `applied_stale_days` - a nudge to follow up, or to update the
      real outcome if you already heard back and forgot to mark it.
    - forgotten_to_apply: successfully tailored `tailored_stale_days` ago but
      still at the default 'not_applied' - a nudge that this may have been
      tailored and then never actually sent, or sent and never marked.

    A tailored job you genuinely decided not to send never stops being
    'not_applied' on its own, so it nagged here forever. The way to clear it
    for one job is to Delete it from the tracker (soft delete -> deleted_at
    set), which drops it from forgotten_to_apply along with every other
    query here; a 'not_applying' status used to serve this and was replaced
    by Delete on 2026-09-10 (see _migrate_not_applying_to_deleted). There's
    no separate dismiss button, since a global dismiss would also hide the
    next real stale item.

    Cutoffs are computed in Python (see app/usage.py's summary_for_account
    for why - SQLite's own 'now' is UTC, these columns are stamped in the
    server's local time via _now()) and passed as literal bound timestamps,
    not resolved via SQLite's 'now' keyword.
    """
    conn = get_connection()
    try:
        applied_cutoff = (datetime.now() - timedelta(days=applied_stale_days)).strftime("%Y-%m-%d %H:%M:%S")
        tailored_cutoff = (datetime.now() - timedelta(days=tailored_stale_days)).strftime("%Y-%m-%d %H:%M:%S")
        stale_applied = conn.execute(
            "SELECT rj.id, COALESCE(NULLIF(rj.company, ''), rj.stem) AS company, rj.role, "
            "rj.application_status, rj.status_updated_at "
            "FROM run_jobs rj JOIN runs r ON r.request_id = rj.request_id "
            "WHERE r.account_slug = ? AND rj.deleted_at IS NULL "
            # outcome = 'succeeded' like forgotten below and every stat in this
            # module: the tracker lets a status be set on any row, and a failed,
            # skipped or duplicate job (no tailored resume) marked "applied"
            # would otherwise nag "follow up" forever. No live row was affected
            # when this was added; it was a latent gap found in an audit.
            "AND rj.outcome = 'succeeded' "
            "AND rj.application_status IN ('applied', 'interview') "
            "AND rj.status_updated_at <= ? ORDER BY rj.status_updated_at ASC",
            (account_slug, applied_cutoff),
        ).fetchall()
        forgotten = conn.execute(
            "SELECT rj.id, COALESCE(NULLIF(rj.company, ''), rj.stem) AS company, rj.role, r.created_at "
            "FROM run_jobs rj JOIN runs r ON r.request_id = rj.request_id "
            "WHERE r.account_slug = ? AND rj.deleted_at IS NULL "
            "AND rj.outcome = 'succeeded' AND rj.application_status = 'not_applied' "
            "AND r.created_at <= ? ORDER BY r.created_at ASC",
            (account_slug, tailored_cutoff),
        ).fetchall()
        return {
            "stale_applied": [dict(r) for r in stale_applied],
            "forgotten_to_apply": [dict(r) for r in forgotten],
        }
    finally:
        conn.close()


def job_success_rate_by_resume(account_slug: str, min_applied: int = 5) -> list[dict]:
    """Same Interview-or-Offer / applied-or-later formula as
    job_application_success_rate(), broken out per saved RESUME (the small
    handful in the resumes table - "Technical" vs "Leadership", say) rather
    than per individual tailored PDF, of which there could be hundreds - one
    row per master resume you've actually used, not one per job.

    A resume needs at least `min_applied` real applied-or-later jobs before
    it's included at all - otherwise a resume used only a handful of times
    can show a headline rate (e.g. "25%" off a single lucky interview in 4
    tries) that reads as a real signal sitting right next to a resume with
    real sample size behind it, when it's actually just noise. Excluded
    resumes simply don't appear rather than showing a rate not worth
    trusting yet - same "not enough data, so say nothing" instinct as the
    account-wide stat showing "-" until it has any data at all.

    Sorted by rate descending, ties broken by more data first, so the
    resume actually worth using floats to the top.
    """
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT r.resume_slug, rj.application_status, COUNT(*) AS n "
            "FROM run_jobs rj JOIN runs r ON r.request_id = rj.request_id "
            "WHERE r.account_slug = ? AND rj.deleted_at IS NULL AND rj.outcome = 'succeeded' "
            "GROUP BY r.resume_slug, rj.application_status",
            (account_slug,),
        ).fetchall()
    finally:
        conn.close()

    by_resume: dict[str, dict[str, int]] = {}
    for row in rows:
        by_resume.setdefault(row["resume_slug"], {})[row["application_status"]] = row["n"]

    labels = {r["slug"]: r["label"] for r in resumes.list_for_account(account_slug)}

    out = []
    for slug, counts in by_resume.items():
        applied_total = sum(counts.get(s, 0) for s in ("applied", "interview", "offer", "rejected", "withdrawn"))
        if applied_total < min_applied:
            continue
        successes = counts.get("interview", 0) + counts.get("offer", 0)
        out.append({
            "resume_slug": slug,
            "resume_label": labels.get(slug, slug),
            "applied_total": applied_total,
            "successes": successes,
            "rate": round(100 * successes / applied_total),
        })
    out.sort(key=lambda r: (-r["rate"], -r["applied_total"]))
    return out


def job_application_success_rate(account_slug: str) -> int | None:
    """Job success rate for the dashboard's Overview KPIs - a genuinely
    different measure from stats_for_account's "resume success rate" (which
    is about whether the model could tailor a resume at all, JDs in vs PDFs
    out). This one is about real-world outcomes on jobs actually applied to:
    an Interview or Offer counts as a success, out of every job whose
    application_status is no longer "not_applied" (Applied, Interview,
    Offer, Rejected, or Withdrawn count toward the denominator) - a job
    still sitting as "not yet applied" isn't a real attempt yet, so it's
    excluded from both sides of the fraction rather than silently counting
    against you. A job deleted from the tracker (deleted_at set) is gone
    from this and every other stat here."""
    conn = get_connection()
    try:
        rows = conn.execute(
            # outcome = 'succeeded' only (added 2026-09-02). The tracker lets a
            # status be set on any row, and in real data failed and duplicate
            # jobs had been marked 'withdrawn' - which put jobs that never
            # produced a resume into the denominator of a rate about jobs
            # actually applied to. Matches score_outcome_correlation, which
            # already filtered this way.
            "SELECT rj.application_status, COUNT(*) AS n FROM run_jobs rj "
            "JOIN runs r ON r.request_id = rj.request_id "
            "WHERE r.account_slug = ? AND rj.deleted_at IS NULL AND rj.outcome = 'succeeded' "
            "GROUP BY rj.application_status",
            (account_slug,),
        ).fetchall()
        counts = {row["application_status"]: row["n"] for row in rows}
        applied_total = sum(counts.get(s, 0) for s in ("applied", "interview", "offer", "rejected", "withdrawn"))
        if not applied_total:
            return None
        successes = counts.get("interview", 0) + counts.get("offer", 0)
        return round(100 * successes / applied_total)
    finally:
        conn.close()


_GRANULARITY = {
    "day": ("%Y-%m-%d", 14, 14),
    "week": ("%Y-%W", 8, 8 * 7),
    "month": ("%Y-%m", 6, 6 * 31),
}


def tailored_counts(account_slug: str, granularity: str) -> list[dict]:
    """Count of successfully-tailored jobs per period, oldest first, zero-
    filled - same idea as app/usage.py's monthly_totals, generalized to day/
    week/month for the Overview tab's granularity toggle."""
    fmt, periods, cutoff_days = _GRANULARITY.get(granularity, _GRANULARITY["week"])
    conn = get_connection()
    try:
        # Same fix as app/usage.py's spend_totals: date('now', ...) is
        # SQLite's own UTC clock, but created_at is stamped in the server's
        # local (EDT) time, so the cutoff has to be computed in Python too or
        # it can clip the oldest bucket short by up to a day.
        cutoff = (datetime.now() - timedelta(days=cutoff_days)).strftime("%Y-%m-%d")
        rows = {
            r["bucket"]: r["n"] for r in conn.execute(
                f"SELECT strftime('{fmt}', r.created_at) AS bucket, COUNT(*) AS n "
                "FROM run_jobs rj JOIN runs r ON r.request_id = rj.request_id "
                "WHERE r.account_slug = ? AND rj.deleted_at IS NULL AND rj.outcome = 'succeeded' "
                "AND r.created_at >= ? GROUP BY bucket",
                (account_slug, cutoff),
            )
        }
    finally:
        conn.close()

    now = datetime.now()
    out = []
    if granularity == "day":
        for i in range(periods - 1, -1, -1):
            d = now - timedelta(days=i)
            key = d.strftime("%Y-%m-%d")
            out.append({"label": d.strftime("%b %d"), "total": rows.get(key, 0)})
    elif granularity == "week":
        for i in range(periods - 1, -1, -1):
            d = now - timedelta(weeks=i)
            key = d.strftime("%Y-%W")
            out.append({"label": "Wk of " + (d - timedelta(days=d.weekday())).strftime("%b %d"), "total": rows.get(key, 0)})
    else:
        month_labels = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
        year, month = now.year, now.month
        for i in range(periods - 1, -1, -1):
            y, m = year, month - i
            while m <= 0:
                m += 12
                y -= 1
            key = f"{y:04d}-{m:02d}"
            out.append({"label": month_labels[m - 1], "total": rows.get(key, 0)})
    return out


def list_for_account(account_slug: str, limit: int = 20) -> list[dict]:
    """This account's most recent runs, newest first - for the dashboard's
    Billing/history section."""
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT request_id, created_at, status, resume_slug, jobs_total, "
            "jobs_succeeded, jobs_failed, to_email FROM runs "
            "WHERE account_slug = ? ORDER BY created_at DESC LIMIT ?",
            (account_slug, limit),
        )
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_run(request_id: str) -> dict | None:
    conn = get_connection()
    try:
        row = conn.execute("SELECT * FROM runs WHERE request_id = ?", (request_id,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def get_jobs(request_id: str) -> list[dict]:
    conn = get_connection()
    try:
        return [
            {"stem": r["stem"], "jd": r["jd_text"]}
            for r in conn.execute(
                "SELECT stem, jd_text FROM run_jobs WHERE request_id = ?", (request_id,)
            )
        ]
    finally:
        conn.close()


def recent_jd_texts_for_account(
    account_slug: str, exclude_request_id: str, limit: int = 200
) -> list[tuple[str, str]]:
    """This account's own past job descriptions, newest first - the
    comparison pool for app/jd_similarity.py's near-duplicate check (see
    worker.py), which extends the vendored exact-match duplicate skip to
    also catch the same job reposted across different job boards. Capped at
    `limit` so a long-lived account doesn't turn every new submission into
    an ever-growing pile of word-overlap comparisons; only the most recent
    history matters in practice; a job reposted from months ago is unlikely
    to be why someone pastes it again today."""
    conn = get_connection()
    try:
        # outcome = 'succeeded' only: mirror jd_index's "only delivered jobs
        # count" rule. Without this, a run that errored (leaving 'pending'
        # jobs) or a run whose jobs were themselves skipped as duplicates
        # ('duplicate') poisons the comparison pool - every retry of the same
        # JDs then reports "near-duplicate of itself" and never tailors.
        rows = conn.execute(
            "SELECT rj.stem, rj.jd_text FROM run_jobs rj "
            "JOIN runs r ON r.request_id = rj.request_id "
            "WHERE r.account_slug = ? AND r.request_id != ? "
            "AND rj.outcome = 'succeeded' "
            "ORDER BY r.created_at DESC LIMIT ?",
            (account_slug, exclude_request_id, limit),
        ).fetchall()
        return [(row["stem"], row["jd_text"]) for row in rows]
    finally:
        conn.close()


def get_batches(request_id: str) -> list[dict]:
    conn = get_connection()
    try:
        return [
            {"id": r["batch_id"], "label": r["label"], "requests": r["requests"]}
            for r in conn.execute(
                "SELECT batch_id, label, requests FROM run_batches WHERE request_id = ? ORDER BY id",
                (request_id,),
            )
        ]
    finally:
        conn.close()


# Which phase a running batch is actually in, read from the LATEST batch's
# label rather than a generic "still working on it" - see routes.py's
# status_lookup (the original home of this) for the free-ness argument
# (recover_batch.batch_record already writes this label the moment
# batch_runner submits each phase). Moved here 2026-09-03 so the dashboard's
# "N batches running" notification can share the exact same wording instead
# of guessing at its own. Checked in order, most specific first: "tailor
# retry" and both warm-up variants must be matched before the generic
# "keyword-match"/"tailor" fallbacks, since a retry or warm-up label also
# starts with those.
_PHASE_LABELS: tuple[tuple, ...] = (
    (lambda l: l.startswith("keyword-match") and "warm-up" in l, "warming up the cache, checking job fit"),
    (lambda l: l.startswith("tailor retry"), "redoing a couple at a lighter setting"),
    (lambda l: l.startswith("tailor") and "warm-up" in l, "warming up the cache, tailoring"),
    (lambda l: l.startswith("keyword-match"), "checking job fit"),
    (lambda l: l.startswith("tailor"), "tailoring your resume(s)"),
    (lambda l: l == "rescore", "scoring the finished resumes"),
)


def run_phase(request_id: str) -> str:
    batches = get_batches(request_id)
    if not batches:
        return "getting started"
    label = (batches[-1].get("label") or "").strip().lower()
    for matches, text in _PHASE_LABELS:
        if matches(label):
            return text
    return "in progress"


def active_and_recent_runs(account_slug: str, recent_hours: int = 24) -> dict:
    """For the dashboard's "batches running" notification: every run for this
    account still `status = 'running'` (with its current phase, same wording
    status_lookup shows), plus any run that finished in the last
    `recent_hours` (done/mail_failed/error) - shown once as a green/amber/red
    completion notice instead of forever, the same "recent" idea as
    needs_attention's own cutoffs above, computed in Python for the same
    reason (these columns are stamped in the server's local time)."""
    conn = get_connection()
    try:
        running = conn.execute(
            "SELECT request_id, created_at, jobs_total FROM runs "
            "WHERE account_slug = ? AND status = 'running' ORDER BY created_at ASC",
            (account_slug,),
        ).fetchall()
        cutoff = (datetime.now() - timedelta(hours=recent_hours)).strftime("%Y-%m-%d %H:%M:%S")
        recent_done = conn.execute(
            "SELECT request_id, created_at, updated_at, status, jobs_total, jobs_succeeded, "
            "jobs_failed, mail_error, error_message FROM runs "
            "WHERE account_slug = ? AND status != 'running' AND updated_at >= ? "
            "ORDER BY updated_at DESC",
            (account_slug, cutoff),
        ).fetchall()
        return {
            "running": [
                {**dict(r), "phase": run_phase(r["request_id"])} for r in running
            ],
            "recent_done": [dict(r) for r in recent_done],
        }
    finally:
        conn.close()


def stuck_runs(stale_hours: int = 2) -> list[dict]:
    """System-wide (every account, admin tool only - see admin_routes.py's
    Batch Recovery tab) list of runs that look orphaned: `status = 'running'`
    with no batch-submission activity in `stale_hours`.

    "No activity" means the LATEST `run_batches` row for this request_id
    (batch_runner logs one every time it submits a phase - keyword-match,
    tailor, rescore) is older than the cutoff, or there is no batch row at
    all and the run itself is older than the cutoff (submitted, and the
    worker never even got as far as submitting a batch - a crash right at
    startup, or the run was never picked off the queue). A run legitimately
    mid-batch keeps getting fresh run_batches rows as phases complete, so
    this only flags a run that has gone quiet, not one that's simply slow -
    same reasoning as needs_attention's cutoffs above.

    Deliberately read-only: this never touches queue/, never calls the
    LLM API, and never writes anything - see admin_batch_recovery.html
    for the manual recovery command this surfaces instead of a "Recover"
    button (recover_batch.py fetches real, already-billed batch results and
    writes PDFs, but knows nothing about this app's run_jobs/email/billing
    tables - a human still has to reconcile the tracker afterward, so a
    silent one-click "fix" here would be dishonest about what it actually
    did).
    """
    conn = get_connection()
    try:
        cutoff = (datetime.now() - timedelta(hours=stale_hours)).strftime("%Y-%m-%d %H:%M:%S")
        rows = conn.execute(
            "SELECT r.request_id, r.account_slug, r.created_at, r.jobs_total, r.session_dir, "
            "  (SELECT b.label FROM run_batches b WHERE b.request_id = r.request_id "
            "     ORDER BY b.id DESC LIMIT 1) AS last_label, "
            "  (SELECT b.recorded_at FROM run_batches b WHERE b.request_id = r.request_id "
            "     ORDER BY b.id DESC LIMIT 1) AS last_activity, "
            "  (SELECT GROUP_CONCAT(b.batch_id) FROM run_batches b WHERE b.request_id = r.request_id) AS batch_ids "
            "FROM runs r WHERE r.status = 'running' "
            "  AND COALESCE((SELECT b.recorded_at FROM run_batches b WHERE b.request_id = r.request_id "
            "                ORDER BY b.id DESC LIMIT 1), r.created_at) <= ? "
            "ORDER BY r.created_at ASC",
            (cutoff,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def add_batch_record(request_id: str, record: dict) -> None:
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO run_batches (request_id, batch_id, label, requests, recorded_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (request_id, record["id"], record["label"], record["requests"], _now()),
        )
        conn.execute("UPDATE runs SET updated_at = ? WHERE request_id = ?", (_now(), request_id))
        conn.commit()
    finally:
        conn.close()


def update_status(request_id: str, **fields) -> None:
    """fields may include: status, jobs_succeeded, jobs_failed, output_dir,
    mail_error, error_message."""
    if not fields:
        return
    fields["updated_at"] = _now()
    columns = ", ".join(f"{k} = ?" for k in fields)
    conn = get_connection()
    try:
        conn.execute(
            f"UPDATE runs SET {columns} WHERE request_id = ?",
            (*fields.values(), request_id),
        )
        conn.commit()
    finally:
        conn.close()
