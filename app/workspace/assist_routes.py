"""Assisted apply routes: start or end a session from the Flockara page, the fallback
application package, and the small JSON API the extension calls."""

from __future__ import annotations

import json
from urllib.parse import quote

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response

from app import assist, settings
from app.identity import security as sec
from app.workspace import applications as apps, routes as ws, screening, tailoring

router = APIRouter()
ws.templates.env.globals["extension_configured"] = lambda: bool(settings.EXTENSION_IDS)


# --- the person's side (Flockara pages) -------------------------------------------------------

@router.post("/workspace/applications/{app_id}/assist/start")
async def assist_start(request: Request, app_id: str, apply_url: str = Form(""), csrf: str = Form("")):
    got = ws._need(request, "browser_assist")
    if isinstance(got, Response):
        return got
    identity = got[0]
    ws._csrf(request, csrf)
    a = ws._app_or_404(app_id, identity)
    if apply_url.strip() and not assist._host_of(apply_url.strip()):
        return ws._render(request, "workspace/notice.html", identity, {"title": "That link is not usable", "message": "Paste the employer page address, starting with https://."}, 400)
    try:
        token, hosts = assist.start(a, identity, apply_url.strip())
    except assist.AssistError as e:
        return ws._render(request, "workspace/notice.html", identity, {"title": "Cannot start yet", "message": str(e)}, e.status)
    target = apply_url.strip() or a["source_url"]
    response = ws._render(request, "workspace/assist_start.html", identity, {
        "a": a, "hosts": hosts, "target": target, "handoff": {
            "token": token, "api": settings.FLOCKARA_ORIGIN, "application_id": a["id"], "hosts": hosts, "target": target,
            "employer": a["employer"], "ttl": assist.SESSION_TTL, "min_version": assist.EXTENSION_MIN_VERSION,
            "extension_id": settings.EXTENSION_IDS[0] if settings.EXTENSION_IDS else ""},
        "revoke_url": f"/workspace/applications/{a['id']}/assist/revoke"})
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/workspace/applications/{app_id}/assist/revoke")
async def assist_revoke(request: Request, app_id: str, csrf: str = Form("")):
    got = ws._need(request, "application_queue")
    if isinstance(got, Response):
        return got
    identity = got[0]
    ws._csrf(request, csrf)
    ws._app_or_404(app_id, identity)
    assist.revoke(app_id, identity["id"])
    return RedirectResponse(f"/workspace/applications/{app_id}?notice=" + quote("Extension access ended."), status_code=303)


@router.get("/workspace/applications/{app_id}/package", name="ws_package")
async def package_page(request: Request, app_id: str):
    """The fallback that works on any site: every prepared answer with a copy button, and
    the resume to download. No extension needed."""
    got = ws._need(request, "application_queue")
    if isinstance(got, Response):
        return got
    identity = got[0]
    a = ws._app_or_404(app_id, identity)
    if a["state"] not in assist.READY_STATES + ("ready_for_review", "submitted"):
        return RedirectResponse(f"/workspace/applications/{app_id}", status_code=303)
    pkg = assist.package(a, identity, "")
    return ws._render(request, "workspace/package.html", identity, {"a": a, "pkg": pkg, "has_pdf": tailoring.pdf_path(a) is not None})


# --- the extension's side (JSON API) ---------------------------------------------------------------

def _cors(request: Request, response: Response) -> Response:
    origin = request.headers.get("origin", "")
    if origin.startswith("chrome-extension://") and origin[len("chrome-extension://"):] in settings.EXTENSION_IDS:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Headers"] = "authorization, content-type"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        response.headers["Access-Control-Max-Age"] = "600"
    response.headers["Vary"] = "Origin"
    response.headers["Cache-Control"] = "no-store"
    return response


def _json(request: Request, data: dict, status: int = 200) -> JSONResponse:
    return _cors(request, JSONResponse(data, status_code=status))


def _on() -> bool:
    from app import flags
    return flags.mode("browser_assist") != "off"


@router.options("/api/assist/{path:path}", include_in_schema=False)
async def assist_preflight(request: Request, path: str):
    return _cors(request, Response(status_code=204))


def _auth(request: Request, host: str):
    if not _on():
        raise HTTPException(status_code=404)
    bearer = request.headers.get("authorization", "")
    token = bearer[7:].strip() if bearer.lower().startswith("bearer ") else ""
    ip = sec.client_ip(request)
    if not sec.rate_ok("assist:ip", ip, 300, 3600):
        raise assist.AssistError("rate_limited", status=429)
    sec.rate_record("assist:ip", ip)
    return assist.authenticate(token, host)


@router.get("/api/assist/package", include_in_schema=False)
async def api_package(request: Request, host: str = ""):
    try:
        s, identity, a = _auth(request, host)
        pkg = assist.package(a, identity, host.lower())
    except assist.AssistError as e:
        return _json(request, {"error": e.code, "message": str(e)}, e.status)
    from app.db import get_connection
    conn = get_connection()
    try:
        assist._event(conn, a["id"], identity["id"], "package_fetched", host.lower(), {"items": len(pkg["items"])})
        conn.commit()
    finally:
        conn.close()
    pkg["expires_in"] = s.get("expires_in", assist.SESSION_TTL)
    return _json(request, pkg)


@router.get("/api/assist/config", include_in_schema=False)
async def api_config(request: Request, ext: str = ""):
    """Matching rules and switches for the extension. Public: the rules are not personal. The extension
    caches this for hours and falls back to the copy it ships with, so an outage here changes nothing."""
    response = _json(request, assist.config(ext or request.headers.get("x-flockara-extension", ""), _on()))
    response.headers["Cache-Control"] = "public, max-age=600"
    return response


@router.post("/api/assist/hosts", include_in_schema=False)
async def api_add_host(request: Request, host: str = ""):
    """The person pressed "Use this page" on a site the session did not list. The token must be valid for
    the application; the host becomes one more place it may be filled."""
    if not _on():
        raise HTTPException(status_code=404)
    bearer = request.headers.get("authorization", "")
    token = bearer[7:].strip() if bearer.lower().startswith("bearer ") else ""
    ip = sec.client_ip(request)
    if not sec.rate_ok("assist:ip", ip, 300, 3600):
        return _json(request, {"error": "rate_limited"}, 429)
    sec.rate_record("assist:ip", ip)
    try:
        conn_hosts = assist.session_for(token)
        hosts = assist.add_host(conn_hosts[0], conn_hosts[1], conn_hosts[2], host)
    except assist.AssistError as e:
        return _json(request, {"error": e.code, "message": str(e)}, e.status)
    return _json(request, {"ok": True, "hosts": len(hosts)})


def _device_auth(request: Request):
    if not _on():
        raise HTTPException(status_code=404)
    bearer = request.headers.get("authorization", "")
    token = bearer[7:].strip() if bearer.lower().startswith("bearer ") else ""
    ip = sec.client_ip(request)
    if not sec.rate_ok("assist:ip", ip, 300, 3600):
        raise assist.AssistError("rate_limited", status=429)
    sec.rate_record("assist:ip", ip)
    return assist.authenticate_device(token)


@router.get("/api/assist/profile", include_in_schema=False)
async def api_profile(request: Request, host: str = ""):
    try:
        d, identity = _device_auth(request)
        return _json(request, assist.profile_package(identity, host.lower()))
    except assist.AssistError as e:
        return _json(request, {"error": e.code, "message": str(e)}, e.status)


@router.post("/api/assist/profile/report", include_in_schema=False)
async def api_profile_report(request: Request, host: str = ""):
    body = await request.body()
    if len(body) > assist.MAX_BODY:
        return _json(request, {"error": "too_large"}, 413)
    try:
        data = json.loads(body)
        assert isinstance(data, dict)
    except Exception:  # noqa: BLE001
        return _json(request, {"error": "bad_request"}, 400)
    try:
        d, identity = _device_auth(request)
        assist.record_profile(identity, data, host.lower())
    except assist.AssistError as e:
        return _json(request, {"error": e.code}, e.status)
    return _json(request, {"ok": True})


# --- connect this browser (profile mode) -------------------------------------------------------------

@router.get("/workspace/extension", name="ws_extension")
async def extension_page(request: Request):
    got = ws._need(request, "browser_assist")
    if isinstance(got, Response):
        return got
    identity = got[0]
    return ws._render(request, "workspace/extension.html", identity, {"devices": assist.devices(identity["id"]),
                      "device_days": assist.DEVICE_DAYS, "handoff": None, "min_version": assist.EXTENSION_MIN_VERSION,
                      "extension_id": settings.EXTENSION_IDS[0] if settings.EXTENSION_IDS else "", "ext_version": _ext_version()})


# The files the extension runs, as an unpacked folder for "Load unpacked" or for copying over an older copy.
# Unlike extension/build.py's store package this keeps the manifest's development key, so the extension keeps
# its ID (and its connection to Flockara) across updates.
def _ext_version() -> str:
    try:
        return json.loads((settings.BASE_DIR / "extension" / "manifest.json").read_text()).get("version", "")
    except (OSError, ValueError):
        return ""


_EXTENSION_FILES = ["manifest.json", "background.js", "content.js", "matcher.js", "rules.json", "autostart.js", "options.html", "options.js",
                    "icons/icon16.png", "icons/icon32.png", "icons/icon48.png", "icons/icon128.png"]


@router.get("/workspace/extension/download")
async def extension_download(request: Request):
    got = ws._need(request, "browser_assist")
    if isinstance(got, Response):
        return got
    import io
    import zipfile
    src = settings.BASE_DIR / "extension"
    version = _ext_version()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for f in _EXTENSION_FILES:
            z.write(src / f, f"flockara-apply-assistant/{f}")
    return Response(buf.getvalue(), media_type="application/zip", headers={
        "Content-Disposition": f'attachment; filename="flockara-apply-assistant-{version}.zip"', "Cache-Control": "no-store"})


@router.post("/workspace/extension/connect")
async def extension_connect(request: Request, label: str = Form(""), csrf: str = Form("")):
    got = ws._need(request, "browser_assist")
    if isinstance(got, Response):
        return got
    identity = got[0]
    ws._csrf(request, csrf)
    token, days = assist.connect_device(identity, label.strip() or "This browser")
    response = ws._render(request, "workspace/extension.html", identity, {
        "devices": assist.devices(identity["id"]), "device_days": days, "min_version": assist.EXTENSION_MIN_VERSION,
        "extension_id": settings.EXTENSION_IDS[0] if settings.EXTENSION_IDS else "", "ext_version": _ext_version(),
        "handoff": {"token": token, "days": days, "label": label.strip()[:60] or "This browser",
                    "extension_id": settings.EXTENSION_IDS[0] if settings.EXTENSION_IDS else ""}})
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/workspace/extension/revoke")
async def extension_revoke(request: Request, device: str = Form(""), csrf: str = Form("")):
    got = ws._need(request, "browser_assist")
    if isinstance(got, Response):
        return got
    identity = got[0]
    ws._csrf(request, csrf)
    assist.revoke_device(identity["id"], device)
    return RedirectResponse("/workspace/extension?notice=" + quote("That browser is disconnected."), status_code=303)


@router.get("/api/assist/resume", include_in_schema=False)
async def api_resume(request: Request, host: str = ""):
    try:
        s, identity, a = _auth(request, host)
    except assist.AssistError as e:
        return _json(request, {"error": e.code}, e.status)
    p = tailoring.pdf_path(a)
    if p is None:
        return _json(request, {"error": "no_resume"}, 404)
    response = FileResponse(p, media_type="application/pdf", filename=tailoring.download_name(a))
    return _cors(request, response)


@router.post("/api/assist/report", include_in_schema=False)
async def api_report(request: Request, host: str = ""):
    body = await request.body()
    if len(body) > assist.MAX_BODY:
        return _json(request, {"error": "too_large"}, 413)
    try:
        data = json.loads(body)
        assert isinstance(data, dict)
    except Exception:  # noqa: BLE001
        return _json(request, {"error": "bad_request"}, 400)
    try:
        s, identity, a = _auth(request, host)
        assist.record(a, identity, data, host.lower())
    except assist.AssistError as e:
        return _json(request, {"error": e.code}, e.status)
    return _json(request, {"ok": True})
