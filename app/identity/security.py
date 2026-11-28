"""Small security primitives shared by the identity routes: time, tokens, CSRF,
rate limiting, redirect safety and the password policy."""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from datetime import datetime, timedelta, timezone

from fastapi import Request

from app import settings
from app.db import get_connection

_TS = "%Y-%m-%dT%H:%M:%SZ"


def now() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime | None = None) -> str:
    return (dt or now()).strftime(_TS)


def parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.strptime(ts, _TS).replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def in_seconds(seconds: int) -> str:
    return iso(now() + timedelta(seconds=seconds))


def new_token(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


def sha256(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def hmac_hex(label: str, value: str) -> str:
    return hmac.new(settings.SESSION_SECRET.encode(), f"{label}|{value}".encode(), hashlib.sha256).hexdigest()


def eq(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


# --- CSRF -------------------------------------------------------------------
#
# Double submit with a keyed hash: the browser holds a random cookie, every form
# carries HMAC(secret, cookie). An attacker page can neither read the cookie nor
# compute the field. Works before sign in too, which covers login CSRF.

CSRF_COOKIE = "fk_csrf"


def csrf_cookie_value(request: Request) -> tuple[str, bool]:
    """(cookie value, True if a new one must be set on the response)."""
    existing = request.cookies.get(CSRF_COOKIE, "")
    if 20 <= len(existing) <= 100:
        return existing, False
    return new_token(24), True


def csrf_field(cookie_value: str) -> str:
    return hmac_hex("csrf", cookie_value)


def csrf_ok(request: Request, submitted: str) -> bool:
    cookie = request.cookies.get(CSRF_COOKIE, "")
    if not cookie or not submitted:
        return False
    if not eq(csrf_field(cookie), submitted):
        return False
    return origin_ok(request)


def origin_ok(request: Request) -> bool:
    """A browser that sends Origin (or Referer) must send our own host. Absent
    headers pass, since the keyed CSRF field is the primary defence."""
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").split(",")[0].strip().lower()
    for header in ("origin", "referer"):
        value = request.headers.get(header)
        if value:
            m = re.match(r"^[a-z]+://([^/]+)", value.lower())
            return bool(m) and m.group(1) == host
    return True


def set_csrf_cookie(response, cookie_value: str) -> None:
    response.set_cookie(CSRF_COOKIE, cookie_value, httponly=True, samesite="lax",
                        secure=settings.COOKIE_SECURE, path="/", max_age=8 * 3600)


# --- client address and rate limiting ---------------------------------------

def client_ip(request: Request) -> str:
    """The connecting address. Behind the Cloudflare Tunnel the peer is
    localhost, so trust CF-Connecting-IP only then."""
    peer = request.client.host if request.client else ""
    if peer in ("127.0.0.1", "::1"):
        fwd = request.headers.get("cf-connecting-ip") or request.headers.get("x-forwarded-for", "")
        if fwd:
            return fwd.split(",")[0].strip()
    return peer or "unknown"


def _key(value: str) -> str:
    return hmac_hex("rl", value.strip().lower())


def rate_ok(bucket: str, key: str, limit: int, window_seconds: int) -> bool:
    """True if fewer than `limit` attempts were recorded in the window."""
    since = iso(now() - timedelta(seconds=window_seconds))
    conn = get_connection()
    try:
        n = conn.execute(
            "SELECT COUNT(*) FROM auth_attempt WHERE bucket = ? AND key_hash = ? AND at >= ?",
            (bucket, _key(key), since),
        ).fetchone()[0]
        return n < limit
    finally:
        conn.close()


def rate_record(bucket: str, key: str) -> None:
    conn = get_connection()
    try:
        conn.execute("INSERT INTO auth_attempt (bucket, key_hash, at) VALUES (?, ?, ?)",
                     (bucket, _key(key), iso()))
        # Opportunistic prune so the table cannot grow without bound.
        conn.execute("DELETE FROM auth_attempt WHERE at < ?", (iso(now() - timedelta(days=2)),))
        conn.commit()
    finally:
        conn.close()


def rate_clear(bucket: str, key: str) -> None:
    conn = get_connection()
    try:
        conn.execute("DELETE FROM auth_attempt WHERE bucket = ? AND key_hash = ?", (bucket, _key(key)))
        conn.commit()
    finally:
        conn.close()


# --- redirects and passwords -------------------------------------------------

def safe_next(value: str | None, default: str = "/access") -> str:
    """Only same site absolute paths. Blocks //host, /\\host, schemes and
    control characters so a crafted next= can never bounce to another site."""
    v = (value or "").strip()
    if not v.startswith("/") or v.startswith("//") or "\\" in v or any(ord(c) < 32 for c in v):
        return default
    return v


_COMMON = {"password", "password1", "passw0rd", "12345678", "123456789", "1234567890",
           "qwertyuiop", "iloveyou12", "letmein123", "flockara123", "tailorbird1"}


def password_problem(password: str, email: str = "") -> str | None:
    """A user facing reason the password is not acceptable, or None."""
    if len(password) < 10:
        return "Use at least 10 characters."
    if len(password) > 200:
        return "That password is too long."
    low = password.lower()
    if low in _COMMON or (email and low == email.lower()):
        return "That password is too easy to guess."
    if len(set(password)) < 5:
        return "Use a wider mix of characters."
    return None


EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[^@\s]{2,}$")


def clean_email(value: str) -> str | None:
    v = (value or "").strip()
    if len(v) > 254 or "\r" in v or "\n" in v or not EMAIL_RE.match(v):
        return None
    return v.lower()
