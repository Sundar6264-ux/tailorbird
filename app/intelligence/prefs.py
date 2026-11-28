"""Candidate preferences for fit intelligence, from the Workspace Screening
Profile: work authorization, sponsorship, relocation, remote preference, city,
country. They affect ranking and verification (a posting that cannot sponsor vs
a person who needs sponsorship is a verified conflict) and are part of the
evidence index version, so changing one re-checks."""

from __future__ import annotations

KEYS = ("work_authorization", "sponsorship_required", "relocation", "remote_preference", "city", "country")


def for_identity(identity_id: str | None) -> dict:
    if not identity_id:
        return {}
    try:
        from app.workspace import screening
        return {e["key"]: e["value"] for e in screening.profile(identity_id) if e["key"] in KEYS and e.get("value")}
    except Exception:  # noqa: BLE001 - preferences are an extra, never a failure
        return {}


def for_account(account_slug: str | None) -> dict:
    """The Tailorbird account's identity's preferences (legacy link), or {}."""
    if not account_slug:
        return {}
    try:
        from app.db import get_connection
        conn = get_connection()
        try:
            r = conn.execute("SELECT identity_id FROM legacy_account_link WHERE product = 'tailorbird' AND legacy_user_id = ?",
                             (account_slug,)).fetchone()
        finally:
            conn.close()
        return for_identity(r["identity_id"]) if r else {}
    except Exception:  # noqa: BLE001
        return {}
