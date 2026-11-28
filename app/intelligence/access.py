"""Who fit intelligence runs for, whether an account has asked for automatic
reviews, and which of the account's own keys a background review may use.

Rollout is the `fit_intelligence` flag (app/flags.py), read per account here
because a tailoring run and a Job Portal request have an account, not a
browser: `on` everyone, `internal` admins and FLOCKARA_INTERNAL_EMAILS,
`pct:N` a stable N percent of accounts, `off` nobody.
"""

from __future__ import annotations

import hashlib

from app import account_keys, flags, session_store
from app.db import get_connection
from app.intelligence import config

FLAG = "fit_intelligence"


def _account(slug: str) -> dict | None:
    conn = get_connection()
    try:
        r = conn.execute("SELECT slug, email, is_admin, auto_fit_analysis FROM accounts WHERE slug = ?", (slug,)).fetchone()
        return dict(r) if r else None
    finally:
        conn.close()


def enabled_for_account(slug: str | None) -> bool:
    if not slug:
        return False
    m = flags.mode(FLAG)
    if m == "on":
        return True
    if m == "off":
        return False
    acct = _account(slug)
    if acct is None:
        return False
    if m == "internal":
        # An administrator account, or an account linked to an approved Flockara
        # identity (flags.is_internal: immutable id first, verified email only as
        # the temporary route). The Tailorbird account's own email field no longer
        # counts on its own (2026-09-26).
        if acct["is_admin"]:
            return True
        from app.identity import store as id_store
        owner = id_store.link_owner("tailorbird", slug)
        return bool(owner) and flags.is_internal(id_store.get_identity(owner))
    if m.startswith("pct:"):
        try:
            pct = max(0, min(100, int(m[4:])))
        except ValueError:
            return False
        return int(hashlib.sha256(f"{FLAG}:{slug}".encode()).hexdigest()[:8], 16) % 100 < pct
    return False


def auto_on(slug: str) -> bool:
    """The account's automatic review setting; NULL follows the configured default."""
    acct = _account(slug)
    if acct is None:
        return False
    v = acct.get("auto_fit_analysis")
    return config.auto_default() if v is None else bool(v)


def set_auto(slug: str, on: bool, key: str | None = None) -> bool:
    """Turn automatic checks on or off. Turning them on with a usable key of the
    account's own (just unlocked, or a legacy plain one) also stores that key
    encrypted with the server data key, so checks and Workspace tailoring keep
    working after a web restart; turning them off deletes that copy. Returns
    whether a background key is now stored."""
    conn = get_connection()
    try:
        conn.execute("UPDATE accounts SET auto_fit_analysis = ? WHERE slug = ?", (1 if on else 0, slug))
        if not on:
            conn.execute("DELETE FROM account_background_key WHERE account_slug = ?", (slug,))
        elif key:
            from app.workspace import crypto
            conn.execute("INSERT INTO account_background_key (account_slug, ciphertext, consented_at) VALUES (?, ?, "
                         "datetime('now')) ON CONFLICT(account_slug) DO UPDATE SET ciphertext = excluded.ciphertext, "
                         "consented_at = excluded.consented_at", (slug, crypto.encrypt(key)))
        conn.commit()
        return bool(conn.execute("SELECT 1 FROM account_background_key WHERE account_slug = ?", (slug,)).fetchone())
    finally:
        conn.close()


def background_key(slug: str) -> str | None:
    """The account's own key stored for background use, decrypted, or None."""
    conn = get_connection()
    try:
        r = conn.execute("SELECT ciphertext FROM account_background_key WHERE account_slug = ?", (slug,)).fetchone()
    finally:
        conn.close()
    if not r:
        return None
    try:
        from app.workspace import crypto
        return crypto.decrypt(r["ciphertext"])
    except Exception:  # noqa: BLE001 - a lost data key means locked, never a crash
        return None


def own_key(slug: str) -> str | None:
    """A key of this account's own that verification may bill, in order: one the
    person unlocked in a live session (web process memory), the stored background
    copy (set only with their consent), or a legacy unencrypted one. Never the
    server's key."""
    key = session_store.find_account_key(slug)
    if key:
        return key
    key = background_key(slug)
    if key:
        return key
    if account_keys.status(slug) == "plain":
        return account_keys.load(slug)
    return None


def health(slug: str | None) -> str:
    """ready | key_locked | daily_cap_reached | globally_capped | provider_unavailable
    | disabled | degraded, for the account's automatic verification."""
    from app.intelligence import budget, store
    if not slug or not enabled_for_account(slug) or not auto_on(slug):
        return "disabled"
    if not own_key(slug):
        return "key_locked"
    mine, everyone = budget.headroom(slug)
    floor = budget.cost(config.model(), 3000, 300)        # the smallest useful verification
    if everyone < floor:
        return "globally_capped"
    if mine < floor:
        return "daily_cap_reached"
    recent = store.provider_recent(config.provider_failure_window_minutes())
    if recent and all(not ok for ok in recent[: config.provider_failure_threshold()]) \
            and len(recent) >= config.provider_failure_threshold():
        return "provider_unavailable"
    if len(recent) >= 5 and sum(1 for ok in recent[:10] if not ok) * 3 > len(recent[:10]):
        return "degraded"
    return "ready"
