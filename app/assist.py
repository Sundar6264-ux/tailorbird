"""Browser assisted apply (Phase 4): what the optional extension may read and report.

The extension never gets a password, a cookie, or a broad token. It gets a short lived
bearer token for one application, honoured only for the hosts the person chose, and it
can read the prepared package for that application and download its resume. It reports
counts and field keys back, never values. Nothing here submits anything: the person
presses the employer's own Submit button, then tells Flockara what happened."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from pathlib import Path
from urllib.parse import urlsplit

from app import settings
from app.ats import registry
from app.db import get_connection

_log = logging.getLogger("tailorbird.assist")
from app.identity import security as sec, store as id_store
from app.workspace import applications as apps, screening, snapshots, tailoring

# A session lives an hour from its last use (long multi step forms need that), and never more than four hours
# in total. The extension learns the remaining time from every package response.
SESSION_TTL = 60 * 60
SESSION_MAX = 4 * 3600
MAX_EXTRA_HOSTS = 8
DEVICE_DAYS = 30
EXTENSION_MIN_VERSION = "1.0.0"
READY_STATES = ("reviewed", "external_completion_required")
PROVIDER_HOSTS = {"greenhouse": ("boards.greenhouse.io", "job-boards.greenhouse.io"), "lever": ("jobs.lever.co",),
                  "ashby": ("jobs.ashbyhq.com",)}
_HOST = re.compile(r"^[a-z0-9]([a-z0-9\-\.]{0,251}[a-z0-9])?$")
MAX_BODY = 64_000   # a full page outline (150 questions) fits; what is stored is trimmed further
ALLOWED_KINDS = {"fill_report", "permission_granted", "permission_denied", "permission_revoked", "confirmation_detected",
                 "mapping_saved", "session_ended", "fallback_used", "unsupported_page", "page_outline"}
# Keys the extension may report: the screening catalog plus the two it derives from the legal name.
REPORT_KEYS = set(screening.CATALOG) | {"first_name", "last_name"}
SERVER_FIELD_KEY = re.compile(r"^employer_field_[0-9a-f]{16}$")
PROFILE_KINDS = {"fill_report", "mapping_saved", "page_outline", "unsupported_page"}
CONFIDENCE = {"high", "medium", "low"}
# Answers that are filled for the person automatically (after the person's own review in
# Flockara). Everything else is offered as a suggestion the person fills field by field.
FILL_KINDS = ("stable", "role")
BLOCKED_HOSTS = {"flockara.com", "localhost", "127.0.0.1"}


class AssistError(Exception):
    def __init__(self, code: str, message: str = "", status: int = 400):
        super().__init__(message or code)
        self.code, self.status = code, status


def _host_of(url: str) -> str | None:
    p = urlsplit(url or "")
    h = (p.hostname or "").lower()
    if p.scheme not in ("http", "https") or not h or not _HOST.match(h):
        return None
    return h


def allowed_hosts_for(application: dict, extra_url: str = "") -> list[str]:
    """The hosts this application may be filled on: the job's own host, the ATS's
    application hosts, and one page the person names themselves."""
    hosts: list[str] = []
    src = _host_of(application["source_url"])
    if src:
        hosts.append(src)
    ref = registry.detect(application["source_url"])
    if ref:
        hosts += list(PROVIDER_HOSTS.get(ref.provider, ()))
    if extra_url:
        h = _host_of(extra_url)
        if h and not re.fullmatch(r"[\d\.]+", h) or (h and settings.ASSIST_ALLOW_LOCAL):
            hosts.append(h)
    return sorted({h for h in hosts if h not in _blocked()})


def _blocked() -> set[str]:
    """Hosts a session may never cover: Flockara itself, and local addresses outside local testing."""
    return BLOCKED_HOSTS - ({"localhost", "127.0.0.1"} if settings.ASSIST_ALLOW_LOCAL else set())


def _event(conn, app_id: str, identity_id: str, kind: str, host: str | None, detail: dict | None = None) -> None:
    conn.execute("INSERT INTO assist_event (application_id, identity_id, occurred_at, kind, host, detail_json) VALUES (?, ?, ?, ?, ?, ?)",
                 (app_id, identity_id, sec.iso(), kind, host, _fit(detail or {}, 48000 if kind == "page_outline" else 12000)))


def _fit(detail: dict, limit: int = 12000) -> str:
    """JSON for a stored detail, shortened by dropping whole outline entries, never by cutting the text (a
    cut would leave invalid JSON)."""
    text = json.dumps(detail)
    while len(text) > limit and isinstance(detail.get("questions"), list) and detail["questions"]:
        detail["questions"] = detail["questions"][: max(0, len(detail["questions"]) * 3 // 4)]
        text = json.dumps(detail)
    return text if len(text) <= limit else json.dumps({"truncated": True})


def start(application: dict, identity: dict, extra_url: str = "") -> tuple[str, list[str]]:  # noqa: C901
    if application["state"] not in READY_STATES:
        raise AssistError("not_ready", "Review the application in Flockara first.", 409)
    hosts = allowed_hosts_for(application, extra_url)
    if not hosts:
        raise AssistError("no_hosts", "There is no employer page to fill.", 400)
    token = sec.new_token(32)
    conn = get_connection()
    try:
        conn.execute("UPDATE assist_session SET revoked_at = ? WHERE application_id = ? AND revoked_at IS NULL", (sec.iso(), application["id"]))
        conn.execute("INSERT INTO assist_session (id, identity_id, application_id, allowed_hosts, created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?)",
                     (sec.sha256(token), identity["id"], application["id"], json.dumps(hosts), sec.iso(), sec.in_seconds(SESSION_TTL)))
        _event(conn, application["id"], identity["id"], "session_started", hosts[0], {"hosts": len(hosts)})
        conn.commit()
    finally:
        conn.close()
    return token, hosts


def revoke(application_id: str, identity_id: str) -> int:
    conn = get_connection()
    try:
        cur = conn.execute("UPDATE assist_session SET revoked_at = ? WHERE application_id = ? AND identity_id = ? AND revoked_at IS NULL",
                           (sec.iso(), application_id, identity_id))
        if cur.rowcount:
            _event(conn, application_id, identity_id, "session_ended", None, {"by": "user"})
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


def active_session(application_id: str) -> dict | None:
    conn = get_connection()
    try:
        r = conn.execute("SELECT * FROM assist_session WHERE application_id = ? AND revoked_at IS NULL AND expires_at > ? "
                         "ORDER BY created_at DESC LIMIT 1", (application_id, sec.iso())).fetchone()
        return dict(r) if r else None
    finally:
        conn.close()


def authenticate(token: str, host: str) -> tuple[dict, dict, dict]:
    """(session, identity, application) or AssistError. Every call re-checks the person's
    status, Tailorbird access, the application's state and the host."""
    if not token or len(token) > 200:
        raise AssistError("unauthorized", status=401)
    conn = get_connection()
    try:
        r = conn.execute("SELECT * FROM assist_session WHERE id = ?", (sec.sha256(token),)).fetchone()
        if r is None or r["revoked_at"] or r["expires_at"] <= sec.iso():
            raise AssistError("expired", "This session ended. Start again from Flockara.", 401)
        s = dict(r)
        conn.execute("UPDATE assist_session SET last_used_at = ? WHERE id = ?", (sec.iso(), s["id"]))
        conn.commit()
    finally:
        conn.close()
    identity = id_store.get_identity(s["identity_id"])
    if identity is None or identity["status"] != "active" or id_store.get_access(identity["id"], "tailorbird")["status"] != "active":
        raise AssistError("access_changed", "Your access changed.", 403)
    application = apps.get(s["application_id"], identity["id"])
    if application is None or application["state"] not in READY_STATES:
        raise AssistError("not_ready", "The application is no longer ready.", 409)
    if (host or "").lower() not in json.loads(s["allowed_hosts"]):
        raise AssistError("host_not_allowed", "This is not the employer page chosen for this application.", 403)
    s["expires_at"] = _slide(s)
    s["expires_in"] = max(0, int((sec.parse(s["expires_at"]) - sec.now()).total_seconds()))
    return s, identity, application


def _slide(s: dict) -> str:
    """Extend a session that is in use by up to SESSION_TTL, capped at SESSION_MAX after it started."""
    cap = sec.parse(s["created_at"]).timestamp() + SESSION_MAX
    new = min(sec.now().timestamp() + SESSION_TTL, cap)
    from datetime import datetime, timezone
    iso = datetime.fromtimestamp(new, timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    if iso > s["expires_at"]:
        conn = get_connection()
        try:
            conn.execute("UPDATE assist_session SET expires_at = ? WHERE id = ?", (iso, s["id"]))
            conn.commit()
        finally:
            conn.close()
        return iso
    return s["expires_at"]


def add_host(session: dict, identity: dict, application: dict, host: str) -> list[str]:
    """The person pressed "Use this page" on a site the session did not name (a company career site, a
    redirect to another applicant system). Allowed for real web hosts only, a few per session."""
    h = (host or "").lower()
    if not _HOST.match(h) or h in _blocked() or (re.fullmatch(r"[\d.]+", h) and not settings.ASSIST_ALLOW_LOCAL):
        raise AssistError("host_add_failed", "That page cannot be used.", 400)
    hosts = json.loads(session["allowed_hosts"])
    if h in hosts:
        return hosts
    if len(hosts) >= len(allowed_hosts_for(application)) + MAX_EXTRA_HOSTS:
        raise AssistError("too_many_hosts", "Too many pages were added to this application already.", 409)
    hosts.append(h)
    conn = get_connection()
    try:
        conn.execute("UPDATE assist_session SET allowed_hosts = ? WHERE id = ?", (json.dumps(hosts), session["id"]))
        _event(conn, application["id"], identity["id"], "host_added", h, {"hosts": len(hosts)})
        conn.commit()
    finally:
        conn.close()
    return hosts


def package(application: dict, identity: dict, host: str) -> dict:
    """The approved, reviewed package for one application. Sensitive answers are never
    included; review-required answers are offered as suggestions, not auto filled."""
    prof = screening.profile(identity["id"])
    items = []
    for e in prof:
        if not e["saved"] or e["category"] not in screening.PROFILE_CATEGORIES:
            continue
        kind = "stable" if e["category"] == "stable" else "review"
        items.append({"key": e["key"], "label": e["label"], "value": e["value"], "kind": kind, "stale": bool(e["stale"])})
    withheld = 0
    for key, a in screening.application_answers(application["id"]).items():
        spec = screening.CATALOG.get(key)
        if not spec:
            continue
        if spec["category"] == "sensitive":
            withheld += 1
            continue
        items.append({"key": key, "label": spec["label"], "value": a["value"], "kind": "role", "stale": False})
    ref = registry.detect(application["source_url"])
    server_fields = []
    # The real board form may offer exact ids and choices. Include only values the
    # person has approved for this exact field, and only on the source board host.
    # A redirect to a different career site must continue using heuristic matching.
    source_host = (urlsplit(application.get("source_url") or "").hostname or "").lower()
    server_host_allowed = bool(host) and (host.lower() == source_host or
                                          bool(ref and host.lower() in PROVIDER_HOSTS.get(ref.provider, ())))
    if not host or server_host_allowed:
        try:
            from app.ats import mapping as ats_mapping, submission
            cached = submission._load_form(application["id"])
            if cached:
                form = cached[0]
                prof_values = {e["key"]: e["value"] for e in prof if e["saved"]}
                answer_values = {k: v["value"] for k, v in screening.application_answers(application["id"]).items()}
                plans = ats_mapping.build(form, prof_values, answer_values,
                                          resume_name=application.get("tailored_pdf"),
                                          stored=submission._stored_values(application["id"]))
                for plan in plans:
                    f = plan.field
                    if (not plan.approved or plan.value in (None, "", []) or f.voluntary or
                            screening.is_sensitive_label(f.label) or f.group == "compliance" or
                            f.type.value in ("file", "consent", "voluntary_demographic", "unknown")):
                        continue
                    item_key = "employer_field_" + hashlib.sha256(f.id.encode()).hexdigest()[:16]
                    value = plan.value
                    if f.type.value == "boolean":
                        value = "Yes" if value is True else "No" if value is False else str(value)
                    items.append({"key": item_key, "label": f.label, "value": value, "kind": "field", "stale": False})
                    if server_host_allowed:
                        server_fields.append({"id": f.id, "key": item_key, "value": value,
                                              "label": f.label, "answer": "yesno" if f.type.value == "boolean" else "text"})
        except Exception:  # noqa: BLE001 - a stale board form must not break the application package
            server_fields = []
    pdf = tailoring.pdf_path(application)
    conn = get_connection()
    try:
        learned = [dict(r) for r in conn.execute("SELECT question_hash, answer_key FROM assist_mapping WHERE identity_id = ? AND host = ?",
                                                 (identity["id"], host))]
    finally:
        conn.close()
    return {"application_id": application["id"], "employer": application["employer"], "title": application["title"],
            "provider": ref.provider if ref else None, "items": items, "server_fields": server_fields,
            "withheld_sensitive": withheld,
            "resume": ({"filename": application["tailored_pdf"], "sha256": hashlib.sha256(pdf.read_bytes()).hexdigest()} if pdf else None),
            "learned": learned, "fill_kinds": list(FILL_KINDS) + (["field"] if server_fields else [])}


def record(application: dict, identity: dict, body: dict, host: str) -> None:
    """Store a report. Only whitelisted, value-free fields survive."""
    kind = str(body.get("kind", ""))
    if kind not in ALLOWED_KINDS:
        raise AssistError("bad_kind", status=400)
    detail = _detail(kind, body, identity, host)
    conn = get_connection()
    try:
        _event(conn, application["id"], identity["id"], kind, host, detail)
        confirmed = kind == "confirmation_detected" and detail.get("reliable")
        if confirmed:
            conn.execute("INSERT INTO application_event (application_id, occurred_at, from_state, to_state, kind, actor, note) "
                         "VALUES (?, ?, NULL, NULL, 'confirmation_detected', 'extension', ?)",
                         (application["id"], sec.iso(), ("Employer page showed a confirmation" + (f" ({detail['confirmation_id']})" if detail.get("confirmation_id") else "") + ".")[:200]))
        conn.commit()
    finally:
        conn.close()
    if confirmed:
        _mark_submitted(application, detail)


def _mark_submitted(application: dict, detail: dict) -> None:
    """The employer's own page said the application went in, so record it rather
    than asking the person to tell us what we already saw (owner report,
    2026-09-24). Only on the extension's reliable signal, and only along a legal
    path; the person can still change it afterwards. The Tailorbird tracker
    follows through workspace/board_sync.py."""
    from app.workspace import applications as apps, states
    note = "the employer page showed a confirmation" + (f" ({detail['confirmation_id']})" if detail.get("confirmation_id") else "")
    try:
        current = apps.get(application["id"], application["identity_id"])
        if current is None or current["state"] == "submitted":
            return
        path = ["submitted"]
        if "submitted" not in states.TRANSITIONS.get(current["state"], set()):
            if "external_completion_required" in states.TRANSITIONS.get(current["state"], set()):
                path = ["external_completion_required", "submitted"]
            else:
                return
        for state in path:
            current = apps.transition(current["id"], state, expected_version=current["version"],
                                      actor="extension", kind="state_change", note=note)
    except Exception:  # noqa: BLE001 - the report is already stored
        _log.warning("could not mark %s submitted from a confirmation", application.get("id"), exc_info=True)


def _count(v) -> int:
    t = str(v if v is not None else 0)
    return int(t) if t.isdigit() and len(t) < 7 else 0


def _detail(kind: str, body: dict, identity: dict, host: str) -> dict:
    """The value free part of a report that is kept."""
    detail: dict = {}
    if kind == "fill_report":
        allowed_report_key = lambda key: key in REPORT_KEYS or bool(SERVER_FIELD_KEY.fullmatch(key))
        filled = [{"key": str(f.get("key", ""))[:40], "confidence": f.get("confidence") if f.get("confidence") in CONFIDENCE else "low"}
                  for f in (body.get("filled") or [])[:100] if isinstance(f, dict) and allowed_report_key(str(f.get("key", "")))]
        detail = {"filled": filled, "uncertain": [str(k)[:40] for k in (body.get("uncertain") or [])[:100] if allowed_report_key(str(k))],
                  "unmatched": int(body.get("unmatched") or 0) if str(body.get("unmatched") or 0).isdigit() else 0,
                  "resume": body.get("resume") if body.get("resume") in ("attached", "blocked", "not_found", "skipped", "has_value") else "skipped",
                  "ambiguous": _count(body.get("ambiguous")), "had_value": _count(body.get("had_value")),
                  "required_left": _count(body.get("required_left")),
                  "rules_version": re.sub(r"[^0-9A-Za-z.\-]", "", str(body.get("rules_version", "")))[:20],
                  "frame": "frame" if body.get("frame") == "frame" else "top",
                  "mode": "profile" if body.get("mode") == "profile" else "application"}
    elif kind == "confirmation_detected":
        c = body.get("confirmation") if isinstance(body.get("confirmation"), dict) else {}
        detail = {"reliable": bool(c.get("reliable")), "provider": str(c.get("provider", ""))[:30],
                  "confirmation_id": re.sub(r"[^A-Za-z0-9_\-]", "", str(c.get("confirmation_id", "")))[:60]}
    elif kind == "mapping_saved":
        m = body.get("mapping") if isinstance(body.get("mapping"), dict) else {}
        qh, key = str(m.get("question_hash", "")), str(m.get("key", ""))
        if not re.fullmatch(r"[0-9a-f]{16,64}", qh) or key not in screening.CATALOG or screening.CATALOG[key]["category"] == "sensitive":
            raise AssistError("bad_mapping", status=400)
        conn = get_connection()
        try:
            conn.execute("INSERT INTO assist_mapping (identity_id, host, question_hash, answer_key, created_at) VALUES (?, ?, ?, ?, ?) "
                         "ON CONFLICT(identity_id, host, question_hash) DO UPDATE SET answer_key = excluded.answer_key", (identity["id"], host, qh, key, sec.iso()))
            conn.commit()
        finally:
            conn.close()
        detail = {"key": key}
    elif kind == "page_outline":
        # Sent only when the person presses "Send this page's questions". The employer's question wording
        # and field kinds, which is what a matching rule needs; never an answer or a field's value.
        items = []
        for q in (body.get("outline") or [])[:150]:
            if not isinstance(q, dict):
                continue
            items.append({"kind": re.sub(r"[^a-z_]", "", str(q.get("kind", "")))[:20], "reason": re.sub(r"[^a-z_]", "", str(q.get("reason", "")))[:20],
                          "label": _clean_label(q.get("label")), "options": _count(q.get("options")), "required": bool(q.get("required")),
                          "ac": re.sub(r"[^a-z\-]", "", str(q.get("ac", "")))[:30],
                          # How the form is built (2026-10-01), for writing rules from evidence: the choices'
                          # wording, the element, and how its label is attached. Structure only, never values.
                          "option_texts": [_clean_label(t)[:80] for t in (q.get("option_texts") or [])[:25] if isinstance(t, str)],
                          "tag": _token(q.get("tag"), 20), "type": _token(q.get("type"), 20), "role": _token(q.get("role"), 30),
                          "label_via": _token(q.get("label_via"), 20), "automation_id": _token(q.get("automation_id"), 60),
                          "name": _token(q.get("name"), 60)})
        page = body.get("page") if isinstance(body.get("page"), dict) else {}
        detail = {"questions": items, "rules_version": re.sub(r"[^0-9A-Za-z.\-]", "", str(body.get("rules_version", "")))[:20],
                  "page": {"path": re.sub(r"[^\w/.\-:%]", "", re.split(r"[?#]", str(page.get("path", "")))[0])[:200], "heading": _clean_label(page.get("heading"))[:120],
                           "frames": _count(page.get("frames")), "shadow_roots": _count(page.get("shadow_roots"))}}
    return detail


def _token(v, limit: int) -> str:
    """An identifier-like attribute (tag, role, data-automation-id, name): letters, digits and _ - : . [ ] only."""
    return re.sub(r"[^\w\-:.\[\]]", "", str(v or ""))[:limit]


_EMAILISH = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+|\+?\d[\d\s().-]{7,}\d")


def _clean_label(v) -> str:
    """A question's wording, with anything that looks like an email address or a phone number removed, in
    case a page puts the person's own details into a label."""
    return _EMAILISH.sub("[removed]", str(v or ""))[:160]


def last_report(application_id: str) -> dict | None:
    conn = get_connection()
    try:
        r = conn.execute("SELECT occurred_at, kind, host, detail_json FROM assist_event WHERE application_id = ? AND kind IN ('fill_report', 'confirmation_detected') "
                         "ORDER BY id DESC LIMIT 1", (application_id,)).fetchone()
        return {**dict(r), "detail": json.loads(r["detail_json"])} if r else None
    finally:
        conn.close()


# --- matching rules for the extension -------------------------------------------------------------------

RULES_PATH = Path(__file__).resolve().parent.parent / "extension" / "rules.json"
_rules_cache: tuple[float, dict] | None = None


def rules() -> dict:
    """The newest matching rules. The extension ships a copy of the same file; this one wins, so wording can
    be taught to every installed extension by editing extension/rules.json here, with no store update."""
    global _rules_cache
    mtime = RULES_PATH.stat().st_mtime
    if _rules_cache is None or _rules_cache[0] != mtime:
        _rules_cache = (mtime, json.loads(RULES_PATH.read_text()))
    return _rules_cache[1]


def config(extension_version: str, enabled: bool) -> dict:
    return {"rules": rules(), "min_version": EXTENSION_MIN_VERSION, "disabled": not enabled, "messages": {},
            "server_time": sec.iso(), "your_version": re.sub(r"[^0-9.]", "", extension_version or "")[:20]}


# --- connected browsers (profile mode) ------------------------------------------------------------------

def connect_device(identity: dict, label: str) -> tuple[str, int]:
    token = sec.new_token(32)
    conn = get_connection()
    try:
        conn.execute("INSERT INTO assist_device (id, identity_id, label, created_at, expires_at) VALUES (?, ?, ?, ?, ?)",
                     (sec.sha256(token), identity["id"], re.sub(r"[\r\n]", " ", label or "")[:60], sec.iso(), sec.in_seconds(DEVICE_DAYS * 86400)))
        conn.commit()
    finally:
        conn.close()
    return token, DEVICE_DAYS


def devices(identity_id: str) -> list[dict]:
    conn = get_connection()
    try:
        return [dict(r) for r in conn.execute("SELECT id, label, created_at, expires_at, last_used_at FROM assist_device WHERE identity_id = ? "
                                              "AND revoked_at IS NULL AND expires_at > ? ORDER BY created_at DESC", (identity_id, sec.iso()))]
    finally:
        conn.close()


def revoke_device(identity_id: str, device_id: str) -> int:
    conn = get_connection()
    try:
        n = conn.execute("UPDATE assist_device SET revoked_at = ? WHERE id = ? AND identity_id = ? AND revoked_at IS NULL",
                         (sec.iso(), device_id, identity_id)).rowcount
        conn.commit()
        return n
    finally:
        conn.close()


def authenticate_device(token: str) -> tuple[dict, dict]:
    if not token or len(token) > 200:
        raise AssistError("unauthorized", status=401)
    conn = get_connection()
    try:
        r = conn.execute("SELECT * FROM assist_device WHERE id = ?", (sec.sha256(token),)).fetchone()
        if r is None or r["revoked_at"] or r["expires_at"] <= sec.iso():
            raise AssistError("expired", "This browser is no longer connected. Connect it again from Flockara.", 401)
        conn.execute("UPDATE assist_device SET last_used_at = ? WHERE id = ?", (sec.iso(), r["id"]))
        conn.commit()
        d = dict(r)
    finally:
        conn.close()
    identity = id_store.get_identity(d["identity_id"])
    if identity is None or identity["status"] != "active" or id_store.get_access(identity["id"], "tailorbird")["status"] != "active":
        raise AssistError("access_changed", "Your access changed.", 403)
    return d, identity


def profile_package(identity: dict, host: str) -> dict:
    """Profile mode: the person's stable, reviewed answers only. No role specific answers (they belong to one
    application), no review-required ones (salary, dates), never sensitive ones, and no resume."""
    items = []
    for e in screening.profile(identity["id"]):
        if e["saved"] and e["category"] == "stable":
            items.append({"key": e["key"], "label": e["label"], "value": e["value"], "kind": "stable", "stale": bool(e["stale"])})
    conn = get_connection()
    try:
        learned = [dict(r) for r in conn.execute("SELECT question_hash, answer_key FROM assist_mapping WHERE identity_id = ? AND host = ?",
                                                 (identity["id"], host))]
    finally:
        conn.close()
    return {"mode": "profile", "application_id": None, "employer": "", "title": "", "provider": None, "items": items,
            "withheld_sensitive": 0, "resume": None, "learned": learned, "fill_kinds": ["stable"]}


def record_profile(identity: dict, body: dict, host: str) -> None:
    kind = str(body.get("kind", ""))
    if kind not in PROFILE_KINDS:
        raise AssistError("bad_kind", status=400)
    detail = _detail(kind, body, identity, host)
    conn = get_connection()
    try:
        conn.execute("INSERT INTO assist_profile_event (identity_id, occurred_at, kind, host, detail_json) VALUES (?, ?, ?, ?, ?)",
                     (identity["id"], sec.iso(), kind, host, _fit(detail, 48000 if kind == "page_outline" else 12000)))
        conn.commit()
    finally:
        conn.close()


def session_for(token: str) -> tuple[dict, dict, dict]:
    """(session, identity, application) for a live token, whatever host it is used from: adding a host is
    exactly the case where the current host is not in the list yet."""
    if not token or len(token) > 200:
        raise AssistError("unauthorized", status=401)
    conn = get_connection()
    try:
        r = conn.execute("SELECT * FROM assist_session WHERE id = ?", (sec.sha256(token),)).fetchone()
    finally:
        conn.close()
    if r is None or r["revoked_at"] or r["expires_at"] <= sec.iso():
        raise AssistError("expired", "This session ended. Start again from Flockara.", 401)
    s = dict(r)
    identity = id_store.get_identity(s["identity_id"])
    if identity is None or identity["status"] != "active" or id_store.get_access(identity["id"], "tailorbird")["status"] != "active":
        raise AssistError("access_changed", "Your access changed.", 403)
    application = apps.get(s["application_id"], identity["id"])
    if application is None or application["state"] not in READY_STATES:
        raise AssistError("not_ready", "The application is no longer ready.", 409)
    return s, identity, application
