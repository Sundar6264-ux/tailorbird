"""Account-scoped bring-your-own API keys for the self-serve dashboard
(app/account_routes.py), backed by the `account_api_keys` table.

Same scrypt+Fernet scheme as app/api_keys.py (which stays keyed by resume
slug for the admin/shared intake page and is untouched by this module) -
duplicated here rather than shared, since the two tables' identity column
differs and the crypto helper is small enough that a shared abstraction
would add more indirection than it saves.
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


def status(account_slug: str | None) -> str:
    """One of "none", "locked" (passphrase-protected) or "plain" (legacy -
    save() below always writes "locked", but load()/status() still handle
    "plain" for symmetry with api_keys.py, in case that ever changes)."""
    if not account_slug:
        return "none"
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT locked FROM account_api_keys WHERE account_slug = ?", (account_slug,)
        ).fetchone()
        if not row:
            return "none"
        return "locked" if row["locked"] else "plain"
    finally:
        conn.close()


def load(account_slug: str, passphrase: str | None = None) -> str | None:
    """Return the saved key, or None. A wrong passphrase returns None rather
    than raising - the only caller is a login-shaped form."""
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT * FROM account_api_keys WHERE account_slug = ?", (account_slug,)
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


def save(account_slug: str, api_key: str, passphrase: str) -> None:
    if not passphrase:
        raise ValueError("A passphrase is required to save an API key.")

    from cryptography.fernet import Fernet

    salt = os.urandom(16)
    ciphertext = Fernet(_derive(passphrase, salt)).encrypt(api_key.strip().encode())
    conn = get_connection()
    try:
        conn.execute(
            """INSERT INTO account_api_keys
               (account_slug, locked, plaintext_key, salt_b64, ciphertext_b64,
                scrypt_n, scrypt_r, scrypt_p)
               VALUES (?, 1, NULL, ?, ?, ?, ?, ?)
               ON CONFLICT(account_slug) DO UPDATE SET
                   locked=1, plaintext_key=NULL, salt_b64=excluded.salt_b64,
                   ciphertext_b64=excluded.ciphertext_b64,
                   scrypt_n=excluded.scrypt_n, scrypt_r=excluded.scrypt_r,
                   scrypt_p=excluded.scrypt_p""",
            (account_slug, base64.b64encode(salt).decode(),
             base64.b64encode(ciphertext).decode(), _SCRYPT_N, _SCRYPT_R, _SCRYPT_P),
        )
        conn.commit()
    finally:
        conn.close()


def verify(api_key: str) -> str | None:
    """Best-effort check that the LLM provider accepts this key, run at save time so a
    bad key is caught the moment it is pasted rather than hours later inside a
    batch (every own-key run one account submitted over a week failed with
    401 'invalid x-api-key' and there was no earlier signal). Returns an error
    string to show the user, or None when the key works - or when the check
    could not be completed, since a transient LLM provider problem must not stop
    someone from managing their own key.

    The probe is one fast-model call with max_tokens=1: a few input tokens and a
    single output token, a fraction of a cent, billed to the key being tested.
    """
    key = (api_key or "").strip()
    if not key:
        return "Paste your API key above first."

    try:
        import anthropic
        import llm_service
        from config import FAST_MODEL
    except Exception:
        return None  # library/config not importable here - skip rather than block

    try:
        client = llm_service.build_client(key).with_options(timeout=10.0, max_retries=0)
        client.messages.create(
            model=FAST_MODEL,
            max_tokens=1,
            messages=[{"role": "user", "content": "ping"}],
        )
    except anthropic.AuthenticationError:
        return ("The LLM provider rejected this key (invalid, revoked, or copied "
                "incompletely). Create a fresh key at console.anthropic.com, "
                "copy it with the Copy button shown when it is created, and "
                "paste that here.")
    except anthropic.PermissionDeniedError:
        return ("The LLM provider recognised the key but this account cannot use the "
                "API, usually because it has no active billing. Add a payment "
                "method or credits at console.anthropic.com, then save again.")
    except anthropic.BadRequestError as exc:
        text = str(exc).lower()
        if "credit balance" in text or "billing" in text:
            return ("The LLM provider recognised the key but the account has no credit "
                    "balance. Add credits at console.anthropic.com, then save "
                    "again.")
        return None  # some other 400 not about the key itself - let the save proceed
    except anthropic.RateLimitError:
        return None  # a 429 means the key authenticated fine
    except Exception:
        return None  # network error, timeout, anything unexpected - do not block

    return None


def forget(account_slug: str) -> bool:
    conn = get_connection()
    try:
        cur = conn.execute("DELETE FROM account_api_keys WHERE account_slug = ?", (account_slug,))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()
