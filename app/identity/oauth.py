"""OAuth 2.0 Authorization Code with PKCE, between Flockara and Job Portal.

Two directions share the machinery:

* Flockara is the authorization server and Job Portal the client, for "Continue
  with Flockara" (client id `jobportal`).
* Job Portal is the authorization server and Flockara the client, but only to
  prove "this browser just typed the password for this Job Portal account", for
  linking (client id `flockara`).

Per purpose secrets are derived from the one shared secret so a secret learned
for one purpose is useless for another. Nothing here trusts a URL that came from
a request: redirect URIs are built from configuration and matched exactly.
"""

from __future__ import annotations

import base64
import hashlib
import hmac

from app import settings

SCOPE_JOBPORTAL = "openid jobportal"


def derive_secret(purpose: str) -> str | None:
    base = settings.FLOCKARA_SHARED_SECRET
    if len(base) < 32:
        return None
    return hmac.new(base.encode(), f"flockara-workspace|{purpose}".encode(), hashlib.sha256).hexdigest()


def pkce_challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


def clients() -> dict[str, dict]:
    """Registered clients, built from configuration on each call."""
    secret = derive_secret("client:jobportal")
    if not secret:
        return {}
    return {
        "jobportal": {
            "secret": secret,
            "product": "jobportal",
            "redirect_uris": (f"{settings.JOBPORTAL_ORIGIN}/auth/flockara/callback",),
        }
    }


def valid_verifier(v: str) -> bool:
    return 43 <= len(v) <= 128 and all(c.isalnum() or c in "-._~" for c in v)


def valid_challenge(c: str) -> bool:
    return len(c) == 43 and all(ch.isalnum() or ch in "-_" for ch in c)
