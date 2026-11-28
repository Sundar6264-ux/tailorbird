"""SQL for the identity tables. Raw sqlite3 like the rest of the app; every
function opens and closes its own connection. Business rules live in service.py."""

from __future__ import annotations

import base64
import json
import sqlite3
import uuid

from app import accounts
from app.db import get_connection
from app.identity import security as sec

PRODUCTS = ("tailorbird", "jobportal")
STATUSES = ("not_requested", "pending", "active", "denied", "suspended")


class Conflict(Exception):
    """A uniqueness rule refused a write (a legacy account already linked, an
    email already owned). The message is for logs, never for the user."""


def _row(r):
    return dict(r) if r is not None else None


def _hash_pw(password: str) -> tuple[str, str]:
    return accounts.hash_password(password)


def _verify_pw(password: str, salt_b64: str, hash_b64: str) -> bool:
    # accounts._hash is the same scrypt the legacy logins use.
    return sec.eq(accounts._hash(password, base64.b64decode(salt_b64)), hash_b64)


# --- identities --------------------------------------------------------------

def get_identity(identity_id: str) -> dict | None:
    conn = get_connection()
    try:
        return _row(conn.execute("SELECT * FROM flockara_identity WHERE id = ?", (identity_id,)).fetchone())
    finally:
        conn.close()


def find_by_email(email: str) -> dict | None:
    """The identity that owns this email (any address it holds, verified or not)."""
    conn = get_connection()
    try:
        return _row(conn.execute(
            "SELECT i.* FROM flockara_identity i JOIN identity_email e ON e.identity_id = i.id "
            "WHERE LOWER(e.email) = LOWER(?)", (email,)).fetchone())
    finally:
        conn.close()


def create_identity(email: str, password: str, display_name: str, source: str = "signup") -> str:
    salt, hashed = _hash_pw(password)
    iid = "fid_" + uuid.uuid4().hex
    ts = sec.iso()
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO flockara_identity (id, primary_email, display_name, status, password_salt_b64, "
            "password_hash_b64, created_at, updated_at) VALUES (?, ?, ?, 'active', ?, ?, ?, ?)",
            (iid, email, display_name, salt, hashed, ts, ts))
        conn.execute(
            "INSERT INTO identity_email (identity_id, email, verified_at, is_primary, source, created_at) "
            "VALUES (?, ?, NULL, 1, ?, ?)", (iid, email, source, ts))
        conn.commit()
        return iid
    except sqlite3.IntegrityError as e:
        conn.rollback()
        raise Conflict("email already owned") from e
    finally:
        conn.close()


def check_password(identity: dict, password: str) -> bool:
    return _verify_pw(password, identity["password_salt_b64"], identity["password_hash_b64"])


def dummy_password_check(password: str) -> None:
    """Burn the same scrypt time when the identity does not exist."""
    accounts._hash(password, accounts._DUMMY_SALT)


def set_password(identity_id: str, password: str) -> None:
    salt, hashed = _hash_pw(password)
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE flockara_identity SET password_salt_b64 = ?, password_hash_b64 = ?, "
            "auth_version = auth_version + 1, updated_at = ? WHERE id = ?", (salt, hashed, sec.iso(), identity_id))
        conn.commit()
    finally:
        conn.close()


def touch_login(identity_id: str) -> None:
    conn = get_connection()
    try:
        conn.execute("UPDATE flockara_identity SET last_login_at = ? WHERE id = ?", (sec.iso(), identity_id))
        conn.commit()
    finally:
        conn.close()


def set_status(identity_id: str, status: str) -> None:
    conn = get_connection()
    try:
        conn.execute("UPDATE flockara_identity SET status = ?, auth_version = auth_version + 1, "
                     "updated_at = ? WHERE id = ?", (status, sec.iso(), identity_id))
        conn.commit()
    finally:
        conn.close()


def list_identities(limit: int = 200) -> list[dict]:
    conn = get_connection()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT id, primary_email, display_name, status, created_at, last_login_at "
            "FROM flockara_identity ORDER BY created_at DESC LIMIT ?", (limit,))]
    finally:
        conn.close()


def admin_overview(q: str = "", limit: int = 500) -> list[dict]:
    """Every identity for the administrator's account list, newest first, with
    its product access, links and live session count. `q` matches name or email."""
    conn = get_connection()
    try:
        args: list = []
        where = ""
        if q:
            like = "%" + q.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            where = ("WHERE LOWER(i.display_name) LIKE ? ESCAPE '\\' OR LOWER(i.primary_email) LIKE ? ESCAPE '\\' "
                     "OR i.id IN (SELECT identity_id FROM identity_email WHERE LOWER(email) LIKE ? ESCAPE '\\')")
            args = [like, like, like]
        rows = [dict(r) for r in conn.execute(
            "SELECT i.id, i.primary_email, i.display_name, i.status, i.email_verified_at, i.created_at, i.last_login_at, "
            "(SELECT COUNT(*) FROM identity_session s WHERE s.identity_id = i.id AND s.revoked_at IS NULL "
            " AND s.expires_at > ?) AS live_sessions FROM flockara_identity i " + where +
            " ORDER BY i.created_at DESC LIMIT ?", [sec.iso()] + args + [limit])]
        for r in rows:
            r["access"] = {p: {"status": "not_requested"} for p in PRODUCTS}
            for a in conn.execute("SELECT * FROM product_access WHERE identity_id = ?", (r["id"],)):
                r["access"][a["product"]] = dict(a)
            r["links"] = {l["product"]: dict(l) for l in conn.execute(
                "SELECT * FROM legacy_account_link WHERE identity_id = ?", (r["id"],))}
        return rows
    finally:
        conn.close()


# --- emails ------------------------------------------------------------------

def emails(identity_id: str) -> list[dict]:
    conn = get_connection()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT email, verified_at, is_primary, source FROM identity_email "
            "WHERE identity_id = ? ORDER BY is_primary DESC, id", (identity_id,))]
    finally:
        conn.close()


def add_email(identity_id: str, email: str, source: str, verified: bool = False) -> bool:
    """False (not an error) if some identity already owns the address."""
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO identity_email (identity_id, email, verified_at, is_primary, source, created_at) "
            "VALUES (?, ?, ?, 0, ?, ?)", (identity_id, email, sec.iso() if verified else None, source, sec.iso()))
        conn.commit()
        return True
    except sqlite3.IntegrityError:
        conn.rollback()
        return False
    finally:
        conn.close()


def mark_email_verified(identity_id: str, email: str) -> None:
    conn = get_connection()
    try:
        ts = sec.iso()
        conn.execute("UPDATE identity_email SET verified_at = COALESCE(verified_at, ?) "
                     "WHERE identity_id = ? AND LOWER(email) = LOWER(?)", (ts, identity_id, email))
        conn.execute("UPDATE flockara_identity SET email_verified_at = COALESCE(email_verified_at, ?) "
                     "WHERE id = ? AND LOWER(primary_email) = LOWER(?)", (ts, identity_id, email))
        conn.commit()
    finally:
        conn.close()


def set_primary_email(identity_id: str, email: str) -> bool:
    """Only a verified address the identity owns can become primary."""
    conn = get_connection()
    try:
        row = conn.execute("SELECT verified_at FROM identity_email WHERE identity_id = ? AND LOWER(email) = LOWER(?)",
                           (identity_id, email)).fetchone()
        if not row or not row["verified_at"]:
            return False
        conn.execute("UPDATE identity_email SET is_primary = 0 WHERE identity_id = ?", (identity_id,))
        conn.execute("UPDATE identity_email SET is_primary = 1 WHERE identity_id = ? AND LOWER(email) = LOWER(?)",
                     (identity_id, email))
        conn.execute("UPDATE flockara_identity SET primary_email = ?, email_verified_at = ?, updated_at = ? WHERE id = ?",
                     (email.lower(), row["verified_at"], sec.iso(), identity_id))
        conn.commit()
        return True
    finally:
        conn.close()


# --- product access ----------------------------------------------------------

def get_access(identity_id: str, product: str) -> dict:
    """Always returns a dict; no row means not_requested."""
    conn = get_connection()
    try:
        r = conn.execute("SELECT * FROM product_access WHERE identity_id = ? AND product = ?",
                         (identity_id, product)).fetchone()
        if r is None:
            return {"identity_id": identity_id, "product": product, "status": "not_requested"}
        d = dict(r)
        d["metadata"] = json.loads(d.get("metadata") or "{}")
        return d
    finally:
        conn.close()


def set_access(identity_id: str, product: str, status: str, *, actor: str | None = None,
               metadata: dict | None = None) -> None:
    assert product in PRODUCTS and status in STATUSES
    ts = sec.iso()
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO product_access (identity_id, product, status, requested_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(identity_id, product) DO NOTHING", (identity_id, product, status, ts))
        sets, args = ["status = ?"], [status]
        if status == "pending":
            sets += ["requested_at = ?", "denied_at = NULL", "suspended_at = NULL"]; args += [ts]
        elif status == "active":
            sets += ["approved_at = ?", "approved_by = ?", "denied_at = NULL", "suspended_at = NULL"]; args += [ts, actor]
        elif status == "denied":
            sets += ["denied_at = ?", "approved_by = ?"]; args += [ts, actor]
        elif status == "suspended":
            sets += ["suspended_at = ?"]; args += [ts]
        elif status == "not_requested":
            sets += ["approved_at = NULL", "denied_at = NULL", "suspended_at = NULL"]
        if metadata is not None:
            sets.append("metadata = ?"); args.append(json.dumps(metadata))
        args += [identity_id, product]
        conn.execute(f"UPDATE product_access SET {', '.join(sets)} WHERE identity_id = ? AND product = ?", args)
        conn.commit()
    finally:
        conn.close()


def list_access(identity_id: str) -> dict[str, dict]:
    return {p: get_access(identity_id, p) for p in PRODUCTS}


def pending_access() -> list[dict]:
    conn = get_connection()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT a.product, a.requested_at, a.identity_id, i.primary_email, i.display_name "
            "FROM product_access a JOIN flockara_identity i ON i.id = a.identity_id "
            "WHERE a.status = 'pending' AND i.status = 'active' AND i.email_verified_at IS NOT NULL "
            "ORDER BY a.requested_at")]
    finally:
        conn.close()


def all_access() -> list[dict]:
    conn = get_connection()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT a.identity_id, a.product, a.status, i.primary_email, i.display_name FROM product_access a "
            "JOIN flockara_identity i ON i.id = a.identity_id ORDER BY i.created_at DESC, a.product")]
    finally:
        conn.close()


# --- links -------------------------------------------------------------------

def get_link(identity_id: str, product: str) -> dict | None:
    conn = get_connection()
    try:
        return _row(conn.execute("SELECT * FROM legacy_account_link WHERE identity_id = ? AND product = ?",
                                 (identity_id, product)).fetchone())
    finally:
        conn.close()


def link_owner(product: str, legacy_user_id: str) -> str | None:
    conn = get_connection()
    try:
        r = conn.execute("SELECT identity_id FROM legacy_account_link WHERE product = ? AND legacy_user_id = ?",
                         (product, legacy_user_id)).fetchone()
        return r["identity_id"] if r else None
    finally:
        conn.close()


def create_link(identity_id: str, product: str, legacy_user_id: str, method: str) -> dict:
    """Atomic. The two UNIQUE constraints are the concurrency guarantee: of two
    simultaneous requests for one legacy account exactly one commits."""
    ts = sec.iso()
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO legacy_account_link (identity_id, product, legacy_user_id, linked_at, "
            "linked_by_method, last_verified_at) VALUES (?, ?, ?, ?, ?, ?)",
            (identity_id, product, legacy_user_id, ts, method, ts))
        conn.commit()
    except sqlite3.IntegrityError as e:
        conn.rollback()
        raise Conflict("legacy account already linked") from e
    finally:
        conn.close()
    return get_link(identity_id, product)


def delete_link(identity_id: str, product: str) -> bool:
    conn = get_connection()
    try:
        cur = conn.execute("DELETE FROM legacy_account_link WHERE identity_id = ? AND product = ?",
                           (identity_id, product))
        # An address that came only from that legacy account and was never
        # confirmed goes with it, so it cannot block someone else's link later.
        conn.execute("DELETE FROM identity_email WHERE identity_id = ? AND source = ? AND verified_at IS NULL "
                     "AND is_primary = 0", (identity_id, f"legacy_{product}"))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def delete_links_for_legacy(product: str, legacy_user_id: str) -> list[str]:
    """Used when a product account is deleted. Returns the identity ids affected."""
    conn = get_connection()
    try:
        ids = [r["identity_id"] for r in conn.execute(
            "SELECT identity_id FROM legacy_account_link WHERE product = ? AND legacy_user_id = ?",
            (product, legacy_user_id))]
        conn.execute("DELETE FROM legacy_account_link WHERE product = ? AND legacy_user_id = ?",
                     (product, legacy_user_id))
        conn.commit()
        return ids
    finally:
        conn.close()


def touch_link_verified(identity_id: str, product: str) -> None:
    conn = get_connection()
    try:
        conn.execute("UPDATE legacy_account_link SET last_verified_at = ? WHERE identity_id = ? AND product = ?",
                     (sec.iso(), identity_id, product))
        conn.commit()
    finally:
        conn.close()


# --- sessions ----------------------------------------------------------------

SESSION_ABSOLUTE = 12 * 3600
SESSION_IDLE = 4 * 3600


def create_session(identity: dict, *, auth_time: str | None = None) -> str:
    token = sec.new_token()
    ts = sec.iso()
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO identity_session (id, identity_id, created_at, last_seen_at, auth_time, expires_at, "
            "auth_version) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (sec.sha256(token), identity["id"], ts, ts, auth_time or ts, sec.in_seconds(SESSION_ABSOLUTE),
             identity["auth_version"]))
        conn.commit()
    finally:
        conn.close()
    return token


def read_session(token: str) -> tuple[dict, dict] | None:
    """(identity, session) for a live token, else None. Checks revocation,
    expiry, idle timeout, identity status and the identity's auth_version."""
    if not token or len(token) > 200:
        return None
    conn = get_connection()
    try:
        s = conn.execute("SELECT * FROM identity_session WHERE id = ?", (sec.sha256(token),)).fetchone()
        if s is None or s["revoked_at"]:
            return None
        now = sec.now()
        if sec.parse(s["expires_at"]) <= now:
            return None
        if (now - sec.parse(s["last_seen_at"])).total_seconds() > SESSION_IDLE:
            return None
        i = conn.execute("SELECT * FROM flockara_identity WHERE id = ?", (s["identity_id"],)).fetchone()
        if i is None or i["status"] != "active" or i["auth_version"] != s["auth_version"]:
            return None
        if (now - sec.parse(s["last_seen_at"])).total_seconds() > 60:
            conn.execute("UPDATE identity_session SET last_seen_at = ? WHERE id = ?", (sec.iso(), s["id"]))
            conn.commit()
        return dict(i), dict(s)
    finally:
        conn.close()


def revoke_session(token: str) -> None:
    if not token:
        return
    conn = get_connection()
    try:
        conn.execute("UPDATE identity_session SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
                     (sec.iso(), sec.sha256(token)))
        conn.commit()
    finally:
        conn.close()


def revoke_all_sessions(identity_id: str, *, except_token: str | None = None) -> int:
    conn = get_connection()
    try:
        keep = sec.sha256(except_token) if except_token else ""
        cur = conn.execute(
            "UPDATE identity_session SET revoked_at = ? WHERE identity_id = ? AND revoked_at IS NULL AND id <> ?",
            (sec.iso(), identity_id, keep))
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


# --- one time tokens ---------------------------------------------------------

def create_token(identity_id: str, purpose: str, ttl_seconds: int, email: str | None = None) -> str:
    token = sec.new_token()
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO identity_token (identity_id, purpose, email, token_hash, created_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (identity_id, purpose, email, sec.sha256(token), sec.iso(), sec.in_seconds(ttl_seconds)))
        conn.commit()
    finally:
        conn.close()
    return token


def consume_token(token: str, purpose: str) -> dict | None:
    """Atomically mark a token used. A second call, an expired token, a wrong
    purpose and an unknown token all return None (indistinguishable)."""
    if not token or len(token) > 200:
        return None
    conn = get_connection()
    try:
        h = sec.sha256(token)
        cur = conn.execute(
            "UPDATE identity_token SET used_at = ? WHERE token_hash = ? AND purpose = ? "
            "AND used_at IS NULL AND expires_at > ?", (sec.iso(), h, purpose, sec.iso()))
        conn.commit()
        if cur.rowcount != 1:
            return None
        return _row(conn.execute("SELECT * FROM identity_token WHERE token_hash = ?", (h,)).fetchone())
    finally:
        conn.close()


def token_is_live(token: str, purpose: str) -> bool:
    """True if this looks like an unused, unexpired token of that purpose. Does not consume it."""
    if not token or len(token) > 200:
        return False
    conn = get_connection()
    try:
        return conn.execute("SELECT 1 FROM identity_token WHERE token_hash = ? AND purpose = ? AND used_at IS NULL AND expires_at > ?",
                            (sec.sha256(token), purpose, sec.iso())).fetchone() is not None
    finally:
        conn.close()


def invalidate_tokens(identity_id: str, purpose: str) -> None:
    conn = get_connection()
    try:
        conn.execute("UPDATE identity_token SET used_at = ? WHERE identity_id = ? AND purpose = ? AND used_at IS NULL",
                     (sec.iso(), identity_id, purpose))
        conn.commit()
    finally:
        conn.close()


# --- oauth codes and link flows ---------------------------------------------

CODE_TTL = 60


def create_code(*, client_id: str, identity_id: str, redirect_uri: str, challenge: str, nonce: str,
                product: str, auth_time: str) -> str:
    code = sec.new_token()
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO oauth_code (code_hash, client_id, identity_id, redirect_uri, code_challenge, nonce, "
            "product, auth_time, created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (sec.sha256(code), client_id, identity_id, redirect_uri, challenge, nonce, product, auth_time,
             sec.iso(), sec.in_seconds(CODE_TTL)))
        conn.commit()
    finally:
        conn.close()
    return code


def redeem_code(code: str) -> tuple[str, dict | None]:
    """('ok', row) on the first redemption; ('reused', row) if it was already
    used; ('invalid', None) if unknown or expired."""
    conn = get_connection()
    try:
        h = sec.sha256(code or "")
        row = conn.execute("SELECT * FROM oauth_code WHERE code_hash = ?", (h,)).fetchone()
        if row is None:
            return "invalid", None
        cur = conn.execute("UPDATE oauth_code SET used_at = ? WHERE code_hash = ? AND used_at IS NULL "
                           "AND expires_at > ?", (sec.iso(), h, sec.iso()))
        conn.commit()
        if cur.rowcount == 1:
            return "ok", dict(row)
        if row["used_at"]:
            return "reused", dict(row)
        return "invalid", None
    finally:
        conn.close()


def create_link_flow(identity_id: str, product: str, state: str, verifier: str) -> str:
    fid = sec.new_token(24)
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO link_flow (id, identity_id, product, state_hash, code_verifier, created_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (fid, identity_id, product, sec.sha256(state), verifier, sec.iso(), sec.in_seconds(600)))
        conn.commit()
    finally:
        conn.close()
    return fid


def consume_link_flow(flow_id: str, state: str, identity_id: str) -> dict | None:
    """One use. Fails unless the flow belongs to this identity and the state matches."""
    if not flow_id or len(flow_id) > 100:
        return None
    conn = get_connection()
    try:
        row = conn.execute("SELECT * FROM link_flow WHERE id = ?", (flow_id,)).fetchone()
        if row is None or row["identity_id"] != identity_id or not sec.eq(row["state_hash"], sec.sha256(state or "")):
            return None
        cur = conn.execute("UPDATE link_flow SET used_at = ? WHERE id = ? AND used_at IS NULL AND expires_at > ?",
                           (sec.iso(), flow_id, sec.iso()))
        conn.commit()
        return dict(row) if cur.rowcount == 1 else None
    finally:
        conn.close()


# --- cleanup queue -----------------------------------------------------------

def queue_cleanup(product: str, action: str, legacy_user_id: str) -> None:
    conn = get_connection()
    try:
        conn.execute("INSERT INTO identity_cleanup (product, action, legacy_user_id, created_at) VALUES (?, ?, ?, ?)",
                     (product, action, legacy_user_id, sec.iso()))
        conn.commit()
    finally:
        conn.close()


def pending_cleanup(limit: int = 50) -> list[dict]:
    conn = get_connection()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM identity_cleanup WHERE done_at IS NULL AND attempts < 20 ORDER BY id LIMIT ?", (limit,))]
    finally:
        conn.close()


def finish_cleanup(cleanup_id: int, ok: bool) -> None:
    conn = get_connection()
    try:
        conn.execute("UPDATE identity_cleanup SET attempts = attempts + 1, last_attempt_at = ?, "
                     "done_at = CASE WHEN ? THEN ? ELSE NULL END WHERE id = ?",
                     (sec.iso(), int(ok), sec.iso(), cleanup_id))
        conn.commit()
    finally:
        conn.close()
