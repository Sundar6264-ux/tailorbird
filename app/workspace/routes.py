"""Workspace pages on flockara.com: applications, screening Q&A, resumes, and the
signed intake endpoint Job Portal calls. Gated by three flags (workspace_navigation,
application_queue, screening_profile); every page needs a Flockara sign in."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
from datetime import date
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from app import auth, flags, settings
from app.db import get_connection
from app.identity import events, oauth, routes as idr, security as sec, store as id_store
from app.workspace import applications as apps, outreach, readiness, screening, snapshots, states, tailoring

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).resolve().parent.parent / "templates"))
templates.env.globals["state_label"] = states.LABELS.get
templates.env.globals["state_tone"] = lambda s: states.TONES.get(s, "plain")
templates.env.globals["jobportal_origin"] = settings.JOBPORTAL_ORIGIN
templates.env.globals["status_text"] = idr.STATUS_TEXT
templates.env.filters["day"] = lambda ts: (ts or "")[:10]
templates.env.filters["host"] = lambda u: (urlsplit(u or "").hostname or "")

# Waiting on the person: every ready-to-apply state (a fresh "Resume ready" was missing until 2026-10-06), a
# failed tailoring, and drafts not yet started.
NEEDS_YOU = states.READY_TO_APPLY + ("tailoring_failed", "draft_created")


def _on(request: Request, identity: dict, flag: str) -> bool:
    return flags.for_identity(flag, identity, preview=flags.request_has_preview(request))


def _need(request: Request, flag: str):
    """(identity, session, token) after the flag and session checks, or a response."""
    got = idr._need_session(request)
    if isinstance(got, Response):
        return got
    identity = got[0]
    if not _on(request, identity, flag):
        raise HTTPException(status_code=404)
    return got


def _render(request: Request, name: str, identity: dict, ctx: dict | None = None, status: int = 200):
    counts = apps.counts(identity["id"])
    cookie, fresh = sec.csrf_cookie_value(request)
    # The admin pages (/admin/access and its siblings) check the Tailorbird admin session;
    # Workspace links to them only for that session (2026-11-04: they had no link at all).
    tb_admin = bool((auth.get_session(request) or {}).get("is_admin"))
    context = {"request": request, "csrf": sec.csrf_field(cookie), "identity": identity,
               # Follow-ups due count too (2026-11-03): on a phone the badge is the reminder.
               "nav_needs": sum(counts.get(s, 0) for s in NEEDS_YOU) + outreach.due_count(identity["id"]),
               "assist_on": _on(request, identity, "browser_assist"),
               "tb_admin": tb_admin, "admin_pending": len(id_store.pending_access()) if tb_admin else 0,
               # every confirm page renders the run settings panel, including its
               # error branches, so the defaults it shows are always in context
               "run_defaults": _run_defaults(), **(ctx or {})}
    response = templates.TemplateResponse(request, name, context, status_code=status)
    if fresh:
        sec.set_csrf_cookie(response, cookie)
    response.headers["Cache-Control"] = "no-store"
    return response


def _csrf(request: Request, submitted: str) -> None:
    idr._csrf_or_403(request, submitted)


def _app_or_404(app_id: str, identity: dict) -> dict:
    a = apps.get(app_id, identity["id"])
    if a is None:
        raise HTTPException(status_code=404)
    return a


def _detail(request: Request, identity: dict, a: dict, *, employer_form: dict | None = None,
            error: str | None = None, notice: str | None = None,
            status: int = 200, dup: bool = False):
    a = tailoring.reconcile(a)
    a = readiness.refresh(a)
    a = apps.get(a["id"], identity["id"])
    missing = screening.missing_items(identity["id"], a) if a["state"] in ("resume_ready", "answers_needed", "ready_for_review", "reviewed") else []
    prof = {e["key"]: e for e in screening.profile(identity["id"])}
    per_app = screening.application_answers(a["id"])
    op = tailoring.latest_operation(a["id"])
    retry_ok, retry_why = tailoring.can_retry(a) if a["state"] == "tailoring_failed" else (True, "")
    role_keys = [k for k, v in screening.CATALOG.items() if v["category"] == "role_specific"]
    sens_keys = [k for k, v in screening.CATALOG.items() if v["category"] == "sensitive"]
    from app.ats import submission as _sub
    direct, provider, direct_reason = (False, "", "")
    if a["state"] == "reviewed":
        from app.ats import registry as _reg
        direct, provider, direct_reason = _sub.availability(a, flags_ok_for=lambda p: _reg.flags_on(
            p, email=identity["primary_email"] if identity.get("email_verified_at") else None, identity_id=identity["id"], preview=flags.request_has_preview(request)))
    from app import assist as _assist
    assist_report = _assist.last_report(a["id"]) if a["state"] in _assist.READY_STATES else None
    # The employer's own questions, when their board lets us read the form. This
    # is a public read and never submits anything; it replaces guessing with
    # what the form actually asks (owner report, 2026-09-24).

    return _render(request, "workspace/application.html", identity, {
        "assist_on": _on(request, identity, "browser_assist"), "assist_report": assist_report,
        "assist_session": _assist.active_session(a["id"]) if a["state"] in _assist.READY_STATES else None,
        "direct": direct, "provider": provider, "direct_reason": direct_reason, "employer_form": employer_form,
        "a": a, "timeline": apps.timeline(a["id"]), "missing": missing, "prof": prof, "per_app": per_app, "op": op,
        "retry_ok": retry_ok, "retry_why": retry_why, "role_keys": role_keys, "sens_keys": sens_keys,
        "catalog": screening.CATALOG, "resume_options": tailoring.resume_options(identity["id"]),
        "has_pdf": tailoring.pdf_path(a) is not None, "pdf_name": tailoring.download_name(a), "error": error, "notice": notice, "dup": dup,
        "snapshot_text": a["normalized_description"][:6000], "editable": a["state"] not in states.TERMINAL_FOR_EDITS,
        "fit": _canonical_fit(a),
        # Sentences legacy_patches flagged with "REVIEW:", shown apart from the routine warnings.
        "review_lines": [ln for ln in (a.get("validation_warnings") or "").split("\n") if ln.startswith("REVIEW:")],
        "outreach": outreach.for_application(a["id"]), "channels": outreach.CHANNELS,
        # ?person=&channel= prefill the form, so an outreach sheet can link straight to it.
        "outreach_prefill": {"person": request.query_params.get("person", "")[:120],
                             "channel": request.query_params.get("channel", "linkedin")},
        "outreach_today": outreach.today().isoformat(),
    }, status)


FIT_LABELS = {"good_fit": "Good fit", "stretch": "Stretch", "not_fit": "Not a fit", "needs_review": "Needs review",
              "needs_clarification": "Needs review"}
templates.env.globals["fit_label"] = lambda v: FIT_LABELS.get(v, v or "")
# Plain definitions for the labels on an application (owner request, 2026-09-30),
# as hover text and as a "What these labels mean" list that also works on a phone.
# Two scales exist: Job Portal's fit check, and Tailorbird's own keyword match.
FIT_TERMS = [
    ("Keyword match (0 to 100)", "How much of the job's wording the tailored resume covers, scored by Tailorbird "
     "after tailoring. It measures coverage, not whether you suit the job."),
    ("Strong fit, good fit, stretch, poor fit", "Tailorbird's own quick verdict from the same keyword pass. It tends "
     "to be generous; the fit check below is the one to rely on."),
    ("Good fit", "Most of the stated requirements are shown in your resume, in the same line of work."),
    ("Needs review", "Not enough to judge, or something important (a degree, clearance or credential) is "
     "unconfirmed. Read the posting before deciding."),
    ("Stretch", "Possible, with gaps: some requirements are not shown in your resume, or the role is next to your "
     "line of work rather than in it."),
    ("Not a fit", "A hard conflict, such as a required clearance, citizenship or level of experience your resume "
     "does not show."),
    ("Verified", "The model checked the fit against your resume. Preliminary means only the free, local check ran."),
]
templates.env.globals["fit_terms"] = FIT_TERMS
templates.env.globals["fit_term"] = lambda label: next((d for t, d in FIT_TERMS if t == label), "")


def _canonical_fit(a: dict) -> dict | None:
    """The canonical fit the tailoring run recorded for this application's job
    (app/intelligence/tailor.py), if any. Read only; never computed here."""
    if not a.get("run_request_id") or not a.get("run_job_stem"):
        return None
    conn = get_connection()
    try:
        r = conn.execute("SELECT canonical_fit_json FROM run_jobs WHERE request_id = ? AND stem = ?",
                         (a["run_request_id"], a["run_job_stem"])).fetchone()
    finally:
        conn.close()
    try:
        return json.loads(r["canonical_fit_json"]) if r and r["canonical_fit_json"] else None
    except ValueError:
        return None


# --- pages ---------------------------------------------------------------------------------

@router.get("/workspace", name="workspace_home")
async def home(request: Request):
    """The front page after sign in: both products, how they connect, and what needs you."""
    got = _need(request, "workspace_navigation")
    if isinstance(got, Response):
        return got
    identity = got[0]
    iid = identity["id"]
    products = []
    for key, name, blurb in (("jobportal", "Job Portal", "Search fresh roles and send the ones you like to Tailorbird."),
                             ("tailorbird", "Tailorbird", "Tailor your resume for each job and check it before you apply.")):
        acc = id_store.get_access(iid, key)
        link = id_store.get_link(iid, key)
        products.append({"key": key, "name": name, "blurb": blurb, "status": acc["status"], "linked": bool(link)})
    counts = apps.counts(iid)
    needs = [a for a in apps.list_for(iid, state="active", sort="ready", limit=50) if a["state"] in NEEDS_YOU][:5]
    ready_count = sum(counts.get(s, 0) for s in states.READY_TO_APPLY)
    recent = apps.list_for(iid, sort="newest", limit=5)
    prof = [e for e in screening.profile(iid) if e["needed"] and e["category"] in screening.PROFILE_CATEGORIES]
    return _render(request, "workspace/home.html", identity, {
        "products": products, "counts": counts, "needs": needs, "recent": recent, "ready_count": ready_count,
        "followups_due": outreach.due_count(iid),
        "total": sum(counts.values()), "profile_done": sum(1 for e in prof if e["saved"] and not e["stale"]), "profile_total": len(prof),
        "resume_count": len(tailoring.resume_options(iid)),
        "queue_on": _on(request, identity, "application_queue"), "screening_on": _on(request, identity, "screening_profile")})


APPLICATIONS_PER_PAGE = 20


@router.get("/workspace/applications", name="ws_applications")
async def applications_page(request: Request, state: str = "", q: str = "", sort: str = "ready", notice: str = "",
                            page: str = "1", tone: str = ""):
    got = _need(request, "application_queue")
    if isinstance(got, Response):
        return got
    identity = got[0]
    tailoring.reconcile_all()
    q, sort = q[:80], (sort if sort in apps.SORTS else "ready")
    # 20 to a page, counted over every match (owner request, 2026-10-01); the
    # list used to stop at the first 100.
    per = APPLICATIONS_PER_PAGE
    total = apps.count_for(identity["id"], state=state, q=q)
    pages = max(1, -(-total // per))
    page_n = min(max(1, int(page) if page.isdigit() else 1), pages)
    rows = apps.list_for(identity["id"], state=state, q=q, sort=sort, limit=per, offset=(page_n - 1) * per)

    def page_url(n: int) -> str:
        params = {k: v for k, v in (("q", q), ("state", state), ("sort", "" if sort == "ready" else sort)) if v}
        if n > 1:
            params["page"] = n
        return "/workspace/applications" + ("?" + urlencode(params) if params else "")

    return _render(request, "workspace/applications.html", identity, {
        "outreach_summary": outreach.summary(identity["id"]), "followups_due": outreach.due_count(identity["id"]),
        "rows": rows, "state": state, "q": q, "sort": sort, "state_choices": states.STATES, "counts": apps.counts(identity["id"]),
        "ready_total": sum(apps.counts(identity["id"]).get(s, 0) for s in states.READY_TO_APPLY),
        "notice": notice[:300], "notice_tone": "error" if tone == "error" else "ok", "total": total, "page": page_n, "pages": pages,
        "first": (page_n - 1) * per + 1 if total else 0, "last": (page_n - 1) * per + len(rows),
        "prev_url": page_url(page_n - 1) if page_n > 1 else None,
        "next_url": page_url(page_n + 1) if page_n < pages else None})


# Before /workspace/applications/{app_id}, which would read "start" as an id.
@router.get("/workspace/applications/start", name="ws_start_drafts")
async def start_drafts_page(request: Request, ids: str = ""):
    """Which drafts, and with which run settings, before any paid run starts."""
    got = _need(request, "application_queue")
    if isinstance(got, Response):
        return got
    identity = got[0]
    drafts = apps.list_for(identity["id"], state="draft_created", limit=tailoring.MAX_BULK)
    wanted = {i for i in ids.split(",") if i}
    if wanted:
        drafts = [a for a in drafts if a["id"] in wanted]
    if not drafts:
        return RedirectResponse("/workspace/applications?notice=" + quote("There are no drafts to start."), status_code=303)
    return _render(request, "workspace/start_drafts.html", identity, {"drafts": drafts, "settings_open": True,
                   "key": tailoring.key_ready(request, identity, [a["base_resume_slug"] for a in drafts])})


# --- jobs added by hand (2026-10-19) ---------------------------------------------------------------
# A job found outside Job Portal (LinkedIn, a recruiter email, a company site): paste the
# description and the apply link, add as many as needed, and save them as drafts. Nothing is
# tailored here; the drafts wait on the Start page like any other. Registered before
# /workspace/applications/{app_id} so "new" is never read as an application id.

ADD_MIN_DESCRIPTION = 200


def _add_rows(form) -> list[dict]:
    """The submitted job cards, in order, with blank ones dropped."""
    cols = {k: form.getlist(k) for k in ("url", "employer", "title", "location", "description")}
    n = max((len(v) for v in cols.values()), default=0)
    rows = []
    for i in range(n):
        r = {k: (str(cols[k][i]) if i < len(cols[k]) else "").strip() for k in cols}
        if any(r.values()):
            rows.append(r)
    return rows


def _add_errors(row: dict) -> str | None:
    if len(row["description"]) < ADD_MIN_DESCRIPTION:
        return "Paste the full job description (a few paragraphs), so Tailorbird has something to tailor against."
    _job, reason = snapshots.clean_job({"source_url": row["url"], "employer": row["employer"], "title": row["title"],
                                        "location": row["location"], "description": row["description"]})
    return reason


def _add_page(request, identity, rows=None, errors=None, error="", resume=""):
    options = tailoring.resume_options(identity["id"])
    return _render(request, "workspace/add_jobs.html", identity, {
        "rows": rows or [{"url": "", "employer": "", "title": "", "location": "", "description": ""}],
        "errors": errors or {}, "error": error, "options": options, "resume": resume,
        "tb_active": tailoring.linked_account(identity["id"]) is not None, "max_jobs": tailoring.MAX_BULK},
        status=400 if (error or errors) else 200)


@router.get("/workspace/applications/new", name="ws_add_jobs")
async def add_jobs_page(request: Request):
    got = _need(request, "application_queue")
    if isinstance(got, Response):
        return got
    # Prefill from the address (2026-10-27): an iPhone share shortcut, or any link,
    # can open this page as /workspace/applications/new?url=...&title=... Only an
    # http(s) link is taken; everything is trimmed to the form's own limits.
    q = request.query_params
    url = (q.get("url") or "").strip()
    if not re.match(r"https?://", url, re.I):
        url = ""
    row = {"url": url[:2000], "employer": (q.get("employer") or "").strip()[:160], "title": (q.get("title") or "").strip()[:200],
           "location": (q.get("location") or "").strip()[:200], "description": (q.get("description") or "").strip()[:20000]}
    return _add_page(request, got[0], [row] if any(row.values()) else None)


@router.post("/workspace/applications/new")
async def add_jobs_save(request: Request, csrf: str = Form("")):
    got = _need(request, "application_queue")
    if isinstance(got, Response):
        return got
    identity = got[0]
    _csrf(request, csrf)
    form = await request.form()
    rows = _add_rows(form)
    resume = str(form.get("resume") or "")
    options = {o["slug"]: o["label"] for o in tailoring.resume_options(identity["id"])}
    if not rows:
        return _add_page(request, identity, error="Add at least one job.", resume=resume)
    if len(rows) > tailoring.MAX_BULK:
        return _add_page(request, identity, rows, error=f"Save up to {tailoring.MAX_BULK} jobs at a time.", resume=resume)
    if resume not in options:
        return _add_page(request, identity, rows, error="Choose the base resume for these jobs.", resume=resume)
    errors = {i: e for i, r in enumerate(rows) if (e := _add_errors(r))}
    if errors:
        return _add_page(request, identity, rows, errors, "Fix the highlighted jobs; nothing was saved yet.", resume)
    created, duplicates = 0, 0
    for r in rows:
        job = {"source_url": r["url"], "employer": r["employer"], "title": r["title"], "location": r["location"],
               "description": r["description"]}
        iid = apps.stage_intake(identity["id"], "workspace", job)
        result = apps.create_from_intake(identity["id"], iid, resume, options[resume], note="Added by hand in Workspace")
        if result["status"] == "created":
            created += 1
        else:
            duplicates += 1
    parts = [f"{created} draft{'s' if created != 1 else ''} saved"]
    if duplicates:
        parts.append(f"{duplicates} already in your applications with this resume")
    parts.append("Start tailoring them when you are ready")
    return RedirectResponse("/workspace/applications?notice=" + quote(". ".join(parts) + "."), status_code=303)


@router.get("/workspace/applications/{app_id}", name="ws_application")
async def application_page(request: Request, app_id: str, dup: int = 0, notice: str = ""):
    got = _need(request, "application_queue")
    if isinstance(got, Response):
        return got
    identity = got[0]
    a = _app_or_404(app_id, identity)
    # The employer's own questions, when their board lets us read the form: a
    # public read that never submits, so the page can ask what the form actually
    # asks instead of Flockara's generic catalogue (owner report, 2026-09-24).
    employer_form = None
    if a["state"] in ("resume_ready", "answers_needed", "ready_for_review", "reviewed"):
        from app.ats import submission as _subm
        try:
            employer_form = await _subm.employer_questions(a, identity)
        except Exception:  # noqa: BLE001 - never cost the person their page
            employer_form = None
    return _detail(request, identity, a, employer_form=employer_form, dup=bool(dup), notice=notice[:300] or None)


@router.get("/workspace/applications/{app_id}/resume.pdf")
async def resume_pdf(request: Request, app_id: str):
    got = _need(request, "application_queue")
    if isinstance(got, Response):
        return got
    a = _app_or_404(app_id, got[0])
    p = tailoring.pdf_path(a)
    if p is None:
        raise HTTPException(status_code=404)
    # A download, not a view (owner request, 2026-10-28): served inline for a day, it
    # opened a tab that then needed its own download. An iPhone shows the download
    # prompt instead, with Save to Files.
    return FileResponse(p, media_type="application/pdf", filename=tailoring.download_name(a),
                        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


def _action(fn):
    """Common shape for every application action: session, flag, CSRF, ownership,
    version check, and a friendly message when someone else changed it first."""
    async def handler(request: Request, app_id: str, version: int = Form(0), csrf: str = Form("")):
        got = _need(request, "application_queue")
        if isinstance(got, Response):
            return got
        identity = got[0]
        _csrf(request, csrf)
        a = _app_or_404(app_id, identity)
        try:
            result = fn(request, identity, a, version)
            if hasattr(result, "__await__"):
                result = await result
        except apps.StaleVersion:
            return _detail(request, identity, apps.get(app_id, identity["id"]),
                           error="This application changed in another tab or window. It has been reloaded.", status=200)
        except states.IllegalTransition:
            return _detail(request, identity, apps.get(app_id, identity["id"]),
                           error="That step is not available for this application right now.")
        if isinstance(result, Response):
            return result
        return RedirectResponse(f"/workspace/applications/{app_id}", status_code=303)
    return handler


async def _tailor(request, identity, a, version):
    res = await tailoring.start(request, identity, a, expected_version=version)
    if not res["ok"] and res["code"] not in ("already_queued",):
        return _detail(request, identity, apps.get(a["id"], identity["id"]), error=res["message"])


def _cancel(request, identity, a, version):
    tailoring.cancel(a, expected_version=version)


def _archive(request, identity, a, version):
    apps.archive(a["id"], identity["id"], version)


def _reopen(request, identity, a, version):
    apps.reopen(a["id"], identity["id"], version)


def _withdraw(request, identity, a, version):
    apps.transition(a["id"], "withdrawn", expected_version=version, actor="user", kind="withdrawn")


def _review(request, identity, a, version):
    readiness.mark_reviewed(a, expected_version=version)


def _submitted(request, identity, a, version):
    readiness.mark_submitted_elsewhere(a, expected_version=version)
    # Straight on to the next one whose resume is ready (owner request, 2026-09-30).
    done = f"Marked {a['title']} at {a['employer']} as submitted."
    nxt = apps.next_ready(identity["id"], a["id"])
    if nxt is None:
        return RedirectResponse("/workspace/applications?" + urlencode({"notice": done + " Nothing else is ready to apply."}),
                                status_code=303)
    return RedirectResponse(f"/workspace/applications/{nxt['id']}?" + urlencode({"notice": done + " Here is the next one."}),
                            status_code=303)


for _name, _fn in (("tailor", _tailor), ("cancel", _cancel), ("archive", _archive), ("reopen", _reopen),
                   ("withdraw", _withdraw), ("review", _review), ("submitted", _submitted)):
    router.add_api_route(f"/workspace/applications/{{app_id}}/{_name}", _action(_fn), methods=["POST"],
                         name=f"ws_{_name}", include_in_schema=False)


# --- outreach (2026-11-03) ---------------------------------------------------------------------------------
# Not state changes, so no version check: logging who you contacted never conflicts with tailoring or submitting.

@router.post("/workspace/applications/{app_id}/outreach", name="ws_outreach_log")
async def outreach_log(request: Request, app_id: str, csrf: str = Form(""), person: str = Form(""),
                       channel: str = Form("linkedin"), note: str = Form(""), sent_on: str = Form("")):
    got = _need(request, "application_queue")
    if isinstance(got, Response):
        return got
    identity = got[0]
    _csrf(request, csrf)
    a = _app_or_404(app_id, identity)
    try:
        when = date.fromisoformat(sent_on) if sent_on else None
    except ValueError:
        return _detail(request, identity, a, error="That date doesn't look right.", status=400)
    try:
        row = outreach.log(a, identity["id"], person, channel, note, sent_on=when)
    except ValueError as exc:
        return _detail(request, identity, a, error=str(exc), status=400)
    msg = f"Logged: {outreach.CHANNELS[row['channel']]} to {row['person']}. Follow-up due {row['follow_up_due']}."
    return RedirectResponse(f"/workspace/applications/{app_id}?" + urlencode({"notice": msg}) + "#outreach", status_code=303)


async def _outreach_close(request: Request, app_id: str, outreach_id: str, csrf: str, which: str):
    got = _need(request, "application_queue")
    if isinstance(got, Response):
        return got
    identity = got[0]
    _csrf(request, csrf)
    _app_or_404(app_id, identity)
    fn = outreach.followed_up if which == "followed_up" else outreach.replied
    if fn(outreach_id, app_id, identity["id"]) is None:
        raise HTTPException(status_code=404)
    msg = "Follow-up logged. That's the last one for this person." if which == "followed_up" else "Reply logged."
    return RedirectResponse(f"/workspace/applications/{app_id}?" + urlencode({"notice": msg}) + "#outreach", status_code=303)


@router.post("/workspace/applications/{app_id}/outreach/{outreach_id}/followed-up", name="ws_outreach_followed_up")
async def outreach_followed_up(request: Request, app_id: str, outreach_id: str, csrf: str = Form("")):
    return await _outreach_close(request, app_id, outreach_id, csrf, "followed_up")


@router.post("/workspace/applications/{app_id}/outreach/{outreach_id}/replied", name="ws_outreach_replied")
async def outreach_replied(request: Request, app_id: str, outreach_id: str, csrf: str = Form("")):
    return await _outreach_close(request, app_id, outreach_id, csrf, "replied")


@router.post("/workspace/applications/{app_id}/delete")
async def delete_application(request: Request, app_id: str, csrf: str = Form(""), confirm_text: str = Form("")):
    got = _need(request, "application_queue")
    if isinstance(got, Response):
        return got
    identity = got[0]
    _csrf(request, csrf)
    a = _app_or_404(app_id, identity)
    if confirm_text.strip().lower() != "delete":
        return _detail(request, identity, a, error="Type delete to confirm.")
    apps.delete(app_id, identity["id"])
    return RedirectResponse("/workspace/applications", status_code=303)


@router.post("/workspace/applications/{app_id}/deadline")
async def set_deadline(request: Request, app_id: str, version: int = Form(0), deadline: str = Form(""), csrf: str = Form("")):
    got = _need(request, "application_queue")
    if isinstance(got, Response):
        return got
    identity = got[0]
    _csrf(request, csrf)
    a = _app_or_404(app_id, identity)
    import re
    d = deadline.strip()
    if d and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", d):
        return _detail(request, identity, a, error="Use a date like 2026-10-31.")
    try:
        apps.set_deadline(app_id, identity["id"], version, d or None)
    except apps.StaleVersion:
        return _detail(request, identity, apps.get(app_id, identity["id"]), error="This application changed in another tab. It has been reloaded.")
    return RedirectResponse(f"/workspace/applications/{app_id}", status_code=303)


@router.post("/workspace/applications/{app_id}/answers")
async def save_application_answers(request: Request, app_id: str, csrf: str = Form("")):
    got = _need(request, "screening_profile")
    if isinstance(got, Response):
        return got
    identity = got[0]
    _csrf(request, csrf)
    a = _app_or_404(app_id, identity)
    form = await request.form()
    if int(form.get("version") or 0) != a["version"] and a["state"] != "reviewed":
        pass   # answers are additive and versioned per key; the state check below guards review
    for key in form.keys():
        if key.startswith("ans_") and key[4:] in screening.CATALOG:
            v = str(form.get(key) or "")
            if v.strip():
                try:
                    screening.set_application_answer(app_id, key[4:], v)
                except ValueError:
                    pass
    fresh = apps.get(app_id, identity["id"])
    readiness.refresh(fresh)
    return RedirectResponse(f"/workspace/applications/{app_id}?notice=" + quote("Answers saved.") + "#answers", status_code=303)


@router.post("/workspace/applications/{app_id}/form-answers")
async def save_employer_form_answers(request: Request, app_id: str, csrf: str = Form("")):
    """Save answers against the employer's current, normalized form fields.

    Choice values are constrained to the values published by the employer. A
    changed or unknown field id is ignored rather than being attached to a
    different question.
    """
    got = _need(request, "application_queue")
    if isinstance(got, Response):
        return got
    identity = got[0]
    _csrf(request, csrf)
    a = _app_or_404(app_id, identity)
    if a["state"] in states.TERMINAL_FOR_EDITS:
        return RedirectResponse(f"/workspace/applications/{app_id}?notice=" + quote("This application is no longer editable."), status_code=303)

    from app.ats import submission
    cached = submission._load_form(app_id)
    if cached is None:
        return RedirectResponse(f"/workspace/applications/{app_id}?notice=" + quote("The employer's form could not be loaded. Refresh and try again.") + "#answers", status_code=303)
    form = await request.form()
    if str(form.get("form_version") or "") != cached[0].version:
        return RedirectResponse(f"/workspace/applications/{app_id}?notice=" + quote("The employer's questions changed. Review the refreshed form before saving.") + "#answers", status_code=303)
    for field in cached[0].fields:
        if field.voluntary or field.group == "compliance" or screening.is_sensitive_label(field.label) or field.type in (submission.FieldType.FILE, submission.FieldType.CONSENT,
                                              submission.FieldType.VOLUNTARY_DEMOGRAPHIC, submission.FieldType.UNKNOWN):
            continue
        if field.type in (submission.FieldType.SINGLE_SELECT, submission.FieldType.MULTI_SELECT) and not field.options:
            continue
        if form.get(f"clear_{field.id}") == "1":
            submission._drop_values(app_id, [field.id])
            continue
        name = f"val_{field.id}"
        if name not in form:
            continue
        if field.type == submission.FieldType.MULTI_SELECT:
            value = [str(v) for v in form.getlist(name) if str(v)]
            allowed = {str(option[1]) for option in field.options}
            if value and (len(value) > len(allowed) or set(value) - allowed):
                continue
            if not value:
                continue
        elif field.type == submission.FieldType.BOOLEAN:
            raw = str(form.get(name) or "").lower()
            if raw not in ("true", "false"):
                continue
            value = raw == "true"
        else:
            value = str(form.get(name) or "").strip()
            if not value:
                continue
            if field.options and value not in {str(option[1]) for option in field.options}:
                continue
            if len(value) > 10_000:
                continue
            if field.type == submission.FieldType.EMAIL and not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value):
                continue
            if field.type == submission.FieldType.PHONE:
                digits = re.sub(r"\D", "", value)
                if not re.fullmatch(r"[+()\d\s.\-]{7,32}", value) or not 7 <= len(digits) <= 15:
                    continue
            if field.type == submission.FieldType.URL:
                parsed = urlsplit(value)
                if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
                    continue
            if field.type == submission.FieldType.NUMBER and not re.fullmatch(r"-?\d+(?:\.\d+)?", value):
                continue
            if field.type == submission.FieldType.DATE and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                continue
            if field.type == submission.FieldType.DATE:
                try:
                    date.fromisoformat(value)
                except ValueError:
                    continue
        submission.save_value(app_id, field.id, value, source="user", fingerprint=field.fingerprint())
    return RedirectResponse(f"/workspace/applications/{app_id}?notice=" + quote("Employer form answers saved.") + "#answers", status_code=303)


@router.post("/workspace/applications/{app_id}/version")
async def new_version(request: Request, app_id: str, resume: str = Form(""), csrf: str = Form("")):
    """Create another version of the same job: a fresh snapshot and application."""
    got = _need(request, "application_queue")
    if isinstance(got, Response):
        return got
    identity = got[0]
    _csrf(request, csrf)
    a = _app_or_404(app_id, identity)
    options = {o["slug"]: o["label"] for o in tailoring.resume_options(identity["id"])}
    if resume not in options:
        return _detail(request, identity, a, error="Choose one of your resumes.")
    snap = snapshots.get(a["snapshot_id"])
    job = {k: snap[k] for k in ("source_url", "ats_provider", "ats_job_id", "employer", "title", "location", "workplace_type",
                                "salary_text", "original_description", "source_updated_at")}
    iid = apps.stage_intake(identity["id"], "workspace", job)
    res = apps.create_from_intake(identity["id"], iid, resume, options[resume], force_new=True)
    return RedirectResponse(f"/workspace/applications/{res['application']['id']}", status_code=303)


# --- intake from Job Portal ----------------------------------------------------------------------

@router.get("/workspace/intake/bulk", name="ws_intake_bulk")
async def intake_bulk_page(request: Request, ids: str = ""):
    got = _need(request, "application_queue")
    if isinstance(got, Response):
        return got
    identity = got[0]
    jobs = _bulk_jobs(identity, ids)
    if not jobs:
        raise HTTPException(status_code=404)
    options = tailoring.resume_options(identity["id"])
    return _render(request, "workspace/bulk_intake.html", identity, {
        "jobs": jobs, "ids": ",".join(j["id"] for j in jobs), "options": options,
        "tb_active": tailoring.linked_account(identity["id"]) is not None,
        "estimates": _estimates(identity, options, [apps.get_intake(j["id"], identity["id"])["job"] for j in jobs])})


def _bulk_jobs(identity: dict, ids: str) -> list[dict]:
    out = []
    for iid in [i for i in ids.split(",") if i][:tailoring.MAX_BULK]:
        it = apps.get_intake(iid, identity["id"])
        if it is None:
            continue
        job, _r = snapshots.clean_job(it["job"])
        if job:
            out.append({"id": iid, "job": job, "consumed": bool(it["consumed_at"]), "expired": it["expired"]})
    return out


@router.post("/workspace/intake/bulk/confirm")
async def intake_bulk_confirm(request: Request, csrf: str = Form("")):
    got = _need(request, "application_queue")
    if isinstance(got, Response):
        return got
    identity = got[0]
    _csrf(request, csrf)
    form = await request.form()
    chosen = [v for k, v in form.multi_items() if k == "pick"][:tailoring.MAX_BULK]
    resume = str(form.get("resume") or "")
    options = {o["slug"]: o["label"] for o in tailoring.resume_options(identity["id"])}
    all_ids = str(form.get("ids") or "")
    jobs = _bulk_jobs(identity, all_ids)
    if resume not in options or not chosen:
        return _render(request, "workspace/bulk_intake.html", identity, {
            "jobs": jobs, "ids": all_ids, "options": [{"slug": k, "label": v} for k, v in options.items()], "tb_active": bool(options),
            "error": "Choose a resume and at least one job."})
    created, existing = [], []
    for iid in chosen:
        try:
            r = apps.create_from_intake(identity["id"], iid, resume, options[resume])
        except (apps.NotFound, ValueError):
            continue
        (created if r["status"] == "created" else existing).append(r["application"])
    results = await tailoring.start_many(request, identity, created, settings=_run_settings(form)) if created else {}
    started = sum(1 for r in results.values() if r["ok"])
    parts = [f"{len(created)} added"]
    if existing:
        parts.append(f"{len(existing)} already in your applications")
    if created and started == len(created):
        parts.append("Tailorbird is working on them")
    elif created:
        why = next((r["message"] for r in results.values() if not r["ok"]), "")
        parts.append(f"tailoring has not started: {why}")
    return RedirectResponse("/workspace/applications?notice=" + quote(". ".join(parts) + "."), status_code=303)


@router.post("/workspace/applications/start-all")
async def start_all_drafts(request: Request, csrf: str = Form("")):
    got = _need(request, "application_queue")
    if isinstance(got, Response):
        return got
    identity = got[0]
    _csrf(request, csrf)
    form = await request.form()
    picked = set(form.getlist("pick"))
    drafts = [a for a in apps.list_for(identity["id"], state="draft_created", limit=tailoring.MAX_BULK) if a["id"] in picked]
    if not drafts:
        return RedirectResponse("/workspace/applications?tone=error&notice=" + quote("Nothing was ticked, so nothing started."), status_code=303)
    results = await tailoring.start_many(request, identity, drafts, settings=_run_settings(form))
    ok = sum(1 for r in results.values() if r["ok"])
    # A refusal must never read like a start (owner report, 2026-10-02: "Open Tailorbird, unlock your API key,
    # then come back and start tailoring" showed in the green success box and looked like a run had begun).
    failed = len(results) - ok
    if ok:
        msg = f"Tailoring started for {ok} application{'s' if ok != 1 else ''}." + (
            f" {failed} did not start: {next(r['message'] for r in results.values() if not r['ok'])}" if failed else "")
    else:
        msg = "Nothing started. " + next((r["message"] for r in results.values()), "")
    return RedirectResponse("/workspace/applications?" + ("tone=error&" if failed else "") + "notice=" + quote(msg.strip()), status_code=303)


@router.get("/workspace/intake/{intake_id}", name="ws_intake")
async def intake_page(request: Request, intake_id: str):
    got = _need(request, "application_queue")
    if isinstance(got, Response):
        return got
    identity = got[0]
    intake = apps.get_intake(intake_id, identity["id"])
    if intake is None:
        raise HTTPException(status_code=404)
    job, _reason = snapshots.clean_job(intake["job"])
    options = tailoring.resume_options(identity["id"])
    return _render(request, "workspace/intake.html", identity, {
        "intake": intake, "job": job, "options": options, "tb_active": tailoring.linked_account(identity["id"]) is not None,
        "estimates": _estimates(identity, options, [intake["job"]])})


# What the Run settings panel on a confirm page can change. Everything absent
# keeps the server default, which is what every Workspace run used before the
# panel existed (owner report, 2026-09-24: the page had no settings at all and
# the defaults, high effort with a rescore pass, were invisible).
RUN_SETTING_KEYS = ("effort", "scoring", "processing_mode", "cache_choice")


def _run_defaults() -> dict:
    """What a run uses when the person changes nothing, for the panel to show."""
    from app import panel
    d = panel.defaults()
    return {"effort": d["effort"], "rescore": tailoring.WORKSPACE_SCORING_DEFAULT == panel.SCORE_BOTH}


def _run_settings(form) -> dict:
    out = {}
    for key in RUN_SETTING_KEYS:
        value = str(form.get(key) or "").strip()
        if value:
            out[key] = value
    return out


def _estimates(identity: dict, options: list[dict], raw_jobs: list[dict]) -> dict:
    """Cost estimate per resume option for the confirm pages (never breaks the page)."""
    try:
        acct = tailoring.linked_account(identity["id"])
        if acct is None:
            return {}
        from app.intelligence import tailor as fit_tailor
        jobs = []
        for raw in raw_jobs:
            clean, _ = snapshots.clean_job(raw)
            if clean:
                jobs.append({"title": clean["title"], "description": clean["normalized_description"],
                             "source_ref": raw.get("source_ref"), "source_content_hash": clean.get("source_content_hash")})
        return fit_tailor.workspace_estimate(acct["slug"], [o["slug"] for o in options], jobs)
    except Exception:  # noqa: BLE001
        return {}


@router.post("/workspace/intake/{intake_id}/confirm")
async def intake_confirm(request: Request, intake_id: str, resume: str = Form(""), another: str = Form(""),
                         csrf: str = Form(""), effort: str = Form(""), scoring: str = Form(""),
                         processing_mode: str = Form(""), cache_choice: str = Form("")):
    got = _need(request, "application_queue")
    if isinstance(got, Response):
        return got
    identity = got[0]
    _csrf(request, csrf)
    options = {o["slug"]: o["label"] for o in tailoring.resume_options(identity["id"])}
    intake = apps.get_intake(intake_id, identity["id"])
    if intake is None:
        raise HTTPException(status_code=404)
    job, _r = snapshots.clean_job(intake["job"])
    if resume not in options:
        return _render(request, "workspace/intake.html", identity, {
            "intake": intake, "job": job, "options": list(map(lambda k: {"slug": k, "label": options[k]}, options)),
            "tb_active": bool(options), "error": "Choose one of your resumes."})
    try:
        res = apps.create_from_intake(identity["id"], intake_id, resume, options[resume], force_new=bool(another))
    except apps.NotFound:
        return _render(request, "workspace/notice.html", identity, {
            "title": "That request expired", "message": "Go back to Job Portal and press Tailor and add to queue again."}, 410)
    a = res["application"]
    if res["status"] == "duplicate":
        return RedirectResponse(f"/workspace/applications/{a['id']}?dup=1", status_code=303)
    if res["status"] == "created":
        result = await tailoring.start(request, identity, a, expected_version=a["version"],
                                       settings=_run_settings({"effort": effort, "scoring": scoring,
                                                               "processing_mode": processing_mode, "cache_choice": cache_choice}))
        if not result["ok"]:
            return RedirectResponse(f"/workspace/applications/{a['id']}?notice=" + quote(result["message"]), status_code=303)
    return RedirectResponse(f"/workspace/applications/{a['id']}", status_code=303)


# --- screening Q&A -----------------------------------------------------------------------------------

@router.get("/workspace/screening", name="ws_screening")
async def screening_page(request: Request, notice: str = "", at: str = ""):
    got = _need(request, "screening_profile")
    if isinstance(got, Response):
        return got
    identity = got[0]
    entries = screening.profile(identity["id"])
    groups = [{"key": k, "title": t, "help": h, "entries": [e for e in entries if e["category"] == k]}
              for k, t, h in screening.CATEGORIES]
    done = sum(1 for e in entries if e["needed"] and e["category"] in screening.PROFILE_CATEGORIES and e["saved"] and not e["stale"])
    total = sum(1 for e in entries if e["needed"] and e["category"] in screening.PROFILE_CATEGORIES)
    return _render(request, "workspace/screening.html", identity, {"groups": groups, "done": done, "total": total, "notice": notice, "at": at})


def _back_to(key: str, notice: str) -> RedirectResponse:
    """Back to the answer just saved, open and in view, instead of the top of a long page."""
    k = key if re.fullmatch(r"[a-z0-9_]{1,40}", key or "") else ""
    return RedirectResponse(f"/workspace/screening?notice={quote(notice)}" + (f"&at={k}#q-{k}" if k else ""), status_code=303)


@router.post("/workspace/screening/save")
async def screening_save(request: Request, key: str = Form(""), value: str = Form(""), version: int = Form(0),
                         csrf: str = Form("")):
    got = _need(request, "screening_profile")
    if isinstance(got, Response):
        return got
    identity = got[0]
    _csrf(request, csrf)
    try:
        screening.set_answer(identity["id"], key, value, expected_version=version or None)
    except KeyError:
        raise HTTPException(status_code=404)
    except ValueError:
        return _back_to(key, "That answer cannot be saved here.")
    except LookupError:
        return _back_to(key, "That answer changed in another tab. Reloaded.")
    readiness.refresh_identity(identity["id"])
    return _back_to(key, "Saved.")


@router.post("/workspace/screening/confirm")
async def screening_confirm(request: Request, key: str = Form(""), csrf: str = Form("")):
    got = _need(request, "screening_profile")
    if isinstance(got, Response):
        return got
    _csrf(request, csrf)
    screening.confirm_reviewed(got[0]["id"], key)
    readiness.refresh_identity(got[0]["id"])
    return _back_to(key, "Marked as reviewed today.")


@router.post("/workspace/screening/delete")
async def screening_delete(request: Request, key: str = Form(""), csrf: str = Form("")):
    got = _need(request, "screening_profile")
    if isinstance(got, Response):
        return got
    _csrf(request, csrf)
    screening.delete_answer(got[0]["id"], key)
    readiness.refresh_identity(got[0]["id"])
    return _back_to(key, "Deleted.")


@router.get("/workspace/screening/export")
async def screening_export(request: Request):
    got = _need(request, "screening_profile")
    if isinstance(got, Response):
        return got
    return Response(json.dumps(screening.export(got[0]["id"]), indent=2), media_type="application/json",
                    headers={"Content-Disposition": 'attachment; filename="flockara-screening-answers.json"',
                             "Cache-Control": "no-store"})


@router.get("/workspace/screening/history/{key}", name="ws_screening_history")
async def screening_history(request: Request, key: str):
    got = _need(request, "screening_profile")
    if isinstance(got, Response):
        return got
    if key not in screening.CATALOG:
        raise HTTPException(status_code=404)
    return _render(request, "workspace/history.html", got[0], {"spec": screening.CATALOG[key],
                                                                "rows": screening.history(got[0]["id"], key)})


# --- resumes and jobs -------------------------------------------------------------------------------------

TAILORED_SHOWN = 40


@router.get("/workspace/resumes", name="ws_resumes")
async def resumes_page(request: Request):
    got = _need(request, "workspace_navigation")
    if isinstance(got, Response):
        return got
    identity = got[0]
    # The tailored PDFs too (2026-10-27), newest first, so a phone can pull up the
    # resume sent to any job without opening each application.
    tailored = []
    for a in apps.list_for(identity["id"], sort="newest", limit=200):
        if len(tailored) < TAILORED_SHOWN and a.get("tailored_pdf") and tailoring.pdf_path(a):
            tailored.append(a)
    return _render(request, "workspace/resumes.html", identity, {
        "options": tailoring.resume_options(identity["id"]), "tb_active": tailoring.linked_account(identity["id"]) is not None,
        "tailored": tailored})


@router.get("/workspace/jobs", name="ws_jobs")
async def jobs_redirect(request: Request):
    got = _need(request, "workspace_navigation")
    if isinstance(got, Response):
        return got
    return RedirectResponse(f"{settings.JOBPORTAL_ORIGIN}/auth/flockara/start?next=/jobs", status_code=303)


# --- signed intake API (Job Portal to Flockara) ------------------------------------------------------------

def _verify(request: Request, body: bytes) -> bool:
    secret = oauth.derive_secret("workspace")
    ts, sig = request.headers.get("x-flockara-timestamp", ""), request.headers.get("x-flockara-signature", "")
    if not secret or not ts.isdigit() or abs(time.time() - int(ts)) > 120:
        return False
    expected = hmac.new(secret.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, sig)


@router.post("/api/workspace/intake", include_in_schema=False)
async def api_intake(request: Request):
    if flags.mode("application_queue") == "off":
        raise HTTPException(status_code=404)
    body = await request.body()
    if len(body) > 400_000 or not _verify(request, body):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    try:
        data = json.loads(body)
        slug = str(data["legacy_user_id"])
        jobs = data["jobs"] if "jobs" in data else [data["job"]]
        assert isinstance(jobs, list) and 1 <= len(jobs) <= tailoring.MAX_BULK and all(isinstance(j, dict) for j in jobs)
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "bad_request"}, status_code=400)
    if not sec.rate_ok("intake:user", slug, 60, 3600):
        return JSONResponse({"error": "rate_limited"}, status_code=429)
    sec.rate_record("intake:user", slug)
    owner = id_store.link_owner("jobportal", slug)
    ident = id_store.get_identity(owner) if owner else None
    if ident is None or ident["status"] != "active" or id_store.get_access(ident["id"], "jobportal")["status"] != "active":
        return JSONResponse({"error": "not_linked", "connect_url": f"{settings.FLOCKARA_ORIGIN}/connect?source=jobportal"}, status_code=403)
    for job in jobs:
        clean, reason = snapshots.clean_job(job)
        if clean is None:
            return JSONResponse({"error": "invalid_job", "message": reason}, status_code=422)
    ids = [apps.stage_intake(ident["id"], "jobportal", job) for job in jobs]
    url = (f"{settings.FLOCKARA_ORIGIN}/workspace/intake/{ids[0]}" if len(ids) == 1
           else f"{settings.FLOCKARA_ORIGIN}/workspace/intake/bulk?ids={','.join(ids)}")
    return JSONResponse({"intake_id": ids[0], "intake_ids": ids, "url": url}, headers={"Cache-Control": "no-store"})
