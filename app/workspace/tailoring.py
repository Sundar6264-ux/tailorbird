"""The bridge between the Workspace and Tailorbird's existing run pipeline.

Starting tailoring creates an ordinary Tailorbird run for one job, exactly as the
intake form would, so billing, the anti fabrication validation, ATS checks and PDF
rendering are all the existing, tested code. The Workspace then follows the run:
reconcile() reads the run's own records and moves the application forward. Nothing
here edits the pipeline or the vendored modules.

The person's own API key is unlocked in their Tailorbird session and never stored,
so the request that starts tailoring must carry that session. Without it the
application waits, with a clear instruction, in the draft state."""

from __future__ import annotations

import json
import random
import re
import secrets
import sqlite3
import uuid
from datetime import datetime
from pathlib import Path

from app import auth, panel, queue, resumes, runs, view_helpers
from app.db import get_connection
from app.identity import events, security as sec, store as id_store
from app.workspace import applications as apps, states

# Workspace runs skip the second scoring pass unless the person turns it on in Run settings (Soma, 2026-11-05:
# "change this to no by default"). It saves one call per job; the Tailorbird intake page keeps the server default.
WORKSPACE_SCORING_DEFAULT = "before_only"

MAX_ATTEMPTS = 5
MAX_BULK = 25
NON_RETRYABLE = {"poor_fit_skipped", "below_fit_floor", "description_too_short", "resume_invalid", "resume_unavailable",
                 "unsupported_claim"}
MESSAGES = {
    "key_needed": "Open Tailorbird, unlock your API key, then come back and start tailoring.",
    "no_tailorbird": "Connect or activate Tailorbird on your Flockara account first.",
    "resume_unavailable": "That resume is no longer available to this account. Choose another version.",
    "resume_invalid": "That resume needs fixing before it can be used. Open it in Tailorbird and check it.",
    "description_too_short": "The job description is too short to tailor against.",
    "enqueue_failed": "We could not start the tailoring service just now. Try again in a moment.",
    "poor_fit_skipped": "This job looked like a poor fit for the chosen resume, so no resume was made.",
    "below_fit_floor": ("This job scored below the fit floor for the chosen resume, so no resume was made and nothing "
                        "was spent on tailoring. Trying again gives the same result; choose another resume instead."),
    "unsupported_claim": ("The tailored resume included a detail that is not in your resume, so it was not used. "
                          "Regenerate it, or correct your base resume."),
    "pipeline_failed": "Tailoring did not finish. You can try again.",
    "run_missing": "The tailoring request was lost. You can try again.",
    "duplicate_jd": "Tailorbird already has a resume for this exact job. Open it in Tailorbird.",
}


def backoff_seconds(attempt: int, *, base: int = 30, cap: int = 1800) -> int:
    """Exponential with jitter: attempt 1 about 30 s, 2 about 60 s, capped at 30 min."""
    return int(min(cap, base * 2 ** (attempt - 1)) * random.uniform(0.5, 1.5))


def linked_account(identity_id: str) -> dict | None:
    link = id_store.get_link(identity_id, "tailorbird")
    if not link or id_store.get_access(identity_id, "tailorbird")["status"] != "active":
        return None
    from app import accounts
    return accounts.session_identity(link["legacy_user_id"])


def resume_options(identity_id: str) -> list[dict]:
    acct = linked_account(identity_id)
    if acct is None:
        return []
    options, _ = view_helpers.resume_options({"slug": acct["slug"], "is_admin": acct["is_admin"]})
    return options


def _stem(snapshot_employer: str, title: str) -> str:
    s = re.sub(r"[^A-Za-z0-9 _.\-]+", " ", f"{snapshot_employer} {title}")
    return re.sub(r"\s+", " ", s).strip()[:60] or "Job"


def _op(conn, app_id: str, key: str, attempt: int) -> str | None:
    op_id = "op_" + uuid.uuid4().hex
    try:
        conn.execute("INSERT INTO workspace_operation (id, application_id, kind, idempotency_key, status, attempt, "
                     "max_attempts, created_at, started_at) VALUES (?, ?, 'tailor', ?, 'queued', ?, ?, ?, ?)",
                     (op_id, app_id, key, attempt, MAX_ATTEMPTS, sec.iso(), sec.iso()))
        return op_id
    except sqlite3.IntegrityError:
        return None


def latest_operation(app_id: str) -> dict | None:
    conn = get_connection()
    try:
        r = conn.execute("SELECT * FROM workspace_operation WHERE application_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
                         (app_id,)).fetchone()
        return dict(r) if r else None
    finally:
        conn.close()


def _finish_op(app_id: str, status: str, category: str | None = None, message: str | None = None) -> None:
    conn = get_connection()
    try:
        nxt = None
        op = conn.execute("SELECT id, attempt FROM workspace_operation WHERE application_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
                          (app_id,)).fetchone()
        if op is None:
            return
        if status == "failed" and category not in NON_RETRYABLE and op["attempt"] < MAX_ATTEMPTS:
            nxt = sec.in_seconds(backoff_seconds(op["attempt"]))
        conn.execute("UPDATE workspace_operation SET status = ?, failure_category = ?, last_error_code = ?, safe_message = ?, "
                     "next_attempt_at = ?, completed_at = ? WHERE id = ?",
                     (status, category, category, message, nxt, sec.iso(), op["id"]))
        conn.commit()
    finally:
        conn.close()


def _fail(application: dict, code: str, note: str = "") -> dict:
    msg = MESSAGES.get(code, MESSAGES["pipeline_failed"])
    _finish_op(application["id"], "failed", code, msg)
    events.record(events.TAILORING_FAILED, identity_id=application["identity_id"], application_id=application["id"], code=code)
    cur = apps.get(application["id"], application["identity_id"])
    return apps.transition(cur["id"], "tailoring_failed", expected_version=None, actor="system", kind="tailoring_failed",
                           note=note or code, last_error_code=code, safe_message=msg)


def can_retry(application: dict) -> tuple[bool, str]:
    """(allowed, reason). Honors the backoff and the attempt cap."""
    op = latest_operation(application["id"])
    if op is None or op["status"] != "failed":
        return True, ""
    if op["failure_category"] in NON_RETRYABLE:
        return False, "Retrying will not help. Choose another resume or create another version."
    if op["attempt"] >= op["max_attempts"]:
        return False, "That was the last automatic attempt. Create another version to start fresh."
    nxt = sec.parse(op["next_attempt_at"])
    if nxt and nxt > sec.now():
        wait = int((nxt - sec.now()).total_seconds()) + 1
        return False, f"Please wait about {wait} seconds before trying again."
    return True, ""


def key_ready(request, identity: dict, resume_slugs) -> str:
    """Whether a run started now would find an API key, checked the way start_many() does: "ok",
    "no_tailorbird", "signin" (no Tailorbird session in this browser) or "locked" (a saved key that is not
    unlocked in this session). Unlocked keys live only in the web process's memory (app/session_store.py),
    so a restart or a new sign-in locks them again; the start page says so before anything is pressed
    (owner report, 2026-10-02: a batch was refused overnight after the web server restarted)."""
    from app import routes as _routes
    acct = linked_account(identity["id"])
    if acct is None:
        return "no_tailorbird"
    tb = auth.get_session(request)
    if not tb or tb.get("slug") != acct["slug"]:
        return "signin"
    return "ok" if any(_routes._resolve_api_key(tb, slug, "") for slug in set(resume_slugs) or {""}) else "locked"


async def start(request, identity: dict, application: dict, *, expected_version: int, settings: dict | None = None) -> dict:
    """Queue tailoring for one application. Returns {"ok": bool, "code": str, "message": str}."""
    return (await start_many(request, identity, [application], versions={application["id"]: expected_version},
                             settings=settings))[application["id"]]


async def start_many(request, identity: dict, application_list: list[dict], versions: dict | None = None,
                     settings: dict | None = None) -> dict[str, dict]:
    """Queue tailoring for several applications as ONE Tailorbird run (one batch, one email).
    Applications that share a base resume go together; each keeps its own job in the run. Returns a result
    dict per application id: {"ok": bool, "code": str, "message": str}."""
    from app import routes as _routes
    import claude_service as cs, resume_store as rs, config as lconfig     # vendored, resolved by app/__init__.py
    from app.workspace.snapshots import MIN_DESCRIPTION

    results: dict[str, dict] = {}

    def refuse(a, code):
        results[a["id"]] = {"ok": False, "code": code, "message": MESSAGES[code]}

    groups: dict[str, list[dict]] = {}
    for a in application_list[:MAX_BULK]:
        groups.setdefault(a["base_resume_slug"], []).append(a)
    for a in application_list[MAX_BULK:]:
        results[a["id"]] = {"ok": False, "code": "too_many", "message": f"Start at most {MAX_BULK} at a time."}
    acct = linked_account(identity["id"])
    allowed = {o["slug"] for o in resume_options(identity["id"])} if acct else set()
    tb = auth.get_session(request)
    for slug, group in groups.items():
        ready = []
        for a in group:
            try:
                states.check(a["state"], "tailoring_queued")
            except states.IllegalTransition:
                results[a["id"]] = {"ok": False, "code": "not_allowed", "message": "This application cannot be tailored right now."}
                continue
            ok, why = can_retry(a)
            if not ok:
                results[a["id"]] = {"ok": False, "code": "backoff", "message": why}
            elif acct is None:
                refuse(a, "no_tailorbird")
            elif slug not in allowed:
                refuse(a, "resume_unavailable")
            elif len(a["normalized_description"]) < MIN_DESCRIPTION:
                refuse(a, "description_too_short")
            else:
                ready.append(a)
        if not ready:
            continue
        resume_json = resumes.load_resume(slug)
        errs, _ = rs.check_master_resume(resume_json)
        if errs:
            for a in ready:
                refuse(a, "resume_invalid")
            continue
        if not tb or tb.get("slug") != acct["slug"]:
            for a in ready:
                refuse(a, "key_needed")
            continue
        api_key = _routes._resolve_api_key(tb, slug, "")
        if not api_key:
            for a in ready:
                refuse(a, "key_needed")
            continue
        queued = []
        for a in ready:
            generation = a["artifact_generation"] + 1
            last = latest_operation(a["id"])
            attempt = last["attempt"] + 1 if (last and a["state"] == "tailoring_failed") else 1
            conn = get_connection()
            try:
                op_id = _op(conn, a["id"], f"tailor:{a['id']}:{generation}", attempt)
                conn.commit()
            finally:
                conn.close()
            if op_id is None:          # the same click again: the first one already queued it
                results[a["id"]] = {"ok": True, "code": "already_queued", "message": "Tailoring is already queued."}
                continue
            try:
                cur = apps.transition(a["id"], "tailoring_queued", expected_version=(versions or {}).get(a["id"], a["version"]),
                                      actor="user", kind="tailoring_requested", artifact_generation=generation,
                                      last_error_code=None, safe_message=None)
            except apps.StaleVersion:
                conn = get_connection(); conn.execute("DELETE FROM workspace_operation WHERE id = ?", (op_id,)); conn.commit(); conn.close()
                results[a["id"]] = {"ok": False, "code": "stale", "message": "This application changed in another tab. Reload and try again."}
                continue
            queued.append(cur)
        if not queued:
            continue
        # `settings` is what the person chose on the confirm page (effort,
        # rescore, processing mode, prompt cache). Anything they did not choose keeps the server default, which
        # is what every Workspace run used before the panel existed.
        chosen = dict(settings or {})
        chosen.setdefault("scoring", WORKSPACE_SCORING_DEFAULT)
        values = _routes._panel_values_from_form(chosen)
        values["allow_duplicates"] = True          # the person asked for these jobs explicitly
        p = panel.compute(resume_json, jobs=len(queued), fit_checks=_routes._fit_checks_for(acct), **values)
        # Batch (half price) unless the person picked instant; the cache choice
        # only means anything for batch, exactly as on the Tailorbird intake form.
        instant = (settings or {}).get("processing_mode") == "instant"
        cache_choice = None if instant else (settings or {}).get("cache_choice", "auto")
        if cache_choice not in (None, *_routes._CACHE_CHOICES):
            cache_choice = "auto"
        cache_split = True if instant else _routes._CACHE_CHOICES[cache_choice][1]
        resume_json = cs.with_page_preference(resume_json, p["pages"])
        resume_json = cs.with_c2c_preference(resume_json, p["c2c_enabled"], p["c2c_pages"], p["c2c_gate_optional"])
        jobs, used = [], set()
        for a in queued:
            stem = base = _stem(a["employer"], a["title"])
            n = 2
            while stem in used:
                stem, n = f"{base[:55]} {n}", n + 1
            used.add(stem)
            jobs.append({"stem": stem, "jd": a["normalized_description"], "source": "paste", "app": a["id"]})
        request_id = secrets.token_urlsafe(8)
        session_dir = (lconfig.SESSIONS_DIR / "public" / f"{rs.slugify(slug)}_{datetime.now():%Y%m%d-%H%M%S}_{request_id}")
        session_dir.mkdir(parents=True, exist_ok=True)
        (session_dir / "resume.json").write_text(json.dumps(resume_json, indent=2))
        runs.create_run(
            request_id=request_id, login_kind="account", account_slug=acct["slug"], resume_slug=slug, resume_snapshot=resume_json,
            to_email=identity["primary_email"], processing_mode="instant" if instant else "batch", cache_choice=cache_choice, cache_split=cache_split, fit_floor=p["floor"],
            rescore=p["rescore"], page_mode=p["page_mode"], c2c_enabled=p["c2c_enabled"], c2c_pages=None,
            c2c_gate_optional=p["c2c_gate_optional"], thinking_effort=p["effort"], smart_effort=p["smart_effort"],
            skip_poor_fit=p["skip_poor_fit"], allow_duplicates=True, api_key_source="own", session_dir=str(session_dir),
            jobs=[{k: v for k, v in j.items() if k != "app"} for j in jobs])
        try:
            pool = await queue.get_pool()
            await pool.enqueue_job("run_batch", request_id, queue.Secret(api_key), _job_id=request_id)
        except Exception:  # noqa: BLE001
            runs.update_status(request_id, status="error", error_message="Could not enqueue background job")
            for a in queued:
                _fail(a, "enqueue_failed")
                results[a["id"]] = {"ok": False, "code": "enqueue_failed", "message": MESSAGES["enqueue_failed"]}
            continue
        conn = get_connection()
        try:
            for j in jobs:
                conn.execute("UPDATE application SET run_request_id = ?, run_job_stem = ? WHERE id = ?", (request_id, j["stem"], j["app"]))
            conn.commit()
        finally:
            conn.close()
        for a in queued:
            events.record(events.TAILORING_STARTED, identity_id=identity["id"], application_id=a["id"])
            results[a["id"]] = {"ok": True, "code": "queued", "message": "Tailoring is queued."}
    for a in application_list:
        results.setdefault(a["id"], {"ok": False, "code": "not_allowed", "message": "This application cannot be tailored right now."})
    return results


def cancel(application: dict, *, expected_version: int) -> dict:
    """Stop waiting for a run. The Tailorbird run itself cannot be recalled once
    submitted, but its result is ignored and the application returns to a draft."""
    _finish_op(application["id"], "cancelled", "cancelled", "Cancelled by you.")
    return apps.transition(application["id"], "draft_created", expected_version=expected_version, actor="user",
                           kind="tailoring_cancelled", run_request_id=None, run_job_stem=None)


def reconcile(application: dict) -> dict:
    """Follow the Tailorbird run and move the application forward. Safe to call
    any number of times, from a page view or the worker."""
    if application["state"] not in ("tailoring_queued", "tailoring_in_progress") or not application.get("run_request_id"):
        return application
    rid, stem = application["run_request_id"], application["run_job_stem"]
    run = runs.get_run(rid)
    if run is None:
        return _fail(application, "run_missing")
    conn = get_connection()
    try:
        job = conn.execute("SELECT * FROM run_jobs WHERE request_id = ? AND stem = ?", (rid, stem)).fetchone()
    finally:
        conn.close()
    if run["status"] == "error":
        return _fail(application, "pipeline_failed")
    if run["status"] == "running" and (job is None or job["outcome"] == "pending"):
        if application["state"] == "tailoring_queued":
            return apps.transition(application["id"], "tailoring_in_progress", expected_version=None, actor="tailorbird",
                                   kind="tailoring_started")
        return application
    if job is None or job["outcome"] == "pending":
        return application
    outcome, reason = job["outcome"], (job["failure_reason"] or "")
    if outcome == "succeeded" and job["resume_pdf_filename"]:
        _finish_op(application["id"], "succeeded")
        events.record(events.TAILORING_COMPLETED, identity_id=application["identity_id"], application_id=application["id"])
        score = job["match_score_after"] if job["match_score_after"] is not None else job["match_score_before"]
        return apps.transition(application["id"], "resume_ready", expected_version=None, actor="tailorbird",
                               kind="tailoring_completed", tailored_pdf=job["resume_pdf_filename"], fit_score=score,
                               fit_verdict=job["fit_verdict"], validation_warnings=(job["pipeline_warnings"] or "")[:2000],
                               last_error_code=None, safe_message=None)
    if outcome == "skipped":
        return _fail(application, "poor_fit_skipped")
    if outcome == "duplicate":
        return _fail(application, "duplicate_jd")
    # batch_runner's own wording for a job rejected before tailoring ("job fit 18
    # is below the 60 floor - not tailored"). Found in a real end to end run
    # (2026-09-22): it used to fall through to pipeline_failed, which told the
    # person to retry, and every retry paid for another fit read to be refused.
    if re.search(r"below the \d+ floor", reason, re.I):
        return _fail(application, "below_fit_floor")
    if re.search(r"invent|fabricat|not in (the )?(master|your) resume|unsupported", reason, re.I):
        return _fail(application, "unsupported_claim", note="validation")
    return _fail(application, "pipeline_failed")


def reconcile_all() -> int:
    """Worker sweep: advance every in flight application. Returns how many moved."""
    conn = get_connection()
    try:
        ids = [(r["id"], r["identity_id"]) for r in conn.execute(
            "SELECT id, identity_id FROM application WHERE state IN ('tailoring_queued', 'tailoring_in_progress')")]
    finally:
        conn.close()
    moved = 0
    for app_id, identity_id in ids:
        a = apps.get(app_id, identity_id)
        if a and reconcile(a)["state"] != a["state"]:
            moved += 1
    return moved


def download_name(application: dict) -> str:
    """The file name a tailored PDF downloads as: the candidate's name from the base resume, then
    '_Resume.pdf' (job_naming.send_filename). The stored file keeps its company and role name."""
    from app import job_naming
    try:
        name = (resumes.load_resume(application.get("base_resume_slug") or "").get("contact") or {}).get("name", "")
    except (KeyError, ValueError):
        name = ""
    return job_naming.send_filename(name)


def pdf_path(application: dict) -> Path | None:
    if not application.get("tailored_pdf") or not application.get("run_request_id"):
        return None
    run = runs.get_run(application["run_request_id"])
    if not run or not run.get("output_dir"):
        return None
    base = Path(run["output_dir"]).resolve()
    p = (base / application["tailored_pdf"]).resolve()
    return p if base in p.parents and p.is_file() else None
