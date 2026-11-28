"""Review and send (Phase 3), the administrator credential page, and the signed
webhook receiver. Direct submission exists only for employers whose ATS has an
authorized adapter and a stored employer credential; everything else keeps the
"finish on the employer site" path from Phase 2."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from urllib.parse import quote

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

from app import auth, flags
from app.ats import credentials, registry, submission
from app.ats.model import FieldType, Mapping
from app.db import get_connection
from app.identity import events, routes as idr, security as sec
from app.workspace import applications as apps, routes as ws, screening

router = APIRouter()


def opt_label(f, value) -> str:
    """What the person chose, in the employer's own words. Providers send codes
    ("1", "10"); a review that showed the codes would not be a review."""
    if isinstance(value, bool):
        return "Yes" if value else "No"
    labels = {str(v): l for l, v in (f.options or [])}
    if isinstance(value, list):
        return ", ".join(labels.get(str(x), str(x)) for x in value)
    return labels.get(str(value), str(value if value is not None else ""))


ws.templates.env.globals["opt_label"] = opt_label


def flags_ok_for(request: Request, identity: dict):
    preview = flags.request_has_preview(request)
    return lambda provider: registry.flags_on(provider, email=identity["primary_email"] if identity.get("email_verified_at") else None, identity_id=identity["id"], preview=preview)


async def _review_page(request: Request, identity: dict, a: dict, *, error: str | None = None, notice: str | None = None, status: int = 200):
    ref = registry.detect(a["source_url"])
    ok = bool(ref) and flags_ok_for(request, identity)(ref.provider)
    rv = await submission.prepare(a, identity, flags_ok=ok)
    return ws._render(request, "workspace/submit.html", identity, {
        "a": a, "rv": rv, "error": error, "notice": notice, "consent_text": submission.CONSENT_TEXT,
        "attempts": submission.attempts(a["id"]), "FieldType": FieldType, "Mapping": Mapping,
        "advice": {"exact": "Matches your saved answer", "high_confidence": "Likely match, please confirm",
                   "review_required": "You decide", "unmapped": "Needs your answer", "unsupported": "Finish on the employer site"}}, status)


@router.get("/workspace/applications/{app_id}/submit", name="ws_submit")
async def submit_page(request: Request, app_id: str, notice: str = ""):
    got = ws._need(request, "application_queue")
    if isinstance(got, Response):
        return got
    identity = got[0]
    a = ws._app_or_404(app_id, identity)
    if a["state"] not in ("reviewed", "submission_uncertain", "ready_for_review", "external_completion_required"):
        return RedirectResponse(f"/workspace/applications/{app_id}", status_code=303)
    return await _review_page(request, identity, a, notice=notice or None)


@router.post("/workspace/applications/{app_id}/submit/fields")
async def save_fields(request: Request, app_id: str, csrf: str = Form("")):
    got = ws._need(request, "application_queue")
    if isinstance(got, Response):
        return got
    identity = got[0]
    ws._csrf(request, csrf)
    a = ws._app_or_404(app_id, identity)
    form = await request.form()
    ref = registry.detect(a["source_url"])
    ok = bool(ref) and flags_ok_for(request, identity)(ref.provider)
    rv = await submission.prepare(a, identity, flags_ok=ok)
    if not rv.direct:
        return await _review_page(request, identity, a, error=rv.external_reason or "Not available.")
    plans = {p.field.id: p for p in rv.plans}
    for fid, p in plans.items():
        f = p.field
        if p.state == Mapping.UNSUPPORTED or f.type in (FieldType.FILE, FieldType.CONSENT, FieldType.UNKNOWN):
            continue
        if form.get(f"approve_{fid}") and p.needs_approval and p.value not in (None, ""):
            submission.save_value(app_id, fid, p.value, source="profile", fingerprint=f.fingerprint())
        elif form.get(f"use_{fid}") and p.value not in (None, ""):
            submission.save_value(app_id, fid, p.value, source="user", fingerprint=f.fingerprint())
        elif f"val_{fid}" in form:
            raw = form.getlist(f"val_{fid}") if f.type == FieldType.MULTI_SELECT else str(form.get(f"val_{fid}") or "").strip()
            if raw in ("", []):
                continue
            allowed = {str(o[1]) for o in f.options}
            if f.options and (set(raw) if isinstance(raw, list) else {raw}) - allowed:
                continue           # an option the employer does not offer is dropped, never sent
            if isinstance(raw, str):
                raw = raw[:submission.__dict__.get("MAX_TEXT", 10_000)]
            submission.save_value(app_id, fid, raw, source="user", fingerprint=f.fingerprint())
    return RedirectResponse(f"/workspace/applications/{app_id}/submit?notice=" + quote("Saved."), status_code=303)


@router.post("/workspace/applications/{app_id}/submit/send")
async def send(request: Request, app_id: str, payload_hash: str = Form(""), confirm: str = Form(""), csrf: str = Form("")):
    got = ws._need(request, "application_queue")
    if isinstance(got, Response):
        return got
    identity = got[0]
    ws._csrf(request, csrf)
    a = ws._app_or_404(app_id, identity)
    form = await request.form()
    ref = registry.detect(a["source_url"])
    ok = bool(ref) and flags_ok_for(request, identity)(ref.provider)
    consent_ids = [k[8:] for k in form.keys() if k.startswith("consent_")]
    rv = await submission.prepare(a, identity, flags_ok=ok)
    needed = {c.id for c in rv.consents}
    consents_ok = bool(confirm) and needed <= set(consent_ids)
    try:
        result = await submission.submit(a, identity, posted_payload_hash=payload_hash, consents_ok=consents_ok, flags_ok=ok)
    except submission.Refused as e:
        return await _review_page(request, identity, apps.get(app_id, identity["id"]), error=str(e))
    except apps.StaleVersion:
        return await _review_page(request, identity, apps.get(app_id, identity["id"]), error="This application changed in another tab. It has been reloaded.")
    return RedirectResponse(f"/workspace/applications/{app_id}?notice=" + quote(result["message"] or "Done."), status_code=303)


@router.post("/workspace/applications/{app_id}/submit/resolve")
async def resolve(request: Request, app_id: str, verdict: str = Form(""), csrf: str = Form("")):
    got = ws._need(request, "application_queue")
    if isinstance(got, Response):
        return got
    identity = got[0]
    ws._csrf(request, csrf)
    a = ws._app_or_404(app_id, identity)
    if verdict not in ("arrived", "not_arrived"):
        raise HTTPException(status_code=400)
    try:
        submission.resolve_uncertain(a, identity, verdict)
    except submission.Refused as e:
        return await _review_page(request, identity, apps.get(app_id, identity["id"]), error=str(e))
    return RedirectResponse(f"/workspace/applications/{app_id}", status_code=303)


# --- administrator credentials --------------------------------------------------------------------------------

def _admin(request: Request):
    s = auth.get_session(request)
    if not s or not s.get("is_admin"):
        raise HTTPException(status_code=404)
    return s


def _admin_render(request: Request, error: str | None = None, notice: str | None = None):
    return idr._render(request, "workspace/admin_ats.html", {
        "creds": credentials.list_all(), "providers": sorted(registry.ADAPTERS), "error": error, "notice": notice,
        "caps": [a.capabilities for a in registry.ADAPTERS.values()]})


@router.get("/admin/ats", name="admin_ats_page")
async def admin_ats(request: Request):
    _admin(request)
    return _admin_render(request)


@router.post("/admin/ats/add")
async def admin_ats_add(request: Request, provider: str = Form(""), employer_key: str = Form(""), secret: str = Form(""),
                        webhook_secret: str = Form(""), attested: str = Form(""), csrf: str = Form("")):
    s = _admin(request)
    idr._csrf_or_403(request, csrf)
    from app.ats.common import TOKEN
    if provider not in registry.ADAPTERS or not TOKEN.match(employer_key.strip()) or len(secret.strip()) < 8:
        return _admin_render(request, error="Choose a provider, a valid employer key (letters, digits, dashes) and the API key.")
    credentials.add(provider, employer_key, secret.strip(), created_by=s["slug"], webhook_secret=webhook_secret.strip(),
                    attested_form_complete=bool(attested))
    return RedirectResponse("/admin/ats", status_code=303)


@router.post("/admin/ats/{cred_id}/revoke")
async def admin_ats_revoke(request: Request, cred_id: int, csrf: str = Form("")):
    s = _admin(request)
    idr._csrf_or_403(request, csrf)
    credentials.revoke(cred_id, by=s["slug"])
    return RedirectResponse("/admin/ats", status_code=303)


# --- webhook receiver ------------------------------------------------------------------------------------------------

@router.post("/api/ats/webhook/{provider}/{employer_key}", include_in_schema=False)
async def webhook(request: Request, provider: str, employer_key: str):
    """Signed events from a provider. Verified with the credential's webhook secret
    (HMAC SHA256 over timestamp and body), deduplicated by event id. Each provider's own
    signature scheme is added to its adapter once an authorized account exists; until
    then this is the documented, mock tested contract."""
    if flags.mode("direct_apply") == "off" or provider not in registry.ADAPTERS:
        raise HTTPException(status_code=404)
    body = await request.body()
    secret = credentials.webhook_secret_for(provider, employer_key)
    ts, sig = request.headers.get("x-timestamp", ""), request.headers.get("x-signature", "").removeprefix("sha256=")
    ok = bool(secret) and ts.isdigit() and abs(time.time() - int(ts)) <= 300 and len(body) <= 100_000 and hmac.compare_digest(
        hmac.new(secret.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest(), sig)
    if not ok:
        events.record(events.WEBHOOK_REJECTED, provider=provider, outcome="blocked")
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    try:
        event_id = str(json.loads(body)["id"])[:120]
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "bad_request"}, status_code=400)
    duplicate = False
    conn = get_connection()
    try:
        try:
            conn.execute("INSERT INTO ats_webhook_event (provider, event_id, received_at) VALUES (?, ?, ?)", (provider, event_id, sec.iso()))
            conn.commit()
        except Exception:  # noqa: BLE001 - UNIQUE: the same delivery again
            conn.rollback()
            duplicate = True
    finally:
        conn.close()
    if duplicate:
        events.record(events.WEBHOOK_DUPLICATE, provider=provider)
        return JSONResponse({"ok": True, "duplicate": True})
    return JSONResponse({"ok": True})


@router.get("/admin/metrics", name="admin_metrics")
async def admin_metrics(request: Request, hours: int = 168):
    _admin(request)
    from app import metrics
    return idr._render(request, "workspace/admin_metrics.html", {"m": metrics.snapshot(max(1, min(hours, 24 * 90))), "alerts": metrics.alerts()})
