#!/usr/bin/env python3
"""Weekly "here's what happened" digest email, one per account, meant to run
from a real system cron job (see check_drive_auth.py's docstring for why
cron and not a Claude-session job, which doesn't persist).

Skips an account entirely when there's nothing to report, rather than
sending an empty "you did nothing this week" email - and skips the
persistent demo account by slug, since its on-file email
(demo@tailorbird.app) isn't a real, monitored mailbox.

Reuses runs.needs_attention() (the same data behind the dashboard's amber
nudge) for the "needs attention" section, so the two never drift out of
sync with each other.
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP_DIR))
sys.path.insert(0, str(APP_DIR / "app" / "legacy"))

_SKIP_SLUGS = {"demo-account"}


def _digest_for_account(slug: str, cutoff: str) -> dict | None:
    from app.db import get_connection

    conn = get_connection()
    try:
        tailored = conn.execute(
            "SELECT COUNT(*) FROM run_jobs rj JOIN runs r ON r.request_id = rj.request_id "
            "WHERE r.account_slug = ? AND rj.outcome = 'succeeded' AND r.created_at >= ?",
            (slug, cutoff),
        ).fetchone()[0]
        applied = conn.execute(
            "SELECT COUNT(*) FROM run_jobs rj JOIN runs r ON r.request_id = rj.request_id "
            "WHERE r.account_slug = ? AND rj.application_status = 'applied' AND rj.status_updated_at >= ?",
            (slug, cutoff),
        ).fetchone()[0]
        good_news = conn.execute(
            "SELECT rj.company, rj.role, rj.application_status FROM run_jobs rj "
            "JOIN runs r ON r.request_id = rj.request_id "
            "WHERE r.account_slug = ? AND rj.application_status IN ('interview', 'offer') "
            "AND rj.status_updated_at >= ? ORDER BY rj.status_updated_at DESC",
            (slug, cutoff),
        ).fetchall()
        spend = conn.execute(
            "SELECT COALESCE(SUM(cost_usd), 0) FROM usage_events WHERE account_slug = ? AND occurred_at >= ?",
            (slug, cutoff),
        ).fetchone()[0]
    finally:
        conn.close()

    from app import runs

    attention = runs.needs_attention(slug)

    if (
        tailored == 0
        and applied == 0
        and not good_news
        and not spend
        and not attention["stale_applied"]
        and not attention["forgotten_to_apply"]
    ):
        return None

    return {
        "tailored": tailored,
        "applied": applied,
        "good_news": [dict(r) for r in good_news],
        "spend": spend,
        "attention": attention,
    }


def _format_email(label: str, digest: dict) -> tuple[str, str]:
    import cost_model

    lines = [f"Hi {label},", "", "Here's your Tailorbird week:", ""]
    lines.append(f"- {digest['tailored']} resume(s) tailored")
    lines.append(f"- {digest['applied']} application(s) marked Applied")

    if digest["good_news"]:
        lines.append("")
        lines.append("Good news:")
        for row in digest["good_news"]:
            word = "Interview" if row["application_status"] == "interview" else "Offer"
            company = row["company"] or "a job"
            role = f" - {row['role']}" if row["role"] else ""
            lines.append(f"  - {word}: {company}{role}")

    lines.append("")
    lines.append(f"Spend this week: {cost_model.cents(digest['spend'])}")

    attn = digest["attention"]
    if attn["stale_applied"] or attn["forgotten_to_apply"]:
        lines.append("")
        lines.append("Needs attention:")
        if attn["stale_applied"]:
            n = len(attn["stale_applied"])
            lines.append(f"  - {n} application{'' if n == 1 else 's'} waiting on a follow-up")
        if attn["forgotten_to_apply"]:
            n = len(attn["forgotten_to_apply"])
            lines.append(f"  - {n} tailored resume{'' if n == 1 else 's'} still marked Not yet applied")

    lines.append("")
    lines.append("Check your dashboard for the full picture.")

    subject = f"Your Tailorbird week: {digest['tailored']} tailored, {digest['applied']} applied"
    if digest["good_news"]:
        n = len(digest["good_news"])
        subject += f", {n} interview/offer"

    return subject, "\n".join(lines)


def main() -> int:
    from app import accounts, mailer

    if not mailer.is_configured():
        print("mailer not configured, skipping digest run.")
        return 0

    cutoff = (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
    sent = 0
    for account in accounts.list_all():
        slug = account["slug"]
        email = account.get("email")
        if slug in _SKIP_SLUGS or not email:
            continue
        digest = _digest_for_account(slug, cutoff)
        if digest is None:
            print(f"{slug}: no activity this week, skipped.")
            continue
        subject, body = _format_email(account["label"], digest)
        mailer.send(email, subject, body)
        print(f"{slug}: digest sent to {email}.")
        sent += 1
    print(f"Done. {sent} digest(s) sent.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
