"""The screening Q&A profile: reusable answers, per application answers, and the
readiness rule that decides whether an application can be reviewed.

Four kinds of answer, four rules:
  stable           reuse after the person approved it (name, phone, work authorization)
  review_required  reuse only with the saved value and its last reviewed date shown;
                   goes stale after 180 days (salary, start date, notice period)
  role_specific    always written per application (why this company); AI may draft
                   later, the person always reviews
  sensitive        never filled silently, never reused; reviewed for each application
Answers are encrypted at rest and never written to logs or audit events."""

from __future__ import annotations

import json
import re
from datetime import timedelta

from app.db import get_connection
from app.identity import events, security as sec
from app.workspace import crypto

STALE_DAYS = 180
MAX_ANSWER = 4000
SENSITIVE_LABEL = re.compile(
    r"\b(?:gender|race|ethnic(?:ity)?|veteran|disabilit(?:y|ies)|demographic|sexual orientation|"
    r"pronouns?|military service|criminal (?:history|record|background)|convictions?)\b", re.I)


def is_sensitive_label(label: str) -> bool:
    """Keep voluntary identity, disability and criminal-history answers out of autofill packages."""
    return bool(SENSITIVE_LABEL.search(label or ""))

# key: (label, category, sensitivity, answer_type, needed_for_readiness, hint)
CATALOG: dict[str, dict] = {}


def _q(key, label, category, sensitivity="normal", type_="text", needed=False, hint="", choices=()):
    CATALOG[key] = {"key": key, "label": label, "category": category, "sensitivity": sensitivity, "type": type_,
                    "needed": needed, "hint": hint, "choices": tuple(choices)}


for k, l, s, n in (("legal_name", "Legal name", "personal", True), ("preferred_name", "Preferred name", "normal", False),
                   ("email", "Email", "personal", True), ("phone", "Phone", "personal", True),
                   ("city", "City", "personal", False), ("country", "Country", "personal", True),
                   ("linkedin", "LinkedIn", "normal", False), ("portfolio", "Portfolio or website", "normal", False)):
    _q(k, l, "stable", s, {"email": "email", "phone": "tel", "linkedin": "url", "portfolio": "url"}.get(k, "text"), n)
_q("work_authorization", "Work authorization", "stable", "personal", "text", True,
   "For example: authorized to work in the US without sponsorship")
_q("sponsorship_required", "Do you need visa sponsorship?", "stable", "personal", "select", True,
   choices=(("Yes", "Yes"), ("No", "No")))
_q("relocation", "Open to relocation?", "stable", "normal", "select", choices=(
    ("Yes", "Yes"), ("No", "No"), ("It depends", "It depends on the role or location")))
# "Remote only" has to stay sayable: fit engine v2 reads this answer and only
# treats an on-site posting as a conflict when the words "remote" and "only" are
# both in it. A plain "Remote" would silently switch that check off.
_q("remote_preference", "Remote work preference", "stable", "normal", "select", choices=(
    ("Remote only", "Remote only"), ("Remote preferred", "Remote preferred, open to some office time"),
    ("Hybrid", "Hybrid"), ("On-site", "On-site"), ("No preference", "No preference")))
_q("salary_expectation", "Salary expectation", "review_required", "personal", "text", True, "A number or a range, with currency")
_q("start_date", "Earliest start date", "review_required", "normal", "text", True,
   "A date, such as 2026-10-01, or a phrase such as Immediately")
_q("notice_period", "Notice period", "review_required", "normal", "select", choices=(
    ("Available immediately", "Available immediately"), ("2 weeks", "2 weeks"), ("1 month", "1 month"),
    ("2 months", "2 months"), ("3 months", "3 months"), ("Flexible", "Flexible / discuss with employer")))
_q("travel_willingness", "Willingness to travel", "review_required", "normal", "select", choices=(
    ("Not willing to travel", "Not willing to travel"), ("Up to 10%", "Up to 10%"),
    ("Up to 25%", "Up to 25%"), ("Up to 50%", "Up to 50%"), ("Up to 75%", "Up to 75%"),
    ("Any amount", "Any amount")))
_q("years_experience", "Years of experience", "review_required", "normal", "number")
_q("management_experience", "Management experience", "review_required", "normal", "text")

# Added 2026-09-24. Seventeen questions real application forms ask over and over,
# most of them as a fixed list so the answer is one tap rather than typing the same
# sentence for the hundredth time. Every one is optional (`needed=False`): the
# readiness count and the application gate are unchanged by this, so nobody's
# queue suddenly goes from ready to not ready because the catalogue grew.
_q("github", "GitHub", "stable", "normal", "url")
_q("state_region", "State or region", "stable", "personal", "text", False,
   "Many US forms ask for this separately from the city")
_q("visa_status", "Visa or work status", "stable", "personal", "select", False, "", choices=(
    ("US citizen", "US citizen"), ("Permanent resident", "Permanent resident (green card)"),
    ("H-1B", "H-1B"), ("F-1 OPT or CPT", "F-1 student, OPT or CPT"), ("TN", "TN"),
    ("Other work visa", "Other work visa"), ("Not in the US", "Not in the US")))
_q("highest_education", "Highest level of education", "stable", "normal", "select", False, "", choices=(
    ("High school", "High school or equivalent"), ("Associate degree", "Associate degree"),
    ("Bachelor's degree", "Bachelor's degree"), ("Master's degree", "Master's degree"), ("MBA", "MBA"),
    ("Doctorate", "Doctorate (PhD)"), ("Other", "Other")))
_q("field_of_study", "Field of study", "stable", "normal", "text", False, "For example: Computer Science")
_q("security_clearance", "Security clearance", "stable", "personal", "select", False, "", choices=(
    ("None", "None"), ("Confidential", "Confidential"), ("Secret", "Secret"), ("Top Secret", "Top Secret"),
    ("Top Secret SCI", "Top Secret / SCI"), ("Held previously", "Held one previously, now expired")))
_q("referral_source", "How did you hear about us?", "stable", "normal", "select", False,
   "Asked on most forms, and required on many", choices=(
    ("Job board", "A job board"), ("LinkedIn", "LinkedIn"), ("Company website", "The company's own website"),
    ("Employee referral", "Referred by an employee"), ("Recruiter", "A recruiter contacted me"),
    ("Event", "A career fair or event"), ("Social media", "Social media"), ("Other", "Other")))
_q("employment_type", "Employment type you want", "stable", "normal", "select", False, "", choices=(
    ("Full-time", "Full-time"), ("Part-time", "Part-time"), ("Contract", "Contract"),
    ("Internship", "Internship"), ("Open to any", "Open to any of these")))
_q("languages", "Languages you speak", "stable", "normal", "text", False, "For example: English, Telugu, Hindi")
_q("non_compete", "Bound by a non-compete or NDA?", "stable", "personal", "select", False, "", choices=(
    ("No", "No"), ("Yes", "Yes")))
_q("driver_license", "Valid driver's licence?", "stable", "normal", "select", False, "", choices=(
    ("Yes", "Yes"), ("No", "No")))
_q("current_title", "Current job title", "review_required", "normal", "text")
_q("current_company", "Current or most recent employer", "review_required", "normal", "text")
_q("current_salary", "Current compensation", "review_required", "personal", "text",
   False, "Some places may not ask this. Leave it empty if you would rather not say")
_q("salary_type", "How you quote your pay", "review_required", "normal", "select", False, "", choices=(
    ("Annual", "Annual salary"), ("Hourly", "Hourly rate"), ("Daily", "Daily rate"),
    ("Open", "Open to discuss")))
_q("why_company", "Why this company?", "role_specific", "normal", "long", True)
_q("why_role", "Why this role?", "role_specific", "normal", "long", True)
_q("relevant_project", "Relevant project experience", "role_specific", "normal", "long")
for k, l in (("disability", "Disability status"), ("veteran_status", "Veteran status"), ("gender", "Gender"),
             ("race_ethnicity", "Race or ethnicity"), ("demographic_survey", "Demographic survey"),
             ("background_disclosure", "Background disclosures"), ("pronouns", "Pronouns")):
    _q(k, l, "sensitive", "sensitive", "text", False, "Voluntary. Never filled in for you.")
# Employers ask this on nearly every form, and it is still an age question, so it
# lives here: saved so you stop retyping it, never filled in for you.
_q("age_18", "Are you 18 or older?", "sensitive", "sensitive", "select", False,
   "Voluntary. Never filled in for you.", choices=(("Yes", "Yes"), ("No", "No")))

# Added 2026-10-01 from 237 real application forms (Greenhouse, Lever, Ashby; research/ats in career-central):
# the reusable questions employers asked most often that the catalogue did not have. Questions that name the
# employer or the job's office are "review" answers: reused, but shown for checking each time.
_YES_NO = (("Yes", "Yes"), ("No", "No"))
_q("twitter", "X (Twitter) profile", "stable", "normal", "url")
_q("postal_code", "Postal or ZIP code", "stable", "personal", "text")
_q("certifications", "Professional certifications", "stable", "normal", "long", False,
   "One per line, with the issuer, for example: AWS Certified Cloud Practitioner (Amazon)")
_q("background_check_willing", "Willing to complete a background check if offered the job?", "stable", "normal",
   "select", False, "Only questions asking if you are willing. Statements to acknowledge and criminal history are never filled.",
   choices=_YES_NO)
_q("government_employment", "Do you work, or have you worked, for a government?", "stable", "personal", "select", False,
   "US federal, state or local government, including the military, or a government official.",
   choices=(("No", "No"), ("Yes", "Yes")))
_q("previously_employed_here", "Have you worked for the employer before?", "review_required", "normal", "select", False,
   "Your usual answer. Forms name the company and often its affiliates, so check it for each one.",
   choices=(("No", "No"), ("Yes", "Yes")))
_q("relatives_at_company", "Do you have relatives or close relationships at the employer?", "review_required", "personal",
   "select", False, "Your usual answer; checked for each employer.", choices=(("No", "No"), ("Yes", "Yes")))
_q("onsite_hybrid_willing", "Willing to work on site or hybrid as the job requires?", "review_required", "normal", "select",
   False, "Forms name the office and the days, so it is shown for checking each time.", choices=_YES_NO)
_q("salary_range_ok", "Does the pay range in the posting work for you?", "review_required", "normal", "select", False,
   "Asked as Yes or No against the range in the job description.", choices=_YES_NO)

CATEGORIES = (("stable", "Stable answers", "Reused after you approve them."),
              ("review_required", "Answers to review", "Reused with the saved value and date shown; check them before each use."),
              ("role_specific", "Role specific", "Written for each application. You review every one."),
              ("sensitive", "Sensitive and voluntary", "Never filled in silently. You decide for each application."))
# Reused automatically once approved: these are what a package or the extension
# may fill. Sensitive answers are deliberately NOT here.
PROFILE_CATEGORIES = ("stable", "review_required")
# What the person may SAVE on the Screening Q&A page. Sensitive answers were not
# savable at all until 2026-09-23, which meant retyping disability, veteran and
# demographic answers on every application. They can be saved now, and the rule
# that matters is kept: a saved sensitive answer is never reused on its own. It
# is offered back on the application, the person confirms it there, and it stays
# out of every package, the extension and the autofill path (assist.package).
STORABLE_CATEGORIES = PROFILE_CATEGORIES + ("sensitive",)


def normalize(text: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", "", (text or "").lower()).strip()


def clean_value(v: str) -> str:
    v = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", v or "").strip()
    return v[:MAX_ANSWER]


# --- profile answers --------------------------------------------------------------------------

def set_answer(identity_id: str, key: str, value: str, *, expected_version: int | None = None,
               source: str = "user", jurisdiction: str = "") -> dict:
    """Create or change a profile answer. Only stable and review_required kinds are
    kept in the reusable profile. Raises KeyError for an unknown key, ValueError for
    a kind that must not be stored, LookupError on a stale edit."""
    spec = CATALOG[key]
    if spec["category"] not in STORABLE_CATEGORIES:
        raise ValueError("not stored in the profile")
    value = clean_value(value)
    if not value:
        raise ValueError("empty")
    if spec["choices"]:
        canonical = {choice[0].casefold(): choice[0] for choice in spec["choices"]}
        if value.casefold() not in canonical:
            raise ValueError("choose a listed answer")
        value = canonical[value.casefold()]
    now = sec.iso()
    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute("SELECT * FROM screening_answer WHERE identity_id = ? AND question_key = ? AND jurisdiction = ? "
                           "AND deleted_at IS NULL", (identity_id, key, jurisdiction)).fetchone()
        enc = crypto.encrypt(value)
        if cur is None:
            conn.execute(
                "INSERT INTO screening_answer (identity_id, question_key, category, question_text, normalized_question, "
                "answer_enc, answer_type, sensitivity, source, autofill_permission, requires_confirmation, "
                "last_reviewed_at, jurisdiction, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (identity_id, key, spec["category"], spec["label"], normalize(spec["label"]), enc, spec["type"],
                 spec["sensitivity"], source, int(spec["category"] == "stable"), int(spec["category"] != "stable"),
                 now, jurisdiction, now, now))
            aid, version = conn.execute("SELECT last_insert_rowid()").fetchone()[0], 1
        else:
            if expected_version is not None and cur["version"] != expected_version:
                raise LookupError("stale")
            aid, version = cur["id"], cur["version"] + 1
            conn.execute("INSERT INTO screening_answer_history (answer_id, version, answer_enc, changed_at, source) "
                         "VALUES (?, ?, ?, ?, ?)", (aid, cur["version"], cur["answer_enc"], now, cur["source"]))
            conn.execute("UPDATE screening_answer SET answer_enc = ?, answer_type = ?, version = ?, source = ?, last_reviewed_at = ?, "
                         "updated_at = ? WHERE id = ?", (enc, spec["type"], version, source, now, now, aid))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    events.record(events.SCREENING_ANSWER_CHANGED, identity_id=identity_id, code=key)
    return {"id": aid, "version": version}


def confirm_reviewed(identity_id: str, key: str) -> bool:
    conn = get_connection()
    try:
        cur = conn.execute("UPDATE screening_answer SET last_reviewed_at = ?, updated_at = ? WHERE identity_id = ? "
                           "AND question_key = ? AND deleted_at IS NULL", (sec.iso(), sec.iso(), identity_id, key))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def delete_answer(identity_id: str, key: str) -> bool:
    conn = get_connection()
    try:
        row = conn.execute("SELECT id FROM screening_answer WHERE identity_id = ? AND question_key = ? AND deleted_at IS NULL",
                           (identity_id, key)).fetchone()
        if not row:
            return False
        conn.execute("DELETE FROM screening_answer_history WHERE answer_id = ?", (row["id"],))
        conn.execute("DELETE FROM screening_answer WHERE id = ?", (row["id"],))   # a delete is a delete
        conn.commit()
    finally:
        conn.close()
    events.record(events.SCREENING_ANSWER_CHANGED, identity_id=identity_id, code=key, reason="deleted")
    return True


def is_stale(row: dict) -> bool:
    if row["category"] != "review_required":
        return False
    t = sec.parse(row["last_reviewed_at"])
    return t is None or sec.now() - t > timedelta(days=STALE_DAYS)


def profile(identity_id: str) -> list[dict]:
    """Every catalogue entry of the reusable kinds, with the saved value if any."""
    conn = get_connection()
    try:
        saved = {r["question_key"]: dict(r) for r in conn.execute(
            "SELECT * FROM screening_answer WHERE identity_id = ? AND deleted_at IS NULL", (identity_id,))}
    finally:
        conn.close()
    out = []
    for key, spec in CATALOG.items():
        row = saved.get(key)
        entry = dict(spec)
        entry.update({"saved": bool(row), "value": crypto.decrypt(row["answer_enc"]) if row else "",
                      "version": row["version"] if row else 0, "last_reviewed_at": row["last_reviewed_at"] if row else None,
                      "stale": bool(row) and is_stale(row), "source": row["source"] if row else ""})
        out.append(entry)
    return out


def history(identity_id: str, key: str) -> list[dict]:
    conn = get_connection()
    try:
        row = conn.execute("SELECT id, version, updated_at FROM screening_answer WHERE identity_id = ? AND question_key = ? "
                           "AND deleted_at IS NULL", (identity_id, key)).fetchone()
        if not row:
            return []
        past = [{"version": r["version"], "changed_at": r["changed_at"], "source": r["source"]} for r in conn.execute(
            "SELECT version, changed_at, source FROM screening_answer_history WHERE answer_id = ? ORDER BY version DESC",
            (row["id"],))]
        return [{"version": row["version"], "changed_at": row["updated_at"], "source": "current"}] + past
    finally:
        conn.close()


def export(identity_id: str) -> dict:
    return {"exported_at": sec.iso(), "answers": [
        {"question": e["label"], "key": e["key"], "category": e["category"], "answer": e["value"],
         "last_reviewed_at": e["last_reviewed_at"]} for e in profile(identity_id) if e["saved"]]}


# --- per application answers -----------------------------------------------------------------------

def set_application_answer(app_id: str, key: str, value: str, *, source: str = "user") -> None:
    spec = CATALOG[key]
    if spec["category"] not in ("role_specific", "sensitive"):
        raise ValueError("profile answer")
    value = clean_value(value)
    if not value:
        raise ValueError("empty")
    now = sec.iso()
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO application_answer (application_id, question_key, answer_enc, source, reviewed_at) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT(application_id, question_key) DO UPDATE SET answer_enc = excluded.answer_enc, "
            "source = excluded.source, reviewed_at = excluded.reviewed_at, version = version + 1",
            (app_id, key, crypto.encrypt(value), source, now))
        conn.commit()
    finally:
        conn.close()


def application_answers(app_id: str) -> dict[str, dict]:
    conn = get_connection()
    try:
        return {r["question_key"]: {"value": crypto.decrypt(r["answer_enc"]), "source": r["source"],
                                    "reviewed_at": r["reviewed_at"], "version": r["version"]}
                for r in conn.execute("SELECT * FROM application_answer WHERE application_id = ?", (app_id,))}
    finally:
        conn.close()


# --- readiness ---------------------------------------------------------------------------------------------

def _schema_keys(application: dict) -> set[str]:
    raw = application.get("form_schema_json")
    if not raw:
        return set()
    try:
        return {str(i.get("key")) for i in json.loads(raw) if isinstance(i, dict)}
    except (ValueError, TypeError):
        return set()


def missing_items(identity_id: str, application: dict) -> list[dict]:
    """What still blocks this application from review, in plain words."""
    prof = {e["key"]: e for e in profile(identity_id)}
    per_app = application_answers(application["id"])
    out = []
    for key, spec in CATALOG.items():
        if not spec["needed"] and key not in _schema_keys(application):
            continue
        if spec["category"] in PROFILE_CATEGORIES:
            e = prof[key]
            if not e["saved"]:
                out.append({"key": key, "label": spec["label"], "kind": "missing", "where": "profile"})
            elif e["stale"]:
                out.append({"key": key, "label": spec["label"], "kind": "stale", "where": "profile"})
        else:
            if key not in per_app:
                out.append({"key": key, "label": spec["label"], "kind": "missing", "where": "application",
                            "sensitive": spec["category"] == "sensitive"})
    return out
