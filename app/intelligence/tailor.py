"""What a tailoring run takes from fit intelligence, once per run inside the
worker before any main-model call:

1. the canonical fit (engine v2) of the run's resume against every job, from Job
   Portal, with the candidate's Screening Profile preferences;
2. verification of every job not already verified (the person selected these
   jobs, so each is verified before tailoring unless a valid cached verification
   exists), batched, on the run's own key;
3. guidance for each job's tailoring call from the final fit.

Best effort throughout: if Job Portal is down, the flag is off, or verification
cannot run (global budget, provider down), tailoring proceeds on the preliminary
fit (or none), exactly as before this existed, and that is recorded.
"""

from __future__ import annotations

import logging

from app import runs
from app.intelligence import access, config, fit_client, gate, guidance, prefs as fit_prefs, store, verify

_log = logging.getLogger("tailorbird.intelligence.tailor")


def engine_version(fit: dict) -> str:
    e = fit.get("engine") or {}
    return f"v{e.get('engine')}.canon{e.get('canonical')}.idx{e.get('evidence_index')}"


def review_key(account_slug: str, fit: dict) -> str:
    """Cache identity: account, resume + preferences (the evidence index version),
    job content hash, engine version, verification prompt version, model."""
    return store.cache_key(account_slug or "", fit["resume_version"], fit["job"]["content_hash"],
                           engine_version(fit), config.model(), schema_version=config.prompt_version())


def _posting_origins(request_id: str) -> dict[str, tuple[int | None, str | None, str]]:
    """{stem: (posting id, posting version, title)} for jobs that came through the Workspace."""
    from app.db import get_connection
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT a.run_job_stem stem, a.source_ref ref, s.source_content_hash h, s.title t FROM application a "
            "JOIN job_snapshot s ON s.id = a.snapshot_id WHERE a.run_request_id = ?", (request_id,)).fetchall()
    finally:
        conn.close()
    return {r["stem"]: (int(r["ref"]) if str(r["ref"] or "").isdigit() and r["h"] else None, r["h"], r["t"] or "")
            for r in rows}


def _fit_job(job: dict, origin) -> dict:
    out = {"ref": job["stem"], "job_text": job["jd"], "title": (origin[2] if origin else "") or job["stem"]}
    if origin and origin[0] and origin[1]:
        out.update({"posting_id": origin[0], "job_hash": origin[1]})
    return out


def prepare_run(request_id: str, account_slug: str | None, resume_json: dict, jobs: list[dict],
                api_key: str | None, record_only: list[dict] | None = None) -> list[str]:
    """jobs: [{"stem", "jd"}] about to be tailored; record_only: jobs skipped as a
    poor fit, recorded for comparison only. Returns guidance registry keys. Never raises."""
    try:
        return _prepare(request_id, account_slug, resume_json, jobs, api_key, record_only or [])
    except Exception:  # noqa: BLE001 - never cost a paid run anything
        _log.warning("fit intelligence skipped for run %s", request_id, exc_info=True)
        return []


def _prepare(request_id, account_slug, resume_json, jobs, api_key, record_only) -> list[str]:
    if not (jobs or record_only) or not access.enabled_for_account(account_slug):
        return []
    origins = _posting_origins(request_id)
    preferences = fit_prefs.for_account(account_slug)
    got = fit_client.fits_for_resume(resume_json, [_fit_job(j, origins.get(j["stem"])) for j in jobs + record_only],
                                     preferences=preferences)
    if not got or not got["fits"]:
        return []
    resume_text = got.get("resume_text") or ""
    fits: dict[str, dict] = dict(got["fits"])

    wanted = []
    if config.enrich_on_tailor() and resume_text and api_key:
        for job in jobs:
            fit = fits.get(job["stem"])
            if not fit:
                continue
            key = review_key(account_slug, fit)
            cached = store.result(store.get(key))
            if cached is not None:
                fits[job["stem"]] = cached
                store.event("cache_hit", account_slug=account_slug, trigger="tailor")
                continue
            origin = origins.get(job["stem"])
            state = store.enqueue(key, account_slug=account_slug, trigger="tailor", source="tailorbird",
                                  source_ref=job["stem"], jp_user=None, resume_version=fit["resume_version"],
                                  job_hash=fit["job"]["content_hash"], engine_version=engine_version(fit),
                                  model=config.model(), priority="tailor",
                                  inputs={"resume_text": resume_text, "preferences": preferences or {},
                                          "title": fit["job"].get("title") or job["stem"], "job_text": job["jd"],
                                          "posting_id": fit["job"].get("posting_id")})
            if state in ("new", "queued"):
                wanted.append((job["stem"], key))
    if wanted:
        rows = [r for r in (store.claim(k) for _, k in wanted) if r]
        if rows:
            verify.run_batch(rows, api_key)
        for stem, key in wanted:
            done = store.result(store.get(key))
            if done is not None:
                fits[stem] = done

    for job in record_only:
        if job["stem"] in fits:
            try:
                runs.record_canonical_fit(request_id, job["stem"], fits[job["stem"]], False)
            except Exception:  # noqa: BLE001
                pass
    keys = []
    for job in jobs:
        fit = fits.get(job["stem"])
        if fit is None:
            continue
        text = guidance.build(fit) if config.guidance_on() else None
        if text:
            keys.append(guidance.register(resume_json, job["jd"], text))
        try:
            runs.record_canonical_fit(request_id, job["stem"], fit, bool(text))
        except Exception:  # noqa: BLE001
            pass
    return keys


def workspace_estimate(account_slug: str, resume_slugs: list[str], jobs: list[dict]) -> dict[str, dict]:
    """The cost block for the Workspace confirm pages, per resume option:
    {slug: {tailoring, verification, cached_savings, maximum, jobs, cached}}.
    jobs: [{"title", "description", "source_ref", "source_content_hash"}]. All
    estimated: the real charges are the responses' own usage, on the Billing tab."""
    from app import panel, resumes
    from app.intelligence import enrich
    out = {}
    if not jobs:
        return out
    fit_on = access.enabled_for_account(account_slug) and config.enrich_on_tailor()
    preferences = fit_prefs.for_account(account_slug) if fit_on else {}
    for slug in resume_slugs[:6]:
        try:
            resume_json = resumes.load_resume(slug)
        except KeyError:
            continue
        p = panel.compute(resume_json, jobs=len(jobs), **panel.defaults())
        tailoring = float(p.get("cost_current_usd") or 0.0)
        cached = 0
        verdicts: list[dict] = []
        if fit_on:
            req = [{"ref": str(i), "title": j.get("title") or "", "job_text": j.get("description") or "",
                    **({"posting_id": int(j["source_ref"]), "job_hash": j["source_content_hash"]}
                       if str(j.get("source_ref") or "").isdigit() and j.get("source_content_hash") else {})}
                   for i, j in enumerate(jobs)]
            got = fit_client.fits_for_resume(resume_json, req, include_profile=False, preferences=preferences)
            for ref, fit in (got or {}).get("fits", {}).items():
                cached_fit = store.result(store.get(review_key(account_slug, fit)))
                if cached_fit is not None:
                    cached += 1
                # What the gate will do with this job, so a rejection is visible
                # before the person pays to score it (owner report, 2026-09-23).
                try:
                    title = jobs[int(ref)].get("title") or ""
                except (ValueError, IndexError):
                    title = ""
                verdicts.append({"title": title, **gate.summary(cached_fit or fit)})
        per = enrich.estimated_cost() if fit_on else 0.0
        uncached = len(jobs) - cached if fit_on else 0
        skipped = [v for v in verdicts if not v["tailors"]]
        out[slug] = {"tailoring": tailoring, "verification": uncached * per, "cached_savings": cached * per,
                     "maximum": tailoring * 4 / 3 + uncached * (enrich.max_cost_per_job() if fit_on else 0.0),
                     "jobs": len(jobs), "cached": cached, "verifies": fit_on,
                     "verdicts": verdicts, "will_skip": skipped,
                     "gate": "v2" if (fit_on and gate.in_charge(account_slug)) else "legacy"}
    return out
