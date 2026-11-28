"""The one place Tailorbird asks Job Portal for the canonical candidate profile
and job fit (`POST {JOBPORTAL_INTERNAL_URL}/flockara/fit`, see Job Portal's
job_portal/matching/bridge.py).

Job Portal owns the fit engine; Tailorbird never re-implements its rules. The
call is signed with the same HMAC scheme as the rest of the back channel, under
its own derived secret ("fit"). Anything that goes wrong comes back as None, and
every caller carries on exactly as it did before this existed: a tailoring run
never waits on, or fails because of, Job Portal.
"""

from __future__ import annotations

import json
import logging
import time

import httpx

from app import settings
from app.identity import backchannel, oauth
from app.intelligence import config

_log = logging.getLogger("tailorbird.intelligence.fit")
MAX_JOBS = 25          # Job Portal's own limit per call (bridge.MAX_JOBS)


def _post(url: str, headers: dict, body: bytes, timeout: float) -> tuple[int, dict]:
    """The network call. Patched in tests."""
    r = httpx.post(url, content=body, headers=headers, timeout=timeout, follow_redirects=False)
    try:
        return r.status_code, r.json()
    except ValueError:
        return r.status_code, {}


def request(data: dict, path: str = "/flockara/fit") -> dict | None:
    secret = oauth.derive_secret("fit")
    if not secret:
        return None
    body = json.dumps(data, ensure_ascii=False).encode()
    ts = str(int(time.time()))
    headers = {"content-type": "application/json", "x-flockara-timestamp": ts,
               "x-flockara-signature": backchannel.sign(secret, ts, body)}
    try:
        status, payload = _post(f"{settings.JOBPORTAL_INTERNAL_URL}{path}", headers, body,
                                float(config.fit_timeout_seconds()))
    except Exception:  # noqa: BLE001 - Job Portal down is a normal state, not an error to raise
        _log.warning("canonical fit request failed")
        return None
    if status != 200 or not isinstance(payload, dict):
        _log.warning("canonical fit request answered %s", status)
        return None
    return payload


def version() -> dict | None:
    """Job Portal's running commit and fit engine version (app/versions.py), over
    the same signed channel. None when it cannot be reached."""
    return request({"version": True}, path="/flockara/version")


def fits_for_resume(resume_json: dict, jobs: list[dict], *, include_profile: bool = True,
                    preferences: dict | None = None) -> dict | None:
    """jobs: [{ref, job_text | posting_id, job_hash?, ai_overrides?, ai_summary?}].
    Returns {"profile", "resume_version", "resume_text", "fits": {ref: fit}} or None. Batches of
    MAX_JOBS; a failed batch leaves its refs out rather than failing the rest."""
    out: dict = {"profile": None, "resume_version": None, "resume_text": None, "fits": {}}
    got_any = False
    for i in range(0, len(jobs), MAX_JOBS):
        payload = request({"resume_json": resume_json, "preferences": preferences or {}, "return_resume_text": True,
                           "include_profile": include_profile and i == 0, "jobs": jobs[i:i + MAX_JOBS]})
        if payload is None:
            continue
        got_any = True
        if payload.get("profile") and out["profile"] is None:
            out["profile"] = payload["profile"]
        out["resume_version"] = out["resume_version"] or payload.get("resume_version")
        out["resume_text"] = out["resume_text"] or payload.get("resume_text")
        for f in payload.get("fits") or []:
            if f.get("ok") and isinstance(f.get("fit"), dict):
                out["fits"][str(f.get("ref"))] = f["fit"]
    return out if got_any else None


def fit_for_text(resume_text: str, job: dict) -> dict | None:
    """One (resume text, job) pair, e.g. to merge an AI review for a Job Portal search."""
    payload = request({"resume_text": resume_text, "include_profile": False, "jobs": [job]})
    if not payload:
        return None
    f = (payload.get("fits") or [{}])[0]
    return f["fit"] if f.get("ok") and isinstance(f.get("fit"), dict) else None
