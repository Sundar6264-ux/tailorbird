"""One-time backfill of run_jobs rows that predate the application tracker
(company/role/outcome/resume_pdf_filename - see app/schema.sql, app/worker.py,
app/job_naming.py). Safe to re-run: only touches rows still at their default
('pending' outcome, empty company/role), never rows app/worker.py has already
filled in for a run submitted after this feature shipped.

company/role always get backfilled from the stem (cheap, deterministic).
outcome only gets backfilled to 'succeeded' when the whole parent run
finished with zero failures - a per-job success/fail split for an OLD,
partially-failed run was never recorded, so it's left 'pending' (genuinely
unknown) rather than guessed.

resume_pdf_filename is reconstructed for those succeeded rows using the OLD
naming scheme pdf_renderer.default_output_path actually wrote to disk under
(candidate name from that run's own resume_snapshot_json, not the new
Company_Role scheme - that file was already emailed out under its original
name, so this only points the tracker's download link at it, not renames it),
and only set if that exact file still exists on disk.
"""

import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from app import job_naming  # noqa: E402
from app.db import get_connection, init_db  # noqa: E402


def _old_slug(value: str) -> str:
    """Byte-for-byte the same as app/legacy/pdf_renderer.py's private
    default_output_path()._slug - duplicated here (not imported) because
    it's a closure, not a module-level function."""
    return re.sub(r"[^A-Za-z0-9]+", "", value) or "Unknown"


def backfill_company_role(conn) -> int:
    rows = conn.execute(
        "SELECT id, stem FROM run_jobs WHERE (company IS NULL OR company = '') "
        "AND (role IS NULL OR role = '')"
    ).fetchall()
    for row in rows:
        company, role = job_naming.parse_company_role(row["stem"])
        conn.execute("UPDATE run_jobs SET company = ?, role = ? WHERE id = ?", (company, role, row["id"]))
    return len(rows)


def backfill_outcomes(conn) -> tuple[int, int]:
    succeeded = 0
    found_pdf = 0
    rows = conn.execute(
        "SELECT rj.id, rj.stem, r.status, r.jobs_failed, r.output_dir, r.resume_snapshot_json "
        "FROM run_jobs rj JOIN runs r ON r.request_id = rj.request_id "
        "WHERE rj.outcome = 'pending' AND r.status = 'done' AND r.jobs_failed = 0 "
        "AND r.output_dir IS NOT NULL"
    ).fetchall()
    for row in rows:
        conn.execute("UPDATE run_jobs SET outcome = 'succeeded' WHERE id = ?", (row["id"],))
        succeeded += 1
        try:
            candidate_name = json.loads(row["resume_snapshot_json"]).get("contact", {}).get("name", "Unknown")
        except (json.JSONDecodeError, AttributeError):
            candidate_name = "Unknown"
        old_filename = f"{_old_slug(candidate_name)}_{_old_slug(row['stem'])}_Resume.pdf"
        if (Path(row["output_dir"]) / old_filename).is_file():
            conn.execute(
                "UPDATE run_jobs SET resume_pdf_filename = ? WHERE id = ?", (old_filename, row["id"])
            )
            found_pdf += 1
    return succeeded, found_pdf


if __name__ == "__main__":
    init_db()
    conn = get_connection()
    try:
        named = backfill_company_role(conn)
        succeeded, found_pdf = backfill_outcomes(conn)
        conn.commit()
    finally:
        conn.close()
    print(f"company/role backfilled: {named}")
    print(f"outcome set to succeeded: {succeeded}")
    print(f"resume_pdf_filename recovered from disk: {found_pdf}")
