"""Session cookie handling and login - the FastAPI/HTMX equivalent of
public_intake.py's _gate(), minus its shared-PUBLIC_FORM_PASSWORD path.

That path is retired here (every login now needs a real username + password,
by request) - it stays fully intact in the old app, untouched. What the
shared password used to grant (full resume access, billing the server's
LLM key behind the PUBLIC_SUBMIT_PASSWORD checkpoint) now lives on
app/accounts.py's is_admin flag instead, tied to a real identified account
rather than an anonymous secret. See app/view_helpers.py for where is_admin
changes resume visibility, and app/routes.py's submit() for where it changes
the billing/own-key gate.
"""

from __future__ import annotations

import secrets

from fastapi import Request, Response
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from app import accounts, settings

_SALT = "tb-session"
_MAX_AGE = 5 * 60 * 60  # 5 hours of inactivity - see the refresh middleware in app/main.py

_RESET_SALT = "tb-password-reset"
_RESET_MAX_AGE = 60 * 60  # 1 hour to use a reset link before it expires

_serializer = URLSafeTimedSerializer(settings.SESSION_SECRET)


def authenticate(identifier: str, password: str) -> dict | None:
    """identifier may be a username or an email address; both it and password
    are required - no anonymous/shared login. Returns a session payload
    ({"kind": "account", "slug", "label", "is_admin"}) or None."""
    identifier = (identifier or "").strip()
    if not identifier or not password:
        return None
    account = accounts.verify(identifier, password)
    if not account:
        return None
    return {
        "kind": "account", "slug": account["slug"], "label": account["label"],
        "is_admin": account["is_admin"],
        # Opaque handle into app/session_store.py's in-memory unlock cache -
        # see that module's docstring for why unlocked API keys live there
        # now instead of in this (signed but not encrypted) cookie payload.
        "session_id": secrets.token_urlsafe(18),
    }


def get_session(request: Request) -> dict | None:
    """The signed session, re-checked against the accounts table.

    is_admin used to be read straight off the cookie, where it was written at
    login and never looked at again. Combined with the sliding refresh in
    app/main.py's middleware (which re-issues the same payload on every
    request), that meant an actively browsing user could never be demoted or
    removed: revoking admin had no effect until they stopped using the app for
    five hours, and deleting the account outright left a fully working
    session, because nothing checked the account still existed.

    So the cookie now carries identity and the database carries authority. One
    indexed primary-key lookup per request against a local SQLite file.
    """
    token = request.cookies.get(settings.SESSION_COOKIE_NAME)
    if not token:
        return None
    try:
        payload = _serializer.loads(token, max_age=_MAX_AGE, salt=_SALT)
    except (BadSignature, SignatureExpired):
        return None
    if not isinstance(payload, dict) or payload.get("kind") != "account":
        return None
    slug = payload.get("slug")
    account = accounts.session_identity(slug) if slug else None
    if account is None:
        return None  # deleted (or renamed) since this cookie was issued
    if payload.get("via") == "flockara":
        # Minted by Flockara sign in: valid only while the identity, its
        # Tailorbird access and its link still say so. Imported here because
        # app.identity imports this package's accounts module.
        from app.identity import sso
        if not sso.still_valid(payload, slug):
            return None
    payload["is_admin"] = account["is_admin"]
    payload["label"] = account["label"]
    if not payload.get("session_id"):
        # Backfill for a cookie issued before session_id existed (login
        # predates this fix, or predates a restart in the rare window before
        # it). The sliding refresh in app/main.py's middleware re-signs
        # whatever this function returns even when no route handler calls
        # set_session(), so this persists on the very next response with no
        # extra plumbing - see apply_session_action below.
        payload["session_id"] = secrets.token_urlsafe(18)
    return payload


def set_session_cookie(response: Response, payload: dict) -> None:
    token = _serializer.dumps(payload, salt=_SALT)
    response.set_cookie(
        settings.SESSION_COOKIE_NAME,
        token,
        max_age=_MAX_AGE,
        httponly=True,
        samesite="lax",
        # Real bug fixed 2026-08-30 (found by ultrareview): secure wasn't
        # set at all here, so the browser would happily send this cookie
        # over a plain http:// request too. This app is only ever reached
        # over HTTPS in real use (Tailscale Funnel terminates TLS for both
        # the tailnet-only and public routes - see "Deployment" in
        # docs/DEVELOPMENT.md), so there's no legitimate real-user path this blocks;
        # it only stops the cookie from ever going out in cleartext.
        #
        # Until 2026-09-11 this payload also carried unlocked API keys
        # directly - signed, not encrypted, so anyone who captured the raw
        # cookie (an XSS payload, a rogue extension, a shared computer, a
        # saved HAR file) could read a live key straight back out. Fixed by
        # moving unlocked keys server-side (app/session_store.py); the
        # cookie now carries only the opaque session_id that looks them up.
        secure=True,
    )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(settings.SESSION_COOKIE_NAME)


# --- password reset tokens ---
#
# Separate salt from the session serializer so a reset token and a session
# token can never be confused with each other even though both are signed
# with the same underlying secret. Short-lived (1 hour).
#
# Real bug fixed 2026-08-30 (found by ultrareview): despite the "single-
# purpose" claim this comment used to make, nothing here actually enforced
# it - the payload was just the account slug, so a reset link stayed
# usable for its FULL hour even after already being used once, letting
# anyone who'd ever seen the link (a referrer leak, a screenshot, a glance
# at an open mailbox) reset the password again after the real owner had
# already changed it. Fixed with no schema change needed: the payload now
# also carries the account's password_generation (its current salt_b64,
# which set_password() rotates on every real password change) at issuance
# time, and verify_reset_token rejects the token if that no longer matches
# the account's CURRENT generation - i.e. the moment the password is
# actually changed once, every other outstanding token for that account
# (this one included) stops working, not just at the 1-hour mark.

def make_reset_token(slug: str) -> str:
    return _serializer.dumps({"slug": slug, "gen": accounts.password_generation(slug)}, salt=_RESET_SALT)


def verify_reset_token(token: str) -> str | None:
    """Return the account slug the token was issued for, or None if the
    token is missing, tampered with, older than one hour, or the account's
    password has already been changed since this token was issued."""
    try:
        payload = _serializer.loads(token, max_age=_RESET_MAX_AGE, salt=_RESET_SALT)
    except (BadSignature, SignatureExpired):
        return None
    slug = payload.get("slug")
    if not slug or payload.get("gen") != accounts.password_generation(slug):
        return None
    return slug


# --- request-scoped session mutation, applied once by the refresh middleware ---
#
# Route handlers never call set_session_cookie/clear_session_cookie directly -
# they'd race with the middleware's own end-of-request refresh (whichever
# Set-Cookie header the client applies last wins, and that's implementation-
# defined). Instead a handler that wants to change the session records what it
# wants here, and app/main.py's session_middleware is the one place that
# actually writes the cookie, using this if present or a plain timestamp
# refresh of the existing session otherwise.

def set_session(request: Request, payload: dict) -> None:
    request.state.session_action = ("set", payload)


def clear_session(request: Request) -> None:
    request.state.session_action = ("clear", None)


def apply_session_action(request: Request, response: Response, existing_session: dict | None) -> None:
    action = getattr(request.state, "session_action", None)
    if action is None:
        if existing_session is not None:
            set_session_cookie(response, existing_session)  # sliding refresh
        return
    kind, payload = action
    if kind == "set":
        set_session_cookie(response, payload)
    elif kind == "clear":
        clear_session_cookie(response)
