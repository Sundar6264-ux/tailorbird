import json
import logging
from pathlib import Path

import app  # noqa: F401 - runs the sys.path bootstrap for app/legacy/

from fastapi import FastAPI, Form, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.gzip import GZipMiddleware

from app import auth, mailer, settings
from app import account_routes as _account_routes
from app import admin_routes as _admin_routes
from app import routes as _routes
from app.account_routes import router as account_router
from app.admin_routes import router as admin_router
from app.db import init_db
from app.identity import routes as _identity_routes
from app.workspace import routes as _workspace_routes
from app.workspace import submit_routes as _submit_routes
from app.workspace import assist_routes as _assist_routes
from app.workspace import settings_routes as _settings_routes
from app.intelligence import routes as _fit_routes
from app.queue import close_pool
from app.routes import _EMAIL_RE, router, templates

STATIC_DIR = Path(__file__).resolve().parent / "static"
# Mirrors app/routes.py's STATIC_VERSION pattern (computed once at import,
# from the icons directory's own newest mtime) - added 2026-09-05 after a
# real icon fix didn't reach a phone that had already installed the PWA:
# the manifest and apple-touch-icon both referenced icon URLs with no
# version at all, so neither the browser's HTTP cache nor Android's WebAPK
# cache had any signal that anything changed. Appending this to every icon
# reference means a future icon change gets a genuinely new URL, not just
# new bytes at the same old one.
ICONS_VERSION = str(int(max(
    (p.stat().st_mtime for p in (STATIC_DIR / "icons").glob("*.png")), default=0
)))
# Each router module builds its OWN Jinja2Templates instance, so a global
# registered on one environment is invisible to the other two. icons_version
# used to be set here only (on app/routes.py's environment), which meant
# every page rendered by account_routes.py or admin_routes.py - the whole
# dashboard and all five admin pages - emitted the apple-touch-icon as
# "...tailorbird-192.png?v=" with an empty version, silently losing exactly
# the cache-busting this constant exists to provide. Register both shared
# globals on all three environments instead of remembering to repeat it.
for _env in (_routes.templates.env, _account_routes.templates.env, _admin_routes.templates.env,
             _identity_routes.templates.env, _workspace_routes.templates.env):
    _env.globals["icons_version"] = ICONS_VERSION
    _env.globals["static_version"] = _routes.STATIC_VERSION
    _env.globals["fk_sso"] = _identity_routes.fk_sso
    _env.globals["fk_prompt"] = _identity_routes.fk_prompt
    _env.globals["jobportal_origin"] = settings.JOBPORTAL_ORIGIN
    _env.globals["session_via"] = lambda request: (auth.get_session(request) or {}).get("via")


def _manifest_response(filename: str) -> JSONResponse:
    data = json.loads((STATIC_DIR / filename).read_text())
    for icon in data.get("icons", []):
        icon["src"] = f"{icon['src']}?v={ICONS_VERSION}"
    return JSONResponse(data, media_type="application/manifest+json")


fastapi_app = FastAPI(title="Tailorbird")
# Text responses over 1 KB are gzipped even when reached without Cloudflare (Tailscale,
# localhost); Cloudflare recompresses to Brotli for browsers that accept it.
fastapi_app.add_middleware(GZipMiddleware, minimum_size=1024)
fastapi_app.include_router(router, prefix="/tailorbird")
fastapi_app.include_router(admin_router, prefix="/tailorbird")
fastapi_app.include_router(account_router, prefix="/tailorbird")
# Flockara identity at the site root (see docs/workspace.md); 404s unless the
# unified_identity flag is on for the viewer.
fastapi_app.include_router(_identity_routes.router)
fastapi_app.include_router(_workspace_routes.router)
fastapi_app.include_router(_submit_routes.router)
fastapi_app.include_router(_assist_routes.router)
fastapi_app.include_router(_settings_routes.router)
# Shared fit intelligence (docs/fit-intelligence.md): the signed Job Portal call at
# the root, the account setting beside the dashboard.
fastapi_app.include_router(_fit_routes.router)
fastapi_app.include_router(_fit_routes.account_router, prefix="/tailorbird")
from app.portfolio_api import router as _portfolio_router  # noqa: E402
fastapi_app.include_router(_portfolio_router)


@fastapi_app.exception_handler(403)
async def _forbidden(request: Request, exc):
    """Only the identity forms raise 403 (a failed CSRF check). A short, human
    page rather than the raw JSON body."""
    return _identity_routes.templates.TemplateResponse(request, "identity/notice.html", {
        "request": request, "identity": None, "title": "That form expired", "tone": "error",
        "message": "For your safety the form could not be checked. Go back, reload the page and try again.",
    }, status_code=403)
class _VersionedStatic(StaticFiles):
    """Static files referenced with a ?v= cache buster never change at that
    URL (a new build gets a new v), so they can be cached for a year without
    revalidation. Anything fetched without ?v= keeps the default validators."""

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        if response.status_code == 200 and b"v=" in scope.get("query_string", b""):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response


fastapi_app.mount(
    "/static", _VersionedStatic(directory=str(Path(__file__).resolve().parent / "static")), name="static"
)


@fastapi_app.get("/", name="portal")
async def portal(request: Request):
    """The landing page in front of every app (just Tailorbird for now) -
    intentionally separate from Tailorbird's own auth: reaching this box at
    all already means you're on the tailnet, so this is just a launcher, not
    a second credential gate. Each app tile still requires its own login."""
    identity, _s, _t = _identity_routes._current(request)
    return templates.TemplateResponse(request, "portal.html", {
        "request": request, "tailorbird_url": request.url_for("login_page"),
        "front_door": _identity_routes.fk_sso(request), "who": identity,
    })


@fastapi_app.get("/flockara", name="flockara_home")
async def flockara_home(request: Request):
    """Where the "Flockara" links in Tailorbird and Job Portal go. A person
    signed in to Flockara with the workspace on lands in their workspace; anyone
    else gets the public home page, as the links did before (owner report,
    2026-09-24: the link always opened the home page, even when signed in)."""
    from fastapi.responses import RedirectResponse
    from app import flags
    identity, _s, _t = _identity_routes._current(request)
    if identity and flags.for_identity("workspace_navigation", identity, preview=flags.request_has_preview(request)):
        return RedirectResponse(request.url_for("workspace_home").path, status_code=303)
    return RedirectResponse(request.url_for("portal").path, status_code=303)


@fastapi_app.get("/service-worker.js", name="service_worker")
async def service_worker():
    """Served from the root (not /static/) specifically so its default max
    scope covers the whole origin - a service worker's own scope can never
    exceed the directory it's served from, and this app has two separate
    installable entry points (Flockara at / and Tailorbird at /tailorbird/)
    sharing one origin. The Service-Worker-Allowed header widens it further
    just to be explicit, since some browsers are stricter than others about
    inferring scope from the request path alone."""
    return FileResponse(
        STATIC_DIR / "service-worker.js",
        media_type="application/javascript",
        headers={"Service-Worker-Allowed": "/"},
    )


# Browsers, bookmark bars, iOS home screens and search engines ask for these
# fixed root paths whatever the page declares. Both used to 404, so Safari
# (which ignores SVG favicons) and every cached bookmark kept showing an old or
# generic icon after the mark changed. A day of caching, then revalidation.
_ROOT_ICONS = {
    "/favicon.ico": ("favicon.ico", "image/x-icon"),
    "/apple-touch-icon.png": ("icons/apple-touch-icon.png", "image/png"),
    "/apple-touch-icon-precomposed.png": ("icons/apple-touch-icon.png", "image/png"),
}


def _root_icon(path: str):
    filename, media_type = _ROOT_ICONS[path]
    return FileResponse(STATIC_DIR / filename, media_type=media_type,
                        headers={"Cache-Control": "public, max-age=86400"})


for _icon_path in _ROOT_ICONS:
    fastapi_app.add_api_route(_icon_path, (lambda p: (lambda: _root_icon(p)))(_icon_path),
                              methods=["GET", "HEAD"], include_in_schema=False)


@fastapi_app.get("/manifest-flockara.webmanifest", name="manifest_flockara")
async def manifest_flockara():
    return _manifest_response("manifest-flockara.webmanifest")


# Workspace pages point at their own manifest (2026-10-27), so a phone that adds a
# Workspace page to its home screen opens straight into Workspace, not the portal.
@fastapi_app.get("/manifest-workspace.webmanifest", name="manifest_workspace")
async def manifest_workspace():
    return _manifest_response("manifest-workspace.webmanifest")


@fastapi_app.get("/manifest-tailorbird.webmanifest", name="manifest_tailorbird")
async def manifest_tailorbird():
    return _manifest_response("manifest-tailorbird.webmanifest")


@fastapi_app.get("/ideas", name="ideas_page")
async def ideas_page(request: Request):
    """A tile on the portal opens this: 'drop a project idea'. Public, no
    login, no database - the email landing in a real inbox is the record,
    same pattern as the chatbot's help-contact form (app/routes.py)."""
    return templates.TemplateResponse(request, "ideas.html", {"request": request})


@fastapi_app.post("/ideas", name="submit_idea")
async def submit_idea(request: Request, name: str = Form(""), email: str = Form(""),
                       idea: str = Form("")):
    name, email, idea = name.strip(), email.strip(), idea.strip()
    error = None
    if "\r" in name or "\n" in name:
        error = "Please remove any line breaks from your name."
    elif not idea:
        error = "Please describe your idea first."
    elif email and not _EMAIL_RE.match(email):
        error = "That doesn't look like a valid email address."
    if error:
        return templates.TemplateResponse(request, "ideas.html", {
            "request": request, "error": error,
            "form_name": name, "form_email": email, "form_idea": idea,
        })
    who = name or email or "someone"
    body = f"From: {name or '(no name)'}"
    if email:
        body += f" <{email}>"
    body += f"\n\n{idea}"
    try:
        mailer.send_soon("soma.mamilla@flockara.com", f"Project idea from {who}", body,
                    reply_to=email or None, brand="flockara")
    except Exception:  # noqa: BLE001 - clean message, not a 500, and never the raw exception
        logging.getLogger(__name__).exception("idea email failed")
        return templates.TemplateResponse(request, "ideas.html", {
            "request": request,
            "error": "We could not send that just now. Please try again in a moment, or email soma.mamilla@flockara.com directly.",
            "form_name": name, "form_email": email, "form_idea": idea,
        })
    return templates.TemplateResponse(request, "ideas.html", {"request": request, "sent": True})


@fastapi_app.get("/contact", name="contact_page")
async def contact_page(request: Request):
    """The one Contact destination for every Flockara footer, including Job
    Portal's. Contact links used to be mailto: URLs, which do nothing at all on
    a machine without a configured mail app, so this is a real form."""
    return templates.TemplateResponse(request, "contact.html", {"request": request})


@fastapi_app.post("/contact", name="submit_contact")
async def submit_contact(request: Request, name: str = Form(""), email: str = Form(""),
                         message: str = Form(""), website: str = Form("")):
    name, email, message = name.strip(), email.strip(), message.strip()
    if website:
        # Honeypot: the field is hidden from people, so only a script fills it.
        # Answer exactly like a success so the script learns nothing.
        return templates.TemplateResponse(request, "contact.html", {"request": request, "sent": True})
    error = None
    if "\r" in name or "\n" in name:
        error = "Please remove any line breaks from your name."
    elif not email or not _EMAIL_RE.match(email):
        error = "Please enter a valid email address so I can reply."
    elif not message:
        error = "Please write a message first."
    elif len(message) > 5000 or len(name) > 120 or len(email) > 254:
        error = "That is a little too long. Please shorten it and try again."
    if error:
        return templates.TemplateResponse(request, "contact.html", {
            "request": request, "error": error,
            "form_name": name, "form_email": email, "form_message": message,
        })
    try:
        mailer.send_soon("soma.mamilla@flockara.com", f"Flockara message from {name or email}",
                         f"From: {name or '(no name)'} <{email}>\n\n{message}",
                         reply_to=email, brand="flockara")
    except Exception:  # noqa: BLE001 - clean message, never the raw exception
        logging.getLogger(__name__).exception("contact email failed")
        return templates.TemplateResponse(request, "contact.html", {
            "request": request,
            "error": "We could not send that just now. Please try again in a moment, or email soma.mamilla@flockara.com directly.",
            "form_name": name, "form_email": email, "form_message": message,
        })
    return templates.TemplateResponse(request, "contact.html", {"request": request, "sent": True})


@fastapi_app.get("/privacy", name="privacy_root")
async def privacy_root(request: Request):
    """The Flockara wide privacy policy at a Flockara URL. The same page is
    still served at /tailorbird/privacy, which Google's OAuth consent screen
    points at, so that URL keeps working."""
    return await _routes.privacy_page(request)


@fastapi_app.get("/terms", name="terms_root")
async def terms_root(request: Request):
    return await _routes.terms_page(request)


# The public pages Google should index, each at the address its own canonical tag
# names. Search Console (2026-10-07) found no sitemap and had to guess. Private
# pages (sign in, sign up, workspace, account) carry noindex and stay out.
_SITEMAP_PATHS = ("/", "/ideas", "/contact", "/privacy", "/terms", "/tailorbird/login")


@fastapi_app.get("/sitemap.xml", include_in_schema=False)
async def sitemap():
    from fastapi.responses import Response
    urls = "".join(f"<url><loc>https://flockara.com{p}</loc></url>" for p in _SITEMAP_PATHS)
    body = ('<?xml version="1.0" encoding="UTF-8"?>'
            f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{urls}</urlset>')
    return Response(body, media_type="application/xml", headers={"Cache-Control": "public, max-age=86400"})


@fastapi_app.get("/robots.txt", include_in_schema=False)
async def robots():
    """Cloudflare prepends its content-signal comments to whatever this returns."""
    from fastapi.responses import PlainTextResponse
    return PlainTextResponse("User-agent: *\nAllow: /\n\nSitemap: https://flockara.com/sitemap.xml\n",
                             headers={"Cache-Control": "public, max-age=86400"})


@fastapi_app.middleware("http")
async def session_middleware(request: Request, call_next):
    """Sliding 5-hour session: any request while the cookie is still valid
    re-issues it with a fresh timestamp, so activity keeps you signed in and
    5 hours of nothing logs you out. The one place that writes the session
    cookie - see auth.apply_session_action's docstring for why login/logout/
    the API-key unlock endpoint don't write it themselves."""
    existing_session = auth.get_session(request)
    response = await call_next(request)
    auth.apply_session_action(request, response, existing_session)
    return response


@fastapi_app.on_event("startup")
async def on_startup():
    init_db()
    from app import versions
    versions.record("web")     # what this process runs, for /admin/versions


@fastapi_app.on_event("shutdown")
async def on_shutdown():
    await close_pool()
