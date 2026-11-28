"""Identity business rules: sign up, sign in, product access, account linking.

Routes call these and render the result; nothing here touches a request or a
template. Every user facing failure is a short human sentence, and none of them
reveals whether an email, an identity or a legacy account exists.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
from dataclasses import dataclass

import httpx

from app import accounts, outbox, settings
from app.db import get_connection
from app.identity import backchannel, events, oauth, store
from app.identity import security as sec

_log = logging.getLogger("tailorbird.identity")

PRODUCT_NAMES = {"tailorbird": "Tailorbird", "jobportal": "Job Portal"}
VERIFY_TTL = 24 * 3600
RESET_TTL = 3600
RECENT_AUTH_SECONDS = 600
GENERIC_SIGNIN_ERROR = "That email or password is not right."
LINK_CONFLICT_MESSAGE = ("We could not connect that account. If you think it should be available, "
                         "contact us and an administrator can help.")


def _mail(to: str, subject: str, body: str) -> None:
    """Durable, patched out in tests."""
    outbox.enqueue_and_send_soon(to, subject, body, brand="flockara")


def _link(path: str) -> str:
    return f"{settings.FLOCKARA_ORIGIN}{path}"


@dataclass
class Result:
    ok: bool
    error: str | None = None
    field: str | None = None
    data: dict | None = None


# --- sign up and email verification ----------------------------------------------

def signup(email: str, password: str, display_name: str, products: list[str], ip: str) -> Result:
    if not sec.rate_ok("signup:ip", ip, 10, 3600):
        events.record(events.RATE_LIMITED, outcome="blocked", reason="signup")
        return Result(False, "Too many sign up attempts. Please try again in a while.")
    sec.rate_record("signup:ip", ip)
    clean = sec.clean_email(email)
    if not clean:
        return Result(False, "Enter a valid email address.", "email")
    problem = sec.password_problem(password, clean)
    if problem:
        return Result(False, problem, "password")
    wanted = [p for p in dict.fromkeys(products) if p in store.PRODUCTS]
    if not wanted:
        return Result(False, "Choose Tailorbird, Job Portal, or both.", "products")
    name = (display_name or "").strip()[:80]
    if "\n" in name or "\r" in name:
        name = name.replace("\n", " ").replace("\r", " ")

    existing = store.find_by_email(clean)
    if existing is not None:
        # Same answer as a fresh sign up, so the form cannot be used to learn who
        # has an account. The real owner gets a plain note instead.
        _mail(clean, "Someone tried to create a Flockara account with your email",
              "Someone, possibly you, just tried to create a Flockara account with this email address, "
              "but you already have one.\n\nSign in here: " + _link("/signin") +
              "\nForgot your password? " + _link("/forgot") +
              "\n\nIf this was not you, you can ignore this message.")
        return Result(True, data={"email": clean})
    try:
        iid = store.create_identity(clean, password, name or clean.split("@")[0])
    except store.Conflict:
        return Result(True, data={"email": clean})
    events.record(events.IDENTITY_CREATED, identity_id=iid, method="signup")
    for p in wanted:
        store.set_access(iid, p, "pending", metadata={"via": "signup"})
        events.record(events.ACCESS_REQUESTED, identity_id=iid, product=p, method="signup")
    token = store.create_token(iid, "verify_email", VERIFY_TTL, clean)
    _mail(clean, "Confirm your Flockara email",
          f"Hi {name or 'there'},\n\nConfirm your email to finish creating your Flockara account:\n\n"
          f"{_link('/verify?token=' + token)}\n\nThis link works once and expires in 24 hours. "
          "If you did not sign up, you can ignore this message.")
    return Result(True, data={"email": clean})


def verify_email(token: str) -> Result:
    row = store.consume_token(token, "verify_email")
    if row is None:
        return Result(False, "This link has expired or was already used. Sign in and we will send a new one.")
    iid, email = row["identity_id"], row["email"]
    identity = store.get_identity(iid)
    if identity is None:
        return Result(False, "This link has expired or was already used.")
    store.mark_email_verified(iid, email)
    events.record(events.EMAIL_VERIFIED, identity_id=iid)
    # Signup requests become actionable only once the address is proven. One email
    # to the admins for everything still waiting, not one per product (2026-11-04).
    waiting = []
    for product in store.PRODUCTS:
        acc = store.get_access(iid, product)
        if acc["status"] != "pending" or acc["metadata"].get("via") != "signup":
            continue
        if product == "tailorbird" and settings.TAILORBIRD_AUTO_APPROVE:
            approve_access(iid, product, actor="auto")
        else:
            waiting.append(product)
    if waiting:
        _notify_admins_pending(identity, waiting)
    return Result(True, data={"identity_id": iid})


def resend_verification(identity: dict) -> None:
    if identity.get("email_verified_at"):
        return
    if not sec.rate_ok("verify:identity", identity["id"], 3, 3600):
        return
    sec.rate_record("verify:identity", identity["id"])
    token = store.create_token(identity["id"], "verify_email", VERIFY_TTL, identity["primary_email"])
    _mail(identity["primary_email"], "Confirm your Flockara email",
          f"Confirm your email to finish setting up Flockara:\n\n{_link('/verify?token=' + token)}\n\n"
          "This link works once and expires in 24 hours.")


# --- sign in ---------------------------------------------------------------------

def sign_in(email: str, password: str, ip: str) -> Result:
    clean = sec.clean_email(email) or (email or "").strip().lower()[:254]
    if not sec.rate_ok("login:email", clean, 5, 900) or not sec.rate_ok("login:ip", ip, 30, 900):
        events.record(events.RATE_LIMITED, outcome="blocked", reason="login")
        return Result(False, "Too many attempts. Wait a few minutes and try again.")
    identity = store.find_by_email(clean) if clean else None
    if identity is None:
        store.dummy_password_check(password or "")
        sec.rate_record("login:email", clean)
        sec.rate_record("login:ip", ip)
        events.record(events.LOGIN_FAILURE, outcome="failed", reason="unknown")
        return Result(False, GENERIC_SIGNIN_ERROR)
    if not store.check_password(identity, password or ""):
        sec.rate_record("login:email", clean)
        sec.rate_record("login:ip", ip)
        events.record(events.LOGIN_FAILURE, identity_id=identity["id"], outcome="failed", reason="password")
        return Result(False, GENERIC_SIGNIN_ERROR)
    # The password is right, so it is now safe to say something specific.
    if identity["status"] != "active":
        events.record(events.LOGIN_FAILURE, identity_id=identity["id"], outcome="blocked", reason="status")
        return Result(False, "This account is not available. Contact us if you think that is a mistake.")
    if not identity["email_verified_at"]:
        resend_verification(identity)
        return Result(False, "Confirm your email first. We just sent a fresh link.", "unverified")
    sec.rate_clear("login:email", clean)
    token = store.create_session(identity)
    store.touch_login(identity["id"])
    events.record(events.LOGIN_SUCCESS, identity_id=identity["id"])
    return Result(True, data={"token": token, "identity": identity})


def recent_auth(session: dict) -> bool:
    t = sec.parse(session["auth_time"])
    return bool(t) and (sec.now() - t).total_seconds() <= RECENT_AUTH_SECONDS


def confirm_password(identity: dict, password: str) -> bool:
    """Recent authentication check: the identity password typed again."""
    if not sec.rate_ok("reauth:identity", identity["id"], 8, 900):
        return False
    ok = store.check_password(identity, password or "")
    if not ok:
        sec.rate_record("reauth:identity", identity["id"])
    return ok


# --- password reset and change -----------------------------------------------------

def request_reset(email: str, ip: str) -> None:
    """Always silent about whether the address exists."""
    clean = sec.clean_email(email)
    if not clean or not sec.rate_ok("reset:ip", ip, 10, 3600) or not sec.rate_ok("reset:email", clean, 3, 3600):
        return
    sec.rate_record("reset:ip", ip)
    sec.rate_record("reset:email", clean)
    identity = store.find_by_email(clean)
    if identity is None or identity["status"] != "active":
        return
    token = store.create_token(identity["id"], "reset_password", RESET_TTL, clean)
    _mail(clean, "Reset your Flockara password",
          f"Use this link to choose a new Flockara password:\n\n{_link('/reset?token=' + token)}\n\n"
          "It works once and expires in one hour. If you did not ask for this, ignore this message; "
          "your password has not changed.")


INVITE_TTL = 7 * 24 * 3600


def send_invitation(identity: dict) -> None:
    """For an identity created by the admin migration: a one time link to choose a
    Flockara password. Using it also confirms the email address."""
    token = store.create_token(identity["id"], "reset_password", INVITE_TTL, identity["primary_email"])
    email = identity["primary_email"]
    # Short and step by step on purpose: most people read this on a phone.
    _mail(email, "Set up your Flockara sign in",
          f"Hi {identity.get('display_name') or 'there'},\n\n"
          "Tailorbird and Job Portal now share one sign in at flockara.com.\n\n"
          f"1. Choose your password with this link (it works once, for 7 days):\n{_link('/reset?token=' + token)}\n\n"
          f"2. Sign in at {_link('/signin')} with {email} and your new password.\n\n"
          "3. Open Tailorbird or Job Portal from your workspace. Everything you had is still there.\n\n"
          f"Link expired? Get a new one at {_link('/forgot')}. Your old logins keep working too.")


def complete_reset(token: str, new_password: str) -> Result:
    row = store.consume_token(token, "reset_password")
    if row is None:
        return Result(False, "This link has expired or was already used. Request a new one.")
    identity = store.get_identity(row["identity_id"])
    if identity is None:
        return Result(False, "This link has expired or was already used. Request a new one.")
    problem = sec.password_problem(new_password, identity["primary_email"])
    if problem:
        # Give the token back so a typo does not burn the link.
        conn = get_connection()
        try:
            conn.execute("UPDATE identity_token SET used_at = NULL WHERE token_hash = ?", (row["token_hash"],))
            conn.commit()
        finally:
            conn.close()
        return Result(False, problem, "password")
    store.set_password(identity["id"], new_password)
    if row.get("email"):
        store.mark_email_verified(identity["id"], row["email"])
    n = store.revoke_all_sessions(identity["id"])
    store.invalidate_tokens(identity["id"], "reset_password")
    events.record(events.PASSWORD_CHANGED, identity_id=identity["id"], method="reset")
    events.record(events.SESSIONS_REVOKED, identity_id=identity["id"], count=n)
    _revoke_product_sessions(identity["id"])
    return Result(True)


def change_password(identity: dict, current: str, new: str, keep_token: str | None) -> Result:
    if not confirm_password(identity, current):
        return Result(False, "Your current password is not right.", "current")
    problem = sec.password_problem(new, identity["primary_email"])
    if problem:
        return Result(False, problem, "password")
    store.set_password(identity["id"], new)
    n = store.revoke_all_sessions(identity["id"])
    events.record(events.PASSWORD_CHANGED, identity_id=identity["id"], method="change")
    events.record(events.SESSIONS_REVOKED, identity_id=identity["id"], count=n)
    _revoke_product_sessions(identity["id"])
    fresh = store.get_identity(identity["id"])
    return Result(True, data={"token": store.create_session(fresh)})


def sign_out_everywhere(identity: dict) -> None:
    n = store.revoke_all_sessions(identity["id"])
    events.record(events.SESSIONS_REVOKED, identity_id=identity["id"], count=n, method="user")
    _revoke_product_sessions(identity["id"])


def _revoke_product_sessions(identity_id: str) -> None:
    """Tailorbird sessions minted by Flockara die by themselves (they carry the
    identity's auth_version). Job Portal needs a signed nudge."""
    link = store.get_link(identity_id, "jobportal")
    if link:
        backchannel.notify_jobportal("revoke", link["legacy_user_id"])


# --- product access ----------------------------------------------------------------

def _admin_recipients() -> list[str]:
    return accounts.admin_emails()


def _names(products: list[str]) -> str:
    """'Job Portal', or 'Job Portal and Tailorbird'."""
    return " and ".join(PRODUCT_NAMES[p] for p in sorted(products, key=list(store.PRODUCTS).index))


def _notify_admins_pending(identity: dict, products: str | list[str]) -> None:
    products = [products] if isinstance(products, str) else list(products)
    for addr in _admin_recipients():
        _mail(addr, f"Flockara: {_names(products)} access request",
              f"A verified Flockara user asked for {_names(products)} access.\n\n"
              f"Name: {identity.get('display_name') or '(not given)'}\n"
              f"Review it: {_link('/admin/access')}")


def request_access(identity: dict, product: str) -> Result:
    if product not in store.PRODUCTS:
        return Result(False, "Unknown product.")
    acc = store.get_access(identity["id"], product)
    if acc["status"] in ("active", "pending"):
        return Result(True, data={"status": acc["status"]})
    if acc["status"] == "suspended":
        return Result(False, "Access to this product is paused. Contact us to restore it.")
    store.set_access(identity["id"], product, "pending", metadata={"via": "request"})
    events.record(events.ACCESS_REQUESTED, identity_id=identity["id"], product=product, method="request")
    if product == "tailorbird" and settings.TAILORBIRD_AUTO_APPROVE and identity["email_verified_at"]:
        approve_access(identity["id"], product, actor="auto")
        return Result(True, data={"status": "active"})
    _notify_admins_pending(identity, product)
    return Result(True, data={"status": "pending"})


def provisioned_slug(identity_id: str) -> str:
    return "fk-" + hashlib.sha256(identity_id.encode()).hexdigest()[:12]


def _provision_tailorbird(identity: dict) -> str:
    slug = provisioned_slug(identity["id"])
    salt, hashed = accounts.hash_password(secrets.token_urlsafe(32))  # unusable: no one knows it
    conn = get_connection()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO accounts (slug, label, username, salt_b64, password_hash_b64, created_at, "
            "email, is_admin, flockara_managed) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 1)",
            (slug, identity["display_name"] or identity["primary_email"].split("@")[0], slug, salt, hashed,
             sec.iso(), identity["primary_email"]))
        conn.commit()
    finally:
        conn.close()
    return slug


def approve_access(identity_id: str, product: str, *, actor: str, notify: bool = True) -> Result:
    identity = store.get_identity(identity_id)
    if identity is None or identity["status"] != "active":
        return Result(False, "That identity is not active.")
    if not identity["email_verified_at"]:
        return Result(False, "The email address is not confirmed yet.")
    link = store.get_link(identity_id, product)
    if link is None:
        slug = _provision_tailorbird(identity) if product == "tailorbird" else provisioned_slug(identity_id)
        try:
            store.create_link(identity_id, product, slug, "provisioned")
        except store.Conflict:
            pass  # a concurrent approval already did it
    store.set_access(identity_id, product, "active", actor=actor)
    events.record(events.ACCESS_GRANTED, identity_id=identity_id, product=product, actor=actor)
    if notify:
        _mail_granted(identity, [product])
    return Result(True)


def _mail_granted(identity: dict, products: list[str]) -> None:
    _mail(identity["primary_email"], f"Your {_names(products)} access is ready",
          f"Good news: your {_names(products)} access is active. Open it any time from "
          f"{_link('/access')}.")


def _mail_denied(identity: dict, products: list[str]) -> None:
    _mail(identity["primary_email"], f"Your {_names(products)} access request",
          f"We are not able to open {_names(products)} access for you right now. "
          "If you think that is a mistake, reply to this message or use the contact form.")


def approve_all(identity_id: str, *, actor: str) -> Result:
    """Approve every product this person is waiting for, with one email naming them all
    (2026-11-04: approving Job Portal and Tailorbird one by one sent two emails)."""
    identity = store.get_identity(identity_id)
    if identity is None:
        return Result(False, "Not found.")
    waiting = [p for p in store.PRODUCTS if store.get_access(identity_id, p)["status"] == "pending"]
    done = [p for p in waiting if approve_access(identity_id, p, actor=actor, notify=False).ok]
    if done:
        _mail_granted(identity, done)
    return Result(bool(done), "" if done else "Nothing was waiting, or the email is not confirmed yet.",
                  data={"products": done})


def deny_all(identity_id: str, *, actor: str) -> Result:
    identity = store.get_identity(identity_id)
    if identity is None:
        return Result(False, "Not found.")
    waiting = [p for p in store.PRODUCTS if store.get_access(identity_id, p)["status"] == "pending"]
    for p in waiting:
        deny_access(identity_id, p, actor=actor, notify=False)
    if waiting:
        _mail_denied(identity, waiting)
    return Result(bool(waiting), "" if waiting else "Nothing was waiting.", data={"products": waiting})


def deny_access(identity_id: str, product: str, *, actor: str, notify: bool = True) -> Result:
    identity = store.get_identity(identity_id)
    if identity is None:
        return Result(False, "Not found.")
    store.set_access(identity_id, product, "denied", actor=actor)
    events.record(events.ACCESS_DENIED, identity_id=identity_id, product=product, actor=actor)
    if notify:
        _mail_denied(identity, [product])
    return Result(True)


def suspend_access(identity_id: str, product: str, *, actor: str) -> Result:
    if store.get_access(identity_id, product)["status"] == "not_requested":
        return Result(False, "Nothing to suspend.")
    store.set_access(identity_id, product, "suspended", actor=actor)
    events.record(events.ACCESS_SUSPENDED, identity_id=identity_id, product=product, actor=actor)
    if product == "jobportal":
        link = store.get_link(identity_id, "jobportal")
        if link:
            backchannel.notify_jobportal("revoke", link["legacy_user_id"])
    return Result(True)


def reinstate_access(identity_id: str, product: str, *, actor: str) -> Result:
    if store.get_access(identity_id, product)["status"] != "suspended":
        return Result(False, "That access is not suspended.")
    return approve_access(identity_id, product, actor=actor)


# --- linking ---------------------------------------------------------------------------

def _tailorbird_shadow_is_empty(slug: str) -> bool:
    conn = get_connection()
    try:
        n = conn.execute("SELECT (SELECT COUNT(*) FROM account_resumes WHERE account_slug = ?) + "
                         "(SELECT COUNT(*) FROM runs WHERE account_slug = ?)", (slug, slug)).fetchone()[0]
        return n == 0
    finally:
        conn.close()


def _attach(identity: dict, product: str, legacy_id: str, legacy_email: str | None) -> Result:
    """Common tail of both link paths, after the legacy side has been proven."""
    iid = identity["id"]
    owner = store.link_owner(product, legacy_id)
    if owner is not None and owner != iid:
        events.record(events.LINK_CONFLICT, identity_id=iid, product=product, reason="owned_elsewhere",
                      outcome="blocked")
        return Result(False, LINK_CONFLICT_MESSAGE)
    existing = store.get_link(iid, product)
    if existing is not None:
        if existing["legacy_user_id"] == legacy_id:
            return Result(True, data={"already": True})
        if existing["linked_by_method"] != "provisioned":
            return Result(False, f"A {PRODUCT_NAMES[product]} account is already connected. Disconnect it first.")
        # A Flockara created workspace is in the way. Replace it only if it is empty.
        if product != "tailorbird" or not _tailorbird_shadow_is_empty(existing["legacy_user_id"]):
            events.record(events.LINK_CONFLICT, identity_id=iid, product=product, reason="has_workspace",
                          outcome="blocked")
            return Result(False, "This Flockara account already has its own workspace with data in it, so an "
                                 "existing account cannot be merged automatically. Contact us and an "
                                 "administrator can help.")
        accounts.delete(existing["legacy_user_id"])
        store.delete_link(iid, product)
    email_added = None
    if legacy_email:
        clean = sec.clean_email(legacy_email)
        if clean:
            holder = store.find_by_email(clean)
            if holder is not None and holder["id"] != iid:
                events.record(events.LINK_CONFLICT, identity_id=iid, product=product, reason="email_owned",
                              outcome="blocked")
                return Result(False, LINK_CONFLICT_MESSAGE)
            if holder is None:
                store.add_email(iid, clean, f"legacy_{product}")
                email_added = clean
    try:
        store.create_link(iid, product, legacy_id, "password_both")
    except store.Conflict:
        events.record(events.LINK_CONFLICT, identity_id=iid, product=product, reason="race", outcome="blocked")
        return Result(False, LINK_CONFLICT_MESSAGE)
    store.set_access(iid, product, "active", actor="legacy_link")
    events.record(events.LEGACY_LINKED, identity_id=iid, product=product, method="password_both")
    events.record(events.ACCESS_GRANTED, identity_id=iid, product=product, actor="legacy_link")
    if email_added:
        token = store.create_token(iid, "verify_email", VERIFY_TTL, email_added)
        _mail(email_added, "Confirm this email for your Flockara account",
              f"You connected a {PRODUCT_NAMES[product]} account to Flockara. Confirm this address so it can be "
              f"used as a contact email:\n\n{_link('/verify?token=' + token)}\n\nThis link works once.")
    return Result(True, data={"email_added": bool(email_added)})


def link_tailorbird(identity: dict, identifier: str, tb_password: str, identity_password: str) -> Result:
    iid = identity["id"]
    if not sec.rate_ok("link:identity", iid, 6, 900):
        events.record(events.RATE_LIMITED, identity_id=iid, outcome="blocked", reason="link")
        return Result(False, "Too many attempts. Wait a few minutes and try again.")
    if not confirm_password(identity, identity_password):
        return Result(False, "Your Flockara password is not right.", "identity_password")
    account = accounts.verify((identifier or "").strip(), tb_password or "")
    if account is None:
        sec.rate_record("link:identity", iid)
        events.record(events.LINK_FAILED, identity_id=iid, product="tailorbird", outcome="failed", reason="credentials")
        return Result(False, "That Tailorbird username or password is not right.", "identifier")
    return _attach(identity, "tailorbird", account["slug"], account.get("email"))


# Job Portal: Flockara is the OAuth client, Job Portal proves the password.

def start_link_jobportal(identity: dict) -> Result:
    secret = oauth.derive_secret("client:flockara-link")
    if not secret:
        return Result(False, "Linking is not configured yet.")
    if not sec.rate_ok("link:identity", identity["id"], 6, 900):
        return Result(False, "Too many attempts. Wait a few minutes and try again.")
    state, verifier = sec.new_token(24), sec.new_token(48)
    flow = store.create_link_flow(identity["id"], "jobportal", state, verifier)
    from urllib.parse import urlencode
    q = urlencode({
        "response_type": "code", "client_id": "flockara",
        "redirect_uri": f"{settings.FLOCKARA_ORIGIN}/link/jobportal/callback",
        "state": state, "code_challenge": oauth.pkce_challenge(verifier), "code_challenge_method": "S256",
    })
    return Result(True, data={"url": f"{settings.JOBPORTAL_ORIGIN}/flockara/link/authorize?{q}", "flow": flow})


def _jp_token_post(data: dict) -> dict | None:
    r = httpx.post(f"{settings.JOBPORTAL_INTERNAL_URL}/flockara/link/token", data=data, timeout=8.0,
                   follow_redirects=False)
    return r.json() if r.status_code == 200 else None


def finish_link_jobportal(identity: dict, flow_id: str, state: str, code: str) -> Result:
    iid = identity["id"]
    flow = store.consume_link_flow(flow_id, state, iid)
    if flow is None:
        events.record(events.LINK_FAILED, identity_id=iid, product="jobportal", outcome="failed", reason="state")
        return Result(False, "That connection attempt expired or did not start here. Please start again.")
    try:
        claims = _jp_token_post({
            "grant_type": "authorization_code", "code": code, "client_id": "flockara",
            "client_secret": oauth.derive_secret("client:flockara-link") or "",
            "redirect_uri": f"{settings.FLOCKARA_ORIGIN}/link/jobportal/callback",
            "code_verifier": flow["code_verifier"],
        })
    except Exception:  # noqa: BLE001
        _log.warning("job portal link token exchange failed")
        claims = None
    if not claims or not claims.get("legacy_user_id"):
        events.record(events.LINK_FAILED, identity_id=iid, product="jobportal", outcome="failed", reason="exchange")
        return Result(False, "Job Portal could not confirm that account. Please try again.")
    return _attach(identity, "jobportal", str(claims["legacy_user_id"]), claims.get("email"))


def unlink(identity: dict, product: str, identity_password: str) -> Result:
    if not confirm_password(identity, identity_password):
        return Result(False, "Your Flockara password is not right.", "identity_password")
    link = store.get_link(identity["id"], product)
    if link is None:
        return Result(False, f"No {PRODUCT_NAMES.get(product, 'product')} account is connected.")
    if link["linked_by_method"] == "provisioned":
        return Result(False, "This workspace was created through Flockara and has no separate login, so it cannot "
                             "be disconnected. You can delete your Flockara account instead.")
    # Flockara sign in must remain possible: every identity owns a password, so
    # disconnecting a legacy account can never leave the person locked out.
    store.delete_link(identity["id"], product)
    store.set_access(identity["id"], product, "not_requested")
    events.record(events.LEGACY_UNLINKED, identity_id=identity["id"], product=product, method="user")
    if product == "jobportal":
        backchannel.notify_jobportal("revoke", link["legacy_user_id"])
    return Result(True)


def on_legacy_account_deleted(product: str, legacy_user_id: str) -> None:
    """Called when a Tailorbird account is deleted, so no link is left pointing
    at nothing."""
    for iid in store.delete_links_for_legacy(product, legacy_user_id):
        store.set_access(iid, product, "not_requested")
        events.record(events.LEGACY_UNLINKED, identity_id=iid, product=product, reason="legacy_deleted")


def delete_identity(identity: dict, password: str) -> Result:
    if not confirm_password(identity, password):
        return Result(False, "Your Flockara password is not right.", "password")
    _delete(identity)
    return Result(True)


def _delete(identity: dict, **meta) -> None:
    iid = identity["id"]
    for product in store.PRODUCTS:
        link = store.get_link(iid, product)
        if link and link["linked_by_method"] == "provisioned":
            if product == "tailorbird":
                accounts.delete(link["legacy_user_id"])
            else:
                backchannel.notify_jobportal("delete", link["legacy_user_id"])
        elif link and product == "jobportal":
            backchannel.notify_jobportal("revoke", link["legacy_user_id"])
    conn = get_connection()
    try:
        conn.execute("DELETE FROM flockara_identity WHERE id = ?", (iid,))  # cascades everything identity owned
        conn.commit()
    finally:
        conn.close()
    events.record(events.IDENTITY_DELETED, identity_id=iid, **meta)


# --- administrator: Flockara accounts ---------------------------------------------------
# The Flockara counterpart of Tailorbird's Manage accounts and Job Portal's
# admin users page (owner request, 2026-09-24). Product access itself stays on
# /admin/access; these are the actions on the account.

def admin_send_password_link(identity_id: str, *, actor: str) -> Result:
    """A one time link to choose a password: the invitation for someone who has
    never signed in (7 days), a reset link for everyone else (one hour)."""
    identity = store.get_identity(identity_id)
    if identity is None:
        return Result(False, "That account no longer exists.")
    if identity["status"] != "active":
        return Result(False, "Restore the account before sending it a sign in link.")
    if identity["last_login_at"] is None:
        send_invitation(identity)
        kind = "invitation"
    else:
        token = store.create_token(identity["id"], "reset_password", RESET_TTL, identity["primary_email"])
        _mail(identity["primary_email"], "Reset your Flockara password",
              f"An administrator sent you a link to choose a new Flockara password:\n\n{_link('/reset?token=' + token)}\n\n"
              "It works once and expires in one hour. Your current password keeps working until you use it.")
        kind = "reset"
    events.record(events.ADMIN_PASSWORD_LINK_SENT, identity_id=identity_id, actor=actor, method=kind)
    return Result(True, data={"notice": "Invitation sent." if kind == "invitation" else "Password reset link sent."})


def admin_sign_out(identity_id: str, *, actor: str) -> Result:
    identity = store.get_identity(identity_id)
    if identity is None:
        return Result(False, "That account no longer exists.")
    n = store.revoke_all_sessions(identity_id)
    events.record(events.SESSIONS_REVOKED, identity_id=identity_id, count=n, method="admin", actor=actor)
    _revoke_product_sessions(identity_id)
    return Result(True, data={"notice": "Signed out everywhere."})


def admin_set_status(identity_id: str, status: str, *, actor: str) -> Result:
    """suspended: no Flockara sign in and every session ends (Flockara, Tailorbird
    sessions minted by Flockara, Job Portal). The product accounts themselves and
    their legacy logins are untouched; pause those on /admin/access or in the product."""
    identity = store.get_identity(identity_id)
    if identity is None or status not in ("active", "suspended"):
        return Result(False, "That account no longer exists.")
    if identity["status"] == status:
        return Result(True)
    store.set_status(identity_id, status)           # bumps auth_version
    if status == "suspended":
        store.revoke_all_sessions(identity_id)
        _revoke_product_sessions(identity_id)
    events.record(events.IDENTITY_SUSPENDED if status == "suspended" else events.IDENTITY_REINSTATED,
                  identity_id=identity_id, actor=actor, from_status=identity["status"], to_status=status)
    return Result(True, data={"notice": "Account paused." if status == "suspended" else "Account restored."})


def admin_rename(identity_id: str, display_name: str, *, actor: str) -> Result:
    name = " ".join((display_name or "").split())[:80]
    if not name:
        return Result(False, "Enter a name.")
    conn = get_connection()
    try:
        n = conn.execute("UPDATE flockara_identity SET display_name = ?, updated_at = ? WHERE id = ?",
                         (name, sec.iso(), identity_id)).rowcount
        conn.commit()
    finally:
        conn.close()
    if not n:
        return Result(False, "That account no longer exists.")
    events.record(events.IDENTITY_UPDATED, identity_id=identity_id, actor=actor, reason="display_name")
    return Result(True, data={"notice": "Name saved."})


def admin_delete(identity_id: str, typed_email: str, *, actor: str) -> Result:
    """Deletes the Flockara account the same way its owner would, without their
    password: typing the account's email is the confirmation. A product account
    Flockara created for it goes too; an older product account that was only
    linked stays, with its own login."""
    identity = store.get_identity(identity_id)
    if identity is None:
        return Result(False, "That account no longer exists.")
    if (typed_email or "").strip().lower() != identity["primary_email"].lower():
        return Result(False, "Type the account's email address exactly to delete it.")
    _delete(identity, actor=actor, method="admin")
    return Result(True, data={"notice": "Account deleted."})


def set_primary_email(identity: dict, email: str) -> Result:
    if store.set_primary_email(identity["id"], email):
        for product in store.PRODUCTS:
            link = store.get_link(identity["id"], product)
            if product == "tailorbird" and link and link["linked_by_method"] == "provisioned":
                conn = get_connection()
                try:
                    conn.execute("UPDATE accounts SET email = ? WHERE slug = ? AND flockara_managed = 1",
                                 (email.lower(), link["legacy_user_id"]))
                    conn.commit()
                finally:
                    conn.close()
        return Result(True)
    return Result(False, "Only a confirmed address can be your primary contact.")
