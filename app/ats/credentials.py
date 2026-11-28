"""Employer controlled ATS credentials. A credential is bound to one provider and one
employer key and is looked up by exact match, so it can never be used for another
employer. Secrets are encrypted at rest and only decrypted for the single request that
needs them; nothing returned to a page or a log contains one."""

from __future__ import annotations

from app.db import get_connection
from app.identity import events, security as sec
from app.workspace import crypto


def _row(r):
    return dict(r) if r else None


def add(provider: str, employer_key: str, secret: str, *, created_by: str, webhook_secret: str = "",
        attested_form_complete: bool = False) -> int:
    employer_key = employer_key.strip().lower()
    conn = get_connection()
    try:
        cur = conn.execute("SELECT id FROM ats_credential WHERE provider = ? AND employer_key = ? AND status <> 'revoked'",
                           (provider, employer_key)).fetchone()
        enc = crypto.encrypt(secret)
        wenc = crypto.encrypt(webhook_secret) if webhook_secret else None
        if cur:
            conn.execute("UPDATE ats_credential SET secret_enc = ?, webhook_secret_enc = COALESCE(?, webhook_secret_enc), "
                         "status = 'active', rotated_at = ?, rejected_at = NULL, attested_form_complete = ? WHERE id = ?",
                         (enc, wenc, sec.iso(), int(attested_form_complete), cur["id"]))
            cid, ev = cur["id"], events.CREDENTIAL_ROTATED
        else:
            c = conn.execute("INSERT INTO ats_credential (provider, employer_key, secret_enc, webhook_secret_enc, "
                             "attested_form_complete, created_by, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                             (provider, employer_key, enc, wenc, int(attested_form_complete), created_by, sec.iso()))
            cid, ev = c.lastrowid, events.CREDENTIAL_ADDED
        conn.commit()
    finally:
        conn.close()
    events.record(ev, provider=provider, actor=created_by)
    return cid


def get_active(provider: str, employer_key: str) -> dict | None:
    """Public view (no secret) of the live credential for exactly this employer."""
    conn = get_connection()
    try:
        r = conn.execute("SELECT id, provider, employer_key, status, attested_form_complete, created_at, rotated_at "
                         "FROM ats_credential WHERE provider = ? AND employer_key = ? AND status <> 'revoked'",
                         (provider, (employer_key or "").lower())).fetchone()
        return _row(r)
    finally:
        conn.close()


def secret_for(credential: dict, employer_key: str) -> str | None:
    """The API key, but only for the employer the credential was issued for."""
    if credential is None or credential["status"] != "active" or credential["employer_key"] != (employer_key or "").lower():
        return None
    conn = get_connection()
    try:
        r = conn.execute("SELECT secret_enc FROM ats_credential WHERE id = ?", (credential["id"],)).fetchone()
        return crypto.decrypt(r["secret_enc"]) if r else None
    finally:
        conn.close()


def webhook_secret_for(provider: str, employer_key: str) -> str | None:
    conn = get_connection()
    try:
        r = conn.execute("SELECT webhook_secret_enc FROM ats_credential WHERE provider = ? AND employer_key = ? "
                         "AND status = 'active'", (provider, (employer_key or "").lower())).fetchone()
        return crypto.decrypt(r["webhook_secret_enc"]) if r and r["webhook_secret_enc"] else None
    finally:
        conn.close()


def revoke(credential_id: int, *, by: str) -> bool:
    conn = get_connection()
    try:
        r = conn.execute("SELECT provider FROM ats_credential WHERE id = ? AND status <> 'revoked'", (credential_id,)).fetchone()
        if not r:
            return False
        conn.execute("UPDATE ats_credential SET status = 'revoked', revoked_at = ? WHERE id = ?", (sec.iso(), credential_id))
        conn.commit()
    finally:
        conn.close()
    events.record(events.CREDENTIAL_REVOKED, provider=r["provider"], actor=by)
    return True


def mark_rejected(credential_id: int) -> None:
    """The provider refused the key. Stop using it at once and tell an administrator."""
    conn = get_connection()
    try:
        r = conn.execute("SELECT provider FROM ats_credential WHERE id = ?", (credential_id,)).fetchone()
        conn.execute("UPDATE ats_credential SET status = 'rejected', rejected_at = ? WHERE id = ? AND status = 'active'",
                     (sec.iso(), credential_id))
        conn.commit()
    finally:
        conn.close()
    if r:
        events.record(events.CREDENTIAL_REJECTED, provider=r["provider"], outcome="failed")


def list_all() -> list[dict]:
    conn = get_connection()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT id, provider, employer_key, status, attested_form_complete, created_by, created_at, rotated_at, rejected_at "
            "FROM ats_credential WHERE status <> 'revoked' ORDER BY provider, employer_key")]
    finally:
        conn.close()
