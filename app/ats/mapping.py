"""Turns a normalised form into a plan: for each field, a proposed value, how sure we
are, and whether it may be sent. Only `exact` mappings, and `high_confidence` ones the
person explicitly approved, are ever included; everything else needs a typed or chosen
value from the person. Nothing low confidence is guessed."""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.ats.model import FieldType, FormDefinition, FormField, Mapping


@dataclass
class Plan:
    field: FormField
    state: Mapping
    value: object = None              # proposed or approved value ("" when none)
    source: str = ""                  # profile | application_answer | user | resume | ""
    approved: bool = False            # will be sent
    needs_approval: bool = False      # high confidence, waiting for the person's tick
    blocker: str = ""                 # why it can never be sent from here (unsupported)


def _opt(text: str, options) -> str | None:
    t = (text or "").strip().lower()
    for label, value in options:
        if label.strip().lower() == t or str(value).lower() == t:
            return str(value)
    return None


# First match wins, so the order is load bearing in two places, both marked below.
# The 2026-09-24 additions come from the catalogue growing past the original twelve
# questions: a saved answer is worth nothing if nothing on a real form maps to it.
_RULES = [
    (re.compile(r"^(?!.*(export control|u\.?s\.? persons?\b))(?:.*(authori[sz]ed to work|legally (authori[sz]ed|eligible)|work authori[sz]ation|eligible to work))", re.I), "work_authorization", Mapping.HIGH_CONFIDENCE, "profile"),
    (re.compile(r"sponsor", re.I), "sponsorship_required", Mapping.HIGH_CONFIDENCE, "profile"),
    (re.compile(r"relocat", re.I), "relocation", Mapping.HIGH_CONFIDENCE, "profile"),
    # Added 2026-10-01 from 237 real forms, mirroring the extension's rules.json (tests.test_extension_phrasings).
    # Government before relatives: "a close relative of a government official" is neither question.
    (re.compile(r"^(?!.*relative)(?=.*((current|former) employee of the (u\.?s\.? )?government|\bemployee of the u\.?s\.? government"
                r"|(current|were you a) government official|employed by the u\.?s\.? government))", re.I),
     "government_employment", Mapping.HIGH_CONFIDENCE, "profile"),
    (re.compile(r"^(?!.*(competitor|industry|government|military|e-?learning|ed-?tech))(?:(are you currently (employed by|working for),? or )?have you "
                r"(ever|previously) (been )?(employed by|worked (for|at))\b|are you currently or have you ever worked (for|at)\b"
                r"|are you currently employed by,? or have you previously been employed by\b)", re.I),
     "previously_employed_here", Mapping.REVIEW_REQUIRED, "profile"),
    (re.compile(r"^(?!if |.*(please (list|provide|enter)|government official|their (full )?name))(?=.*((family members?|relatives?|familial"
                r"|close (personal )?relationships?)\b.{0,80}\b(work|works|working|employed|employee|at)\b))", re.I),
     "relatives_at_company", Mapping.REVIEW_REQUIRED, "profile"),
    (re.compile(r"^(?!.*(relocat|how (do|will) you plan|please (share|describe|explain)|which .{0,20}(office|location)|prefer|travel|experience))"
                r"(?=.*((on-?site|in-?office|in office|hybrid|in person|commute)\b.{0,200}\b(are you|do you|would you|can you|please confirm)\b"
                r"|\b(are you|do you|would you|can you)\b.{0,120}(on-?site|in-?office|in office|hybrid (schedule|work)|commute)))", re.I),
     "onsite_hybrid_willing", Mapping.REVIEW_REQUIRED, "profile"),
    (re.compile(r"^(?!i (understand|acknowledge|certify|confirm)|by (submitting|applying)|.*(criminal|drug))"
                r"(?=.*willing to (submit to|undergo|complete) (a |an )?(pre-?employment )?background (check|screen))", re.I),
     "background_check_willing", Mapping.HIGH_CONFIDENCE, "profile"),
    # BEFORE salary_expectation: "current salary" contains "salary", and offering an
    # expectation where a form asked what you earn now would be a bad answer to send.
    (re.compile(r"current (salary|compensation|pay|base|rate)|salary history|present (salary|compensation)", re.I), "current_salary", Mapping.REVIEW_REQUIRED, "profile"),
    # BEFORE salary_expectation: a Yes/No "does the posted range work for you" is not a salary figure.
    (re.compile(r"(align|within|fit|comfortable|work for you|acceptable).{0,60}(salary|pay|compensation|base) range"
                r"|(salary|pay|compensation|base pay) range.{0,80}(align|acceptable|work for you|comfortable)", re.I),
     "salary_range_ok", Mapping.REVIEW_REQUIRED, "profile"),
    (re.compile(r"salary|compensation (expectation|requirement)|expected pay", re.I), "salary_expectation", Mapping.REVIEW_REQUIRED, "profile"),
    (re.compile(r"start date|available to start|earliest .*start|when can you start|(what date|when) (are|would|will) you (be )?available to (join|begin|start)", re.I), "start_date", Mapping.REVIEW_REQUIRED, "profile"),
    (re.compile(r"notice period", re.I), "notice_period", Mapping.REVIEW_REQUIRED, "profile"),
    (re.compile(r"why (do you want|are you (interested|excited)|would you like).*(company|us|join|work (at|for|with))|why .*(this|our) company", re.I), "why_company", Mapping.HIGH_CONFIDENCE, "application_answer"),
    (re.compile(r"why .*(this|the) (role|position|job)|why are you interested in this (role|position)", re.I), "why_role", Mapping.HIGH_CONFIDENCE, "application_answer"),
    (re.compile(r"linkedin", re.I), "linkedin", Mapping.HIGH_CONFIDENCE, "profile"),
    # BEFORE portfolio, whose pattern also matches "github".
    (re.compile(r"github", re.I), "github", Mapping.HIGH_CONFIDENCE, "profile"),
    (re.compile(r"portfolio|personal website|website", re.I), "portfolio", Mapping.HIGH_CONFIDENCE, "profile"),
    (re.compile(r"how (did|do) you (hear|find out|learn) about|where did you (hear|find)|referral source|how were you referred", re.I), "referral_source", Mapping.HIGH_CONFIDENCE, "profile"),
    (re.compile(r"highest (level of )?(education|degree)|education level|level of education", re.I), "highest_education", Mapping.HIGH_CONFIDENCE, "profile"),
    (re.compile(r"field of study|area of study|\bmajor\b", re.I), "field_of_study", Mapping.HIGH_CONFIDENCE, "profile"),
    (re.compile(r"security clearance|clearance level|hold (an? )?(active )?clearance|level of .{0,20}clearance", re.I), "security_clearance", Mapping.HIGH_CONFIDENCE, "profile"),
    (re.compile(r"visa status|immigration status|type of visa|current visa|work permit", re.I), "visa_status", Mapping.HIGH_CONFIDENCE, "profile"),
    (re.compile(r"employment type|type of employment|employment preference|type of (work|position) desired", re.I), "employment_type", Mapping.HIGH_CONFIDENCE, "profile"),
    (re.compile(r"languages? (you |do you )?(speak|spoken|are fluent)|language proficiency|what languages", re.I), "languages", Mapping.HIGH_CONFIDENCE, "profile"),
    (re.compile(r"non-?compete|non-?disclosure agreement|restrictive covenant", re.I), "non_compete", Mapping.HIGH_CONFIDENCE, "profile"),
    (re.compile(r"driver'?s? licen[sc]e|valid licen[sc]e to drive", re.I), "driver_license", Mapping.HIGH_CONFIDENCE, "profile"),
    (re.compile(r"current (job )?title|present (job )?title|your current role", re.I), "current_title", Mapping.HIGH_CONFIDENCE, "profile"),
    (re.compile(r"current (employer|company)|most recent employer|present employer", re.I), "current_company", Mapping.HIGH_CONFIDENCE, "profile"),
    (re.compile(r"^state$|state\s*/?\s*(province|region)|state or (province|region)", re.I), "state_region", Mapping.HIGH_CONFIDENCE, "profile"),
    # These four had page rules for the extension but nothing here, so a form read
    # from the board could never be answered with them (found 2026-09-24).
    (re.compile(r"years of (relevant |professional |total )?experience|how many years", re.I), "years_experience", Mapping.HIGH_CONFIDENCE, "profile"),
    (re.compile(r"willing(ness)? to travel|able to travel|comfortable (with )?travel", re.I), "travel_willingness", Mapping.HIGH_CONFIDENCE, "profile"),
    (re.compile(r"remote work preference|work (location|arrangement|style) preference|prefer.*(remote|hybrid|on-?site)", re.I), "remote_preference", Mapping.HIGH_CONFIDENCE, "profile"),
    (re.compile(r"management experience|have you (ever )?managed|people management|managed a team", re.I), "management_experience", Mapping.HIGH_CONFIDENCE, "profile"),
    (re.compile(r"^(twitter|x)( \(formerly twitter\)| \(twitter\))?( url| profile| handle| link)?$|\btwitter\b", re.I), "twitter", Mapping.HIGH_CONFIDENCE, "profile"),
    (re.compile(r"^(?!.*(address|street|city))(?:(postal|zip)( ?code)?$|(postal/zip|zip/postal) code$|(what'?s|what is) your (postal|zip) code"
                r"|please (provide|enter) your (zip|postal) code)", re.I), "postal_code", Mapping.HIGH_CONFIDENCE, "profile"),
    (re.compile(r"^(?!.*(upload|initial)|do you (currently )?(hold|have))(?:certifications?( and licen[cs]es)?$"
                r"|(please )?list (any|your) (relevant )?(professional )?certifications|(please )?list any (work[- ]related |relevant |active )?(certifications|licen[cs]es)|what (active )?(industry[- ]related )?certifications do you have)", re.I),
     "certifications", Mapping.HIGH_CONFIDENCE, "profile"),
]


def _coerce(f: FormField, text: str):
    """Fit a saved text answer to the field, or None if it does not fit."""
    if f.type in (FieldType.SINGLE_SELECT, FieldType.VOLUNTARY_DEMOGRAPHIC) and f.options:
        return _opt(text, f.options)
    if f.type == FieldType.MULTI_SELECT:
        m = _opt(text, f.options)
        return [m] if m else None
    if f.type == FieldType.BOOLEAN:
        return {"yes": True, "true": True, "no": False, "false": False}.get((text or "").strip().lower())
    return text


def build(form: FormDefinition, profile: dict[str, str], app_answers: dict[str, str], *, resume_name: str | None,
          stored: dict[str, dict]) -> list[Plan]:
    """profile / app_answers map catalogue keys to plain text. stored is what the
    person already approved or typed, by field id (each row carries the fingerprint of
    the field it was given for, so a changed field drops it)."""
    plans: list[Plan] = []
    for f in form.fields:
        p = _plan_one(f, profile, app_answers, resume_name)
        row = stored.get(f.id)
        if row and row["field_fingerprint"] == f.fingerprint():
            if row["source"] == "user":
                p.value, p.source, p.approved, p.needs_approval = row["value"], "user", True, False
            elif p.state == Mapping.HIGH_CONFIDENCE and row["approved"] and row["value"] == p.value:
                p.approved, p.needs_approval = True, False
        plans.append(p)
    return plans


def _plan_one(f: FormField, profile, ans, resume_name) -> Plan:
    if f.type == FieldType.UNKNOWN:
        return Plan(f, Mapping.UNSUPPORTED, blocker="This question type cannot be answered here.")
    if f.type == FieldType.FILE:
        if f.id == "resume":
            return Plan(f, Mapping.EXACT, resume_name, "resume", approved=bool(resume_name)) if resume_name else \
                Plan(f, Mapping.UNMAPPED, blocker="No tailored resume file is available.")
        return Plan(f, Mapping.UNSUPPORTED, blocker="Extra file uploads are finished on the employer site.")
    if f.type == FieldType.CONSENT:
        return Plan(f, Mapping.REVIEW_REQUIRED, "", "user")
    if f.type == FieldType.VOLUNTARY_DEMOGRAPHIC or f.voluntary:
        return Plan(f, Mapping.REVIEW_REQUIRED, "", "user")      # never suggested, never filled silently
    fid = f.id
    if fid == "first_name" or fid == "last_name":
        name = (profile.get("legal_name") or "").strip()
        if name:
            parts = name.split()
            v = parts[0] if fid == "first_name" else (" ".join(parts[1:]) or parts[0])
            return Plan(f, Mapping.HIGH_CONFIDENCE, v, "profile", needs_approval=True)
    if fid == "name" and profile.get("legal_name"):
        return Plan(f, Mapping.EXACT, profile["legal_name"], "profile", approved=True)
    if (fid == "email" or f.type == FieldType.EMAIL) and profile.get("email"):
        return Plan(f, Mapping.EXACT, profile["email"], "profile", approved=True)
    if (fid == "phone" or f.type == FieldType.PHONE) and profile.get("phone"):
        return Plan(f, Mapping.EXACT, profile["phone"], "profile", approved=True)
    if fid == "location" and (profile.get("city") or profile.get("country")):
        # as the extension's "location" answer: city and state when both are saved, else city and country
        parts = (profile.get("city"), profile.get("state_region")) if profile.get("city") and profile.get("state_region") else (profile.get("city"), profile.get("country"))
        return Plan(f, Mapping.HIGH_CONFIDENCE, ", ".join(x for x in parts if x), "profile", needs_approval=True)
    for rx, key, state, src in _RULES:
        if rx.search(f.label):
            text = (profile if src == "profile" else ans).get(key)
            if not text:
                return Plan(f, Mapping.UNMAPPED)
            v = _coerce(f, text)
            if v is None:                        # the saved answer is not one of the offered options
                return Plan(f, Mapping.REVIEW_REQUIRED, "", "")
            return Plan(f, state, v, src, needs_approval=(state == Mapping.HIGH_CONFIDENCE))
    return Plan(f, Mapping.UNMAPPED)
