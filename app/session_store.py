"""Server-side store for API keys unlocked during a browsing session.

Priority 0 fix from the end-to-end reliability review. These used to live
directly in the session cookie's payload (app/auth.py, `unlocked_keys` and
`unlocked_account_key`), which itsdangerous SIGNS but does not ENCRYPT - the
payload is just base64, tamper-evident but fully readable by anyone who
gets hold of the raw cookie value (an XSS payload, a rogue browser
extension, a shared or public computer, a saved HAR file, an intermediary's
access log). That meant a real, live Anthropic API key - unlocked once with
its passphrase specifically so it does NOT need to be retyped - sat in
plain sight in the browser's own cookie jar for up to 5 hours.

The cookie now carries only an opaque, unguessable `session_id` (minted at
login in app/auth.py); the actual key never leaves the server process.

Kept in memory only, never written to disk, so a web process restart (a
deploy) simply means retyping the unlock passphrase once - the same
inconvenience an ordinary session expiry already causes, and strictly
better than a key surviving at rest anywhere. Pruned on write against the
same idle window as the session cookie itself (see app/auth.py's
_MAX_AGE), so a store nobody explicitly logs out of still stays bounded.
"""

from __future__ import annotations

import threading
import time

_LOCK = threading.Lock()
_STORE: dict[str, dict] = {}  # session_id -> {"identity_keys": {...}, "account_key": str|None, "touched_at": float}

# Mirrors app/auth.py's _MAX_AGE (5 hours). Duplicated rather than imported
# to avoid a circular import (auth.py will import this module); the two are
# allowed to drift independently since this is only a memory-bound, not a
# security boundary - the cookie's own expiry is what actually ends a
# session.
_MAX_IDLE_SECONDS = 5 * 60 * 60


def _prune_locked() -> None:
    cutoff = time.time() - _MAX_IDLE_SECONDS
    for sid in [sid for sid, e in _STORE.items() if e["touched_at"] < cutoff]:
        del _STORE[sid]


def _entry(session_id: str) -> dict:
    e = _STORE.get(session_id)
    if e is None:
        e = {"identity_keys": {}, "account_key": None, "touched_at": time.time()}
        _STORE[session_id] = e
    e["touched_at"] = time.time()
    return e


def get_identity_key(session_id: str | None, identity: str) -> str | None:
    """The resume-scoped key (app/api_keys.py) unlocked for `identity` this
    session, or None if it was never unlocked (or the session_id is empty -
    an old cookie predating this store, or no session at all)."""
    if not session_id:
        return None
    with _LOCK:
        e = _STORE.get(session_id)
        return e["identity_keys"].get(identity) if e else None


def set_identity_key(session_id: str | None, identity: str, key: str) -> None:
    if not session_id or not key:
        return
    with _LOCK:
        _prune_locked()
        _entry(session_id)["identity_keys"][identity] = key


def get_account_key(session_id: str | None) -> str | None:
    """The account-scoped key (app/account_keys.py) unlocked this session."""
    if not session_id:
        return None
    with _LOCK:
        e = _STORE.get(session_id)
        return e["account_key"] if e else None


def set_account_key(session_id: str | None, key: str | None, account_slug: str | None = None) -> None:
    if not session_id:
        return
    with _LOCK:
        _prune_locked()
        e = _entry(session_id)
        e["account_key"] = key
        if account_slug:
            e["account_slug"] = account_slug


def find_account_key(account_slug: str | None) -> str | None:
    """The account key this account unlocked in its most recently active live
    session, or None. Used only by fit intelligence's automatic reviews
    (app/intelligence/access.py), so a review started from a Job Portal search
    can bill the person's own key while they are signed in to Tailorbird with it
    unlocked, and never otherwise. Reading does not extend the session's life."""
    if not account_slug:
        return None
    with _LOCK:
        cutoff = time.time() - _MAX_IDLE_SECONDS
        live = [e for e in _STORE.values()
                if e.get("account_slug") == account_slug and e.get("account_key") and e["touched_at"] >= cutoff]
        if not live:
            return None
        return max(live, key=lambda e: e["touched_at"])["account_key"]


def clear_session(session_id: str | None) -> None:
    """Drop everything unlocked for this session - called at logout so a
    stale entry doesn't linger in memory for the rest of _MAX_IDLE_SECONDS."""
    if not session_id:
        return
    with _LOCK:
        _STORE.pop(session_id, None)
