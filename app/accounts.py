"""Per-person accounts, backed by the `accounts`/`account_resumes` tables
instead of resume-pipeline's users.json.

Ports app/legacy/users.py's hashing scheme (same scrypt parameters, same
generated-password word lists) verbatim, since that's the hard-won detail
worth keeping byte-for-byte identical. The storage layer is new: this app's
accounts table is a one-time snapshot of the old users.json (see
migrate_data.py) that now evolves independently - see START_HERE.md's "no
live sync between the two apps" - so this module talks to SQLite directly
rather than importing users.py's file-backed _load/_save.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from datetime import datetime

from app.db import get_connection

# Same constants as app/legacy/users.py - kept identical so hashes computed
# by either implementation are indistinguishable and equally hard to guess.
_N, _R, _P = 2 ** 15, 8, 1

_ADJECTIVES = (
    "amber brave calm clever coral crisp eager fair gentle golden happy ivory "
    "jolly keen lively lucky mellow noble olive proud quick quiet rapid royal "
    "sharp silver smooth solar sunny swift tidy true vivid warm wise zesty"
).split()
_NOUNS = (
    "anchor arrow badger beacon canyon cedar comet coral delta ember falcon "
    "forest garnet harbor heron island jasper kestrel lantern maple meadow "
    "onyx orbit otter pebble quartz raven ridge river sable summit thistle "
    "tiger topaz valley walnut willow"
).split()


def generate_password() -> str:
    return "{}-{}-{:02d}".format(
        secrets.choice(_ADJECTIVES),
        secrets.choice(_NOUNS),
        secrets.randbelow(100),
    )


# Fixed, non-secret salt used only to burn the same scrypt time on a login
# for an account that does not exist - see verify().
_DUMMY_SALT = b"tailorbird-timing-equalizer"


def _hash(password: str, salt: bytes) -> str:
    raw = hashlib.scrypt(
        password.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32, maxmem=64 * 1024 * 1024
    )
    return base64.b64encode(raw).decode()


def hash_password(password: str) -> tuple[str, str]:
    """(salt_b64, password_hash_b64) for a fresh password - used by
    app/account_requests.py to hash a request's chosen password immediately,
    before an admin ever reviews it, so the plaintext is never stored."""
    salt = secrets.token_bytes(16)
    return base64.b64encode(salt).decode(), _hash(password, salt)


def get_account(slug: str) -> dict | None:
    conn = get_connection()
    try:
        row = conn.execute("SELECT * FROM accounts WHERE slug = ?", (slug,)).fetchone()
        if not row:
            return None
        resumes = [
            r["resume_slug"]
            for r in conn.execute(
                "SELECT resume_slug FROM account_resumes WHERE account_slug = ?", (slug,)
            )
        ]
        return {"slug": row["slug"], "label": row["label"], "username": row["username"],
                "email": row["email"], "is_admin": bool(row["is_admin"]),
                "resumes": resumes, "created": row["created_at"]}
    finally:
        conn.close()


def session_identity(slug: str) -> dict | None:
    """The few fields a session needs, in one query.

    app/auth.py's get_session runs on every request (middleware and again in
    each route guard), and get_account() issues a second query to build a
    `resumes` list that session validation never looks at. This is the slim
    version: one row, one table.
    """
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT slug, label, is_admin FROM accounts WHERE slug = ?", (slug,)
        ).fetchone()
        if not row:
            return None
        return {"slug": row["slug"], "label": row["label"], "is_admin": bool(row["is_admin"])}
    finally:
        conn.close()


def get_by_identifier(identifier: str) -> dict | None:
    """Look up an account by username OR email, case-insensitively - either
    identifies it, and login identifiers shouldn't be case-sensitive."""
    if not identifier:
        return None
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT slug FROM accounts WHERE flockara_managed = 0 AND (LOWER(username) = LOWER(?) OR LOWER(email) = LOWER(?))",
            (identifier, identifier),
        ).fetchone()
        return get_account(row["slug"]) if row else None
    finally:
        conn.close()


def password_generation(slug: str) -> str | None:
    """The account's current salt_b64 - changes every time set_password()
    runs (a fresh random salt each time), so it doubles as a free "has the
    password changed since X" marker with no schema change needed. Used by
    auth.py's reset-token verification to invalidate a reset link the
    moment it's actually used, instead of leaving it valid for its whole
    1-hour window even after the password it was for has already changed."""
    conn = get_connection()
    try:
        row = conn.execute("SELECT salt_b64 FROM accounts WHERE slug = ?", (slug,)).fetchone()
        return row["salt_b64"] if row else None
    finally:
        conn.close()


def set_password(slug: str, new_password: str) -> None:
    """Used by the password-reset flow, after the reset token is verified."""
    salt = secrets.token_bytes(16)
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE accounts SET salt_b64 = ?, password_hash_b64 = ? WHERE slug = ?",
            (base64.b64encode(salt).decode(), _hash(new_password, salt), slug),
        )
        conn.commit()
    finally:
        conn.close()


def verify(identifier: str, password: str) -> dict | None:
    """Return the account for this username-or-email/password pair, or None.

    Looked up by identifier first (unlike users.py's password-only verify,
    which scanned every account's hash) - narrows the check to one account
    instead of comparing against everyone's hash on every login. The
    identifier match is case-insensitive (login fields shouldn't be
    case-sensitive); the password itself still is.
    """
    if not identifier:
        return None
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT slug, salt_b64, password_hash_b64 FROM accounts "
            "WHERE flockara_managed = 0 AND (LOWER(username) = LOWER(?) OR LOWER(email) = LOWER(?))",
            (identifier, identifier),
        ).fetchone()
        if not row:
            # Hash anyway against a fixed dummy salt before returning. Without
            # this, an unknown username answered in about a millisecond while
            # a real one took the ~100ms scrypt cost (N=2^15), which is a
            # 100x timing difference and a trivially measurable way to
            # enumerate valid accounts.
            _hash(password, _DUMMY_SALT)
            return None
        salt = base64.b64decode(row["salt_b64"])
        if not hmac.compare_digest(_hash(password, salt), row["password_hash_b64"]):
            return None
        return get_account(row["slug"])
    finally:
        conn.close()


# --- account management (Manage Accounts admin view) ------------------

def list_all() -> list[dict]:
    conn = get_connection()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT slug, label, username, email, is_admin, created_at FROM accounts ORDER BY label"
        )]
    finally:
        conn.close()


def count_admins() -> int:
    conn = get_connection()
    try:
        return conn.execute("SELECT COUNT(*) FROM accounts WHERE is_admin = 1").fetchone()[0]
    finally:
        conn.close()


def admin_emails() -> list[str]:
    """Every admin account's email, for notifying them about something that
    needs review (a new self-serve signup request). Blank emails are skipped."""
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT email FROM accounts WHERE is_admin = 1 AND TRIM(email) <> '' ORDER BY email"
        ).fetchall()
        return [r[0].strip() for r in rows]
    finally:
        conn.close()


def identifier_taken_by_other(slug: str, username: str, email: str) -> bool:
    """True if username/email belongs to a DIFFERENT account - used when
    editing an account, where it's fine for the values to match itself.

    Real bug fixed 2026-08-30 (found by ultrareview): a blank email used to
    match every OTHER account that also left email blank (LOWER('') =
    LOWER('') is true), so a second account with no email set could never
    save a profile edit at all - "That username or email is already used
    by a different account" fired every time, even changing just the
    display name. Only checks the email clause when email is actually set.
    """
    conn = get_connection()
    try:
        if email:
            return bool(conn.execute(
                "SELECT 1 FROM accounts WHERE slug != ? AND (LOWER(username) = LOWER(?) OR (flockara_managed = 0 AND LOWER(email) = LOWER(?)))",
                (slug, username, email),
            ).fetchone())
        return bool(conn.execute(
            "SELECT 1 FROM accounts WHERE slug != ? AND LOWER(username) = LOWER(?)",
            (slug, username),
        ).fetchone())
    finally:
        conn.close()


def update(slug: str, label: str, username: str, email: str, is_admin: bool) -> None:
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE accounts SET label = ?, username = ?, email = ?, is_admin = ? WHERE slug = ?",
            (label, username, email, int(is_admin), slug),
        )
        conn.commit()
    finally:
        conn.close()


def set_resumes(slug: str, resume_slugs: list[str]) -> None:
    """Replace the full set of resumes an account can see."""
    conn = get_connection()
    try:
        conn.execute("DELETE FROM account_resumes WHERE account_slug = ?", (slug,))
        conn.executemany(
            "INSERT INTO account_resumes (account_slug, resume_slug) VALUES (?, ?)",
            [(slug, r) for r in dict.fromkeys(resume_slugs)],  # dict.fromkeys dedupes, keeps order
        )
        conn.commit()
    finally:
        conn.close()


def delete(slug: str) -> None:
    """Deletes the account (account_resumes cascades). Any run this account
    submitted stays - it's just detached (runs.account_slug is nullable and
    has no cascade), same as the safe pattern used to clean up test data."""
    conn = get_connection()
    try:
        conn.execute("UPDATE runs SET account_slug = NULL WHERE account_slug = ?", (slug,))
        conn.execute("DELETE FROM accounts WHERE slug = ?", (slug,))
        conn.commit()
    finally:
        conn.close()
    # A Flockara identity may be linked to this account; do not leave the link
    # pointing at nothing. Imported here because app.identity imports this module.
    from app.identity import service as _identity
    _identity.on_legacy_account_deleted("tailorbird", slug)
