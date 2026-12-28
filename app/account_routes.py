"""The self-serve account dashboard: profile, own API key, resume
management (uploaded + auto-parsed, billed to that key), and a real billing
summary. Distinct from app/admin_routes.py's "Manage accounts," which
manages *other* people's accounts - this is every signed-in account's own
page, admins included.
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import re
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode

from fastapi import APIRouter, Form, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

import cost_model
import resume_store  # slugify()/check_master_resume() - pure functions, no file I/O

from app import (
    account_keys, account_requests, accounts, auth, cover_letter, interview_prep,
    resume_parser, resumes, runs, session_store, usage,
)
from app.routes import STATIC_VERSION  # see routes.py's own comment for why this is shared

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).resolve().parent / "templates"))
templates.env.globals["static_version"] = STATIC_VERSION
# A static estimate (fixed token-shape constants, not per-request data) - a
# Jinja global instead of threading it through every context dict that might
# render account_application_row.html (the full table, the status-change
# swap, the cover-letter-generation swap, each success and error branch).
templates.env.globals["cover_letter_cost_fmt"] = cost_model.cents(cover_letter.estimated_cost())
templates.env.globals["interview_prep_costs"] = interview_prep.estimated_costs()


def _humandate(value: str | None) -> str:
    """A raw isoformat() timestamp (microseconds and all - that's just what
    Python's datetime.now(timezone.utc).isoformat() produces, and what
    account.created is stored as) -> "September 8, 2026". Found via a
    Playwright visual-test screenshot 2026-09-08: the dashboard's "Member
    since" line was showing the raw string verbatim to a real user."""
    if not value:
        return ""
    try:
        dt = datetime.fromisoformat(str(value))
    except ValueError:
        return str(value)
    return dt.strftime("%B %-d, %Y")


templates.env.filters["humandate"] = _humandate

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]{2,}$")  # tld >= 2 chars; see app/routes.py
_MAX_RESUME_UPLOAD_BYTES = 5 * 1024 * 1024


def _require_session(request: Request) -> dict | None:
    return auth.get_session(request)


# Every usage_events.kind that actually exists (see app/usage.py's record_*
# functions) - centralized here so the Billing ledger's "What" column can't
# silently mislabel a kind it doesn't recognize as "Resume parsed" the way a
# two-way tailor_run/else ternary once did in both ledger templates.
_EVENT_KIND_LABELS = {
    "tailor_run": "Tailoring run",
    "resume_parse": "Resume parsed",
    "duplicate_saved": "Duplicates skipped",
    "cover_letter": "Cover letter",
    "interview_prep": "Interview prep",
    "fit_review": "Job fit check",
    "portfolio_ask": "Portfolio assistant",
}


def enrich_estimate() -> float:
    from app.intelligence import enrich
    return enrich.estimated_cost()


FIT_HEALTH_TEXT = {
    "ready": "Ready: checks run automatically.",
    "key_locked": "Paused: your key is locked. Unlock it above and turn checks on again to let them run in the background.",
    "daily_cap_reached": "Paused for today: your daily verification budget is used. Search still shows preliminary fit.",
    "globally_capped": "Paused for today across Flockara. Search still shows preliminary fit.",
    "provider_unavailable": "Paused: the AI provider is not responding. It resumes on its own.",
    "degraded": "Some checks are failing; results may show preliminary fit only.",
    "disabled": "Off.",
}


templates.env.globals["fit_health_text"] = FIT_HEALTH_TEXT


def _fit_settings(slug: str) -> dict | None:
    """The automatic AI job fit check setting, or None while fit intelligence
    is off for this account (the card is not shown at all then)."""
    from app.intelligence import access, config as fit_config
    try:
        if not access.enabled_for_account(slug):
            return None
        from app.intelligence import budget
        from app.db import get_connection
        conn = get_connection()
        try:
            has_bg = bool(conn.execute("SELECT 1 FROM account_background_key WHERE account_slug = ?", (slug,)).fetchone())
        finally:
            conn.close()
        return {"auto": access.auto_on(slug), "cap": fit_config.account_daily_usd_cap(), "health": access.health(slug),
                "background_key": has_bg, "spent_today": budget.spent_today(slug),
                "per_job": enrich_estimate()}
    except Exception:  # noqa: BLE001 - a settings card never breaks the dashboard
        return None


def _formatted_events(events: list[dict]) -> list[dict]:
    out = []
    for e in events:
        is_saved = e["kind"] == "duplicate_saved"
        out.append({
            **e,
            "kind_label": _EVENT_KIND_LABELS.get(e["kind"], e["kind"]),
            "cost_fmt": cost_model.cents(e["cost_usd"]),
            # duplicate_saved is money NOT spent, not a charge - kept visually
            # distinct (cyan, matching the Overview tab's duplicate-savings
            # stat card) so it never reads as an actual bill line. Real
            # charges are colored by cost_basis: green for a real,
            # Batches-API-sourced number (batch runs), amber for a
            # cost_model.py estimate (instant runs, which have no batch to
            # pull real usage from). Both are recorded only after the run
            # finishes - see usage.record_tailor_run.
            "cost_class": (
                "cost-saved" if is_saved
                else "cost-actual" if e["cost_basis"] == "actual"
                else "cost-estimated"
            ),
        })
    return out


def _formatted_trend(trend: list[dict]) -> list[dict]:
    peak = max((m["total"] for m in trend), default=0) or 1
    return [{**m, "fmt": cost_model.cents(m["total"]), "bar_pct": max(4, round(100 * m["total"] / peak))}
            for m in trend]


def _formatted_count_trend(trend: list[dict]) -> list[dict]:
    peak = max((m["total"] for m in trend), default=0) or 1
    return [{**m, "bar_pct": max(4, round(100 * m["total"] / peak))} for m in trend]


def _formatted_duplicate_savings(summary: dict) -> dict:
    return {**summary, "saved_fmt": cost_model.cents(summary["saved"])}


def _dashboard_context(request: Request, session: dict, *, initial_section: str = "overview", **extra) -> dict:
    slug = session["slug"]
    account = accounts.get_account(slug)
    key_status = account_keys.status(slug)
    unlocked_key = session_store.get_account_key(session.get("session_id"))
    summary = usage.summary_for_account(slug)
    run_stats = runs.stats_for_account(slug)
    job_success_rate = runs.job_application_success_rate(slug)
    needs_attention = runs.needs_attention(slug)
    batch_activity = runs.active_and_recent_runs(slug)
    resume_performance = runs.job_success_rate_by_resume(slug)
    # What score actually converts. This is the payoff of persisting the
    # pipeline's own scores onto run_jobs (see runs.record_job_scores): the
    # tracker already knows which jobs reached an interview, so it can finally
    # be asked whether a higher ATS score correlates with getting one.
    score_correlation = runs.score_outcome_correlation(slug)
    ctx = {
        "request": request, "account": account, "is_admin": session.get("is_admin", False),
        "initial_section": initial_section,
        "key_status": key_status,
        "unlocked_last4": unlocked_key[-4:] if unlocked_key else None,
        "fit_settings": _fit_settings(slug),
        "resume_list": resumes.list_for_account(slug),
        "usage_summary": {
            **summary,
            "total_spent_fmt": cost_model.cents(summary["total_spent"]),
            "this_month_spent_fmt": cost_model.cents(summary["this_month_spent"]),
            "avg_cost_per_job_fmt": (
                cost_model.cents(summary["avg_cost_per_job"]) if summary["avg_cost_per_job"] is not None else "-"
            ),
        },
        "run_stats": run_stats,
        "job_success_rate": job_success_rate,
        "needs_attention": needs_attention,
        "batch_activity": batch_activity,
        "score_correlation": score_correlation,
        "resume_performance": resume_performance,
        "recent_events": _formatted_events(usage.recent_events(slug)),
        "recent_runs": runs.list_for_account(slug),
        "recent_jobs": runs.recent_job_applications(slug),
        "spend_trend": {
            g: _formatted_trend(usage.spend_totals(slug, g))
            for g in ("day", "week", "month")
        },
        **_applications_ctx(slug, _app_filters({})),
        "deleted_applications": runs.list_deleted_applications_for_account(slug),
        "tailored_trend": {
            g: _formatted_count_trend(runs.tailored_counts(slug, g))
            for g in ("day", "week", "month")
        },
        "pending_request_count": account_requests.count_pending() if session.get("is_admin") else 0,
        "stuck_run_count": len(runs.stuck_runs()) if session.get("is_admin") else 0,
        "duplicate_savings": _formatted_duplicate_savings(usage.duplicate_savings_summary(slug)),
    }
    ctx.update(extra)
    return ctx


def _resumes_partial_context(session: dict, **extra) -> dict:
    slug = session["slug"]
    ctx = {
        "is_admin": session.get("is_admin", False),
        "key_status": account_keys.status(slug),
        "has_usable_key": bool(session_store.get_account_key(session.get("session_id"))) or account_keys.status(slug) == "plain",
        "resume_list": resumes.list_for_account(slug),
    }
    ctx.update(extra)
    return ctx


# --- dashboard shell -------------------------------------------------------

# The sidenav's own known tabs - see account_dashboard.html. Anything outside
# this set from a query param is never trusted (see account_dashboard below).
_VALID_SECTIONS = {"overview", "profile", "apikey", "resumes", "applications", "billing", "help"}


# Feedback from the profile/password/API-key POST handlers is carried back to
# the dashboard as a short CODE in the redirect URL (POST-redirect-GET), not as
# the message text itself - so a stale URL can't be reloaded into a 405, and a
# crafted link can't reflect arbitrary text into the page. The GET below maps
# the code to the real message.
_DASH_MESSAGES = {
    # profile / password
    "name_required": ("profile_error", "Name and username are required."),
    "bad_email": ("profile_error", "That doesn't look like a valid email address."),
    "id_taken": ("profile_error", "That username or email is already used by a different account."),
    "pw_wrong": ("password_error", "Current password is wrong."),
    "pw_short": ("password_error", "New password must be at least 8 characters."),
    "pw_saved": ("password_saved", True),
    # API key
    "need_key": ("key_error", "Paste your API key above first."),
    "need_pass": ("key_error", "A passphrase is required to save a key."),
    "wrong_current_replace": ("key_error", "Current passphrase is wrong, can't replace the saved key."),
    "key_saved": ("key_saved", True),
    "unlock_wrong": ("key_unlock_error", "Wrong passphrase."),
    "forget_wrong": ("key_forget_error", "Current passphrase is wrong."),
}


def _dash_redirect(request: Request, section: str, msg: str | None = None):
    params = {"section": section}
    if msg:
        params["msg"] = msg
    return RedirectResponse(
        request.url_for("account_dashboard").include_query_params(**params), status_code=303
    )


@router.get("/account")
async def account_dashboard(request: Request, section: str = "overview", msg: str = ""):
    session = _require_session(request)
    if not session:
        return RedirectResponse(request.url_for("login_page"))
    # Real reflected-XSS bug fixed 2026-08-30 (found by ultrareview):
    # `section` used to be dropped straight into account_dashboard.html's
    # `x-data="{ section: '{{ initial_section }}' }"` with no validation -
    # Jinja escapes a literal `'` to `&#39;`, but the browser DOM-decodes an
    # attribute's value BEFORE Alpine evaluates it as JS, so an HTML-entity-
    # encoded quote in the URL could still break out of that JS string and
    # run arbitrary script in a signed-in victim's session (no CSRF
    # protection anywhere in this app makes that especially bad - an account
    # takeover, not just a cosmetic glitch). Since every real value here is
    # one of a small, fixed set of tab names anyway, the fix is a plain
    # allowlist rather than trying to out-escape the browser's own decoding.
    if section not in _VALID_SECTIONS:
        section = "overview"
    feedback = {}
    if msg in _DASH_MESSAGES:
        key, value = _DASH_MESSAGES[msg]
        feedback[key] = value
    return templates.TemplateResponse(request, "account_dashboard.html",
                                       _dashboard_context(request, session, initial_section=section, **feedback))


# --- profile / password -----------------------------------------------------

@router.post("/account/profile")
async def account_profile_update(request: Request, label: str = Form(...),
                                  username: str = Form(...), email: str = Form("")):
    session = _require_session(request)
    if not session:
        return RedirectResponse(request.url_for("login_page"))
    slug = session["slug"]
    label, username, email = label.strip(), username.strip(), email.strip()

    code = None
    if not label or not username:
        code = "name_required"
    elif email and not _EMAIL_RE.match(email):
        code = "bad_email"
    elif accounts.identifier_taken_by_other(slug, username, email):
        code = "id_taken"

    if code:
        return _dash_redirect(request, "profile", code)

    accounts.update(slug, label, username, email, session.get("is_admin", False))
    auth.set_session(request, {**session, "label": label})  # so the header reflects the new name immediately
    return _dash_redirect(request, "profile")


@router.post("/account/password")
async def account_password_update(request: Request, current_password: str = Form(...),
                                   new_password: str = Form(...)):
    session = _require_session(request)
    if not session:
        return RedirectResponse(request.url_for("login_page"))
    slug = session["slug"]

    code = None
    if not accounts.verify(_username_for(slug), current_password):
        code = "pw_wrong"
    elif len(new_password) < 8:
        code = "pw_short"

    if code:
        return _dash_redirect(request, "profile", code)

    accounts.set_password(slug, new_password)
    return _dash_redirect(request, "profile", "pw_saved")


def _username_for(slug: str) -> str:
    account = accounts.get_account(slug)
    return account["username"] if account else ""


# --- API key --------------------------------------------------------------
#
# The three forms below hx-swap just #apikey-panel (partials/account_apikey_panel.html)
# rather than redirecting the whole dashboard - saving/unlocking/forgetting a
# key was doing a full boosted page reload + Alpine re-init + slide, which read
# as "the save is taking forever" when the actual work is ~100ms.

def _apikey_panel(request: Request, session: dict, **flags):
    slug = session["slug"]
    unlocked = session_store.get_account_key(session.get("session_id"))
    return templates.TemplateResponse(request, "partials/account_apikey_panel.html", {
        "request": request,
        "is_admin": session.get("is_admin", False),
        "key_status": account_keys.status(slug),
        "unlocked_last4": unlocked[-4:] if unlocked else None,
        **flags,
    })


@router.post("/account/api-key/save")
async def account_key_save(request: Request, api_key: str = Form(""), new_passphrase: str = Form("")):
    """Save or replace the account's key. Replacing does NOT ask for the old
    passphrase - the caller is already signed in, and the old passphrase only
    ever gated READING the stored key, not the account owner's right to swap
    their own key. Saving still needs a NEW passphrase (the key is encrypted
    under it at rest)."""
    session = _require_session(request)
    if not session:
        return RedirectResponse(request.url_for("login_page"))
    slug = session["slug"]
    typed_key = api_key.strip()

    error = None
    if not typed_key:
        error = "Paste your API key above first."
    elif not new_passphrase:
        error = "A passphrase is required to save a key."
    else:
        # Probe the key against the LLM provider before storing it, so a bad key is
        # rejected here instead of failing every run submitted with it later.
        error = account_keys.verify(typed_key)

    if error is None:
        account_keys.save(slug, typed_key, new_passphrase)
        session_store.set_account_key(session["session_id"], typed_key, session["slug"])

    return _apikey_panel(request, session, key_error=error, key_saved=(error is None))


@router.post("/account/api-key/unlock")
async def account_key_unlock(request: Request, passphrase: str = Form("")):
    session = _require_session(request)
    if not session:
        return RedirectResponse(request.url_for("login_page"))
    slug = session["slug"]

    resolved = account_keys.load(slug, passphrase) if passphrase else None
    if resolved:
        session_store.set_account_key(session["session_id"], resolved, session["slug"])
        return _apikey_panel(request, session)
    return _apikey_panel(request, session, key_unlock_error="Wrong passphrase.")


@router.post("/account/api-key/forget")
async def account_key_forget(request: Request):
    """Remove the saved key. No passphrase asked - see account_key_save's note;
    removing your own key is account management, not key access."""
    session = _require_session(request)
    if not session:
        return RedirectResponse(request.url_for("login_page"))
    slug = session["slug"]

    account_keys.forget(slug)
    session_store.set_account_key(session["session_id"], None)

    return _apikey_panel(request, session)


_API_KEY_GUIDE_PATH = Path(__file__).resolve().parent / "templates" / "api_key_guide.html"


@router.get("/account/api-key/guide")
async def account_api_key_guide(request: Request, download: int = 0):
    """The detailed 'how to get and use an API key' page. Deliberately NOT a
    file under app/static/ (that mount serves without any auth) - it is
    account help content, so it goes through a session check like the rest of
    the dashboard: a signed-out visitor pasting the URL gets the login page.
    ?download=1 returns the same HTML as a file attachment."""
    session = _require_session(request)
    if not session:
        return RedirectResponse(request.url_for("login_page"))
    html = _API_KEY_GUIDE_PATH.read_text(encoding="utf-8")
    headers = (
        {"Content-Disposition": 'attachment; filename="tailorbird-api-key-guide.html"'}
        if download else {}
    )
    return HTMLResponse(html, headers=headers)


# --- resumes -----------------------------------------------------------------

def _resolve_own_key(session: dict, typed_key: str) -> str | None:
    typed_key = (typed_key or "").strip()
    if typed_key:
        return typed_key
    unlocked = session_store.get_account_key(session.get("session_id"))
    if unlocked:
        return unlocked
    if account_keys.status(session["slug"]) == "plain":
        return account_keys.load(session["slug"])
    return None


@router.post("/account/resumes/auto-fill")
async def account_resume_autofill(request: Request, resume_file: UploadFile, api_key: str = Form("")):
    session = _require_session(request)
    if not session:
        return RedirectResponse(request.url_for("login_page"))

    own_key = _resolve_own_key(session, api_key)
    if not own_key and not session.get("is_admin"):
        return templates.TemplateResponse(request, "partials/account_resumes.html", _resumes_partial_context(
            session, error="Save your API key in the API Key tab first - resume parsing is billed to your own key.",
        ))

    filename = resume_file.filename or ""
    if not filename:
        return templates.TemplateResponse(request, "partials/account_resumes.html", _resumes_partial_context(
            session, error="Choose a resume file (PDF or text) to upload.",
        ))
    content = await resume_file.read()
    if len(content) > _MAX_RESUME_UPLOAD_BYTES:
        return templates.TemplateResponse(request, "partials/account_resumes.html", _resumes_partial_context(
            session, error="That file is too large (5MB max).",
        ))

    try:
        text = resume_parser.extract_text(content, filename, resume_file.content_type)
        parsed, cost_usd = resume_parser.parse_resume(text, api_key=own_key)
    except Exception as e:
        return templates.TemplateResponse(request, "partials/account_resumes.html", _resumes_partial_context(
            session, error=f"Couldn't parse that resume: {e}",
        ))

    usage.record_resume_parse(session["slug"], cost_usd, detail=filename)
    contact_email = (parsed.get("contact") or {}).get("email", "")
    duplicate = resumes.find_by_contact_email(session["slug"], contact_email)
    suggested_name = (parsed.get("contact") or {}).get("name") or Path(filename).stem

    return templates.TemplateResponse(request, "partials/account_resumes.html", _resumes_partial_context(
        session,
        review_json=json.dumps(parsed, indent=2), suggested_name=suggested_name,
        duplicate=duplicate, parse_cost=cost_usd,
    ))


@router.post("/account/resumes/save")
async def account_resume_save(request: Request, resume_json: str = Form(...),
                               target_slug: str = Form(""), name: str = Form("")):
    session = _require_session(request)
    if not session:
        return RedirectResponse(request.url_for("login_page"))
    slug_ = session["slug"]

    try:
        parsed = json.loads(resume_json)
        if not isinstance(parsed, dict):
            raise ValueError("must be a JSON object")
    except (json.JSONDecodeError, ValueError) as e:
        return templates.TemplateResponse(request, "partials/account_resumes.html", _resumes_partial_context(
            session, error=f"That resume JSON isn't valid: {e}", review_json=resume_json,
        ))

    errors, warnings = resume_store.check_master_resume(parsed)
    if errors:
        return templates.TemplateResponse(request, "partials/account_resumes.html", _resumes_partial_context(
            session, error=" ".join(errors), review_json=resume_json,
        ))

    is_admin = session.get("is_admin", False)
    target_slug = target_slug.strip()
    if target_slug:
        # Pre-check for a clear message; save_resume() below enforces the
        # same rule regardless (Priority 0's "in the storage function, not
        # only in the route" - a viewer-level grant is not enough to
        # overwrite someone else's resume).
        if not resumes.can_edit(target_slug, slug_, is_admin=is_admin):
            return templates.TemplateResponse(request, "partials/account_resumes.html", _resumes_partial_context(
                session, error="You don't have permission to edit that resume.",
            ))
        save_slug = target_slug
    else:
        base = name.strip() or (parsed.get("contact") or {}).get("name") or "resume"
        save_slug = resumes.unique_slug(base)

    if not resumes.save_resume(save_slug, parsed, slug_, is_admin=is_admin):
        return templates.TemplateResponse(request, "partials/account_resumes.html", _resumes_partial_context(
            session, error="You don't have permission to edit that resume.",
        ))
    return templates.TemplateResponse(request, "partials/account_resumes.html", _resumes_partial_context(
        session, saved_slug=save_slug, warnings=warnings,
    ))


@router.post("/account/resumes/{slug}/delete")
async def account_resume_delete(request: Request, slug: str):
    session = _require_session(request)
    if not session:
        return RedirectResponse(request.url_for("login_page"))
    resumes.delete_resume(slug, session["slug"], is_admin=session.get("is_admin", False))
    return templates.TemplateResponse(request, "partials/account_resumes.html", _resumes_partial_context(session))


# --- application tracker ------------------------------------------------

@router.post("/account/applications/{job_id}/status")
async def account_application_status(request: Request, job_id: int, status: str = Form(...)):
    session = _require_session(request)
    if not session:
        return RedirectResponse(request.url_for("login_page"))
    ok = runs.update_application_status(job_id, session["slug"], status)
    # Re-renders just this one <tr> (hx-target="closest tr" in
    # account_application_row.html), not the whole table - swapping the
    # entire table on every status change reset every other row's expanded
    # "View"/"Why?" <details> and the table's scroll position, which read as
    # the whole page refreshing even though it was only ever a partial swap.
    row = runs.get_application_row(job_id, session["slug"]) if ok else None
    if row is None:
        # Ownership check failed or job_id doesn't exist (tampered request,
        # not a normal flow) - nothing valid to re-render as a <tr>, so swap
        # in a one-off error row rather than silently dropping the response.
        return HTMLResponse(
            '<tr><td colspan="9" class="alert alert-error" style="margin: 0;">'
            "Couldn't update that - refresh and try again.</td></tr>"
        )
    return templates.TemplateResponse(request, "partials/account_application_row.html", {
        "request": request, "a": row,
    })


_APP_OUTCOMES = ("succeeded", "failed", "duplicate")
_STATUS_LABELS = {"not_applied": "Not yet applied", "applied": "Applied", "interview": "Interview",
                  "offer": "Offer", "rejected": "Rejected", "withdrawn": "Withdrawn"}
_OUTCOME_LABELS = {"succeeded": "Tailored", "failed": "Failed", "duplicate": "Duplicate",
                   "skipped": "Skipped", "pending": "Pending"}


def _app_filters(params) -> dict:
    """The Applications tab's search, filters, sort and page, from a query
    string or a form. Anything unexpected falls back to the default."""
    def get(k):
        return str(params.get(k) or "").strip()
    try:
        page = max(1, int(get("page") or 1))
    except ValueError:
        page = 1
    return {
        "q": get("q")[:100],
        "jd": get("jd") in ("1", "on", "true"),
        "status": get("status") if get("status") in runs.APPLICATION_STATUSES else "",
        "outcome": get("outcome") if get("outcome") in _APP_OUTCOMES else "",
        "sort": get("sort") if get("sort") in runs.APPLICATION_SORTS else "newest",
        "page": page,
    }


def _filters_qs(f: dict, **change) -> str:
    f = {**f, **change}
    return urlencode({k: ("1" if v is True else v) for k, v in f.items()
                      if v not in ("", False, None) and not (k == "page" and v == 1)
                      and not (k == "sort" and v == "newest")})


def _applications_ctx(slug: str, f: dict) -> dict:
    """One page of applications, plus what the controls and pager need."""
    res = runs.search_applications_for_account(slug, q=f["q"], search_jd=f["jd"], status=f["status"],
                                               outcome=f["outcome"], sort=f["sort"], page=f["page"])
    f = {**f, "page": res["page"]}
    return {
        "apps_page": res,
        "app_filters": f,
        "app_prev_qs": _filters_qs(f, page=res["page"] - 1) if res["page"] > 1 else None,
        "app_next_qs": _filters_qs(f, page=res["page"] + 1) if res["page"] < res["pages"] else None,
        "app_export_qs": _filters_qs(f, page=1),
    }


def _applications_partial(request: Request, slug: str, f: dict | None = None, **extra):
    """Re-render the whole Applications section (main table + Recently deleted
    panel). Used by restore / permanent-delete, where a surgical single-row
    swap can't express "row moves between the two lists". Keeps the search and
    filters the person had (the buttons send them along)."""
    return templates.TemplateResponse(request, "partials/account_applications.html", {
        "request": request,
        **_applications_ctx(slug, f or _app_filters({})),
        "deleted_applications": runs.list_deleted_applications_for_account(slug),
        **extra,
    })


@router.get("/account/applications/list")
async def account_applications_list(request: Request):
    """Just the results (count, table, pager) for the current search, filters
    and page, swapped in under the controls so the search box keeps focus."""
    session = _require_session(request)
    if not session:
        return RedirectResponse(request.url_for("login_page"))
    return templates.TemplateResponse(request, "partials/account_applications_results.html", {
        "request": request, **_applications_ctx(session["slug"], _app_filters(request.query_params)),
    })


@router.get("/account/applications/export.csv")
async def account_applications_export(request: Request):
    """Every application matching the current search and filters, across all
    pages, in the current sort."""
    session = _require_session(request)
    if not session:
        return RedirectResponse(request.url_for("login_page"))
    f = _app_filters(request.query_params)
    res = runs.search_applications_for_account(session["slug"], q=f["q"], search_jd=f["jd"], status=f["status"],
                                               outcome=f["outcome"], sort=f["sort"], page=1, per_page=1_000_000)
    out = io.StringIO()
    w = csv.writer(out, quoting=csv.QUOTE_ALL, lineterminator="\r\n")
    w.writerow(["Date", "Company", "Role", "Fit", "Result", "Status"])
    for a in res["rows"]:
        w.writerow([str(a["created_at"])[:10], a["company"] or "-", a["role"] or "-", a["fit_verdict"] or "",
                    _OUTCOME_LABELS.get(a["outcome"], a["outcome"]),
                    _STATUS_LABELS.get(a["application_status"], a["application_status"])])
    return Response("\ufeff" + out.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="tailorbird-applications.csv"',
                             "Cache-Control": "no-store"})


@router.post("/account/applications/{job_id}/delete")
async def account_application_delete(request: Request, job_id: int):
    """Soft-delete from the tracker (replaced the old 'not_applying' status).
    The row's own hx-swap="outerHTML" on `closest tr` removes it; the response
    carries only an out-of-band refresh of the Recently deleted panel so its
    count stays right without reloading the page."""
    session = _require_session(request)
    if not session:
        return RedirectResponse(request.url_for("login_page"))
    if not runs.soft_delete_application(job_id, session["slug"]):
        return HTMLResponse(
            '<tr><td colspan="9" class="alert alert-error" style="margin: 0;">'
            "Couldn't delete that - refresh and try again.</td></tr>"
        )
    return templates.TemplateResponse(request, "partials/account_deleted_panel.html", {
        "request": request,
        "deleted_applications": runs.list_deleted_applications_for_account(session["slug"]),
        "oob": True,
    })


@router.post("/account/applications/{job_id}/restore")
async def account_application_restore(request: Request, job_id: int):
    session = _require_session(request)
    if not session:
        return RedirectResponse(request.url_for("login_page"))
    runs.restore_application(job_id, session["slug"])
    return _applications_partial(request, session["slug"], _app_filters(await request.form()))


@router.post("/account/applications/{job_id}/delete-now")
async def account_application_delete_now(request: Request, job_id: int):
    session = _require_session(request)
    if not session:
        return RedirectResponse(request.url_for("login_page"))
    removed = runs.hard_delete_application(job_id, session["slug"])
    if removed and removed.get("resume_pdf_filename") and removed.get("output_dir"):
        try:
            pdf = (Path(removed["output_dir"]) / removed["resume_pdf_filename"]).resolve()
            if Path(removed["output_dir"]).resolve() in pdf.parents and pdf.is_file():
                pdf.unlink()
        except OSError:
            pass
    return _applications_partial(request, session["slug"], _app_filters(await request.form()))


@router.post("/account/applications/{job_id}/cover-letter")
async def account_application_cover_letter(request: Request, job_id: int):
    session = _require_session(request)
    if not session:
        return RedirectResponse(request.url_for("login_page"))
    slug = session["slug"]

    # Deliberately NO is_admin bypass here, unlike _resolve_own_key's other
    # callers (e.g. account_resume_autofill) - this feature always bills the
    # account's own key or refuses outright, never the server's, regardless
    # of admin status. See app/cover_letter.py's module docstring for why.
    own_key = _resolve_own_key(session, "")
    context = runs.get_application_for_cover_letter(job_id, slug)
    if context is None:
        return HTMLResponse(
            '<tr><td colspan="9" class="alert alert-error" style="margin: 0;">'
            "Couldn't find that application - refresh and try again.</td></tr>"
        )
    row = runs.get_application_row(job_id, slug)

    if not own_key:
        return templates.TemplateResponse(request, "partials/account_application_row.html", {
            "request": request, "a": row,
            "cover_letter_error": "Save or unlock your API key in the API Key tab first - "
                                   "cover letters are billed to your own key, never the server's.",
        })

    try:
        resume_json = json.loads(context["resume_snapshot_json"])
        # Off the event loop: this is a blocking LLM call that can run
        # for many seconds, and called directly it froze every other request
        # to the web process (including the page's own clicks) until it
        # returned - see the interview-prep route below.
        text, cost_usd = await asyncio.to_thread(
            cover_letter.generate,
            resume_json, context["jd_text"], context["company"], context["role"], own_key,
        )
    except Exception as e:
        return templates.TemplateResponse(request, "partials/account_application_row.html", {
            "request": request, "a": row,
            "cover_letter_error": f"Couldn't generate a cover letter: {e}",
        })

    runs.save_cover_letter(job_id, slug, text)
    usage.record_cover_letter(slug, cost_usd, detail=f"{context['company']} - {context['role'] or 'role'}")
    row = runs.get_application_row(job_id, slug)
    return templates.TemplateResponse(request, "partials/account_application_row.html", {
        "request": request, "a": row,
    })


@router.post("/account/applications/{job_id}/interview-prep")
async def account_application_interview_prep(request: Request, job_id: int, tier: str = Form(interview_prep.DEFAULT_TIER)):
    session = _require_session(request)
    if not session:
        return RedirectResponse(request.url_for("login_page"))
    slug = session["slug"]

    # Same hard rule as the cover-letter route: no is_admin bypass, always
    # the account's own key or an outright refusal - see
    # app/interview_prep.py's module docstring.
    own_key = _resolve_own_key(session, "")
    context = runs.get_application_for_interview_prep(job_id, slug)
    if context is None:
        return HTMLResponse(
            '<tr><td colspan="9" class="alert alert-error" style="margin: 0;">'
            "Couldn't find that application - refresh and try again.</td></tr>"
        )
    row = runs.get_application_row(job_id, slug)

    if not own_key:
        return templates.TemplateResponse(request, "partials/account_application_row.html", {
            "request": request, "a": row,
            "interview_prep_error": "Save or unlock your API key in the API Key tab first - "
                                     "interview prep is billed to your own key, never the server's.",
        })

    try:
        resume_json = json.loads(context["resume_snapshot_json"])
        # Off the event loop. The thorough tier is the main model at high effort
        # (up to 32k output tokens) and takes a minute or more; called
        # directly from this async handler it blocked the whole web process
        # for that long, so every other click on the page, this button's own
        # loading state included, sat waiting behind it and the button
        # looked dead.
        text, cost_usd = await asyncio.to_thread(
            interview_prep.generate,
            resume_json, context["jd_text"], context["company"], context["role"], own_key, tier=tier,
        )
    except Exception as e:
        return templates.TemplateResponse(request, "partials/account_application_row.html", {
            "request": request, "a": row,
            "interview_prep_error": f"Couldn't generate interview prep: {e}",
        })

    runs.save_interview_prep(job_id, slug, text, tier)
    usage.record_interview_prep(slug, cost_usd, detail=f"{context['company']} - {context['role'] or 'role'} ({tier})")
    row = runs.get_application_row(job_id, slug)
    return templates.TemplateResponse(request, "partials/account_application_row.html", {
        "request": request, "a": row,
    })


@router.get("/account/applications/{job_id}/resume")
async def account_application_resume(request: Request, job_id: int):
    session = _require_session(request)
    if not session:
        return RedirectResponse(request.url_for("login_page"))
    application = runs.get_application(job_id, session["slug"])
    if not application or application["outcome"] != "succeeded" or not application["resume_pdf_filename"]:
        return RedirectResponse(request.url_for("account_dashboard").include_query_params(section="applications"))
    pdf_path = Path(application["output_dir"]) / application["resume_pdf_filename"]
    if not pdf_path.is_file():
        return RedirectResponse(request.url_for("account_dashboard").include_query_params(section="applications"))
    return FileResponse(pdf_path, media_type="application/pdf", filename=application["resume_pdf_filename"])


@router.get("/account/applications/{job_id}/jd")
async def account_application_jd(request: Request, job_id: int):
    """The job description this application was tailored against, as a plain
    text download - same ownership check as the resume download."""
    session = _require_session(request)
    if not session:
        return RedirectResponse(request.url_for("login_page"))
    context = runs.get_application_for_cover_letter(job_id, session["slug"])
    if not context or not (context["jd_text"] or "").strip():
        return RedirectResponse(request.url_for("account_dashboard").include_query_params(section="applications"))
    parts = [resume_store.slugify(context["company"] or ""), resume_store.slugify(context["role"] or "")]
    base = "-".join(p for p in parts if p and p != "resume") or "job"
    filename = f"{base[:80].strip('-')}-job-description.txt"
    return Response(
        context["jd_text"], media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )

# Note: the "ask about Tailorbird" chatbot (app/faq_bot.py) lives on the
# PUBLIC router (app/routes.py's GET /help/ask), not here - it needs to work
# from the floating widget on pre-login pages too, not just the signed-in
# Help tab, and it never touches account-specific data anyway.
