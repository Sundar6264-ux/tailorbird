"""Feature flags for the Flockara Workspace rollout.

Configured in .env as FLOCKARA_FLAGS, a comma separated list of name=mode:

    FLOCKARA_FLAGS=unified_identity=internal,workspace_navigation=off

Modes:
  off       nobody (the default for every flag, so an unset flag is safe)
  internal  identities whose immutable id is in FLOCKARA_INTERNAL_IDS (preferred),
            or whose VERIFIED primary email is in FLOCKARA_INTERNAL_EMAILS (the
            older, temporary route; an email can change hands, an id cannot),
            plus any browser
            holding the preview cookie (set by visiting /flockara/preview?key=
            with FLOCKARA_PREVIEW_KEY), which is how the anonymous sign in pages
            are tried on production before anyone else sees them
  pct:N     a stable N percent of identities (hash of the identity id); anonymous
            visitors only see it for N = 100
  on        everybody

Read from the environment on every call so a change needs a restart and nothing
else, and so tests can flip a flag without reloading modules.
"""

from __future__ import annotations

import hashlib
import os

FLAGS = (
    "unified_identity",
    "workspace_navigation",
    "application_queue",
    "screening_profile",
    "direct_apply",
    "browser_assist",
    "fit_intelligence",
)
PREVIEW_COOKIE = "fk_preview"


def _parse() -> dict[str, str]:
    out: dict[str, str] = {}
    for part in os.environ.get("FLOCKARA_FLAGS", "").split(","):
        name, sep, mode = part.strip().partition("=")
        if sep and name.strip():
            out[name.strip().lower()] = mode.strip().lower()
    return out


def mode(name: str) -> str:
    return _parse().get(name, "off")


def _internal_emails() -> set[str]:
    return {e.strip().lower() for e in os.environ.get("FLOCKARA_INTERNAL_EMAILS", "").split(",") if e.strip()}


def _internal_ids() -> set[str]:
    return {e.strip() for e in os.environ.get("FLOCKARA_INTERNAL_IDS", "").split(",") if e.strip()}


def is_internal(identity: dict | None) -> bool:
    """An approved internal user: by immutable identity id, or by a verified
    primary email while FLOCKARA_INTERNAL_EMAILS is still in use."""
    if not identity:
        return False
    if identity.get("id") and identity["id"] in _internal_ids():
        return True
    email = (identity.get("primary_email") or "").strip().lower()
    return bool(identity.get("email_verified_at") and email and email in _internal_emails())


def for_identity(name: str, identity: dict | None, *, preview: bool = False) -> bool:
    """enabled() for a signed in identity. The one to use wherever an identity row
    is at hand: it honours FLOCKARA_INTERNAL_IDS and only trusts a verified email."""
    if mode(name) == "internal":
        return preview or is_internal(identity)
    return enabled(name, identity_id=identity["id"] if identity else None, preview=preview)


def preview_key() -> str:
    return os.environ.get("FLOCKARA_PREVIEW_KEY", "").strip()


def enabled(name: str, *, email: str | None = None, identity_id: str | None = None,
            preview: bool = False) -> bool:
    """Is `name` on for this viewer? email/identity_id are known only after
    sign in; preview is whether the request carried a valid preview cookie."""
    m = mode(name)
    if m == "on":
        return True
    if m == "internal":
        return preview or bool(identity_id and identity_id in _internal_ids()) \
            or bool(email and email.strip().lower() in _internal_emails())
    if m.startswith("pct:"):
        try:
            pct = max(0, min(100, int(m[4:])))
        except ValueError:
            return False
        if pct >= 100:
            return True
        if identity_id is None:
            return preview
        bucket = int(hashlib.sha256(f"{name}:{identity_id}".encode()).hexdigest()[:8], 16) % 100
        return bucket < pct
    return False


def provider_flag(provider: str) -> str:
    """Name of the per provider direct apply flag, e.g. direct_apply_greenhouse."""
    return f"direct_apply_{provider.strip().lower()}"


def request_has_preview(request) -> bool:
    """True if the request carries a valid preview cookie."""
    key = preview_key()
    if not key:
        return False
    token = request.cookies.get(PREVIEW_COOKIE, "")
    return bool(token) and hashlib.sha256(f"preview:{key}".encode()).hexdigest() == token


def preview_cookie_value() -> str:
    return hashlib.sha256(f"preview:{preview_key()}".encode()).hexdigest()
