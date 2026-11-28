"""One Settings page for the Workspace: everything that used to be reachable
only from Tailorbird's own dashboard, in the place people look for it.

The API key is the reason this exists. It belongs to the linked Tailorbird
account (app/account_keys.py) and is what every paid action bills to, but it
could only be saved or unlocked on the Tailorbird dashboard, so a person working
in the Workspace had to leave it and come back (owner report, 2026-09-23). The
same account key, the same store and the same rules are used here; nothing about
where a key lives changed.

An unlocked key is held in the server's memory only (app/session_store.py),
keyed by a hash of this session's token, so it is never written to disk and
never travels in a cookie. A web restart means unlocking once more.
"""

from __future__ import annotations

import hashlib
from urllib.parse import quote

from fastapi import APIRouter, Form, Request
from fastapi.responses import RedirectResponse, Response

from app import account_keys, session_store
from app.identity import routes as idr
from app.intelligence import access as fit_access, budget as fit_budget, config as fit_config, enrich as fit_enrich
from app.workspace import routes as ws, tailoring

router = APIRouter()

HEALTH_TEXT = {
    "ready": "On. Your key is unlocked and fit checks can run.",
    "key_locked": "Waiting for your key. Unlock it above and checks resume.",
    "daily_cap_reached": "Paused for today: this account reached its daily limit. Search still works.",
    "globally_capped": "Paused for today: the server reached its own daily limit. Search still works.",
    "provider_unavailable": "Paused: Claude is not answering right now. Search still works.",
    "degraded": "Running, but several checks failed recently.",
    "disabled": "Off. Turn it on to have the top search results checked in depth.",
}


def _session_key_id(token: str) -> str:
    """The in memory slot for this session's unlocked key. Hashed so the session
    token itself is never used as a dictionary key."""
    return "ws:" + hashlib.sha256((token or "").encode()).hexdigest()[:32]


def _account(identity: dict) -> dict | None:
    return tailoring.linked_account(identity["id"])


def _ctx(request: Request, identity: dict, token: str, **extra) -> dict:
    acct = _account(identity)
    slug = acct["slug"] if acct else None
    unlocked = session_store.get_account_key(_session_key_id(token)) or (
        session_store.find_account_key(slug) if slug else None)
    status = account_keys.status(slug) if slug else "none"
    fit_on = bool(slug) and fit_access.enabled_for_account(slug)
    ctx = {
        "account": acct,
        "key_status": status,
        "key_unlocked": bool(unlocked) or status == "plain",
        "key_last4": (unlocked or "")[-4:] if unlocked else "",
        "fit_available": fit_on,
        "fit_on": bool(slug) and fit_access.auto_on(slug),
        "fit_health": fit_access.health(slug) if fit_on else "disabled",
        "fit_health_text": HEALTH_TEXT,
        "fit_background_key": bool(slug) and bool(fit_access.background_key(slug)),
        "fit_cap": fit_config.account_daily_usd_cap(),
        "fit_spent": fit_budget.spent_today(slug) if slug else 0.0,
        "fit_per_job": fit_enrich.estimated_cost(),
    }
    ctx.update(extra)
    return ctx


@router.get("/workspace/settings", name="ws_settings")
async def settings_page(request: Request, notice: str = "", error: str = ""):
    got = ws._need(request, "workspace_navigation")
    if isinstance(got, Response):
        return got
    identity, _session, token = got
    return ws._render(request, "workspace/settings.html", identity,
                      _ctx(request, identity, token, notice=notice, error=error))


def _back(notice: str = "", error: str = "") -> RedirectResponse:
    q = ("?notice=" + quote(notice)) if notice else (("?error=" + quote(error)) if error else "")
    return RedirectResponse("/workspace/settings" + q, status_code=303)


@router.post("/workspace/settings/key")
async def settings_key(request: Request, api_key: str = Form(""), passphrase: str = Form(""), csrf: str = Form("")):
    """Save or replace the account's Anthropic key, encrypted with a passphrase
    exactly as the Tailorbird dashboard does."""
    got = ws._need(request, "workspace_navigation")
    if isinstance(got, Response):
        return got
    identity, _session, token = got
    ws._csrf(request, csrf)
    acct = _account(identity)
    if acct is None:
        return _back(error="Connect a Tailorbird account first.")
    typed, phrase = api_key.strip(), passphrase.strip()
    if not typed:
        return _back(error="Paste your API key.")
    if len(phrase) < 8:
        return _back(error="Choose a passphrase of at least 8 characters. You need it to unlock the key later.")
    problem = account_keys.verify(typed)
    if problem:
        return _back(error=problem)
    account_keys.save(acct["slug"], typed, phrase)
    session_store.set_account_key(_session_key_id(token), typed, acct["slug"])
    return _back(notice="Key saved and unlocked for this session.")


@router.post("/workspace/settings/key/unlock")
async def settings_key_unlock(request: Request, passphrase: str = Form(""), csrf: str = Form("")):
    got = ws._need(request, "workspace_navigation")
    if isinstance(got, Response):
        return got
    identity, _session, token = got
    ws._csrf(request, csrf)
    acct = _account(identity)
    if acct is None:
        return _back(error="Connect a Tailorbird account first.")
    resolved = account_keys.load(acct["slug"], passphrase.strip()) if passphrase.strip() else None
    if not resolved:
        return _back(error="Wrong passphrase.")
    session_store.set_account_key(_session_key_id(token), resolved, acct["slug"])
    return _back(notice="Key unlocked for this session.")


@router.post("/workspace/settings/key/forget")
async def settings_key_forget(request: Request, csrf: str = Form("")):
    got = ws._need(request, "workspace_navigation")
    if isinstance(got, Response):
        return got
    identity, _session, token = got
    ws._csrf(request, csrf)
    acct = _account(identity)
    if acct is None:
        return _back(error="Connect a Tailorbird account first.")
    account_keys.forget(acct["slug"])
    fit_access.set_auto(acct["slug"], False)          # the stored background copy goes with it
    session_store.set_account_key(_session_key_id(token), None)
    return _back(notice="Key removed. Automatic fit checks are off.")


@router.post("/workspace/settings/fit")
async def settings_fit(request: Request, enabled: str = Form(""), csrf: str = Form("")):
    """Automatic job fit checks, with the same consent as the Tailorbird card:
    turning them on while the key is unlocked stores an encrypted copy so checks
    keep working in the background; turning them off deletes that copy."""
    got = ws._need(request, "workspace_navigation")
    if isinstance(got, Response):
        return got
    identity, _session, token = got
    ws._csrf(request, csrf)
    acct = _account(identity)
    if acct is None:
        return _back(error="Connect a Tailorbird account first.")
    on = enabled in ("1", "on", "true")
    key = None
    if on:
        key = session_store.get_account_key(_session_key_id(token)) or session_store.find_account_key(acct["slug"])
        if not key and account_keys.status(acct["slug"]) == "plain":
            key = account_keys.load(acct["slug"])
        if not key:
            return _back(error="Unlock your API key first: fit checks bill to it, never to the server's key.")
    stored = fit_access.set_auto(acct["slug"], on, key)
    if not on:
        return _back(notice="Automatic fit checks are off.")
    return _back(notice="Automatic fit checks are on." + ("" if stored else " Unlock your key to let them run in the background."))
