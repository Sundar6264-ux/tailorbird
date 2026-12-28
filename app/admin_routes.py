"""Admin-only account-request review: approve/reject the requests
app/routes.py's /create-account collects. Gated by the is_admin flag that
replaced the old shared-password tier - see app/auth.py's module docstring.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from fastapi import APIRouter, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

import resume_store  # slugify() only - pure function, no file I/O used here

from app import account_requests, accounts, audit, auth, mailer, outbox, resume_parser, resumes, runs
from app.routes import STATIC_VERSION  # see routes.py's own comment for why this is shared

_EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).resolve().parent / "templates"))
templates.env.globals["static_version"] = STATIC_VERSION

_SKELETON_RESUME = {
    "contact": {"name": "", "email": "", "phone": "", "location": ""},
    "summary": "",
    "skills": {"languages": [], "tools": [], "other": []},
    "experience": [
        {"company": "", "title": "", "location": "", "start_date": "", "end_date": "", "bullets": []},
    ],
    "education": [],
    "certifications": [],
}


def _require_admin(request: Request) -> dict | None:
    """Returns the session if it's an admin, else None - caller redirects."""
    session = auth.get_session(request)
    if session and session.get("is_admin"):
        return session
    return None


def _skeleton_json(req: dict) -> str:
    skeleton = dict(_SKELETON_RESUME)
    skeleton["contact"] = {**skeleton["contact"], "name": req["label"], "email": req["email"]}
    return json.dumps(skeleton, indent=2)


@router.get("/admin/requests")
async def admin_requests_list(request: Request):
    session = _require_admin(request)
    if not session:
        return RedirectResponse(request.url_for("login_page"))
    return templates.TemplateResponse(request, "admin_requests_list.html", {
        "request": request, "pending": account_requests.list_pending(),
    })


@router.get("/admin/requests/{request_id}")
async def admin_request_detail(request: Request, request_id: int):
    session = _require_admin(request)
    if not session:
        return RedirectResponse(request.url_for("login_page"))
    req = account_requests.get(request_id)
    if not req:
        return RedirectResponse(request.url_for("admin_requests_list"))

    return templates.TemplateResponse(request, "admin_request_detail.html", {
        "request": request, "req": req,
        "suggested_slug": resume_store.slugify(req["label"]),
        "skeleton_json": _skeleton_json(req),
    })


@router.post("/admin/requests/{request_id}/auto-fill")
async def admin_request_auto_fill(request: Request, request_id: int, api_key: str = Form("")):
    """Extracts text from the uploaded resume and asks the model to structure it
    into the resume JSON shape - the admin still reviews/edits before
    approving, same as the blank skeleton path. One real API call per click,
    billed to the typed key if given, else the server's key; failures fall
    back to the blank skeleton rather than half-filling something silently."""
    session = _require_admin(request)
    if not session:
        return RedirectResponse(request.url_for("login_page"))
    req = account_requests.get(request_id)
    if not req:
        return RedirectResponse(request.url_for("admin_requests_list"))

    suggested_slug = resume_store.slugify(req["label"])
    if not req.get("resume_content"):
        return templates.TemplateResponse(request, "admin_request_detail.html", {
            "request": request, "req": req, "suggested_slug": suggested_slug,
            "skeleton_json": _skeleton_json(req),
            "error": "No resume file was attached to this request.",
        })

    try:
        text = resume_parser.extract_text(req["resume_content"], req.get("resume_filename"), req.get("resume_mimetype"))
        # No account exists yet at request-review time, so there's nothing to
        # bill this call's cost to - the second return value is ignored here
        # (see app/account_routes.py's auto-fill route for the billed path).
        parsed, _cost = resume_parser.parse_resume(text, api_key=api_key.strip() or None)
        filled_json = json.dumps(parsed, indent=2)
        error = None
    except Exception as e:
        filled_json = _skeleton_json(req)
        error = f"Auto-fill failed ({e}) - falling back to the blank skeleton."

    return templates.TemplateResponse(request, "admin_request_detail.html", {
        "request": request, "req": req, "suggested_slug": suggested_slug,
        "skeleton_json": filled_json, "error": error,
    })


@router.get("/admin/requests/{request_id}/resume")
async def admin_request_resume(request: Request, request_id: int):
    session = _require_admin(request)
    if not session:
        return RedirectResponse(request.url_for("login_page"))
    req = account_requests.get(request_id)
    if not req or not req.get("resume_content"):
        return RedirectResponse(request.url_for("admin_requests_list"))
    return Response(
        content=req["resume_content"],
        media_type=req.get("resume_mimetype") or "application/octet-stream",
        headers={"Content-Disposition": f'inline; filename="{req.get("resume_filename") or "resume"}"'},
    )


@router.post("/admin/requests/{request_id}/approve")
async def admin_request_approve(request: Request, request_id: int,
                                 resume_slug: str = Form(...), resume_json: str = Form(...)):
    session = _require_admin(request)
    if not session:
        return RedirectResponse(request.url_for("login_page"))
    req = account_requests.get(request_id)
    if not req:
        return RedirectResponse(request.url_for("admin_requests_list"))

    try:
        parsed = json.loads(resume_json)
        if not isinstance(parsed, dict):
            raise ValueError("must be a JSON object")
    except (json.JSONDecodeError, ValueError) as e:
        return templates.TemplateResponse(request, "admin_request_detail.html", {
            "request": request, "req": req, "suggested_slug": resume_slug,
            "skeleton_json": resume_json, "error": f"That resume JSON isn't valid: {e}",
        })

    # Same pre-flight submit() now runs. Approving a request creates a live
    # master resume, and a structurally broken one (most importantly a missing
    # experience[].company) fails every job of its first batch only after the
    # tailoring has been paid for. Two records already in this database got in
    # through this path.
    resume_errors, _ = resume_store.check_master_resume(parsed)
    if resume_errors:
        return templates.TemplateResponse(request, "admin_request_detail.html", {
            "request": request, "req": req, "suggested_slug": resume_slug,
            "skeleton_json": resume_json,
            "error": "This resume isn't usable for a run yet: " + " ".join(resume_errors),
        })

    error = account_requests.approve(request_id, session["slug"], resume_slug.strip(), json.dumps(parsed, indent=2))
    if error:
        return templates.TemplateResponse(request, "admin_request_detail.html", {
            "request": request, "req": req, "suggested_slug": resume_slug,
            "skeleton_json": resume_json, "error": error,
        })

    if mailer.is_configured():
        try:
            outbox.enqueue_and_send_soon(
                req["email"],
                "Your Tailorbird account is ready",
                f"Hi {req['label']},\n\n"
                f"Your Tailorbird account has been approved. You can sign in now with the "
                f"username and password you chose when you requested it:\n\n"
                f"Username: {req['username']}\n"
                f"Sign in: {request.url_for('login_page')}\n\n"
                f"If you don't remember your password, use \"Forgot password?\" on that page.",
            )
        except Exception:
            pass  # the account is created either way; the DB write for the notice itself
                  # is what's durable now, not this call - see app/outbox.py
    return RedirectResponse(request.url_for("admin_requests_list"), status_code=303)


@router.post("/admin/requests/{request_id}/reject")
async def admin_request_reject(request: Request, request_id: int, note: str = Form("")):
    session = _require_admin(request)
    if not session:
        return RedirectResponse(request.url_for("login_page"))
    req = account_requests.get(request_id)
    note = note.strip()
    account_requests.reject(request_id, session["slug"], note)

    if req and mailer.is_configured():
        try:
            outbox.enqueue_and_send_soon(
                req["email"],
                "About your Tailorbird account request",
                f"Hi {req['label']},\n\n"
                f"Your request for a Tailorbird account wasn't approved."
                + (f"\n\nNote from the reviewer: {note}" if note else "")
                + "\n\nIf you think this is a mistake, feel free to reach out directly at "
                + "soma.mamilla@flockara.com.",
            )
        except Exception:
            pass
    return RedirectResponse(request.url_for("admin_requests_list"), status_code=303)


# --- manage existing accounts ------------------------------------------

@router.get("/admin/accounts")
async def admin_accounts_list(request: Request):
    session = _require_admin(request)
    if not session:
        return RedirectResponse(request.url_for("login_page"))
    return templates.TemplateResponse(request, "admin_accounts_list.html", {
        "request": request, "accounts": accounts.list_all(),
    })


@router.get("/admin/accounts/{slug}")
async def admin_account_detail(request: Request, slug: str):
    session = _require_admin(request)
    if not session:
        return RedirectResponse(request.url_for("login_page"))
    account = accounts.get_account(slug)
    if not account:
        return RedirectResponse(request.url_for("admin_accounts_list"))
    return templates.TemplateResponse(request, "admin_account_detail.html", {
        "request": request, "account": account, "all_resumes": resumes.list_all(),
        "granted": set(account["resumes"]), "resume_owners": resumes.owners_map(),
        "is_self": slug == session["slug"],
    })


@router.post("/admin/accounts/{slug}/update")
async def admin_account_update(request: Request, slug: str):
    session = _require_admin(request)
    if not session:
        return RedirectResponse(request.url_for("login_page"))
    account = accounts.get_account(slug)
    if not account:
        return RedirectResponse(request.url_for("admin_accounts_list"))

    form = await request.form()
    label = (form.get("label") or "").strip()
    username = (form.get("username") or "").strip()
    email = (form.get("email") or "").strip()
    is_admin = "is_admin" in form
    granted = form.getlist("resumes")
    owner_of = set(form.getlist("owner_of"))

    def rerender(error: str):
        return templates.TemplateResponse(request, "admin_account_detail.html", {
            "request": request, "account": {**account, "label": label, "username": username, "email": email,
                                              "is_admin": is_admin},
            "all_resumes": resumes.list_all(), "granted": set(granted),
            "resume_owners": resumes.owners_map(),
            "is_self": slug == session["slug"], "error": error,
        })

    if not label or not username:
        return rerender("Name and username are required.")
    if email and not _EMAIL_RE.match(email):
        return rerender("That doesn't look like a valid email address.")
    if accounts.identifier_taken_by_other(slug, username, email):
        return rerender("That username or email is already used by a different account.")
    if account["is_admin"] and not is_admin and accounts.count_admins() <= 1:
        return rerender("Can't remove admin from the only remaining admin account.")

    # Read ownership state BEFORE set_resumes() below, which wipes and
    # rebuilds every account_resumes row for this account (dropping any
    # 'edit' permission) - set_owner()/clear_owner() run after it so a
    # reassignment made in this same submit sticks instead of being
    # immediately clobbered back to the 'use' default.
    before_owners = resumes.owners_map()
    accounts.update(slug, label, username, email, is_admin)
    accounts.set_resumes(slug, granted)
    for resume_slug in resumes.list_all():
        wants_owner = resume_slug in owner_of
        was_owner = before_owners.get(resume_slug) == slug
        if wants_owner and not was_owner:
            if resumes.set_owner(resume_slug, slug):
                audit.record("account", session["label"],
                              detail=f"made {slug} the owner of resume '{resume_slug}'")
        elif was_owner and not wants_owner:
            if resumes.clear_owner(resume_slug):
                audit.record("account", session["label"],
                              detail=f"removed {slug} as owner of resume '{resume_slug}' (now unowned)")
    return RedirectResponse(request.url_for("admin_accounts_list"), status_code=303)


@router.post("/admin/accounts/{slug}/reset-password")
async def admin_account_reset_password(request: Request, slug: str):
    session = _require_admin(request)
    if not session:
        return RedirectResponse(request.url_for("login_page"))
    account = accounts.get_account(slug)
    if not account:
        return RedirectResponse(request.url_for("admin_accounts_list"))

    new_password = None
    if account.get("email") and mailer.is_configured():
        token = auth.make_reset_token(slug)
        reset_url = request.url_for("login_page").include_query_params(view="reset", token=token)
        try:
            outbox.enqueue_and_send_soon(
                account["email"],
                "Reset your Tailorbird password",
                f"Hi {account['label']},\n\n"
                f"An admin started a password reset for your Tailorbird account.\n\n"
                f"Reset it here (valid for 1 hour): {reset_url}\n\n"
                f"If this wasn't expected, you can ignore this email.",
            )
            sent = True
        except Exception:
            sent = False
    else:
        # No email on file (or SMTP unset) - fall back to a fresh generated
        # password shown once, same as users.py's old reset_password flow.
        new_password = accounts.generate_password()
        accounts.set_password(slug, new_password)
        sent = False

    return templates.TemplateResponse(request, "admin_account_detail.html", {
        "request": request, "account": account, "all_resumes": resumes.list_all(),
        "granted": set(account["resumes"]), "resume_owners": resumes.owners_map(),
        "is_self": slug == session["slug"],
        "reset_sent": sent, "new_password": new_password,
    })


@router.post("/admin/accounts/{slug}/delete")
async def admin_account_delete(request: Request, slug: str):
    session = _require_admin(request)
    if not session:
        return RedirectResponse(request.url_for("login_page"))
    account = accounts.get_account(slug)
    if not account:
        return RedirectResponse(request.url_for("admin_accounts_list"))

    if slug == session["slug"]:
        return templates.TemplateResponse(request, "admin_account_detail.html", {
            "request": request, "account": account, "all_resumes": resumes.list_all(),
            "granted": set(account["resumes"]), "is_self": True,
            "error": "You can't delete the account you're currently signed in as.",
        })
    if account["is_admin"] and accounts.count_admins() <= 1:
        return templates.TemplateResponse(request, "admin_account_detail.html", {
            "request": request, "account": account, "all_resumes": resumes.list_all(),
            "granted": set(account["resumes"]), "is_self": False,
            "error": "Can't delete the only remaining admin account.",
        })

    accounts.delete(slug)
    return RedirectResponse(request.url_for("admin_accounts_list"), status_code=303)


# --- batch recovery ----------------------------------------------------

@router.get("/admin/recovery")
async def admin_batch_recovery(request: Request):
    """View-only list of runs that look orphaned (status='running' with no
    batch activity in 2+ hours) - see runs.stuck_runs()'s own docstring for
    exactly what "stuck" means and why this stays read-only rather than a
    one-click "Recover" button."""
    session = _require_admin(request)
    if not session:
        return RedirectResponse(request.url_for("login_page"))
    stuck = runs.stuck_runs()
    for r in stuck:
        batch_flags = " ".join(f"--batch {bid}" for bid in (r["batch_ids"] or "").split(",") if bid)
        r["recover_command"] = (
            f"venv/bin/python3 scripts/recover_batch.py --session {r['session_dir']}"
            + (f" {batch_flags}" if batch_flags else "")
        )
    return templates.TemplateResponse(request, "admin_batch_recovery.html", {
        "request": request, "stuck_runs": stuck,
    })


# --- service versions --------------------------------------------------

@router.get("/admin/versions", name="admin_versions")
async def admin_versions(request: Request):
    """Which commit, prompt version and model each service is running, and
    whether they all match the code on disk and Job Portal (app/versions.py)."""
    session = _require_admin(request)
    if not session:
        return RedirectResponse(request.url_for("login_page"))
    from app import versions
    return templates.TemplateResponse(request, "admin_versions.html", {"request": request, "v": versions.report()})


@router.get("/admin/versions.json", name="admin_versions_json")
async def admin_versions_json(request: Request):
    session = _require_admin(request)
    if not session:
        return JSONResponse({"error": "not signed in as an administrator"}, status_code=401)
    from app import versions
    return JSONResponse(versions.report(), headers={"Cache-Control": "no-store"})
