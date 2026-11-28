"""Turning a Flockara sign in into a Tailorbird session.

The Tailorbird cookie stays a separate, host scoped cookie carrying the legacy
shape of session, plus `via`, the identity id and the identity's auth_version.
`still_valid` runs on every request, so suspending access, unlinking, or changing
the Flockara password ends the Tailorbird session on the very next click.
"""

from __future__ import annotations

import secrets

from app import accounts, settings
from app.identity import events, store


def tailorbird_payload(identity: dict) -> tuple[dict | None, str | None]:
    """(session payload, None) or (None, reason) where reason is one of
    not_active | not_linked | admin_blocked | missing_account."""
    acc = store.get_access(identity["id"], "tailorbird")
    if acc["status"] != "active":
        return None, "not_active"
    link = store.get_link(identity["id"], "tailorbird")
    if link is None:
        return None, "not_linked"
    account = accounts.session_identity(link["legacy_user_id"])
    if account is None:
        return None, "missing_account"
    if account["is_admin"] and not settings.SSO_ALLOW_ADMIN:
        return None, "admin_blocked"
    return {
        "kind": "account", "slug": account["slug"], "label": account["label"], "is_admin": account["is_admin"],
        "session_id": secrets.token_urlsafe(18),
        "via": "flockara", "fid": identity["id"], "idv": identity["auth_version"],
    }, None


def issued(identity: dict) -> None:
    events.record(events.SSO_SESSION_ISSUED, identity_id=identity["id"], product="tailorbird")


def still_valid(payload: dict, slug: str) -> bool:
    """Revalidate a Flockara minted Tailorbird session against current state."""
    fid = payload.get("fid")
    identity = store.get_identity(fid) if fid else None
    if identity is None or identity["status"] != "active" or identity["auth_version"] != payload.get("idv"):
        return False
    if store.get_access(fid, "tailorbird")["status"] != "active":
        return False
    link = store.get_link(fid, "tailorbird")
    return bool(link) and link["legacy_user_id"] == slug
