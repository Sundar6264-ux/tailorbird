"""Bring-your-own API keys, backed by the `api_keys` table instead of
resume-pipeline's <slug>.key / <slug>.key.enc sidecar files.

Ports app/legacy/resume_store.py's scrypt+Fernet scheme verbatim (same
parameters), so ciphertext migrated from the old app's files (see
migrate_data.py) stays decryptable, and any key saved through this app uses
the identical scheme. Storage is SQLite instead of files for the same reason
as app/accounts.py: this app's data is a from-here independently-evolving
snapshot, not a live view onto resume-pipeline's disk.
"""

from __future__ import annotations

import base64
import os

from app.db import get_connection

_SCRYPT_N = 2 ** 15
_SCRYPT_R = 8
_SCRYPT_P = 1


def _derive(passphrase: str, salt: bytes) -> bytes:
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

    raw = Scrypt(salt=salt, length=32, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P).derive(
        passphrase.encode()
    )
    return base64.urlsafe_b64encode(raw)


def status(resume_slug: str | None) -> str:
    """One of "none", "locked" (passphrase-protected) or "plain" (legacy)."""
    if not resume_slug:
        return "none"
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT locked FROM api_keys WHERE resume_slug = ?", (resume_slug,)
        ).fetchone()
        if not row:
            return "none"
        return "locked" if row["locked"] else "plain"
    finally:
        conn.close()


def load(resume_slug: str, passphrase: str | None = None) -> str | None:
    """Return the saved key, or None. A wrong passphrase returns None rather
    than raising - the only caller is a login-shaped form."""
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT * FROM api_keys WHERE resume_slug = ?", (resume_slug,)
        ).fetchone()
        if not row:
            return None
        if not row["locked"]:
            return row["plaintext_key"]
        if not passphrase:
            return None
        from cryptography.fernet import Fernet, InvalidToken

        try:
            salt = base64.b64decode(row["salt_b64"])
            token = Fernet(_derive(passphrase, salt))
            return token.decrypt(base64.b64decode(row["ciphertext_b64"])).decode()
        except (InvalidToken, ValueError, KeyError):
            return None
    finally:
        conn.close()


def save(resume_slug: str, api_key: str, passphrase: str) -> None:
    if not passphrase:
        raise ValueError("A passphrase is required to save an API key.")

    from cryptography.fernet import Fernet

    salt = os.urandom(16)
    ciphertext = Fernet(_derive(passphrase, salt)).encrypt(api_key.strip().encode())
    conn = get_connection()
    try:
        conn.execute(
            """INSERT INTO api_keys
               (resume_slug, locked, plaintext_key, salt_b64, ciphertext_b64,
                scrypt_n, scrypt_r, scrypt_p)
               VALUES (?, 1, NULL, ?, ?, ?, ?, ?)
               ON CONFLICT(resume_slug) DO UPDATE SET
                   locked=1, plaintext_key=NULL, salt_b64=excluded.salt_b64,
                   ciphertext_b64=excluded.ciphertext_b64,
                   scrypt_n=excluded.scrypt_n, scrypt_r=excluded.scrypt_r,
                   scrypt_p=excluded.scrypt_p""",
            (resume_slug, base64.b64encode(salt).decode(),
             base64.b64encode(ciphertext).decode(), _SCRYPT_N, _SCRYPT_R, _SCRYPT_P),
        )
        conn.commit()
    finally:
        conn.close()


def forget(resume_slug: str) -> bool:
    conn = get_connection()
    try:
        cur = conn.execute("DELETE FROM api_keys WHERE resume_slug = ?", (resume_slug,))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()
