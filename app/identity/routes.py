"""Flockara sign in, product access, account linking and the OAuth endpoints.

Mounted at the site root (not under /tailorbird) because this is Flockara's own
identity, above any one product. Everything is gated by the `unified_identity`
flag and answers 404 when it is off, so turning the flag off makes this whole
surface disappear while both legacy logins carry on unchanged.

Forms here are plain (hx-boost off): sign in and linking are full page
navigations with redirects, and they must never be swapped into another page.
"""

from __future__ import annotations

import secrets
from pathlib import Path
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from app import accounts, auth, flags, settings
from app.identity import events, oauth, service, sso, store
from app.identity import security as sec

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).resolve().parent.parent / "templates"))

SESSION_COOKIE = "fk_id"
LINK_COOKIE = "fk_link"
STATUS_TEXT = {
    "not_requested": "Not set up", "pending": "Waiting for approval", "active": "Active",
    "denied": "Not approved", "suspended": "Paused",
}
templates.env.globals["status_text"] = STATUS_TEXT
templates.env.globals["jobportal_origin"] = settings.JOBPORTAL_ORIGIN


# --- plumbing --------------------------------------------------------------------

def _current(request: Request):
    """(identity, session, token) or (None, None, token)."""
    token = request.cookies.get(SESSION_COOKIE, "")
    found = store.read_session(token) if token else None
    if not found:
        return None, None, token
    return found[0], found[1], token


def _flag_on(request: Request, identity: dict | None = None) -> bool:
    return flags.for_identity("unified_identity", identity, preview=flags.request_has_preview(request))


def _require_flag(request: Request, identity: dict | None = None) -> None:
    if not _flag_on(request, identity):
        raise HTTPException(status_code=404)


def _require_flag_or_token(request: Request, token: str, purpose: str) -> None:
    """The pages an emailed link opens. During a staged rollout the sign in pages are hidden
    from browsers without the preview cookie, but a person holding a live, unused link was
    invited by an administrator or by their own sign up, so the link must open anywhere."""
    if _flag_on(request):
        return
    if flags.mode("unified_identity") != "off" and store.token_is_live(token, purpose):
        return
    raise HTTPException(status_code=404)


def _welcome(response: Response, request: Request) -> Response:
    """After a link is used, let this browser see the sign in page too (staged rollout only)."""
    if flags.mode("unified_identity") not in ("off", "on") and flags.preview_key():
        response.set_cookie(flags.PREVIEW_COOKIE, flags.preview_cookie_value(), httponly=True, samesite="lax",
                            secure=settings.COOKIE_SECURE, path="/", max_age=7 * 86400)
    return response


def _landing(request: Request, identity: dict | None) -> str:
    """Where a person goes after signing in: the workspace home when it is on for them,
    otherwise product access."""
    on = flags.for_identity("workspace_navigation", identity, preview=flags.request_has_preview(request))
    return "/workspace" if on else "/access"


def _set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(SESSION_COOKIE, token, max_age=store.SESSION_ABSOLUTE, httponly=True, samesite="lax",
                        secure=settings.COOKIE_SECURE, path="/")


def _render(request: Request, name: str, ctx: dict | None = None, status: int = 200, identity: dict | None = None):
    cookie, fresh = sec.csrf_cookie_value(request)
    context = {"request": request, "csrf": sec.csrf_field(cookie), "identity": identity, **(ctx or {})}
    response = templates.TemplateResponse(request, name, context, status_code=status)
    if fresh:
        sec.set_csrf_cookie(response, cookie)
    response.headers["Cache-Control"] = "no-store"
    return response


def _csrf_or_403(request: Request, submitted: str) -> None:
    if not sec.csrf_ok(request, submitted):
        raise HTTPException(status_code=403, detail="csrf")


def _need_session(request: Request):
    """Returns (identity, session, token) or a redirect response to sign in."""
    identity, session, token = _current(request)
    if identity is None:
        _require_flag(request)
        nxt = request.url.path + (("?" + request.url.query) if request.url.query else "")
        return RedirectResponse(f"/signin?next={quote(nxt, safe='')}", status_code=303)
    _require_flag(request, identity)
    return identity, session, token


def _rotate(response: Response, identity: dict, session: dict, old_token: str) -> str:
    """New session id after any privilege change; the old one stops working."""
    fresh = store.get_identity(identity["id"])
    token = store.create_session(fresh, auth_time=session["auth_time"])
    store.revoke_session(old_token)
    _set_session_cookie(response, token)
    return token


def _access_context(identity: dict) -> dict:
    iid = identity["id"]
    cards = []
    for product in store.PRODUCTS:
        acc = store.get_access(iid, product)
        link = store.get_link(iid, product)
        cards.append({
            "product": product, "name": service.PRODUCT_NAMES[product], "status": acc["status"],
            "link": link, "provisioned": bool(link and link["linked_by_method"] == "provisioned"),
        })
    return {"cards": cards, "emails": store.emails(iid)}


# --- preview (staged rollout on production) ------------------------------------------

@router.get("/flockara/preview", include_in_schema=False)
async def preview(request: Request, key: str = ""):
    expected = flags.preview_key()
    if not expected or not sec.eq(key, expected):
        raise HTTPException(status_code=404)
    response = RedirectResponse("/signin", status_code=303)
    response.set_cookie(flags.PREVIEW_COOKIE, flags.preview_cookie_value(), httponly=True, samesite="lax",
                        secure=settings.COOKIE_SECURE, path="/", max_age=7 * 86400)
    return response


# --- sign in, sign up, sign out ---------------------------------------------------------

@router.get("/signin", name="signin_page")
async def signin_page(request: Request, next: str = "", notice: str = ""):
    identity, _s, _t = _current(request)
    _require_flag(request, identity)
    if identity is not None:
        return RedirectResponse(sec.safe_next(next, _landing(request, identity)), status_code=303)
    return _render(request, "identity/signin.html", {"next": sec.safe_next(next, ""), "notice": notice})


@router.post("/signin")
async def signin_submit(request: Request, email: str = Form(""), password: str = Form(""),
                        next: str = Form(""), csrf: str = Form("")):
    _require_flag(request)
    _csrf_or_403(request, csrf)
    _i, _s, old_token = _current(request)
    result = service.sign_in(email, password, sec.client_ip(request))
    if not result.ok:
        return _render(request, "identity/signin.html", {
            "error": result.error, "form_email": email[:254], "next": sec.safe_next(next, ""),
            "unverified": result.field == "unverified"})
    store.revoke_session(old_token)  # a session id planted before sign in never survives it
    response = RedirectResponse(sec.safe_next(next, _landing(request, result.data["identity"])), status_code=303)
    _set_session_cookie(response, result.data["token"])
    return response


@router.post("/signout")
async def signout(request: Request, csrf: str = Form("")):
    identity, _s, token = _current(request)
    _require_flag(request, identity)
    _csrf_or_403(request, csrf)
    if identity:
        store.revoke_session(token)
        events.record(events.LOGOUT, identity_id=identity["id"])
    response = RedirectResponse("/signin?notice=" + quote("You are signed out."), status_code=303)
    response.delete_cookie(SESSION_COOKIE, path="/")
    return response


@router.get("/signup", name="signup_page")
async def signup_page(request: Request, product: str = ""):
    _require_flag(request)
    chosen = {"tailorbird": ["tailorbird"], "jobportal": ["jobportal"]}.get(product, ["tailorbird", "jobportal"])
    return _render(request, "identity/signup.html", {"chosen": chosen})


@router.post("/signup")
async def signup_submit(request: Request, email: str = Form(""), password: str = Form(""),
                        name: str = Form(""), product: list[str] = Form(default=[]), csrf: str = Form("")):
    _require_flag(request)
    _csrf_or_403(request, csrf)
    result = service.signup(email, password, name, product, sec.client_ip(request))
    if not result.ok:
        return _render(request, "identity/signup.html", {
            "error": result.error, "field": result.field, "form_email": email[:254], "form_name": name[:80],
            "chosen": product})
    return _render(request, "identity/notice.html", {
        "title": "Check your email", "tone": "ok",
        "message": "If that address can be used, a confirmation link is on its way. It works once and expires in "
                   "24 hours. After you confirm, you can sign in."})


@router.get("/verify", name="verify_page")
async def verify_page(request: Request, token: str = ""):
    _require_flag_or_token(request, token, "verify_email")
    # A button, not an automatic action: mail scanners open links, and must not use them up.
    return _render(request, "identity/verify.html", {"token": token})


@router.post("/verify")
async def verify_submit(request: Request, token: str = Form(""), csrf: str = Form("")):
    _require_flag_or_token(request, token, "verify_email")
    _csrf_or_403(request, csrf)
    result = service.verify_email(token)
    if not result.ok:
        return _render(request, "identity/notice.html", {"title": "Link not valid", "tone": "error",
                                                         "message": result.error})
    return _welcome(RedirectResponse("/signin?notice=" + quote("Email confirmed. You can sign in now."), status_code=303), request)


@router.get("/forgot", name="forgot_page")
async def forgot_page(request: Request):
    _require_flag(request)
    return _render(request, "identity/forgot.html")


@router.post("/forgot")
async def forgot_submit(request: Request, email: str = Form(""), csrf: str = Form("")):
    _require_flag(request)
    _csrf_or_403(request, csrf)
    service.request_reset(email, sec.client_ip(request))
    return _render(request, "identity/notice.html", {
        "title": "Check your email", "tone": "ok",
        "message": "If that address has a Flockara account, a reset link is on its way. It works once and expires "
                   "in one hour."})


@router.get("/reset", name="reset_page")
async def reset_page(request: Request, token: str = ""):
    _require_flag_or_token(request, token, "reset_password")
    return _render(request, "identity/reset.html", {"token": token})


@router.post("/reset")
async def reset_submit(request: Request, token: str = Form(""), password: str = Form(""),
                       confirm: str = Form(""), csrf: str = Form("")):
    _require_flag_or_token(request, token, "reset_password")
    _csrf_or_403(request, csrf)
    if password != confirm:
        return _render(request, "identity/reset.html", {"token": token, "error": "The two passwords do not match.",
                                                        "field": "password"})
    result = service.complete_reset(token, password)
    if not result.ok:
        if result.field == "password":
            return _render(request, "identity/reset.html", {"token": token, "error": result.error, "field": "password"})
        return _render(request, "identity/notice.html", {"title": "Link not valid", "tone": "error",
                                                         "message": result.error})
    return _welcome(RedirectResponse("/signin?notice=" + quote("Password changed. Sign in with the new one."), status_code=303), request)


# --- product access ---------------------------------------------------------------------

@router.get("/access", name="access_page")
async def access_page(request: Request, linked: str = "", unlinked: str = "", notice: str = ""):
    got = _need_session(request)
    if isinstance(got, Response):
        return got
    identity, _s, _t = got
    return _render(request, "identity/access.html", {
        **_access_context(identity), "linked": linked, "unlinked": unlinked, "notice": notice,
        "sso_admin_blocked": False}, identity=identity)


def _access_error(request: Request, identity: dict, message: str, focus: str | None = None):
    return _render(request, "identity/access.html", {**_access_context(identity), "error": message, "focus": focus},
                   identity=identity)


@router.post("/access/request")
async def access_request(request: Request, product: str = Form(""), csrf: str = Form("")):
    got = _need_session(request)
    if isinstance(got, Response):
        return got
    identity, _s, _t = got
    _csrf_or_403(request, csrf)
    result = service.request_access(identity, product)
    if not result.ok:
        return _access_error(request, identity, result.error)
    return RedirectResponse("/access?notice=" + quote("Request received."), status_code=303)


@router.post("/access/link/tailorbird")
async def link_tailorbird(request: Request, identifier: str = Form(""), tb_password: str = Form(""),
                          identity_password: str = Form(""), csrf: str = Form("")):
    got = _need_session(request)
    if isinstance(got, Response):
        return got
    identity, session, token = got
    _csrf_or_403(request, csrf)
    result = service.link_tailorbird(identity, identifier, tb_password, identity_password)
    if not result.ok:
        return _access_error(request, identity, result.error, "tailorbird")
    response = RedirectResponse("/access?linked=tailorbird", status_code=303)
    _rotate(response, identity, session, token)
    return response


@router.post("/access/link/jobportal")
async def link_jobportal_start(request: Request, csrf: str = Form("")):
    got = _need_session(request)
    if isinstance(got, Response):
        return got
    identity, _s, _t = got
    _csrf_or_403(request, csrf)
    result = service.start_link_jobportal(identity)
    if not result.ok:
        return _access_error(request, identity, result.error, "jobportal")
    response = RedirectResponse(result.data["url"], status_code=303)
    response.set_cookie(LINK_COOKIE, result.data["flow"], max_age=600, httponly=True, samesite="lax",
                        secure=settings.COOKIE_SECURE, path="/link")
    return response


@router.get("/link/jobportal/callback", include_in_schema=False)
async def link_jobportal_callback(request: Request, code: str = "", state: str = "", error: str = ""):
    got = _need_session(request)
    if isinstance(got, Response):
        return got
    identity, session, token = got
    flow = request.cookies.get(LINK_COOKIE, "")
    if error or not code:
        store.consume_link_flow(flow, state, identity["id"])
        events.record(events.LINK_FAILED, identity_id=identity["id"], product="jobportal", outcome="failed",
                      reason="cancelled")
        response = _access_error(request, identity, "The Job Portal connection was cancelled.", "jobportal")
        response.delete_cookie(LINK_COOKIE, path="/link")
        return response
    result = service.finish_link_jobportal(identity, flow, state, code)
    if not result.ok:
        response = _access_error(request, identity, result.error, "jobportal")
    else:
        response = RedirectResponse("/access?linked=jobportal", status_code=303)
        _rotate(response, identity, session, token)
    response.delete_cookie(LINK_COOKIE, path="/link")
    return response


@router.post("/access/unlink")
async def access_unlink(request: Request, product: str = Form(""), identity_password: str = Form(""),
                        csrf: str = Form("")):
    got = _need_session(request)
    if isinstance(got, Response):
        return got
    identity, session, token = got
    _csrf_or_403(request, csrf)
    result = service.unlink(identity, product, identity_password)
    if not result.ok:
        return _access_error(request, identity, result.error, product)
    response = RedirectResponse(f"/access?unlinked={quote(product)}", status_code=303)
    _rotate(response, identity, session, token)
    return response


@router.post("/access/primary-email")
async def access_primary_email(request: Request, email: str = Form(""), csrf: str = Form("")):
    got = _need_session(request)
    if isinstance(got, Response):
        return got
    identity, _s, _t = got
    _csrf_or_403(request, csrf)
    result = service.set_primary_email(identity, email)
    if not result.ok:
        return _access_error(request, identity, result.error, "email")
    return RedirectResponse("/access?notice=" + quote("Primary email updated."), status_code=303)


@router.post("/access/password")
async def access_password(request: Request, current: str = Form(""), password: str = Form(""),
                          confirm: str = Form(""), csrf: str = Form("")):
    got = _need_session(request)
    if isinstance(got, Response):
        return got
    identity, _s, _t = got
    _csrf_or_403(request, csrf)
    if password != confirm:
        return _access_error(request, identity, "The two new passwords do not match.", "password")
    result = service.change_password(identity, current, password, None)
    if not result.ok:
        return _access_error(request, identity, result.error, "password")
    response = RedirectResponse("/access?notice=" + quote("Password changed. Other devices were signed out."),
                                status_code=303)
    _set_session_cookie(response, result.data["token"])
    return response


@router.post("/access/signout-all")
async def access_signout_all(request: Request, csrf: str = Form("")):
    got = _need_session(request)
    if isinstance(got, Response):
        return got
    identity, _s, _t = got
    _csrf_or_403(request, csrf)
    service.sign_out_everywhere(identity)
    response = RedirectResponse("/signin?notice=" + quote("Signed out everywhere."), status_code=303)
    response.delete_cookie(SESSION_COOKIE, path="/")
    return response


@router.post("/access/delete")
async def access_delete(request: Request, password: str = Form(""), confirm_text: str = Form(""),
                        csrf: str = Form("")):
    got = _need_session(request)
    if isinstance(got, Response):
        return got
    identity, _s, token = got
    _csrf_or_403(request, csrf)
    if confirm_text.strip().lower() != "delete":
        return _access_error(request, identity, "Type delete to confirm.", "delete")
    result = service.delete_identity(identity, password)
    if not result.ok:
        return _access_error(request, identity, result.error, "delete")
    response = RedirectResponse("/signin?notice=" + quote("Your Flockara account was deleted."), status_code=303)
    response.delete_cookie(SESSION_COOKIE, path="/")
    return response


@router.get("/connect", name="connect_page")
async def connect_page(request: Request, source: str = ""):
    """Where the optional 'Create or connect a Flockara account' prompt lands."""
    identity, _s, _t = _current(request)
    _require_flag(request, identity)
    if identity is not None:
        return RedirectResponse("/access", status_code=303)
    return _render(request, "identity/connect.html", {"source": source if source in store.PRODUCTS else ""})


# --- single sign on into Tailorbird ----------------------------------------------------------

@router.get("/sso/tailorbird", name="sso_tailorbird")
async def sso_tailorbird(request: Request):
    got = _need_session(request)
    if isinstance(got, Response):
        return got
    identity, _s, _t = got
    payload, reason = sso.tailorbird_payload(identity)
    if payload is None:
        message = {
            "not_active": "Tailorbird access is not active on this account yet.",
            "not_linked": "No Tailorbird account is connected yet.",
            "missing_account": "The connected Tailorbird account no longer exists. Disconnect it and try again.",
            "admin_blocked": "Administrator accounts sign in to Tailorbird with their own password.",
        }[reason]
        return _access_error(request, identity, message, "tailorbird")
    auth.set_session(request, payload)
    sso.issued(identity)
    return RedirectResponse(request.url_for("account_dashboard") if _has_route(request, "account_dashboard")
                            else "/tailorbird/account", status_code=303)


def _has_route(request: Request, name: str) -> bool:
    try:
        request.url_for(name)
        return True
    except Exception:  # noqa: BLE001
        return False


# --- OAuth authorization server (Job Portal is the client) -------------------------------------

def _oauth_error_page(request: Request, message: str):
    return _render(request, "identity/notice.html", {"title": "Sign in could not continue", "tone": "error",
                                                     "message": message}, status=400)


@router.get("/oauth/authorize", include_in_schema=False)
async def oauth_authorize(request: Request, response_type: str = "", client_id: str = "", redirect_uri: str = "",
                          scope: str = "", state: str = "", nonce: str = "", code_challenge: str = "",
                          code_challenge_method: str = ""):
    identity, _s, _t = _current(request)
    _require_flag(request, identity)
    client = oauth.clients().get(client_id)
    # Until the redirect URI is proven registered it is never redirected to.
    if client is None or redirect_uri not in client["redirect_uris"]:
        return _oauth_error_page(request, "This sign in request is not valid. Return to the app and try again.")

    def back(err: str):
        return RedirectResponse(f"{redirect_uri}?{urlencode({'error': err, 'state': state})}", status_code=303)

    if response_type != "code" or code_challenge_method != "S256" or not oauth.valid_challenge(code_challenge) \
            or not state or len(state) > 200 or not nonce or len(nonce) > 200:
        return back("invalid_request")
    if identity is None:
        nxt = request.url.path + "?" + request.url.query
        return RedirectResponse(f"/signin?next={quote(nxt, safe='')}", status_code=303)
    acc = store.get_access(identity["id"], client["product"])
    if acc["status"] != "active" or store.get_link(identity["id"], client["product"]) is None:
        return _render(request, "identity/access_needed.html", {
            "product": service.PRODUCT_NAMES[client["product"]], "status": acc["status"]}, identity=identity)
    _s_ = store.read_session(request.cookies.get(SESSION_COOKIE, ""))
    code = store.create_code(client_id=client_id, identity_id=identity["id"], redirect_uri=redirect_uri,
                             challenge=code_challenge, nonce=nonce, product=client["product"],
                             auth_time=_s_[1]["auth_time"] if _s_ else sec.iso())
    events.record(events.OAUTH_CODE_ISSUED, identity_id=identity["id"], product=client["product"], client=client_id)
    return RedirectResponse(f"{redirect_uri}?{urlencode({'code': code, 'state': state})}", status_code=303)


def _json(data: dict, status: int = 200) -> JSONResponse:
    return JSONResponse(data, status_code=status, headers={"Cache-Control": "no-store", "Pragma": "no-cache"})


@router.post("/oauth/token", include_in_schema=False)
async def oauth_token(request: Request, grant_type: str = Form(""), code: str = Form(""), redirect_uri: str = Form(""),
                      client_id: str = Form(""), client_secret: str = Form(""), code_verifier: str = Form("")):
    if flags.mode("unified_identity") == "off":
        raise HTTPException(status_code=404)
    ip = sec.client_ip(request)
    if not sec.rate_ok("oauth_token:ip", ip, 60, 60):
        return _json({"error": "temporarily_unavailable"}, 429)
    sec.rate_record("oauth_token:ip", ip)
    client = oauth.clients().get(client_id)
    if client is None or not sec.eq(client["secret"], client_secret):
        events.record(events.OAUTH_TOKEN_REJECTED, outcome="failed", reason="client", client=client_id)
        return _json({"error": "invalid_client"}, 401)
    if grant_type != "authorization_code" or not oauth.valid_verifier(code_verifier):
        return _json({"error": "invalid_request"}, 400)
    status, row = store.redeem_code(code)
    if status == "reused" and row:
        # A code seen twice means it leaked. Kill whatever it produced.
        events.record(events.OAUTH_CODE_REUSED, identity_id=row["identity_id"], outcome="blocked", client=client_id)
        service._revoke_product_sessions(row["identity_id"])
    if status != "ok" or row is None:
        events.record(events.OAUTH_TOKEN_REJECTED, outcome="failed", reason="code", client=client_id)
        return _json({"error": "invalid_grant"}, 400)
    if row["client_id"] != client_id or row["redirect_uri"] != redirect_uri \
            or not sec.eq(oauth.pkce_challenge(code_verifier), row["code_challenge"]):
        events.record(events.OAUTH_TOKEN_REJECTED, identity_id=row["identity_id"], outcome="failed", reason="binding",
                      client=client_id)
        return _json({"error": "invalid_grant"}, 400)
    identity = store.get_identity(row["identity_id"])
    product = row["product"]
    if identity is None or identity["status"] != "active" or store.get_access(identity["id"], product)["status"] != "active":
        return _json({"error": "access_denied"}, 403)
    link = store.get_link(identity["id"], product)
    if link is None:
        return _json({"error": "access_denied"}, 403)
    store.touch_link_verified(identity["id"], product)
    return _json({
        "sub": identity["id"], "nonce": row["nonce"], "auth_time": row["auth_time"], "product": product,
        "email": identity["primary_email"], "email_verified": bool(identity["email_verified_at"]),
        "name": identity["display_name"], "legacy_user_id": link["legacy_user_id"],
        "link_method": link["linked_by_method"], "auth_version": identity["auth_version"],
        # Which feature flags are on for this identity, decided here by the
        # immutable identity id (flags.for_identity), so the product never has to
        # map an email to an authorization. Job Portal keeps the list only inside
        # its own signed session, which lasts an hour (2026-09-26).
        "flags": [name for name in flags.FLAGS if flags.for_identity(name, identity)],
    })


# --- administrator: product access queue ------------------------------------------------------------

def _admin(request: Request):
    session = auth.get_session(request)
    if not session or not session.get("is_admin"):
        raise HTTPException(status_code=404)
    return session


@router.get("/admin/access", name="admin_access_page")
async def admin_access_page(request: Request):
    session = _admin(request)
    _require_flag(request)
    return _render(request, "identity/admin_access.html", {
        "pending": store.pending_access(), "everyone": store.all_access(), "admin": session})


@router.post("/admin/access/{action}")
async def admin_access_action(request: Request, action: str, identity_id: str = Form(""), product: str = Form(""),
                              csrf: str = Form("")):
    session = _admin(request)
    _require_flag(request)
    _csrf_or_403(request, csrf)
    actor = session["slug"]
    # Every product this person is waiting for, with one email (2026-11-04).
    if action in ("approve-all", "deny-all"):
        (service.approve_all if action == "approve-all" else service.deny_all)(identity_id, actor=actor)
        return RedirectResponse("/admin/access", status_code=303)
    if product not in store.PRODUCTS:
        raise HTTPException(status_code=400)
    fn = {"approve": service.approve_access, "deny": service.deny_access, "suspend": service.suspend_access,
          "reinstate": service.reinstate_access}.get(action)
    if fn is None:
        raise HTTPException(status_code=404)
    fn(identity_id, product, actor=actor)
    return RedirectResponse("/admin/access", status_code=303)


# --- administrator: Flockara accounts ----------------------------------------------------------------

def _own_identity_id(session: dict) -> str | None:
    """The identity linked to the administrator's own Tailorbird account, which
    this page will not pause or delete (that would lock them out)."""
    return store.link_owner("tailorbird", session["slug"])


@router.get("/admin/flockara-accounts", name="admin_identities_page")
async def admin_identities_page(request: Request, q: str = "", notice: str = "", error: str = ""):
    session = _admin(request)
    _require_flag(request)
    q = q.strip()[:80]
    signed_in, _s, _t = _current(request)       # the header shows Account, not Sign in, when they have a Flockara session
    return _render(request, "identity/admin_identities.html", {
        "people": store.admin_overview(q), "q": q, "notice": notice[:200], "error": error[:200],
        "own_id": _own_identity_id(session), "pending_count": len(store.pending_access()), "admin": session},
        identity=signed_in)


@router.post("/admin/flockara-accounts/{identity_id}/{action}")
async def admin_identity_action(request: Request, identity_id: str, action: str, csrf: str = Form(""),
                                display_name: str = Form(""), confirm_email: str = Form(""), q: str = Form("")):
    session = _admin(request)
    _require_flag(request)
    _csrf_or_403(request, csrf)
    actor = session["slug"]
    if action in ("suspend", "delete") and identity_id == _own_identity_id(session):
        result = service.Result(False, "This is your own Flockara account. Use your account page for that.")
    elif action == "send-link":
        result = service.admin_send_password_link(identity_id, actor=actor)
    elif action == "sign-out":
        result = service.admin_sign_out(identity_id, actor=actor)
    elif action in ("suspend", "reinstate"):
        result = service.admin_set_status(identity_id, "suspended" if action == "suspend" else "active", actor=actor)
    elif action == "rename":
        result = service.admin_rename(identity_id, display_name, actor=actor)
    elif action == "delete":
        result = service.admin_delete(identity_id, confirm_email, actor=actor)
    else:
        raise HTTPException(status_code=404)
    key, text = ("notice", (result.data or {}).get("notice", "Done.")) if result.ok else ("error", result.error or "That did not work.")
    target = f"/admin/flockara-accounts?{key}={quote(text)}"
    if q.strip():
        target += "&q=" + quote(q.strip()[:80])
    if result.ok and action != "delete":
        target += f"#fa-{identity_id}"
    return RedirectResponse(target, status_code=303)


# --- pieces other pages use ---------------------------------------------------------------------

def fk_sso(request: Request) -> bool:
    """Show 'Continue with Flockara' on a product sign in? Needs the shared secret
    (otherwise nothing could complete) and the flag on for this browser."""
    return bool(settings.FLOCKARA_SHARED_SECRET) and _flag_on(request)


def fk_prompt(request: Request) -> bool:
    """Show the optional 'Create or connect a Flockara account' banner on the
    Tailorbird dashboard? Only for a legacy sign in, never one minted by Flockara,
    and not after it was dismissed."""
    session = auth.get_session(request)
    if not session or session.get("via") or request.cookies.get("fk_banner_off"):
        return False
    return fk_sso(request)


@router.get("/flockara/banner/dismiss", include_in_schema=False)
async def banner_dismiss(request: Request):
    response = RedirectResponse("/tailorbird/account", status_code=303)
    response.set_cookie("fk_banner_off", "1", max_age=30 * 86400, httponly=True, samesite="lax",
                        secure=settings.COOKIE_SECURE, path="/")
    return response
