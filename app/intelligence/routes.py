"""Routes for fit intelligence:

* `POST /api/workspace/fit/enrich` - signed server to server call from Job
  Portal after a search or when a job is opened. It answers at once: cached
  reviews come back inline, eligible missing ones are queued for the arq worker,
  everything else is reported ineligible or off with a reason. Job Portal's page
  never waits on a model call.
* `POST /account/fit-analysis` - the account's automatic review setting.
"""

from __future__ import annotations

import hashlib
import json
import logging

from fastapi import APIRouter, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse

from app import auth, queue
from app.identity import security as sec, store as id_store
from app.intelligence import access, config, eligibility, store

router = APIRouter()             # site root, beside the other /api/workspace routes
account_router = APIRouter()     # under /tailorbird, beside the account dashboard
_log = logging.getLogger("tailorbird.intelligence.routes")

MAX_CANDIDATES = 25
MAX_JOB_CHARS = 15_000
MAX_RESUME_CHARS = 60_000
OFF_REASONS = {"not_opted_in", "no_key", "disabled", "not_linked", "daily_cap_reached", "globally_capped",
               "provider_unavailable"}


async def enqueue_reviews(keys: list[str], api_key: str | None, *, priority: str = "search") -> bool:
    """One job on the fit queue for this batch of keys (never the tailoring
    queue). Selected jobs jump ahead of search checks: arq takes the lowest
    score first, and a selected job's score is an hour earlier. The key travels
    wrapped (queue.Secret) only when it came from a live session; otherwise the
    fit worker loads the account's consented background key itself."""
    if not keys:
        return True
    from datetime import datetime, timedelta
    job_id = "fitai:" + hashlib.sha256("|".join(sorted(keys)).encode()).hexdigest()[:40]
    when = datetime.now() - timedelta(hours=1) if priority == "selected" else None
    try:
        pool = await queue.get_pool()
        await pool.enqueue_job("verify_fits", keys, queue.Secret(api_key) if api_key else None, _job_id=job_id,
                               _queue_name=config.fit_queue_name(), **({"_defer_until": when} if when else {}))
        for k in keys:
            store.event("queued", trigger=priority)
        return True
    except Exception:  # noqa: BLE001
        _log.warning("could not queue %d fit verification(s)", len(keys))
        for k in keys:
            store.fail(k, "could not queue the verification")
        return False


def _all(candidates, status, reason, state=None):
    return {"results": [{"posting_id": c.get("posting_id"), "status": status, "reason": reason} for c in candidates],
            "state": state or reason}


@router.post("/api/workspace/fit/enrich", include_in_schema=False)
async def api_fit_enrich(request: Request):
    """Job Portal offers a search's ranked pairs (or one opened job). Answers at
    once: cached verifications inline, eligible ones queued, the rest reported
    with a reason, plus the account's verification state for the page banner."""
    from app.workspace.routes import _verify          # the intake API's signature check, same secret
    from app.workspace import tailoring
    body = await request.body()
    if len(body) > 1_500_000 or not _verify(request, body):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    try:
        data = json.loads(body)
        jp_slug = str(data["legacy_user_id"])
        trigger = str(data.get("trigger") or "")
        resume_text = str(data.get("resume_text") or "")[:MAX_RESUME_CHARS]
        rv = str(data["resume_version"])
        prefs = data.get("preferences") if isinstance(data.get("preferences"), dict) else {}
        candidates = [c for c in data["candidates"] if isinstance(c, dict)][:MAX_CANDIDATES]
        assert trigger in ("search", "detail") and resume_text.strip() and rv
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "bad_request"}, status_code=400)
    if not sec.rate_ok("fitreview:user", jp_slug, 240, 3600):
        return JSONResponse({"error": "rate_limited"}, status_code=429)
    sec.rate_record("fitreview:user", jp_slug)

    owner = id_store.link_owner("jobportal", jp_slug)
    ident = id_store.get_identity(owner) if owner else None
    if ident is None or ident["status"] != "active":
        return JSONResponse(_all(candidates, "off", "not_linked"))
    acct = tailoring.linked_account(ident["id"])
    if acct is None:
        return JSONResponse(_all(candidates, "off", "not_linked"))
    slug = acct["slug"]
    if not access.enabled_for_account(slug):
        return JSONResponse(_all(candidates, "off", "disabled"))

    state = access.health(slug)
    auto = access.auto_on(slug)
    key = access.own_key(slug) if auto or trigger not in config.speculative_triggers() else None
    engine = str(data.get("engine_version") or "")
    results, to_queue = [], []
    priority = "selected" if trigger == "detail" else "search"
    for c in sorted(candidates, key=lambda c: (c.get("rank") is None, c.get("rank") or 0)):
        try:
            pid = int(c["posting_id"])
            jh = str(c["job_hash"])
        except (KeyError, TypeError, ValueError):
            continue
        k = store.cache_key(slug, rv, jh, engine, config.model(), schema_version=config.prompt_version())
        row = store.get(k)
        if row and row["status"] == "completed":
            store.event("cache_hit", account_slug=slug, trigger=trigger)
            results.append({"posting_id": pid, "status": "completed", "fit": store.result(row)})
            continue
        if row and row["status"] in ("queued", "running"):
            results.append({"posting_id": pid, "status": "pending"})
            continue
        d = eligibility.decide({"ok": True}, trigger, rank=c.get("rank"), auto_on=auto, has_key=bool(key),
                               relative_score=c.get("relative_score") if isinstance(c.get("relative_score"), (int, float)) else None)
        if d.eligible and state in ("daily_cap_reached", "globally_capped", "provider_unavailable"):
            d = eligibility.Decision(False, state)
        if not d.eligible:
            results.append({"posting_id": pid, "status": "off" if d.reason in OFF_REASONS else "ineligible",
                            "reason": d.reason})
            if d.reason in ("daily_cap_reached", "globally_capped"):
                store.event("skipped_budget", account_slug=slug, trigger=trigger, detail=d.reason)
            elif d.reason == "no_key":
                store.event("skipped_key", account_slug=slug, trigger=trigger)
            continue
        state_q = store.enqueue(k, account_slug=slug, trigger=trigger, source="jobportal", source_ref=str(pid),
                                jp_user=jp_slug, resume_version=rv, job_hash=jh, engine_version=engine,
                                model=config.model(), priority=priority,
                                inputs={"resume_text": resume_text, "preferences": prefs, "posting_id": pid,
                                        "title": str(c.get("title") or "")[:300]})
        if state_q == "new":
            to_queue.append(k)
            results.append({"posting_id": pid, "status": "pending"})
        elif state_q == "completed":
            results.append({"posting_id": pid, "status": "completed", "fit": store.result(store.get(k))})
        elif state_q == "failed":
            results.append({"posting_id": pid, "status": "failed", "reason": "gave_up"})
        else:
            results.append({"posting_id": pid, "status": "pending"})
    session_key = None
    if to_queue:
        from app import session_store
        session_key = session_store.find_account_key(slug)       # only a live session key needs to travel
        if not await enqueue_reviews(to_queue, session_key, priority=priority):
            for r in results:
                if r["status"] == "pending":
                    r.update({"status": "failed", "reason": "queue_unavailable"})
    return JSONResponse({"results": results, "state": state}, headers={"Cache-Control": "no-store"})


@router.post("/api/workspace/fit/resumes", include_in_schema=False)
async def api_fit_resumes(request: Request):
    """Signed call from Job Portal: the structured resumes granted to the linked
    Tailorbird account (never an admin's view of everyone's), so a Job Portal
    search can use exactly the resume tailoring uses. Job Portal renders it with
    the same profile_text() the fit engine reads, which makes the resume
    version, and so the cached AI review, identical in both flows."""
    from app.workspace.routes import _verify
    from app.workspace import tailoring
    from app import resumes
    body = await request.body()
    if len(body) > 10_000 or not _verify(request, body):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    try:
        jp_slug = str(json.loads(body)["legacy_user_id"])
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "bad_request"}, status_code=400)
    if not sec.rate_ok("fitresumes:user", jp_slug, 120, 3600):
        return JSONResponse({"error": "rate_limited"}, status_code=429)
    sec.rate_record("fitresumes:user", jp_slug)
    owner = id_store.link_owner("jobportal", jp_slug)
    ident = id_store.get_identity(owner) if owner else None
    acct = tailoring.linked_account(ident["id"]) if ident and ident["status"] == "active" else None
    if acct is None or not access.enabled_for_account(acct["slug"]):
        return JSONResponse({"resumes": []}, headers={"Cache-Control": "no-store"})
    # The name Tailorbird's own resume picker shows (an admin sees slugs, since
    # several resumes can share one contact name), so both apps agree.
    labels = {o["slug"]: o["label"] for o in tailoring.resume_options(ident["id"])}
    out = []
    for r in resumes.list_for_account(acct["slug"])[:20]:
        try:
            out.append({"slug": r["slug"], "label": labels.get(r["slug"], r["label"]),
                        "resume_json": resumes.load_resume(r["slug"])})
        except KeyError:
            continue
    from app.intelligence import prefs as fit_prefs
    return JSONResponse({"resumes": out, "preferences": fit_prefs.for_identity(ident["id"])},
                        headers={"Cache-Control": "no-store"})


@router.post("/api/workspace/fit/save-resume", include_in_schema=False)
async def api_fit_save_resume(request: Request):
    """Signed call from Job Portal after the person pressed "Save this resume to my
    Flockara profile" on a pasted resume: read it into a structured resume
    (resume_parser, billed to the account's own key) and save it to the linked
    account. Never called without that explicit press."""
    from app.workspace.routes import _verify
    from app.workspace import tailoring
    from app import resumes, resume_parser, usage
    body = await request.body()
    if len(body) > 200_000 or not _verify(request, body):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    try:
        data = json.loads(body)
        jp_slug, text = str(data["legacy_user_id"]), str(data["resume_text"])[:60_000]
        assert len(text.strip()) >= 40
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "bad_request"}, status_code=400)
    owner = id_store.link_owner("jobportal", jp_slug)
    ident = id_store.get_identity(owner) if owner else None
    acct = tailoring.linked_account(ident["id"]) if ident and ident["status"] == "active" else None
    if acct is None:
        return JSONResponse({"error": "not_linked", "message": "Connect a Flockara account first."})
    key = access.own_key(acct["slug"])
    if not key:
        return JSONResponse({"error": "key_locked", "message": "Unlock your API key in Tailorbird first; reading a resume is billed to it."})
    try:
        parsed, cost = resume_parser.parse_resume(text, key)
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "parse_failed", "message": "Tailorbird could not read that resume. Try again."})
    usage.record_resume_parse(acct["slug"], cost, "imported from Job Portal")
    label = (parsed.get("contact") or {}).get("name") or "Imported resume"
    slug = resumes.unique_slug(f"{label} job portal")
    if not resumes.save_resume(slug, parsed, acct["slug"]):
        return JSONResponse({"error": "save_failed", "message": "Could not save it."})
    return JSONResponse({"ok": True, "slug": slug, "label": f"{label} (from Job Portal)"})


@account_router.post("/account/fit-analysis")
async def account_fit_analysis(request: Request, enabled: str = Form("")):
    """Turn automatic AI job fit checks on or off for this account."""
    session = auth.get_session(request)
    if not session:
        return RedirectResponse(request.url_for("login_page"), status_code=303)
    from app import session_store, account_keys
    on = enabled in ("1", "on", "true")
    key = session_store.get_account_key(session.get("session_id")) or (
        account_keys.load(session["slug"]) if account_keys.status(session["slug"]) == "plain" else None)
    access.set_auto(session["slug"], on, key if on else None)
    return RedirectResponse(str(request.url_for("account_dashboard")) + "?section=apikey", status_code=303)
