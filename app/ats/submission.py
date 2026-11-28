"""Review before submit, single use authorization, idempotent submission, and every
outcome. The rule that governs this module: Flockara never sends an application the
person has not reviewed, for that exact job, with that exact payload, and never sends
one twice."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
import uuid
from dataclasses import dataclass, field

from app.ats import credentials, mapping, net, registry
from app.ats.model import FieldType, FormDefinition, JobRef, Mapping, Outcome, SubmissionResult
from app.db import get_connection
from app.identity import events, security as sec, store as id_store
from app.workspace import applications as apps, crypto, screening, states, tailoring

CONSENT_VERSION = "2026-09-v1"
CONSENT_TEXT = ("I have reviewed the employer, the job, my resume file and every answer below. I authorize Flockara to send "
                "this application to the employer named here, once. I understand it cannot be recalled.")
AUTH_TTL = 600
PER_IDENTITY_LIMIT = (10, 3600)
STALE_SENT_SECONDS = 300

SAFE_MESSAGES = {
    Outcome.VALIDATION_FAILURE: "The employer's form rejected something in the application. Nothing was submitted. Check the answers and try again.",
    Outcome.AUTHENTICATION_FAILURE: "Flockara's authorization for this employer did not work, so nothing was submitted. Finish on the employer site.",
    Outcome.RATE_LIMITED: "The employer's system asked us to slow down. Nothing was submitted. Try again in a minute.",
    Outcome.PROVIDER_UNAVAILABLE: "The employer's application system is unavailable. Nothing was submitted. Try again later.",
    Outcome.FILE_UPLOAD_FAILURE: "The employer's system did not accept the resume file. Nothing was submitted.",
    Outcome.FORM_CHANGED: "The employer changed or closed this job. Nothing was submitted. Review the updated form.",
    Outcome.DUPLICATE_APPLICATION: "The employer already has an application from you for this job.",
    Outcome.CANDIDATE_BLOCKED: "The employer's system would not accept this application. Finish it on the employer site.",
    Outcome.CAPTCHA_REQUIRED: "The employer requires a human check that cannot be done here. Finish on the employer site.",
    Outcome.ADDITIONAL_SURVEY_REQUIRED: "The employer needs an additional form after applying. Finish it on the employer site.",
    Outcome.UNKNOWN_AFTER_TIMEOUT: "We could not confirm whether the employer received it. We will not send it again until you tell us what happened.",
}
_last_call: dict[str, float] = {}


class Refused(Exception):
    """A submission was refused before anything was sent. The message is safe to show."""


@dataclass
class Review:
    application_id: str
    ref: JobRef | None = None
    direct: bool = False
    external_reason: str = ""
    form: FormDefinition | None = None
    plans: list = field(default_factory=list)
    changed: list = field(default_factory=list)
    missing: list = field(default_factory=list)
    blockers: list = field(default_factory=list)
    values: dict = field(default_factory=dict)
    resume: dict | None = None
    payload_hash: str = ""
    consents: list = field(default_factory=list)
    credential: dict | None = None
    notes: list = field(default_factory=list)

    @property
    def ready(self) -> bool:
        return self.direct and not self.missing and not self.blockers and bool(self.payload_hash)


# --- stored form and values --------------------------------------------------------------------

def _load_form(app_id: str) -> tuple[FormDefinition, str | None] | None:
    conn = get_connection()
    try:
        r = conn.execute("SELECT form_json, reviewed_version FROM application_form WHERE application_id = ?", (app_id,)).fetchone()
        return (FormDefinition.from_json(r["form_json"]), r["reviewed_version"]) if r else None
    finally:
        conn.close()


def _save_form(app_id: str, form: FormDefinition, *, keep_review: bool) -> None:
    conn = get_connection()
    try:
        conn.execute("INSERT INTO application_form (application_id, provider, employer_key, job_id, form_json, form_version, fetched_at) "
                     "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(application_id) DO UPDATE SET form_json = excluded.form_json, "
                     "form_version = excluded.form_version, fetched_at = excluded.fetched_at"
                     + ("" if keep_review else ", reviewed_version = NULL, reviewed_at = NULL"),
                     (app_id, form.provider, form.employer_key, form.job_id, form.to_json(), form.version, form.fetched_at))
        conn.commit()
    finally:
        conn.close()


def _stored_values(app_id: str) -> dict[str, dict]:
    conn = get_connection()
    try:
        return {r["field_id"]: {"value": json.loads(crypto.decrypt(r["value_enc"]) or "null"), "source": r["source"],
                                "approved": bool(r["approved"]), "field_fingerprint": r["field_fingerprint"]}
                for r in conn.execute("SELECT * FROM application_field_value WHERE application_id = ?", (app_id,))}
    finally:
        conn.close()


def save_value(app_id: str, field_id: str, value, *, source: str, fingerprint: str, approved: bool = True) -> None:
    conn = get_connection()
    try:
        conn.execute("INSERT INTO application_field_value (application_id, field_id, value_enc, source, approved, field_fingerprint, updated_at) "
                     "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(application_id, field_id) DO UPDATE SET value_enc = excluded.value_enc, "
                     "source = excluded.source, approved = excluded.approved, field_fingerprint = excluded.field_fingerprint, updated_at = excluded.updated_at",
                     (app_id, field_id, crypto.encrypt(json.dumps(value)), source, int(approved), fingerprint, sec.iso()))
        conn.commit()
    finally:
        conn.close()


def _drop_values(app_id: str, field_ids: list[str]) -> None:
    if not field_ids:
        return
    conn = get_connection()
    try:
        conn.executemany("DELETE FROM application_field_value WHERE application_id = ? AND field_id = ?", [(app_id, f) for f in field_ids])
        conn.commit()
    finally:
        conn.close()


# --- review ----------------------------------------------------------------------------------------

def _resume(application: dict) -> dict | None:
    p = tailoring.pdf_path(application)
    if p is None:
        return None
    data = p.read_bytes()
    if not data.startswith(b"%PDF") or len(data) > 5_000_000:
        return None
    return {"bytes": data, "filename": application["tailored_pdf"], "sha256": hashlib.sha256(data).hexdigest()}


def _hash_payload(review_ref: JobRef, form: FormDefinition, values: dict, resume: dict | None, generation: int) -> str:
    canon = json.dumps({"p": review_ref.provider, "e": review_ref.employer_key, "j": review_ref.job_id, "v": form.version,
                        "values": {k: values[k] for k in sorted(values)}, "r": resume["sha256"] if resume else None,
                        "g": generation}, sort_keys=True)
    return hashlib.sha256(canon.encode()).hexdigest()


async def prepare(application: dict, identity: dict, *, flags_ok: bool) -> Review:
    """Refetch the employer's form, drop approvals for anything that changed, and
    build the exact payload the person is about to approve."""
    rv = Review(application_id=application["id"])
    ref = registry.detect(application["source_url"])
    rv.ref = ref
    if ref is None:
        rv.external_reason = "Flockara cannot send applications to this employer's system, so you finish on their site."
        return rv
    adapter = registry.adapter_for(ref.provider)
    cred = credentials.get_active(ref.provider, ref.employer_key)
    rv.credential = cred
    need_ext, why = adapter.requires_external_completion(ref, cred)
    if need_ext:
        rv.external_reason = why
        return rv
    if not flags_ok or not adapter.supports_direct_submit(ref, cred) or not adapter.can_fetch_form(ref):
        rv.external_reason = "Direct submission is not switched on for this employer yet."
        return rv
    rv.direct = True
    try:
        raw = await adapter.fetch_form_definition(ref)
        form = adapter.normalize_form(raw, ref, sec.iso())
    except Exception:  # noqa: BLE001 - never show a provider error
        rv.direct = False
        rv.external_reason = "The employer's form could not be loaded just now. Try again in a moment, or finish on their site."
        return rv
    rv.form, rv.notes = form, list(form.notes)
    prior = _load_form(application["id"])
    if prior:
        old, reviewed = prior
        old_fp = {f.id: f.fingerprint() for f in old.fields}
        new_fp = {f.id: f.fingerprint() for f in form.fields}
        changed = sorted(i for i in set(old_fp) | set(new_fp) if old_fp.get(i) != new_fp.get(i))
        if changed:
            rv.changed = changed
            _drop_values(application["id"], changed)
            _save_form(application["id"], form, keep_review=False)
        else:
            _save_form(application["id"], form, keep_review=True)
    else:
        _save_form(application["id"], form, keep_review=False)
    prof = {e["key"]: e["value"] for e in screening.profile(identity["id"]) if e["saved"]}
    ans = {k: v["value"] for k, v in screening.application_answers(application["id"]).items()}
    rv.resume = _resume(application)
    stored = _stored_values(application["id"])
    rv.plans = mapping.build(form, prof, ans, resume_name=rv.resume["filename"] if rv.resume else None, stored=stored)
    values: dict = {}
    for p in rv.plans:
        f = p.field
        if p.state == Mapping.UNSUPPORTED:
            if f.required:
                rv.blockers.append(f"{f.label}: {p.blocker or 'finish on the employer site'}")
            continue
        if p.approved and p.value not in (None, ""):
            values[f.id] = p.value
        elif f.type == FieldType.CONSENT and f.required:
            rv.consents.append(f)
        elif f.required and f.type != FieldType.FILE:
            rv.missing.append(f)
        elif f.required and f.type == FieldType.FILE and f.id == "resume":
            rv.blockers.append("A tailored resume PDF is needed before this can be sent.")
    for p in rv.plans:
        if p.field.type == FieldType.CONSENT:
            (rv.consents.append(p.field) if p.field.required and p.field not in rv.consents else None)
    rv.values = values
    for problem in adapter.validate_application(form, dict(values), rv.resume):
        if not problem.endswith("is required."):
            rv.blockers.append(problem)
    if not form.complete:
        rv.notes.append("This employer's system does not publish all its questions; an administrator confirmed the form is complete.")
    rv.payload_hash = _hash_payload(ref, form, {**values, **{c.id: True for c in rv.consents}}, rv.resume, application["artifact_generation"])
    return rv


def _answers_digest(values: dict) -> str:
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()[:24]


# --- authorization and submission ----------------------------------------------------------------------

def create_authorization(application: dict, identity: dict, rv: Review, employer_name: str) -> str:
    aid = "auth_" + uuid.uuid4().hex
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO submission_authorization (id, application_id, identity_id, payload_hash, provider, employer_key, employer_name, "
            "form_version, artifact_generation, resume_sha256, answers_digest, consent_version, consent_text_hash, created_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (aid, application["id"], identity["id"], rv.payload_hash, rv.ref.provider, rv.ref.employer_key, employer_name[:160],
             rv.form.version, application["artifact_generation"], rv.resume["sha256"], _answers_digest(rv.values), CONSENT_VERSION,
             hashlib.sha256(CONSENT_TEXT.encode()).hexdigest(), sec.iso(), sec.in_seconds(AUTH_TTL)))
        conn.execute("UPDATE application_form SET reviewed_version = ?, reviewed_at = ? WHERE application_id = ?",
                     (rv.form.version, sec.iso(), application["id"]))
        conn.commit()
    finally:
        conn.close()
    return aid


def _consume_authorization(auth_id: str, application_id: str, identity_id: str) -> dict:
    """Atomic single use. A replay, an expired one, or someone else's all fail alike."""
    conn = get_connection()
    try:
        cur = conn.execute("UPDATE submission_authorization SET consumed_at = ? WHERE id = ? AND application_id = ? AND identity_id = ? "
                           "AND consumed_at IS NULL AND expires_at > ?", (sec.iso(), auth_id, application_id, identity_id, sec.iso()))
        conn.commit()
        if cur.rowcount != 1:
            raise Refused("That approval was already used or has expired. Review the application again.")
        return dict(conn.execute("SELECT * FROM submission_authorization WHERE id = ?", (auth_id,)).fetchone())
    finally:
        conn.close()


def attempts(app_id: str) -> list[dict]:
    conn = get_connection()
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM submission_attempt WHERE application_id = ? ORDER BY created_at, rowid", (app_id,))]
    finally:
        conn.close()


def _idempotency_key(app_id: str, payload_hash: str, generation: int, n: int) -> str:
    return hashlib.sha256(f"{app_id}|{payload_hash}|{generation}|{n}".encode()).hexdigest()[:32]


async def _pace(provider: str) -> None:
    gap = 1.0 - (time.monotonic() - _last_call.get(provider, 0.0))
    if gap > 0:
        await asyncio.sleep(min(gap, 1.0))
    _last_call[provider] = time.monotonic()


async def submit(application: dict, identity: dict, *, posted_payload_hash: str, consents_ok: bool, flags_ok: bool) -> dict:
    """The only path that sends. Returns {"outcome": str, "state": str, "message": str}."""
    fresh = apps.get(application["id"], identity["id"])
    if fresh is None:
        raise Refused("Review the application first. It is not ready to send.")
    prior = attempts(fresh["id"])
    if any(a["status"] in ("success", "resolved_success") for a in prior):
        raise Refused("This application was already sent.")
    if any(a["status"] in ("sent", "uncertain") for a in prior):
        raise Refused("An earlier attempt has no confirmed result yet. Tell us what happened before sending again.")
    if fresh["state"] != "reviewed":
        raise Refused("Review the application first. It is not ready to send.")
    if identity["status"] != "active" or id_store.get_access(identity["id"], "tailorbird")["status"] != "active":
        raise Refused("Your access changed, so nothing was sent.")
    if not consents_ok:
        raise Refused("Tick the confirmation to send this application.")
    if not sec.rate_ok("submit:identity", identity["id"], *PER_IDENTITY_LIMIT):
        raise Refused("You have sent several applications in a short time. Please wait a while.")
    rv = await prepare(fresh, identity, flags_ok=flags_ok)
    if not rv.ready:
        raise Refused(rv.external_reason or "Something is still missing. Review the application again.")
    if rv.changed:
        raise Refused("The employer changed its form while you were reviewing. Review the changes and confirm again.")
    if rv.payload_hash != posted_payload_hash:
        raise Refused("The application changed since you reviewed it. Review it again.")
    cred = rv.credential
    key = credentials.secret_for(cred, rv.ref.employer_key)
    if not key:
        raise Refused("The employer authorization is not active. Finish on the employer site.")
    auth_id = create_authorization(fresh, identity, rv, fresh["employer"])
    auth = _consume_authorization(auth_id, fresh["id"], identity["id"])
    idem = _idempotency_key(fresh["id"], rv.payload_hash, fresh["artifact_generation"], len(prior))
    attempt_id = "att_" + uuid.uuid4().hex
    conn = get_connection()
    try:
        conn.execute("INSERT INTO submission_attempt (id, application_id, authorization_id, idempotency_key, provider, employer_key, status, created_at) "
                     "VALUES (?, ?, ?, ?, ?, ?, 'sent', ?)", (attempt_id, fresh["id"], auth["id"], idem, rv.ref.provider, rv.ref.employer_key, sec.iso()))
        conn.commit()
    except Exception:  # noqa: BLE001 - UNIQUE: the same click twice
        raise Refused("This application is already being sent.")
    finally:
        conn.close()
    sec.rate_record("submit:identity", identity["id"])
    a = apps.transition(fresh["id"], "submission_queued", expected_version=fresh["version"], actor="user", kind="submission_authorized",
                        note=f"consent {CONSENT_VERSION}")
    a = apps.transition(a["id"], "submission_in_progress", expected_version=None, actor="system", kind="submission_started")
    events.record(events.SUBMISSION_ATTEMPTED, identity_id=identity["id"], application_id=a["id"], provider=rv.ref.provider)
    adapter = registry.adapter_for(rv.ref.provider)
    await _pace(rv.ref.provider)
    try:
        result = await adapter.submit_application(rv.form, {**rv.values, **{c.id: True for c in rv.consents}}, rv.resume, idem, key)
    except Exception:  # noqa: BLE001 - after the request may have left, treat as unknown
        result = SubmissionResult(Outcome.UNKNOWN_AFTER_TIMEOUT, message="error")
    return _finish(a, attempt_id, rv, result, identity)


def _finish(application: dict, attempt_id: str, rv: Review, r: SubmissionResult, identity: dict) -> dict:
    o = r.outcome
    status = "success" if o in (Outcome.SUCCESS, Outcome.DUPLICATE_APPLICATION) else "uncertain" if o == Outcome.UNKNOWN_AFTER_TIMEOUT else "failed"
    conn = get_connection()
    try:
        conn.execute("UPDATE submission_attempt SET status = ?, outcome = ?, confirmation_id = ?, receipt_ref = ?, http_status = ?, completed_at = ? WHERE id = ?",
                     (status, o.value, r.confirmation_id, r.receipt_ref, r.http_status, sec.iso(), attempt_id))
        conn.commit()
    finally:
        conn.close()
    aid, ver, actor = application["id"], None, "system"
    msg = SAFE_MESSAGES.get(o, "")
    if o == Outcome.SUCCESS:
        state, kind, msg = "submitted", "submission_succeeded", "Submitted. The employer's system accepted it."
        events.record(events.SUBMISSION_SUCCEEDED, identity_id=identity["id"], application_id=aid, provider=rv.ref.provider)
    elif o == Outcome.DUPLICATE_APPLICATION:
        state, kind = "submitted", "duplicate_at_provider"
        events.record(events.SUBMISSION_SUCCEEDED, identity_id=identity["id"], application_id=aid, provider=rv.ref.provider, reason="duplicate")
    elif o == Outcome.UNKNOWN_AFTER_TIMEOUT:
        state, kind = "submission_uncertain", "submission_uncertain"
        events.record(events.SUBMISSION_UNCERTAIN, identity_id=identity["id"], application_id=aid, provider=rv.ref.provider, outcome="unknown")
    elif o in (Outcome.CAPTCHA_REQUIRED, Outcome.CANDIDATE_BLOCKED, Outcome.ADDITIONAL_SURVEY_REQUIRED):
        state, kind = "external_completion_required", "external_completion"
        events.record(events.EXTERNAL_COMPLETION_REQUIRED, identity_id=identity["id"], application_id=aid, provider=rv.ref.provider, reason=o.value)
    else:
        state, kind = "reviewed", "submission_failed"
        events.record(events.SUBMISSION_FAILED, identity_id=identity["id"], application_id=aid, provider=rv.ref.provider, outcome="failed", reason=o.value)
        if o == Outcome.AUTHENTICATION_FAILURE and rv.credential:
            credentials.mark_rejected(rv.credential["id"])
    note = o.value + (f", confirmation {r.confirmation_id}" if r.confirmation_id else "")
    out = apps.transition(aid, state, expected_version=None, actor=actor, kind=kind, note=note, safe_message=msg[:300] or None,
                          last_error_code=None if o == Outcome.SUCCESS else o.value)
    return {"outcome": o.value, "state": out["state"], "message": msg, "retry_after": r.retry_after,
            "confirmation_id": r.confirmation_id}


def resolve_uncertain(application: dict, identity: dict, verdict: str) -> dict:
    """The person says what really happened after an unclear result. 'arrived'
    accepts it as sent; 'not_arrived' allows a fresh attempt with a new idempotency key."""
    a = apps.get(application["id"], identity["id"])
    if a is None or a["state"] != "submission_uncertain":
        raise Refused("There is nothing to resolve.")
    conn = get_connection()
    try:
        ok = "resolved_success" if verdict == "arrived" else "resolved_failed"
        cur = conn.execute("UPDATE submission_attempt SET status = ?, completed_at = ? WHERE application_id = ? AND status = 'uncertain'",
                           (ok, sec.iso(), a["id"]))
        conn.commit()
        if cur.rowcount == 0:
            raise Refused("There is nothing to resolve.")
    finally:
        conn.close()
    events.record(events.SUBMISSION_RESOLVED, identity_id=identity["id"], application_id=a["id"], reason=verdict)
    if verdict == "arrived":
        return apps.transition(a["id"], "submitted", expected_version=a["version"], actor="user", kind="confirmed_by_user",
                               note="Employer received it, confirmed by you")
    return apps.transition(a["id"], "reviewed", expected_version=a["version"], actor="user", kind="not_received",
                           note="Employer did not receive it, confirmed by you")


def reconcile_stale_attempts() -> int:
    """A process that died between recording an attempt and hearing back leaves it
    'sent'. After a few minutes that is an unknown outcome, never a retry."""
    cutoff = sec.iso(sec.now().replace(microsecond=0) - __import__("datetime").timedelta(seconds=STALE_SENT_SECONDS))
    conn = get_connection()
    try:
        rows = [dict(r) for r in conn.execute("SELECT a.id, a.application_id, p.identity_id FROM submission_attempt a "
                                              "JOIN application p ON p.id = a.application_id WHERE a.status = 'sent' AND a.created_at < ?", (cutoff,))]
    finally:
        conn.close()
    n = 0
    for r in rows:
        conn = get_connection()
        try:
            conn.execute("UPDATE submission_attempt SET status = 'uncertain', outcome = 'unknown_after_timeout', completed_at = ? WHERE id = ?", (sec.iso(), r["id"]))
            conn.commit()
        finally:
            conn.close()
        a = apps.get(r["application_id"], r["identity_id"])
        if a and a["state"] in ("submission_in_progress", "submission_queued"):
            if a["state"] == "submission_queued":
                a = apps.transition(a["id"], "submission_in_progress", expected_version=None, actor="system", kind="submission_started")
            apps.transition(a["id"], "submission_uncertain", expected_version=None, actor="system", kind="submission_uncertain", note="no result recorded")
            events.record(events.SUBMISSION_UNCERTAIN, identity_id=r["identity_id"], application_id=a["id"], outcome="unknown")
            n += 1
    return n


def availability(application: dict, *, flags_ok_for) -> tuple[bool, str, str]:
    """Cheap check with no network call: (direct_possible, provider, reason). Used to
    decide what the application page offers."""
    ref = registry.detect(application["source_url"])
    if ref is None:
        return False, "", "Flockara cannot send applications to this employer's system, so you finish on their site."
    adapter = registry.adapter_for(ref.provider)
    cred = credentials.get_active(ref.provider, ref.employer_key)
    need_ext, why = adapter.requires_external_completion(ref, cred)
    if need_ext:
        return False, ref.provider, why
    if not flags_ok_for(ref.provider) or not adapter.supports_direct_submit(ref, cred):
        return False, ref.provider, "Direct submission is not switched on for this employer yet."
    return True, ref.provider, ""


# --- what the employer's own form asks (no credential, no submission) ------------------
# Reading a Greenhouse board form is a public GET; only SENDING needs the
# employer's authorization. Until 2026-09-24 the two were gated together, so a
# person with no employer credential was asked Flockara's generic catalogue
# questions and then found a different set of questions on the employer's page
# (owner report). This path fetches the real form for display and preparation,
# and never submits anything.

FORM_MAX_AGE_SECONDS = 24 * 3600


def _form_age(app_id: str) -> float | None:
    conn = get_connection()
    try:
        r = conn.execute("SELECT fetched_at FROM application_form WHERE application_id = ?", (app_id,)).fetchone()
    finally:
        conn.close()
    if not r or not r["fetched_at"]:
        return None
    try:
        parsed = sec.parse(r["fetched_at"])
        return max(0.0, time.time() - parsed.timestamp()) if parsed else None
    except Exception:  # noqa: BLE001
        return None


async def employer_questions(application: dict, identity: dict) -> dict | None:
    """The employer's real questions with the answers Flockara already has for
    them, or None when this posting's form cannot be read. Never submits."""
    ref = registry.detect(application["source_url"])
    if ref is None:
        return None
    adapter = registry.adapter_for(ref.provider)
    if not adapter.can_fetch_form(ref):
        return None
    form = None
    age = _form_age(application["id"])
    cached = _load_form(application["id"])
    if cached and age is not None and age < FORM_MAX_AGE_SECONDS:
        form = cached[0]
    if form is None:
        try:
            raw = await adapter.fetch_form_definition(ref)
            form = adapter.normalize_form(raw, ref, sec.iso())
            _save_form(application["id"], form, keep_review=bool(cached))
        except Exception:  # noqa: BLE001 - the employer's site is not ours to depend on
            if not cached:
                return None
            form = cached[0]
    prof = {e["key"]: e["value"] for e in screening.profile(identity["id"]) if e["saved"]}
    ans = {k: v["value"] for k, v in screening.application_answers(application["id"]).items()}
    resume = application.get("tailored_pdf")
    stored = _stored_values(application["id"])
    plans = mapping.build(form, prof, ans, resume_name=resume, stored=stored)
    ready = {Mapping.EXACT, Mapping.HIGH_CONFIDENCE}
    items = []
    for p in plans:
        f = p.field
        if f.type == FieldType.FILE:
            prepared = resume or ""
        elif isinstance(p.value, (list, tuple)):
            prepared = ", ".join(str(v) for v in p.value)
        else:
            prepared = "" if p.value is None else str(p.value)
        row = stored.get(f.id, {})
        sensitive = screening.is_sensitive_label(f.label)
        voluntary = bool(f.voluntary or sensitive or f.group == "compliance")
        choice_missing = f.type in (FieldType.SINGLE_SELECT, FieldType.MULTI_SELECT) and not f.options
        editable = (f.type not in (FieldType.FILE, FieldType.CONSENT, FieldType.VOLUNTARY_DEMOGRAPHIC, FieldType.UNKNOWN)
                    and not voluntary and not choice_missing)
        value = p.value if p.value is not None and not voluntary else ""
        items.append({"id": f.id, "label": f.label, "required": bool(f.required), "voluntary": voluntary,
                      "kind": f.type.value if hasattr(f.type, "value") else str(f.type),
                      "options": list(f.options or [])[:300], "group": f.group, "help": f.help[:500],
                      "prepared": "" if voluntary else prepared[:2000],
                      "value": value, "source": row.get("source", p.source), "editable": editable,
                      "have": bool(prepared) and (p.state in ready or p.source == "user"),
                      "yours": p.state == Mapping.UNSUPPORTED or (f.required and not prepared)})
    missing = [i for i in items if i["required"] and not i["have"] and not i["voluntary"]]
    return {"provider": ref.provider, "employer": ref.employer_key, "fetched_at": form.fetched_at, "version": form.version,
            "fields": items, "missing": missing, "notes": list(form.notes or []),
            "counts": {"total": len(items), "ready": sum(1 for i in items if i["have"]), "missing": len(missing)}}
