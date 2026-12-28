"""One-time import of resume-pipeline's flat-file state into tailorbird.db.

Source of truth stays at /home/sundar/resume-pipeline while this app runs in
parallel; this script reads a snapshot of it and is safe to re-run (it clears
and repopulates the migrated tables each time, so it stays idempotent as long
as the source app.py is untouched). logins.csv is intentionally NOT migrated
-- see app/schema.sql.
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from app.db import get_connection, init_db  # noqa: E402

SOURCE = Path("/home/sundar/resume-pipeline")


def migrate_accounts_and_resumes(conn):
    users = json.loads((SOURCE / "users.json").read_text()) if (SOURCE / "users.json").exists() else []
    resume_files = sorted((SOURCE / "resumes").glob("*.json"))

    conn.execute("DELETE FROM account_resumes")
    conn.execute("DELETE FROM accounts")
    conn.execute("DELETE FROM api_keys")
    conn.execute("DELETE FROM resumes")

    # The operator's own single unnamed resume (config.RESUME_JSON_PATH in the
    # old app) - public_intake.py offers it as "My default resume" on the
    # shared-password path only. Migrated under the literal slug "default" to
    # match the identity string that path already uses for its API key.
    default_resume = SOURCE / "resume.json"
    if default_resume.exists():
        conn.execute(
            "INSERT INTO resumes (slug, data_json, updated_at) VALUES ('default', ?, ?)",
            (default_resume.read_text(), str(default_resume.stat().st_mtime)),
        )
        default_enc = default_resume.with_suffix(".key.enc")
        default_plain = default_resume.with_suffix(".key")
        # (Neither exists in the source app today, but handle them the same
        # way as named resumes' sidecars in case that changes.)
        if default_enc.exists():
            blob = json.loads(default_enc.read_text())
            scrypt = blob.get("scrypt", {})
            conn.execute(
                """INSERT INTO api_keys
                   (resume_slug, locked, plaintext_key, salt_b64, ciphertext_b64,
                    scrypt_n, scrypt_r, scrypt_p)
                   VALUES ('default', 1, NULL, ?, ?, ?, ?, ?)""",
                (blob["salt"], blob["ciphertext"], scrypt.get("n"), scrypt.get("r"), scrypt.get("p")),
            )
        elif default_plain.exists():
            conn.execute(
                """INSERT INTO api_keys
                   (resume_slug, locked, plaintext_key, salt_b64, ciphertext_b64,
                    scrypt_n, scrypt_r, scrypt_p)
                   VALUES ('default', 0, ?, NULL, NULL, NULL, NULL, NULL)""",
                (default_plain.read_text().strip(),),
            )

    for path in resume_files:
        slug = path.stem
        data = path.read_text()
        conn.execute(
            "INSERT INTO resumes (slug, data_json, updated_at) VALUES (?, ?, ?)",
            (slug, data, path.stat().st_mtime.__str__()),
        )

        enc_path = path.with_suffix(".key.enc")
        plain_path = path.with_suffix(".key")
        if enc_path.exists():
            blob = json.loads(enc_path.read_text())
            scrypt = blob.get("scrypt", {})
            conn.execute(
                """INSERT INTO api_keys
                   (resume_slug, locked, plaintext_key, salt_b64, ciphertext_b64,
                    scrypt_n, scrypt_r, scrypt_p)
                   VALUES (?, 1, NULL, ?, ?, ?, ?, ?)""",
                (slug, blob["salt"], blob["ciphertext"],
                 scrypt.get("n"), scrypt.get("r"), scrypt.get("p")),
            )
        elif plain_path.exists():
            conn.execute(
                """INSERT INTO api_keys
                   (resume_slug, locked, plaintext_key, salt_b64, ciphertext_b64,
                    scrypt_n, scrypt_r, scrypt_p)
                   VALUES (?, 0, ?, NULL, NULL, NULL, NULL, NULL)""",
                (slug, plain_path.read_text().strip()),
            )

    resume_slugs = {p.stem for p in resume_files}
    for user in users:
        conn.execute(
            "INSERT INTO accounts (slug, label, username, salt_b64, password_hash_b64, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                user["slug"], user["label"],
                # Username seeded from this account's own resume filename (its
                # first granted resume, since that's what's stable and unique
                # today) - "for now" per the user's own request; nothing about
                # the schema ties it to that resume going forward.
                next((r for r in user.get("resumes", []) if r in resume_slugs), user["slug"]),
                user["salt"], user["hash"], user["created"],
            ),
        )
        for resume_slug in user.get("resumes", []):
            if resume_slug in resume_slugs:
                conn.execute(
                    "INSERT OR IGNORE INTO account_resumes (account_slug, resume_slug) VALUES (?, ?)",
                    (user["slug"], resume_slug),
                )

    return len(resume_files) + (1 if default_resume.exists() else 0), len(users)


def migrate_jd_index(conn):
    index_path = SOURCE / "output" / "jd_index.json"
    conn.execute("DELETE FROM jd_index")
    if not index_path.exists():
        return 0

    data = json.loads(index_path.read_text())
    count = 0
    for owner, entries in data.get("owners", {}).items():
        for fingerprint, entry in entries.items():
            conn.execute(
                "INSERT INTO jd_index (owner, fingerprint, job_id, pdf_path, delivered_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (owner, fingerprint, entry["job_id"], entry["pdf"], entry["delivered"]),
            )
            count += 1
    return count


def migrate_logins(conn):
    """Historical logins.csv rows, one-time, into audit_log - the login
    TIMES/session names, not the CSV file itself (docs/DEVELOPMENT.md's "logins.csv
    (Tailorbird has its own, separate audit_log table instead - not the
    same history)" refers to that raw file never being carried over
    wholesale, not to this metadata backfill). New logins from this app go
    straight into audit_log going forward (see app/audit.py).

    Real bug fixed 2026-08-30 (found by ultrareview): this used to
    concatenate row["password_used"] - the actual CLEARTEXT password typed
    at that login, including the old app's shared APP_PASSWORDS - into
    identity. That copied real credentials out of a flat CSV most people
    never open and into a SQL table this app's own code queries and could
    render, widening exposure rather than narrowing it. The password adds
    no real audit value (which session logged in, and when, is what
    matters) - dropped entirely, identity is just the session name now.
    """
    import csv

    log_path = SOURCE / "logins.csv"
    conn.execute("DELETE FROM audit_log WHERE detail = 'migrated from logins.csv'")
    if not log_path.exists():
        return 0

    count = 0
    with log_path.open(newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            conn.execute(
                "INSERT INTO audit_log (occurred_at, login_kind, identity, detail, location) "
                "VALUES (?, 'legacy', ?, 'migrated from logins.csv', ?)",
                (row.get("time", ""), row.get("session_name", ""), row.get("location", "")),
            )
            count += 1
    return count


def migrate_legacy_requests(conn):
    """Backfill sessions/_requests/<id>.json (bulk_runner's per-request status
    files) so a request_id the old app handed out still resolves in /status
    here. One-time, not live-synced - see app/schema.sql's legacy_runs."""
    requests_dir = SOURCE / "sessions" / "_requests"
    conn.execute("DELETE FROM legacy_runs")
    if not requests_dir.is_dir():
        return 0

    count = 0
    for path in sorted(requests_dir.glob("*.json")):
        try:
            state = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        conn.execute(
            """INSERT INTO legacy_runs
               (request_id, created_at, status, to_email, owner, jobs_total,
                jobs_succeeded, jobs_failed, batch_count, output_dir, mail_error, error_message)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                state["request_id"], state.get("started", ""), state.get("state", "unknown"),
                state.get("to_email", ""), state.get("owner", ""), state.get("jobs", 0),
                state.get("succeeded"), state.get("failed"), len(state.get("batches", [])),
                state.get("output_dir"), state.get("mail_error"), state.get("error"),
            ),
        )
        count += 1
    return count


def verify(conn, expected_resumes, expected_accounts, expected_jd_entries, expected_logins, expected_legacy_requests):
    counts = {
        table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for table in ("resumes", "accounts", "account_resumes", "api_keys", "jd_index", "audit_log", "legacy_runs")
    }
    print("Row counts:", counts)
    assert counts["resumes"] == expected_resumes, "resume count mismatch"
    assert counts["accounts"] == expected_accounts, "account count mismatch"
    assert counts["jd_index"] == expected_jd_entries, "jd_index count mismatch"
    assert counts["audit_log"] == expected_logins, "audit_log (migrated logins) count mismatch"
    assert counts["legacy_runs"] == expected_legacy_requests, "legacy_runs count mismatch"

    # Spot-check: every migrated resume's JSON round-trips and every account's
    # granted resumes actually exist in the resumes table.
    for row in conn.execute("SELECT slug, data_json FROM resumes"):
        json.loads(row["data_json"])
    for row in conn.execute(
        "SELECT account_slug, resume_slug FROM account_resumes ar "
        "LEFT JOIN resumes r ON r.slug = ar.resume_slug WHERE r.slug IS NULL"
    ):
        raise AssertionError(f"account {row['account_slug']} grants missing resume {row['resume_slug']}")

    print("Verification passed.")


def main():
    # Real bug fixed 2026-08-30 (found by ultrareview): every migrate_*
    # function below treats a MISSING source file/directory exactly like an
    # EMPTY one (both just mean "nothing found to migrate"), but
    # migrate_accounts_and_resumes still unconditionally runs its four
    # DELETE statements before checking that - so re-running this script
    # after SOURCE has been moved, renamed, or is simply unmounted wipes
    # every already-migrated account/resume/api_key row, and verify()'s own
    # counts (0 == 0) pass anyway since "expected" was also computed as 0
    # from that same missing source. This one check is the difference
    # between "nothing new to migrate" and "SOURCE itself is gone" -
    # refuses outright rather than silently treating them the same.
    if not SOURCE.exists():
        raise SystemExit(
            f"Refusing to migrate: source directory {SOURCE} does not exist. "
            "If this is deliberate (the old app has been decommissioned), "
            "don't run this script again rather than letting it wipe the "
            "already-migrated data."
        )
    init_db()
    conn = get_connection()
    try:
        n_resumes, n_accounts = migrate_accounts_and_resumes(conn)
        n_jd = migrate_jd_index(conn)
        n_logins = migrate_logins(conn)
        n_legacy_requests = migrate_legacy_requests(conn)
        conn.commit()
        verify(conn, n_resumes, n_accounts, n_jd, n_logins, n_legacy_requests)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
