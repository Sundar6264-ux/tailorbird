"""The billing ledger behind the dashboard's Billing section - one row per
billable action an account takes, backed by the `usage_events` table.

Every cost_usd value passed in here should already be a real number derived
from cost_model.py's published rates (see app/routes.py's submit() for the
estimate path and app/worker.py / app/resume_parser.py for the actual-usage
path) - this module only persists and aggregates, it never invents a cost.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from app.db import get_connection


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def record_tailor_run(account_slug: str, request_id: str, jobs_count: int,
                       cost_usd: float, *, actual: bool) -> None:
    """A run's tailoring cost, recorded once by app/worker.py AFTER the run
    finishes and only if it produced tailored resumes (Option B, 2026-08-31):
    the dashboard only ever shows a cost for a run that actually ran. No row
    is written at submit time. `actual` when the real per-token spend came
    back from usage_report.fetch_actual_usage() (batch mode); otherwise the
    value is cost_model.estimate() at the run's real settings (instant mode,
    or a failed usage fetch), still honestly labelled 'estimated'.

    jobs_count is jobs actually TAILORED, so the 'Jobs tailored' KPI and
    avg-cost-per-job both count real output, not submissions - a job rejected
    below the fit floor contributes neither a cost row nor a count."""
    basis = "actual" if actual else "estimated"
    conn = get_connection()
    try:
        # ON CONFLICT DO UPDATE, not a plain INSERT (2026-09-02). A run that
        # gets executed twice must never bill twice. schema.sql now carries a
        # UNIQUE(request_id, kind) index that makes the second write land here
        # instead of adding a row; updating rather than ignoring means the
        # figure ends up as whichever attempt actually finished, which is the
        # one whose resumes were delivered.
        conn.execute(
            """INSERT INTO usage_events
               (account_slug, occurred_at, kind, request_id, cost_usd, cost_basis, jobs_count, detail)
               VALUES (?, ?, 'tailor_run', ?, ?, ?, ?, ?)
               ON CONFLICT(request_id, kind) WHERE request_id IS NOT NULL
               DO UPDATE SET occurred_at=excluded.occurred_at, cost_usd=excluded.cost_usd,
                             cost_basis=excluded.cost_basis, jobs_count=excluded.jobs_count,
                             detail=excluded.detail""",
            (account_slug, _now(), request_id, cost_usd, basis, jobs_count,
             f"{jobs_count} job(s) tailored"),
        )
        conn.commit()
    finally:
        conn.close()


def record_resume_parse(account_slug: str, cost_usd: float, detail: str = "") -> None:
    conn = get_connection()
    try:
        conn.execute(
            """INSERT INTO usage_events
               (account_slug, occurred_at, kind, request_id, cost_usd, cost_basis, jobs_count, detail)
               VALUES (?, ?, 'resume_parse', NULL, ?, 'actual', NULL, ?)""",
            (account_slug, _now(), cost_usd, detail),
        )
        conn.commit()
    finally:
        conn.close()


def record_cover_letter(account_slug: str, cost_usd: float, detail: str = "") -> None:
    """Always 'actual' - a synchronous fast-model call with real usage tokens
    available immediately, same as record_resume_parse. Always billed to
    the account's own key - see app/cover_letter.py's module docstring for
    why this feature has no server-key fallback at all, unlike some other
    dashboard actions."""
    conn = get_connection()
    try:
        conn.execute(
            """INSERT INTO usage_events
               (account_slug, occurred_at, kind, request_id, cost_usd, cost_basis, jobs_count, detail)
               VALUES (?, ?, 'cover_letter', NULL, ?, 'actual', NULL, ?)""",
            (account_slug, _now(), cost_usd, detail),
        )
        conn.commit()
    finally:
        conn.close()


def record_portfolio_ask(account_slug: str, cost_usd: float, detail: str = "") -> None:
    """One answer from the somasundar.dev assistant (app/portfolio_api.py), a
    synchronous fast-model call billed to the account's own key; 'actual' like the
    cover letter, since the response's usage tokens are known immediately."""
    conn = get_connection()
    try:
        conn.execute(
            """INSERT INTO usage_events
               (account_slug, occurred_at, kind, request_id, cost_usd, cost_basis, jobs_count, detail)
               VALUES (?, ?, 'portfolio_ask', NULL, ?, 'actual', NULL, ?)""",
            (account_slug, _now(), cost_usd, detail),
        )
        conn.commit()
    finally:
        conn.close()


def record_fit_review(account_slug: str, cost_usd: float, detail: str = "") -> None:
    """Always 'actual': the review's own response carries its real usage. Billed
    only to the account's own key (app/intelligence/enrich.py has no server key
    fallback), so this is the account's real spend."""
    conn = get_connection()
    try:
        conn.execute(
            """INSERT INTO usage_events
               (account_slug, occurred_at, kind, request_id, cost_usd, cost_basis, jobs_count, detail)
               VALUES (?, ?, 'fit_review', NULL, ?, 'actual', NULL, ?)""",
            (account_slug, _now(), cost_usd, detail),
        )
        conn.commit()
    finally:
        conn.close()


def record_interview_prep(account_slug: str, cost_usd: float, detail: str = "") -> None:
    """Always 'actual', same reasoning as record_cover_letter - always
    billed to the account's own key, see app/interview_prep.py's module
    docstring."""
    conn = get_connection()
    try:
        conn.execute(
            """INSERT INTO usage_events
               (account_slug, occurred_at, kind, request_id, cost_usd, cost_basis, jobs_count, detail)
               VALUES (?, ?, 'interview_prep', NULL, ?, 'actual', NULL, ?)""",
            (account_slug, _now(), cost_usd, detail),
        )
        conn.commit()
    finally:
        conn.close()


def record_duplicate_saved(account_slug: str, duplicate_count: int, cost_usd: float, detail: str = "",
                            request_id: str | None = None) -> None:
    """A run's worth of skipped duplicates (see batch_runner's skip_duplicates
    and jd_index.py) - cost_usd is what those jobs would have cost had they
    actually been tailored, from cost_model.py's real rates at that run's own
    settings, so it's a genuine avoided-cost estimate, not a fabricated
    number. Always 'estimated': the job never ran, so there's no actual
    usage to upgrade it to."""
    conn = get_connection()
    try:
        conn.execute(
            # Same idempotent upsert as record_tailor_run above, and now tied
            # to its run rather than NULL - a duplicate_saved row could not
            # previously be traced back to the run that skipped the jobs, and
            # a re-executed run wrote a second savings row.
            """INSERT INTO usage_events
               (account_slug, occurred_at, kind, request_id, cost_usd, cost_basis, jobs_count, detail)
               VALUES (?, ?, 'duplicate_saved', ?, ?, 'estimated', ?, ?)
               ON CONFLICT(request_id, kind) WHERE request_id IS NOT NULL
               DO UPDATE SET occurred_at=excluded.occurred_at, cost_usd=excluded.cost_usd,
                             jobs_count=excluded.jobs_count, detail=excluded.detail""",
            (account_slug, _now(), request_id, cost_usd, duplicate_count, detail),
        )
        conn.commit()
    finally:
        conn.close()


def duplicate_savings_summary(account_slug: str) -> dict:
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT COALESCE(SUM(jobs_count), 0) AS count, COALESCE(SUM(cost_usd), 0) AS saved "
            "FROM usage_events WHERE account_slug = ? AND kind = 'duplicate_saved'",
            (account_slug,),
        ).fetchone()
        return {"count": row["count"], "saved": row["saved"]}
    finally:
        conn.close()


def summary_for_account(account_slug: str) -> dict:
    conn = get_connection()
    try:
        # kind != 'duplicate_saved': that row is money NOT spent (a skipped
        # duplicate's avoided cost, shown separately on its own cyan card).
        # Summing it into "Total spent" / "Spent this month" inflates both by
        # the savings amount - a real accounting bug.
        totals = conn.execute(
            "SELECT COALESCE(SUM(cost_usd), 0) AS total, COUNT(*) AS n, MAX(occurred_at) AS last_at "
            "FROM usage_events WHERE account_slug = ? AND kind != 'duplicate_saved'",
            (account_slug,),
        ).fetchone()
        # strftime('%Y-%m', 'now') would compare against SQLite's own UTC
        # clock, while occurred_at is stamped in the server's local time
        # (_now(), above) - on this server that's EDT, 4 hours behind UTC,
        # so anything logged in the last ~4 hours of a month's final EDT day
        # would already read as next month to SQLite's 'now' and silently
        # drop out of "this month" even though it's still this month locally.
        # Comparing against a Python-computed local month string avoids that.
        current_month = datetime.now().strftime("%Y-%m")
        this_month = conn.execute(
            "SELECT COALESCE(SUM(cost_usd), 0) AS total FROM usage_events "
            "WHERE account_slug = ? AND kind != 'duplicate_saved' "
            "AND strftime('%Y-%m', occurred_at) = ?",
            (account_slug, current_month),
        ).fetchone()
        tailor = conn.execute(
            "SELECT COALESCE(SUM(jobs_count), 0) AS jobs, COALESCE(SUM(cost_usd), 0) AS cost "
            "FROM usage_events WHERE account_slug = ? AND kind = 'tailor_run'",
            (account_slug,),
        ).fetchone()
        resumes_parsed = conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(cost_usd), 0) AS cost FROM usage_events "
            "WHERE account_slug = ? AND kind = 'resume_parse'",
            (account_slug,),
        ).fetchone()
        return {
            "total_spent": totals["total"],
            "this_month_spent": this_month["total"],
            "event_count": totals["n"],
            "jobs_tailored": tailor["jobs"],
            "tailor_spend": tailor["cost"],
            "avg_cost_per_job": (tailor["cost"] / tailor["jobs"]) if tailor["jobs"] else None,
            "resumes_parsed": resumes_parsed["n"],
            "resume_parse_spend": resumes_parsed["cost"],
            "last_activity_at": totals["last_at"],
        }
    finally:
        conn.close()


_MONTH_LABELS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

# (strftime format, periods to show, days to look back) - day: last 14,
# week: last 8, month: last 6. Same buckets as app/runs.py's tailored_counts,
# so the Overview tab's spend and tailored-resumes charts line up.
_GRANULARITY = {
    "day": ("%Y-%m-%d", 14, 14),
    "week": ("%Y-%W", 8, 8 * 7),
    "month": ("%Y-%m", 6, 6 * 31),
}


def spend_totals(account_slug: str, granularity: str = "month") -> list[dict]:
    """Spend per period, oldest first, zero-filled so the bar chart's x-axis
    never skips around - for the Overview tab's Day/Week/Month toggle."""
    fmt, periods, cutoff_days = _GRANULARITY.get(granularity, _GRANULARITY["month"])
    conn = get_connection()
    try:
        # date('now', ...) would use SQLite's own UTC clock against occurred_at,
        # which is stamped in the server's local time (_now()) - see
        # summary_for_account's "this month" query above for why that mismatch
        # matters. The final per-bucket labels below are already all computed
        # from Python's local `now`, so the SQL-side cutoff has to match it too,
        # not silently clip the oldest bucket short by up to a day.
        cutoff = (datetime.now() - timedelta(days=cutoff_days)).strftime("%Y-%m-%d")
        rows = {
            r["bucket"]: r["total"] for r in conn.execute(
                # kind != 'duplicate_saved', same as summary_for_account
                # (fixed 2026-09-02). That row records money NOT spent - the
                # counterfactual cost of jobs skipped as duplicates - so
                # summing it here charted avoided cost as if it were spend.
                # The "Spent this month" KPI directly above the chart already
                # excluded it, so the two numbers on one page disagreed:
                # sai-krishna-banda's chart read $0.3868 against $0.0925 of
                # real spend, a 4.2x overstatement.
                f"SELECT strftime('{fmt}', occurred_at) AS bucket, SUM(cost_usd) AS total "
                "FROM usage_events WHERE account_slug = ? AND kind != 'duplicate_saved' "
                "AND occurred_at >= ? GROUP BY bucket",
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
            out.append({"label": d.strftime("%b %d"), "total": rows.get(key, 0.0)})
    elif granularity == "week":
        for i in range(periods - 1, -1, -1):
            d = now - timedelta(weeks=i)
            key = d.strftime("%Y-%W")
            out.append({"label": "Wk of " + (d - timedelta(days=d.weekday())).strftime("%b %d"), "total": rows.get(key, 0.0)})
    else:
        year, month = now.year, now.month
        for i in range(periods - 1, -1, -1):
            y, m = year, month - i
            while m <= 0:
                m += 12
                y -= 1
            key = f"{y:04d}-{m:02d}"
            out.append({"label": _MONTH_LABELS[m - 1], "total": rows.get(key, 0.0)})
    return out


def recent_events(account_slug: str, limit: int = 20) -> list[dict]:
    conn = get_connection()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM usage_events WHERE account_slug = ? ORDER BY occurred_at DESC LIMIT ?",
            (account_slug, limit),
        )]
    finally:
        conn.close()
