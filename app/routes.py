"""HTTP routes for the intake form - the FastAPI/HTMX equivalent of
public_intake.py. See app/panel.py, app/api_keys.py, app/accounts.py,
app/resumes.py, app/runs.py, app/auth.py for the pieces this wires together.
"""

from __future__ import annotations

import hmac
import json
import re
import secrets
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Form, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

import claude_service
import config
import email_service
import resume_store  # slugify() only - pure function, no file I/O used here

from app import (
    account_keys, account_requests, accounts, api_keys, audit, auth, faq_bot, idempotency,
    legacy_runs, mailer, outbox, panel, queue, resumes, runs, session_store, settings, view_helpers,
)

router = APIRouter()

# Cache-busts /static/style.css (and any other static asset that ever needs
# it) on a real full page load - hx-boost only ever swaps <body>, never
# re-fetching the <head> stylesheet link for the life of an open tab (see
# base.html), so a CSS change made while a tab is already open never reaches
# it via in-app navigation alone, only a genuine reload/new tab. Appending
# this to the link's URL means at least a FRESH load always gets the latest
# file rather than whatever the browser has cached from before this deploy.
# Computed once here and imported by admin_routes.py/account_routes.py too,
# rather than each stat()-ing the file separately, since base.html (and
# therefore this value) is shared by all three routers.
STATIC_VERSION = str(int(max(
    (Path(__file__).resolve().parent / "static" / name).stat().st_mtime
    for name in ("style.css", "favicon.svg", "favicon-flockara.svg", "favicon.ico")
)))
templates = Jinja2Templates(directory=str(Path(__file__).resolve().parent / "templates"))
templates.env.globals["static_version"] = STATIC_VERSION


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else ""


def _current_job_count(form) -> int:
    """Pasted jobs with real text, plus however many files are currently
    selected in the upload input - used to make the Run Settings panel's
    cost estimate track the batch actually being built instead of always
    quoting a fixed "1 job / 10 jobs" reference (see panel.compute's `jobs`
    param). File CONTENT isn't read here - this only needs a count, and
    intake.html mirrors the file input's real selection into a hidden
    uploaded_files_count field (Alpine's uploadedFiles) precisely so this
    count is available on the panel's plain change-triggered hx-post,
    without needing multipart/form-data just to learn how many files are
    picked."""
    # index()'s initial GET passes a plain {} (no form submitted yet), which
    # has no .getlist() - the two real POST call sites (resume_change,
    # panel_update) always pass a real FormData/MultiDict.
    getlist = getattr(form, "getlist", None)
    pasted = sum(1 for jd in (getlist("job_jd[]") if getlist else []) if (jd or "").strip())
    try:
        uploaded = int(form.get("uploaded_files_count") or 0)
    except (ValueError, TypeError):
        uploaded = 0
    return pasted + uploaded


def _fit_checks_for(session: dict | None) -> bool:
    """Whether a run submitted now may include job fit checks (app/intelligence),
    so the cost estimate can say so. Never breaks the panel."""
    try:
        from app.intelligence import access, config as fit_config
        return bool(session) and fit_config.enrich_on_tailor() and access.enabled_for_account(session.get("slug"))
    except Exception:  # noqa: BLE001
        return False


def _panel_values_from_form(form) -> dict:
    values = panel.defaults()
    if form.get("floor"):
        try:
            values["floor"] = int(form["floor"])
        except ValueError:
            pass
    if form.get("scoring"):
        values["scoring"] = form["scoring"]
    if form.get("page_mode"):
        values["page_mode"] = form["page_mode"]
    if form.get("effort"):
        values["effort"] = form["effort"]
    values["c2c_enabled"] = "c2c_enabled" in form
    if form.get("c2c_pages"):
        try:
            values["c2c_pages"] = int(form["c2c_pages"])
        except ValueError:
            pass
    values["c2c_gate_optional"] = "c2c_gate_optional" in form
    values["smart_effort"] = "smart_effort" in form
    values["skip_poor_fit"] = "skip_poor_fit" in form
    values["allow_duplicates"] = "allow_duplicates" in form
    return values


def _key_box_context(session: dict, identity: str, *, typed_key: str = "",
                      unlocked_last4: str | None = None, unlock_error: str | None = None,
                      save_error: str | None = None, saved: bool = False,
                      forget_error: str | None = None) -> dict:
    key_status = api_keys.status(identity)
    if unlocked_last4 is None and not typed_key:
        if key_status == "locked":
            remembered = session_store.get_identity_key(session.get("session_id"), identity)
            if remembered:
                unlocked_last4 = remembered[-4:]
        elif key_status == "plain":
            remembered = api_keys.load(identity)
            if remembered:
                unlocked_last4 = remembered[-4:]
    return {
        "identity": identity, "key_status": key_status, "typed_key": typed_key,
        "unlocked_last4": unlocked_last4, "unlock_error": unlock_error,
        "save_error": save_error, "saved": saved, "forget_error": forget_error,
        "account_slug": session.get("slug"), "is_admin": session.get("is_admin", False),
        "account_key_state": _account_key_state(session),
    }


def _resume_dependent_context(session: dict, form) -> dict:
    options, _ = view_helpers.resume_options(session)
    allowed = {o["slug"] for o in options}
    resume_slug = form.get("resume") or (options[0]["slug"] if options else None)
    if resume_slug not in allowed:
        resume_slug = options[0]["slug"] if options else None
    resume_json = resumes.load_resume(resume_slug)
    p = panel.compute(resume_json, jobs=_current_job_count(form), fit_checks=_fit_checks_for(session), **_panel_values_from_form(form))
    ctx = {"active_resume_slug": resume_slug,
           "active_resume_name": resume_json.get("contact", {}).get("name", resume_slug),
           "p": p}
    ctx.update(_key_box_context(session, resume_slug, typed_key=(form.get("api_key") or "").strip()))
    return ctx


def _account_own_key(session: dict) -> str:
    """The account-scoped key set on the dashboard's API Key tab
    (app/account_keys.py), which is a DIFFERENT store from the resume-scoped
    api_keys.py the intake page's own key box uses. An account that has
    already set its key on the dashboard should not be asked for one again
    here - the dashboard's own copy already promises "any run you submit from
    the main app bills to this key". Only usable within the same session it
    was unlocked in (or if it was saved without a passphrase)."""
    key = session_store.get_account_key(session.get("session_id"))
    if key:
        return key
    slug = session.get("slug")
    if slug and account_keys.status(slug) == "plain":
        return account_keys.load(slug) or ""
    return ""


def _account_key_state(session: dict) -> str:
    """'ready' (usable now), 'locked' (set, but needs unlocking on the
    dashboard this session), or 'none'."""
    if _account_own_key(session):
        return "ready"
    slug = session.get("slug")
    if slug and account_keys.status(slug) == "locked":
        return "locked"
    return "none"


def _resolve_api_key(session: dict, identity: str, typed_key: str) -> str:
    key_status = api_keys.status(identity)
    remembered = None
    if key_status == "locked":
        remembered = session_store.get_identity_key(session.get("session_id"), identity)
    elif key_status == "plain":
        remembered = api_keys.load(identity)
    return typed_key or remembered or _account_own_key(session) or ""


# --- auth -------------------------------------------------------------

_LOGIN_MESSAGES = {
    "expired": "You were signed out after 5 hours of inactivity - please sign in again.",
    "loggedout": "You've been signed out.",
}


@router.get("/login")
async def login_page(request: Request, reason: str = "", view: str = "", token: str = ""):
    # Already have a valid, non-expired session cookie? Landing on /login (or
    # clicking "Sign in" from the marketing page) shouldn't demand credentials
    # again - go straight to the dashboard instead of showing the form. Skips
    # this for the password-reset link flow (view=reset&token=...), which is
    # tied to whatever account the token names, independent of whoever's
    # currently signed in in this browser - a stray reset email click
    # shouldn't get silently redirected away before it can be used.
    if view != "reset" and auth.get_session(request):
        return RedirectResponse(request.url_for("account_dashboard"))
    initial_view = "signin"
    reset_ctx = {"token": token, "valid": False, "done": False}
    if view == "reset" and token:
        slug = auth.verify_reset_token(token)
        reset_ctx["valid"] = bool(slug)
        initial_view = "reset"
    return templates.TemplateResponse(request, "login.html", {
        "request": request, "error": None,
        "info_message": _LOGIN_MESSAGES.get(reason), "initial_view": initial_view, **reset_ctx,
    })


@router.post("/login")
async def login_submit(request: Request, password: str = Form(...), username: str = Form("")):
    session_payload = auth.authenticate(username, password)
    if not session_payload:
        # 200, not 401: htmx only swaps the response into the target for
        # 2xx/3xx status codes by default, so a 401 here would make the
        # error message get silently generated but never actually shown.
        # username/password are handed back so a typo doesn't mean retyping
        # both fields from scratch.
        return templates.TemplateResponse(request, "partials/auth_signin.html", {
            "request": request, "info_message": None, "error": "Wrong username or password.",
            "username": username, "password": password,
        })

    audit.record("account", f"account gate: {session_payload['label']}", location=_client_ip(request))
    auth.set_session(request, session_payload)
    response = Response(status_code=200)
    # Land on the account dashboard's KPI overview first, not straight into
    # the submission form - app/account_routes.py's account_dashboard().
    response.headers["HX-Redirect"] = str(request.url_for("account_dashboard"))
    return response


@router.get("/logout")
async def logout(request: Request):
    session = auth.get_session(request)
    if session:
        session_store.clear_session(session.get("session_id"))
    auth.clear_session(request)
    return RedirectResponse(
        request.url_for("login_page").include_query_params(reason="loggedout"), status_code=303
    )


@router.post("/forgot-password")
async def forgot_password_submit(request: Request, username: str = Form(...)):
    account = accounts.get_by_identifier(username.strip())
    # Same response whether or not the account/email exists - otherwise this
    # form could be used to probe which usernames/emails are real.
    if account and account.get("email") and mailer.is_configured():
        token = auth.make_reset_token(account["slug"])
        reset_url = request.url_for("login_page").include_query_params(view="reset", token=token)
        try:
            outbox.enqueue_and_send_soon(
                account["email"],
                "Reset your Tailorbird password",
                f"Hi {account['label']},\n\n"
                f"Someone (hopefully you) asked to reset the password for your Tailorbird account.\n\n"
                f"Reset it here (valid for 1 hour): {reset_url}\n\n"
                f"If you didn't request this, you can ignore this email.",
            )
        except Exception:
            pass  # never reveal delivery failure - same as the account-not-found path
    return templates.TemplateResponse(request, "partials/auth_forgot.html", {"request": request, "sent": True})


@router.post("/reset-password")
async def reset_password_submit(request: Request, token: str = Form(...), new_password: str = Form(...)):
    slug = auth.verify_reset_token(token)
    if not slug:
        return templates.TemplateResponse(request, "partials/auth_reset.html", {
            "request": request, "token": token, "valid": False, "done": False,
        })
    if len(new_password) < 8:
        return templates.TemplateResponse(request, "partials/auth_reset.html", {
            "request": request, "token": token, "valid": True, "done": False,
            "error": "Password must be at least 8 characters.",
        })
    accounts.set_password(slug, new_password)
    return templates.TemplateResponse(request, "partials/auth_reset.html", {
        "request": request, "token": token, "valid": True, "done": True,
    })


_USERNAME_RE = re.compile(r"^[A-Za-z0-9._-]{3,32}$")
_MAX_RESUME_UPLOAD_BYTES = 5 * 1024 * 1024


@router.get("/create-account")
async def create_account_page(request: Request):
    return templates.TemplateResponse(request, "create_account.html", {"request": request, "sent": False})


@router.get("/privacy")
async def privacy_page(request: Request):
    """Public, no session required - this is the Privacy Policy URL Google's
    OAuth consent screen links to for the Drive integration (app/legacy/
    drive_service.py), so it has to be reachable without logging in."""
    return templates.TemplateResponse(request, "privacy.html", {"request": request})


@router.get("/terms")
async def terms_page(request: Request):
    """Public, no session required - same reason as privacy_page: Google's
    OAuth consent screen branding also asks for a Terms of Service link."""
    return templates.TemplateResponse(request, "terms.html", {"request": request})


@router.post("/create-account")
async def create_account_submit(request: Request):
    form = await request.form()
    label = (form.get("label") or "").strip()
    username = (form.get("username") or "").strip()
    email = (form.get("email") or "").strip()
    password = form.get("password") or ""
    confirm = form.get("confirm_password") or ""

    def rerender(error: str):
        return templates.TemplateResponse(request, "create_account.html", {
            "request": request, "sent": False, "error": error,
            "label": label, "username": username, "email": email,
        })

    if not label:
        return rerender("Enter your name.")
    if not _USERNAME_RE.match(username):
        return rerender("Username must be 3-32 characters: letters, numbers, dots, hyphens, or underscores.")
    if not _EMAIL_RE.match(email):
        return rerender("Enter a valid email address.")
    if len(password) < 8:
        return rerender("Password must be at least 8 characters.")
    if password != confirm:
        return rerender("Passwords don't match.")
    if account_requests.identifier_taken(username, email):
        return rerender("That username or email is already in use or already has a pending request.")

    resume_filename = resume_content = resume_mimetype = None
    upload = form.get("resume_file")
    filename = getattr(upload, "filename", None)
    if filename:
        content = await upload.read()
        if len(content) > _MAX_RESUME_UPLOAD_BYTES:
            return rerender("That resume file is too large (5MB max).")
        resume_filename = filename
        resume_content = content
        resume_mimetype = getattr(upload, "content_type", None)
    else:
        return rerender("Attach your resume (PDF or text) so it's ready for review.")

    account_requests.create(label, username, email, password, resume_filename, resume_content, resume_mimetype)
    if mailer.is_configured():
        try:
            outbox.enqueue_and_send_soon(
                email,
                "We received your Tailorbird account request",
                f"Hi {label},\n\n"
                f"Your request for a Tailorbird account has been received. An admin will "
                f"review it (including the resume you attached) and get back to you at this "
                f"address once it's been approved or if they need anything else.",
            )
        except Exception:
            pass
        # Notify the admins that there is a request to review. Each admin's
        # alert is its own outbox row (not one row fanned out N ways), so one
        # admin's bad/typo'd email address retries and eventually dies on its
        # own without affecting delivery to the others.
        try:
            review_url = str(request.url_for("admin_requests_list"))
        except Exception:
            review_url = "/tailorbird/admin/requests"
        for admin_email in accounts.admin_emails():
            try:
                outbox.enqueue_and_send_soon(
                    admin_email,
                    "New Tailorbird account request",
                    f"A new Tailorbird account request is waiting for review.\n\n"
                    f"Name:     {label}\n"
                    f"Username: {username}\n"
                    f"Email:    {email}\n"
                    f"Resume:   {resume_filename or '(none attached)'}\n\n"
                    f"Review it: {review_url}",
                )
            except Exception:
                pass  # a failed notice must never block the request being queued
    return templates.TemplateResponse(request, "create_account.html", {"request": request, "sent": True})


# Human phase for a running batch's "Check batch status" message, derived
# from the last label recover_batch.batch_record recorded in run_batches -
# free, since batch_runner already emits this the moment it submits each
# phase, and this is only ever read back, never an extra API call. Moved to
# app/runs.py's run_phase() 2026-09-03 so the dashboard's "N batches
# running" notification can share the exact same wording.


@router.get("/status")
async def status_lookup(request: Request, request_id: str = ""):
    request_id = (request_id or "").strip()
    valid = bool(request_id) and all(c.isalnum() or c in "-_" for c in request_id)
    run = runs.get_run(request_id) if valid else None
    if not run:
        run = legacy_runs.get(request_id) if valid else None
    phase = runs.run_phase(request_id) if run and run.get("status") == "running" else None
    # An htmx fragment with no <head>, so a header keeps it out of search results
    # (Search Console found it as a duplicate page, 2026-10-07).
    return templates.TemplateResponse(request, "partials/status_result.html", {
        "request": request, "request_id": request_id if valid else None,
        "run": run, "phase": phase,
    }, headers={"X-Robots-Tag": "noindex"})


# --- chatbot (public - the floating widget shows on every page, signed in
# or not, so this can't require a session) --------------------------------
# Rule-based, zero-API-cost by design (see app/faq_bot.py's own docstring) -
# no DB write, no session state, since there's nothing here worth persisting:
# no conversation history, no per-account customization, just one question
# in and one answer out. Answers are about the app itself only, never
# account-specific data, so being reachable pre-login is safe by design.

@router.get("/help/ask")
async def help_ask(request: Request, question: str = ""):
    question = question.strip()
    result = faq_bot.answer(question) if question else {"answer": None, "confident": False, "category": None}
    return templates.TemplateResponse(request, "partials/faq_answer.html", {
        "request": request, "question": question, "result": result,
    })


@router.get("/help/topics")
async def help_topics(request: Request, category: str = ""):
    category = category.strip()
    if category:
        return templates.TemplateResponse(request, "partials/faq_questions.html", {
            "request": request, "category": category,
            "entries": faq_bot.entries_for_category(category),
        })
    signed_in = bool(auth.get_session(request))
    return templates.TemplateResponse(request, "partials/faq_topics.html", {
        "request": request, "topics": faq_bot.categories(signed_in),
    })


@router.get("/help/entry/{entry_id}")
async def help_entry(request: Request, entry_id: str):
    return templates.TemplateResponse(request, "partials/faq_entry_answer.html", {
        "request": request, "entry": faq_bot.get_entry(entry_id),
    })


@router.post("/help/contact")
async def help_contact(request: Request, name: str = Form(""), email: str = Form(""), message: str = Form("")):
    name, email, message = name.strip(), email.strip(), message.strip()
    error = None
    # Real bug fixed 2026-08-30 (found by ultrareview): name was only
    # .strip()ed, so interior \r\n survives and reaches mailer.send_soon()'s
    # msg["Subject"] = subject. Python's own email library already refuses
    # a header value containing a raw linefeed/carriage return (verified:
    # it raises ValueError, not a silent injection), so this was never
    # actually exploitable - but that ValueError was falling through to the
    # generic "Couldn't send just now" branch below, exposing a confusing
    # internal exception string instead of a clean validation message.
    # Rejecting it here up front, same as the email/message checks already
    # do for their own bad input.
    if "\r" in name or "\n" in name:
        error = "Please remove any line breaks from your name."
    elif not _EMAIL_RE.match(email):
        error = "That doesn't look like a valid email address."
    elif not message:
        error = "Please include a message."
    if error:
        return templates.TemplateResponse(request, "partials/faq_contact_result.html", {
            "request": request, "error": error,
        })
    subject = f"Tailorbird help request from {name or email}"
    body = f"From: {name or '(no name given)'} <{email}>\n\n{message}"
    try:
        mailer.send_soon("soma.mamilla@flockara.com", subject, body, reply_to=email)
    except Exception:
        return templates.TemplateResponse(request, "partials/faq_contact_result.html", {
            "request": request,
            "error": "We could not send that just now. Please try again, or email soma.mamilla@flockara.com directly.",
        })
    return templates.TemplateResponse(request, "partials/faq_contact_result.html", {
        "request": request, "sent": True,
    })


# --- main page ----------------------------------------------------------

# The intake page's four sidenav tabs, mirroring account_routes.py's
# _VALID_SECTIONS. Anything else in ?section= falls back to the first tab
# rather than reaching the template, for the same reason the dashboard
# validates its own: initial_section is interpolated straight into an
# Alpine x-data attribute.
_VALID_INTAKE_SECTIONS = {"jobs", "settings", "apikey", "status"}


@router.get("/")
async def index(request: Request, section: str = "jobs"):
    session = auth.get_session(request)
    if not session:
        had_cookie = bool(request.cookies.get(settings.SESSION_COOKIE_NAME))
        login_url = request.url_for("login_page")
        return RedirectResponse(login_url.include_query_params(reason="expired") if had_cookie else login_url)

    options, blocking_reason = view_helpers.resume_options(session)
    email_configured = email_service.is_configured()
    can_use_form = email_configured and blocking_reason is None

    ctx = {
        "request": request, "email_configured": email_configured,
        "can_use_form": can_use_form, "blocking_reason": blocking_reason,
        "resume_options": options, "is_admin": session.get("is_admin", False),
        "initial_section": section if section in _VALID_INTAKE_SECTIONS else "jobs",
    }
    if can_use_form:
        ctx.update(_resume_dependent_context(session, {}))
    return templates.TemplateResponse(request, "intake.html", ctx)


_NO_RESUME_HTML = '<p class="alert alert-warning">No resume is available for your account right now.</p>'


@router.post("/resume-change")
async def resume_change(request: Request):
    session = auth.get_session(request)
    if not session:
        return RedirectResponse(request.url_for("login_page"))
    form = await request.form()
    # Real bug fixed 2026-08-30 (found by ultrareview): _resume_dependent_context
    # falls back to resume_slug=None when this account has zero resume
    # options, and resumes.load_resume(None) raises a raw KeyError -> 500
    # instead of a friendly message. index() already guards this the same
    # way (can_use_form is False, so the form controls that hit these two
    # routes are never even rendered) - but a stale tab from before a grant
    # was revoked, or a direct request, could still reach here.
    options, _ = view_helpers.resume_options(session)
    if not options:
        return HTMLResponse(_NO_RESUME_HTML)
    ctx = _resume_dependent_context(session, form)
    return templates.TemplateResponse(request, "partials/resume_change_response.html", {"request": request, **ctx})


@router.post("/panel")
async def panel_update(request: Request):
    session = auth.get_session(request)
    if not session:
        return RedirectResponse(request.url_for("login_page"))
    form = await request.form()
    options, _ = view_helpers.resume_options(session)
    if not options:
        return HTMLResponse(_NO_RESUME_HTML)
    allowed = {o["slug"] for o in options}
    resume_slug = form.get("resume")
    if resume_slug not in allowed:
        resume_slug = options[0]["slug"]
    resume_json = resumes.load_resume(resume_slug)
    p = panel.compute(resume_json, jobs=_current_job_count(form), fit_checks=_fit_checks_for(session), **_panel_values_from_form(form))
    active_resume_name = resume_json.get("contact", {}).get("name", resume_slug)
    return templates.TemplateResponse(request, "partials/panel_response.html",
                                       {"request": request, "p": p, "active_resume_name": active_resume_name})


# --- API key management --------------------------------------------------

def _identity_allowed(session: dict, identity: str) -> bool:
    """True if `identity` (a resume slug) is one this account is actually
    allowed to manage a key for - the same allow-list _resume_dependent_context
    already trusts for the "resume" form field, just never applied here.

    Real bug fixed 2026-08-30 (found by ultrareview): all three /api-key/*
    routes below took `identity` straight from the POST body with no check
    at all - any signed-in account could unlock/overwrite/delete the saved
    key for ANY other resume's identity, including a legacy plaintext key
    (api_keys.load ignores the passphrase entirely for those), reading a
    real Anthropic API key that belongs to someone else's resume/account
    straight out of their own session. Every /api-key/* route now calls this
    first and refuses with a plain error otherwise.
    """
    options, _ = view_helpers.resume_options(session)
    return identity in {o["slug"] for o in options}


def _identity_editable(session: dict, identity: str) -> bool:
    """Stricter than _identity_allowed: true only if this account may EDIT
    identity's resume (its owner, an admin, or an explicit 'edit' grant),
    not merely use it. /api-key/save and /api-key/forget change what the
    key IS for everyone who shares this resume, so they need this instead
    of the plain allow-list - the same Priority 0 fix as
    app/resumes.py.save_resume/delete_resume, applied to the resume-scoped
    API key. /api-key/unlock stays on _identity_allowed: reading the key to
    actually bill a tailoring run is exactly what sharing a resume is for."""
    return resumes.can_edit(identity, session["slug"], is_admin=session.get("is_admin", False))


@router.post("/api-key/unlock")
async def api_key_unlock(request: Request):
    session = auth.get_session(request)
    if not session:
        return RedirectResponse(request.url_for("login_page"))
    form = await request.form()
    identity = form.get("identity", "")
    passphrase = form.get("unlock_passphrase", "")

    if not _identity_allowed(session, identity):
        return templates.TemplateResponse(request, "partials/api_key_box.html", {
            "request": request, **_key_box_context(session, identity, unlock_error="Not allowed."),
        })

    unlocked_last4, unlock_error, resolved_key = None, None, None
    if passphrase:
        resolved_key = api_keys.load(identity, passphrase)
        if resolved_key:
            unlocked_last4 = resolved_key[-4:]
        else:
            unlock_error = "Wrong passphrase."

    ctx = _key_box_context(session, identity, unlocked_last4=unlocked_last4, unlock_error=unlock_error)
    if resolved_key:
        session_store.set_identity_key(session["session_id"], identity, resolved_key)
    return templates.TemplateResponse(request, "partials/api_key_box.html", {"request": request, **ctx})


@router.post("/api-key/save")
async def api_key_save(request: Request):
    session = auth.get_session(request)
    if not session:
        return RedirectResponse(request.url_for("login_page"))
    form = await request.form()
    identity = form.get("identity", "")
    typed_key = (form.get("api_key") or "").strip()
    new_passphrase = form.get("new_passphrase", "")
    current_passphrase = form.get("current_passphrase", "")

    if not _identity_editable(session, identity):
        return templates.TemplateResponse(request, "partials/api_key_box.html", {
            "request": request, **_key_box_context(session, identity, save_error="Not allowed."),
        })

    key_status = api_keys.status(identity)

    save_error, saved = None, False
    if not typed_key:
        save_error = "Paste your API key above first."
    elif not new_passphrase:
        save_error = "A passphrase is required to save a key."
    elif key_status == "locked" and (not current_passphrase or api_keys.load(identity, current_passphrase) is None):
        save_error = "Current passphrase is wrong - can't replace the saved key."
    else:
        api_keys.save(identity, typed_key, new_passphrase)
        saved = True

    ctx = _key_box_context(session, identity, typed_key=typed_key,
                            unlocked_last4=(typed_key[-4:] if saved else None),
                            save_error=save_error, saved=saved)
    return templates.TemplateResponse(request, "partials/api_key_box.html", {"request": request, **ctx})


@router.post("/api-key/forget")
async def api_key_forget(request: Request):
    session = auth.get_session(request)
    if not session:
        return RedirectResponse(request.url_for("login_page"))
    form = await request.form()
    identity = form.get("identity", "")
    passphrase = form.get("forget_passphrase", "")

    if not _identity_editable(session, identity):
        return templates.TemplateResponse(request, "partials/api_key_box.html", {
            "request": request, **_key_box_context(session, identity, forget_error="Not allowed."),
        })

    key_status = api_keys.status(identity)

    forget_error = None
    if key_status == "locked":
        if not passphrase or api_keys.load(identity, passphrase) is None:
            forget_error = "Current passphrase is wrong."
        else:
            api_keys.forget(identity)
    elif key_status == "plain":
        api_keys.forget(identity)

    ctx = _key_box_context(session, identity, forget_error=forget_error)
    return templates.TemplateResponse(request, "partials/api_key_box.html", {"request": request, **ctx})


@router.post("/account-key/unlock")
async def account_key_unlock_inline(request: Request):
    """Unlock the ACCOUNT-scoped key (app/account_keys.py, saved on the
    dashboard) from the tailoring page's own API Key step, so an account
    whose key is locked this session doesn't have to leave for the dashboard
    just to type its passphrase. Re-renders the same #api-key-box partial;
    on success the box flips to the 'using your account key' state."""
    session = auth.get_session(request)
    if not session:
        return RedirectResponse(request.url_for("login_page"))
    form = await request.form()
    identity = form.get("identity", "")
    passphrase = (form.get("account_passphrase") or "").strip()

    resolved = account_keys.load(session["slug"], passphrase) if passphrase else None
    if resolved:
        session_store.set_account_key(session["session_id"], resolved, session["slug"])

    ctx = _key_box_context(session, identity)
    if passphrase and not resolved:
        ctx["account_unlock_error"] = "Wrong passphrase for your account key. This is the passphrase you set when saving the key on your dashboard, not your login password."
    return templates.TemplateResponse(request, "partials/api_key_box.html", {"request": request, **ctx})


# --- submit ---------------------------------------------------------------

# local@domain.tld, tld at least 2 chars (no real 1-char TLD exists). Still
# deliberately loose on the local part - the real proof an address works is
# the delivery, this only rejects obvious junk before spending a run on it.
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]{2,}$")
_MAX_EMAIL_LEN = 254
_CACHE_CHOICES = {"auto": (None, True), "always": (True, True), "fast": (True, False), "never": (False, True)}

# Input floors/ceilings for a submitted run. A one-word "job description" is
# not a job description, and it still costs a real Haiku scoring call - the
# floor stops that before any spend.
_MIN_JD_CHARS = 120
templates.env.globals["min_jd"] = _MIN_JD_CHARS  # intake.html's client-side hint mirrors this
_MAX_JD_CHARS = 60_000
_MAX_JD_FILE_BYTES = 512 * 1024
_MAX_STEM_LEN = 120
_MAX_JOBS_PER_RUN = 100
_STEM_ALNUM_RE = re.compile(r"[A-Za-z0-9]")


def _validate_stem(stem: str, where: str) -> str | None:
    """The optional 'Company or role' label - fine to leave blank, but if
    given it names a PDF and a tracker row, so it has to be real."""
    if "\r" in stem or "\n" in stem:
        return f"Remove the line break from the 'Company or role' label for {where}."
    if "/" in stem or "\\" in stem:
        # Real incident, 2026-09-19 (request Bmm3z8_G3YA): a pasted "Company
        # or role" of "Turing_Senior Software Engineer - AI Evaluation /
        # Coding Agents" reached worker.py's queue_dir / f"{stem}.txt" write
        # unsanitized, so the "/" was read as a path separator into a
        # subdirectory that never existed. That crashed run_batch before any
        # billing happened, but also before runs.update_status ever ran, so
        # the run stuck at status='running' forever with no error shown.
        # Rejecting it here, before anything is queued, is cheaper than
        # sanitizing it downstream at every place the stem becomes a path.
        return f"Remove the '/' from the 'Company or role' label for {where}."
    if len(stem) > _MAX_STEM_LEN:
        return f"The 'Company or role' label for {where} is too long. Keep it under {_MAX_STEM_LEN} characters."
    if len(stem) < 2 or not _STEM_ALNUM_RE.search(stem):
        return (f"The 'Company or role' label for {where} looks invalid. Use something like "
                "'Google Software Engineer', or leave it blank.")
    return None


def _validate_jd(jd: str, where: str) -> str | None:
    n = len(jd)
    if n < _MIN_JD_CHARS:
        return (f"The job description for {where} is too short ({n} character{'' if n == 1 else 's'}). "
                f"Paste the full posting - at least {_MIN_JD_CHARS} characters.")
    if n > _MAX_JD_CHARS:
        return (f"The job description for {where} is very long ({n:,} characters). "
                f"Trim it to the real posting, under {_MAX_JD_CHARS:,} characters.")
    return None


def _error(request: Request, message: str):
    return templates.TemplateResponse(request, "partials/submit_result.html", {"request": request, "error": message})


@router.post("/submit")
async def submit(request: Request):
    session = auth.get_session(request)
    if not session:
        return RedirectResponse(request.url_for("login_page"))
    form = await request.form()

    options, _ = view_helpers.resume_options(session)
    allowed = {o["slug"] for o in options}
    resume_slug = form.get("resume") or ""
    if resume_slug not in allowed:
        return _error(request, "Invalid resume selection.")

    resume_json = resumes.load_resume(resume_slug)

    # Pre-flight the master resume before anything is queued or billed.
    # batch_runner.main() has always done this; the web path never did, so a
    # structurally broken master (most importantly a missing
    # experience[].company, which makes claude_service's anti-fabrication
    # check read EVERY real employer as invented) failed the whole batch only
    # after every Haiku and Sonnet call had been paid for. Two records in this
    # database are in exactly that state today.
    resume_errors, _ = resume_store.check_master_resume(resume_json)
    if resume_errors:
        return _error(
            request,
            "This resume can't be used for a run yet: " + " ".join(resume_errors)
            + " Fix it on the Resumes tab of your dashboard first.",
        )

    identity = resume_slug
    account_slug = session.get("slug")
    is_admin = session.get("is_admin", False)
    typed_key = (form.get("api_key") or "").strip()
    api_key = _resolve_api_key(session, identity, typed_key)

    to_email = (form.get("to_email") or "").strip()
    email_valid = bool(to_email) and len(to_email) <= _MAX_EMAIL_LEN and bool(_EMAIL_RE.match(to_email))

    pasted_companies = form.getlist("job_company[]")
    pasted_jds = form.getlist("job_jd[]")
    pasted_jobs = []
    for i, (c, j) in enumerate(zip(pasted_companies, pasted_jds)):
        company = (c or "").strip()
        jd = (j or "").strip()
        if not company and not jd:
            continue  # an untouched extra row - not an error, just skip it
        where = f"'{company}'" if company else f"job {i + 1}"
        if company:
            stem_error = _validate_stem(company, where)
            if stem_error:
                return _error(request, stem_error)
        jd_error = _validate_jd(jd, where)
        if jd_error:
            return _error(request, jd_error)
        pasted_jobs.append({"stem": company or f"Job {i + 1}", "jd": jd, "source": "paste"})

    uploaded_jobs = []
    for f in form.getlist("job_files"):
        filename = getattr(f, "filename", None)
        if not filename:
            continue
        raw = await f.read()
        if len(raw) > _MAX_JD_FILE_BYTES:
            return _error(request, f"'{filename}' is too large for a job description. Upload the plain-text posting.")
        content = raw.decode("utf-8", errors="replace").strip()
        if not content:
            return _error(request, f"'{filename}' is empty.")
        jd_error = _validate_jd(content, f"'{filename}'")
        if jd_error:
            return _error(request, jd_error)
        uploaded_jobs.append({"stem": Path(filename).stem, "jd": content, "source": "upload"})

    jobs_ready = pasted_jobs + uploaded_jobs
    if len(jobs_ready) > _MAX_JOBS_PER_RUN:
        return _error(request, f"That is {len(jobs_ready)} jobs in one run. Split it into batches of "
                               f"{_MAX_JOBS_PER_RUN} or fewer.")

    can_submit = email_valid and bool(jobs_ready) and (bool(api_key) if not is_admin else True)
    if not can_submit:
        if not email_valid:
            return _error(request, "Enter a valid email address to send the results to (like you@example.com).")
        if not jobs_ready:
            return _error(request, f"Add at least one job description: paste one of at least {_MIN_JD_CHARS} characters, or upload a .txt file.")
        return _error(request, "Your account needs its own API key. Set one on the API Key tab of your dashboard, or paste one in the API Key step here.")

    instant = form.get("processing_mode") == "instant"
    if instant:
        cache_choice_label, cache_split = None, True
    else:
        cache_choice_label = form.get("cache_choice", "auto")
        _, cache_split = _CACHE_CHOICES.get(cache_choice_label, (None, True))

    # jobs=len(jobs_ready) added 2026-08-30 for consistency with panel.compute's
    # other two call sites - investigated a ultrareview finding here and
    # confirmed it's not actually a bug (panel.compute's `jobs` param only
    # affects fields this call site never reads: cost_current/cost_per_job/
    # jobs_n; the real per-submission cost estimate below already correctly
    # uses jobs=len(jobs_ready) directly via cost_model.estimate()). Passing
    # it here anyway removes the apparent inconsistency for any future reader.
    p = panel.compute(resume_json, jobs=len(jobs_ready), fit_checks=_fit_checks_for(session), **_panel_values_from_form(form))

    if is_admin:
        # A signed-in admin billing their own key doesn't also need the legacy
        # shared-form submit password - that password only gates the fallback
        # to the SERVER's key. With no own key, it's still required.
        if api_key:
            authorized, wrong_password = True, False
        else:
            confirm_password = form.get("confirm_password", "")
            authorized = bool(config.PUBLIC_SUBMIT_PASSWORD) and hmac.compare_digest(
                confirm_password, config.PUBLIC_SUBMIT_PASSWORD
            )
            wrong_password = bool(confirm_password) and not authorized
    else:
        authorized, wrong_password = bool(api_key), False

    if wrong_password:
        return _error(request, "Wrong submit password.")
    if not authorized:
        return _error(request, "Paste your own API key above, or enter the submit password to bill the server's key.")

    resume_json = claude_service.with_page_preference(resume_json, p["pages"])
    resume_json = claude_service.with_c2c_preference(
        resume_json, p["c2c_enabled"], p["c2c_pages"], p["c2c_gate_optional"]
    )

    # Server-side double-submit guard (app/idempotency.py). intake.html mints
    # one random token per page load and resends it on every retry of the
    # same click - a double click, a slow-network browser retry, or a bfcache
    # resume all carry the same token, so only the first one queues a run.
    # An empty token (old cached page, direct script call) fails open below.
    idem_token = (form.get("idempotency_token") or "").strip()
    idem_hash = idempotency.payload_hash(
        account_slug=account_slug, resume_slug=resume_slug, to_email=to_email,
        instant=instant, cache_choice=cache_choice_label,
        panel_values=_panel_values_from_form(form),
        jobs=[(j["stem"], j["jd"]) for j in jobs_ready],
    )
    idem_status, idem_request_id = idempotency.claim(idem_token, account_slug, idem_hash)
    if idem_status == "payload_mismatch":
        return _error(
            request,
            "This form was already used for a different submission. Refresh the page and try again.",
        )
    if idem_status == "duplicate":
        if idem_request_id:
            return templates.TemplateResponse(request, "partials/submit_result.html", {
                "request": request, "job_count": len(jobs_ready), "to_email": to_email,
                "instant": instant, "request_id": idem_request_id, "already_submitted": True,
            })
        # The original request claimed the token but hasn't finished creating
        # the run yet - a genuine near-simultaneous race, not a stale retry.
        return _error(
            request,
            "This submission is already being processed. Give it a few seconds, then check your email.",
        )

    # request_id first, so the session directory can carry it. The name used
    # to be resume-slug + a to-the-second timestamp, which two runs of the
    # same resume submitted in the same second would share - they would then
    # write into one queue directory and consume each other's job files. That
    # was unreachable while runs were serialised and is a real collision now
    # that they are not. The request_id is already unique, and having it in
    # the path also makes a session trivial to tie back to its run by eye.
    request_id = secrets.token_urlsafe(8)
    session_dir = (
        config.SESSIONS_DIR / "public"
        / f"{resume_store.slugify(resume_slug)}_{datetime.now():%Y%m%d-%H%M%S}_{request_id}"
    )
    session_dir.mkdir(parents=True, exist_ok=True)
    (session_dir / "resume.json").write_text(json.dumps(resume_json, indent=2))
    runs.create_run(
        request_id=request_id, login_kind=session["kind"], account_slug=account_slug,
        resume_slug=resume_slug, resume_snapshot=resume_json, to_email=to_email,
        processing_mode="instant" if instant else "batch",
        cache_choice=cache_choice_label, cache_split=cache_split,
        fit_floor=p["floor"], rescore=p["rescore"],
        page_mode=None if p["c2c_enabled"] else p["page_mode"],
        c2c_enabled=p["c2c_enabled"], c2c_pages=p["c2c_pages"] if p["c2c_enabled"] else None,
        c2c_gate_optional=p["c2c_gate_optional"], thinking_effort=p["effort"],
        smart_effort=p["smart_effort"], skip_poor_fit=p["skip_poor_fit"],
        allow_duplicates=p["allow_duplicates"],
        api_key_source="own" if api_key else "server", session_dir=str(session_dir),
        jobs=jobs_ready,
    )
    idempotency.attach_request_id(idem_token, request_id)

    enqueue_error = None
    try:
        pool = await queue.get_pool()
        # _job_id=request_id ties the arq job to the run, which makes the
        # worker log readable and lets a job be looked up by request id. It
        # does NOT deduplicate double submits: request_id is minted fresh a
        # few lines above, so a double-clicked form produces two request_ids,
        # two runs rows and two jobs. The real double-submit guard is
        # client-side (intake.html's hx-disabled-elt plus the `submitted`
        # flag) - do not remove that on the strength of this parameter.
        # What this DOES prevent is arq re-running one job (see
        # WorkerSettings' max_tries).
        #
        # The key is wrapped because arq logs every job's arguments through
        # arq.utils.args_to_string, which calls repr() on each one - so a raw
        # string put roughly the first 46 characters of a live Anthropic key
        # into logs/worker.log on every single run. Secret.__repr__ redacts it
        # while the worker still receives the real value.
        await pool.enqueue_job(
            "run_batch", request_id, queue.Secret(api_key) if api_key else None,
            _job_id=request_id,
        )
    except Exception as e:
        runs.update_status(request_id, status="error", error_message=f"Could not enqueue background job: {e}")
        enqueue_error = str(e)

    # No cost is recorded here. app/worker.py records the tailoring cost once
    # the run has actually finished and only if it produced resumes (Option B,
    # 2026-08-31) - actual per-token spend for batch runs, cost_model.estimate
    # at the run's real settings for instant runs. A submitted run that never
    # completes, or one where every job fell below the fit floor, leaves no
    # billing line.

    audit.record(
        session["kind"], session.get("label", "shared form"),
        detail=(f"resume={resume_slug} jobs={len(jobs_ready)} to={to_email} request={request_id}"
                + (" mode=instant" if instant else "") + (" key=own" if api_key else " key=server")),
        location=_client_ip(request),
    )

    if enqueue_error:
        return _error(
            request,
            "Saved the run but couldn't start it in the background (queue "
            f"unreachable - is Redis/arq running?): {enqueue_error}",
        )

    return templates.TemplateResponse(request, "partials/submit_result.html", {
        "request": request, "job_count": len(jobs_ready), "to_email": to_email,
        "instant": instant, "request_id": request_id,
    })
