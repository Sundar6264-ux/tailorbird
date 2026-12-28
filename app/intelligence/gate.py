"""Which jobs of a run are worth tailoring, decided by engine v2.

Until 2026-09-24 two different systems judged the same pair and disagreed. The
chips in Job Portal and the fit recorded on every run come from engine v2
(requirement by requirement, verified by the model for anything sent to tailoring).
The gate that actually decided whether to spend a main-model call was the vendored
keyword-match pass: a single fast-model score against `PRE_TAILOR_FLOOR`, default 60.

They disagreed badly. In run v4du--b6cjY (12 jobs, 2026-09-23) the old floor
rejected 8, and engine v2 rated 5 of those stretch or good_fit, including a
Stripe ML role it scored 72 that the old pass scored 42. The person had picked
those jobs BECAUSE the product told them they fit.

So v2 is the gate now: a job is skipped only when the engine says not_fit with a
verified hard conflict (a missing licence, a profession mismatch, work
authorization). Everything else is tailored, and the vendored floor is passed 0
so it can no longer reject anything. The fast-model score is still computed and still
shown, it just no longer decides.

FIT_TAILOR_GATE=legacy puts the old floor back.
"""

from __future__ import annotations

import json
import re
import logging
import os

from app.db import get_connection
from app.intelligence import access

_log = logging.getLogger("tailorbird.intelligence.gate")


def mode() -> str:
    """'v2' (engine v2 decides) or 'legacy' (the vendored fast-model floor decides)."""
    value = (os.environ.get("FIT_TAILOR_GATE", "v2") or "v2").strip().lower()
    return value if value in ("v2", "legacy") else "v2"


def in_charge(account_slug: str | None) -> bool:
    """True when engine v2 decides this run's gate. Needs the fit flag for the
    account: without it there is no canonical fit to decide with."""
    return mode() == "v2" and access.enabled_for_account(account_slug)


def _relocation_answers(conflict: dict, fit: dict, relocates: bool | None = None) -> bool:
    """A location "conflict" the person's own relocation answer settles. The rule engine leaves location to
    the person ("location fit is yours to judge"), but the AI review can still confirm one: on 2026-10-03 it
    marked Varick Agents' "Based in SF or willing to relocate" a conflict for someone in Sunnyvale who said
    yes to relocation, and the gate dropped a strong FDE job. When the posting accepts relocation and the
    evidence shows the person's relocation answer is yes, the conflict never blocks a run."""
    if conflict.get("type") != "location":
        return False
    req = next((r for r in fit.get("requirements") or [] if str(r.get("id")) == str(conflict.get("requirement_id"))), {})
    wording = " ".join([str(conflict.get("text") or ""), str(req.get("text") or "")] + [str(a) for a in req.get("alternatives") or []]).lower()
    # The person's own answer: from the requirement's evidence when the engine cited it, else from the saved
    # Screening Q&A (Kaizen Labs, 2026-10-06: the evidence listed only city and country).
    said_yes = relocates is True or any(str(e).strip().lower() in ("relocation: yes", "relocation: true")
                                        for e in req.get("evidence") or [])
    if not said_yes:
        return False
    # Widened 2026-10-06 (Kaizen Labs: "must reside in New York or be able to commute to New York City"): a
    # person who relocates meets any US location by moving, so only a posting that wants people already there
    # ("locals only", "must currently reside", "no relocation") or a place outside the US still blocks.
    locals_only = re.search(r"locals? only|local candidates|currently (?:reside|live|located)|already (?:live|reside)|"
                            r"no relocation|not (?:offer|provide|support) relocation|without relocation", wording)
    abroad = re.search(r"\b(?:london|united kingdom|\buk\b|europe|canada|toronto|india|bangalore|singapore|sydney|"
                       r"australia|germany|berlin|paris|france|brazil|mexico|tokyo|japan)\b", wording)
    return not locals_only and not abroad


def relocates_for_run(request_id: str) -> bool | None:
    """The run owner's saved relocation answer: True for yes, False for no, None when unknown."""
    try:
        from app import runs
        from app.identity import store as id_store
        from app.workspace import screening
        run = runs.get_run(request_id) or {}
        identity = id_store.link_owner("tailorbird", run.get("account_slug") or "")
        if not identity:
            return None
        value = next((e.get("value") or "" for e in screening.profile(identity) if e.get("key") == "relocation"), "")
        v = value.strip().lower()
        return True if v.startswith(("yes", "y ", "open", "willing")) or v == "y" else False if v.startswith("no") else None
    except Exception:  # noqa: BLE001 - unknown is the safe answer: the engine's verdict stands
        return None


def _reason(fit: dict, relocates: bool | None = None) -> str | None:
    """The sentence for a job the engine rejects, or None to tailor it."""
    final = fit.get("final") or {}
    if final.get("verdict") != "not_fit":
        return None
    hard = [c for c in final.get("conflicts") or []
            if c.get("verified") and not c.get("refuted") and not c.get("soft") and not _relocation_answers(c, fit, relocates)]
    if not hard:
        # not_fit without a confirmed conflict is a preliminary read, not a
        # decision: engine v2 never treats that as final, and neither does this.
        return None
    checked = (fit.get("verification") or {}).get("status") == "verified"
    return ("not a fit for this role: " + str(hard[0].get("text") or "").strip()[:160]
            + (" (checked in depth)" if checked else " (from the local rules)")
            + " - not tailored, never billed")


def decide(request_id: str, stems: list[str]) -> dict[str, str]:
    """{stem: reason} for the jobs engine v2 rejects. Reads the canonical fit
    that prepare_run recorded on each run_jobs row; a job with no recorded fit
    (Job Portal down, flag off) is never rejected here."""
    if not stems:
        return {}
    conn = get_connection()
    try:
        marks = ",".join("?" * len(stems))
        rows = conn.execute(
            f"SELECT stem, canonical_fit_json FROM run_jobs WHERE request_id = ? AND stem IN ({marks})",
            (request_id, *stems)).fetchall()
    finally:
        conn.close()
    out: dict[str, str] = {}
    relocates = relocates_for_run(request_id)
    for row in rows:
        if not row["canonical_fit_json"]:
            continue
        try:
            fit = json.loads(row["canonical_fit_json"])
        except ValueError:
            continue
        reason = _reason(fit, relocates)
        if reason:
            out[row["stem"]] = reason
    if out:
        _log.info("fit gate (v2) skipped %d job(s) of run %s", len(out), request_id)
    return out


def summary(fit: dict | None) -> dict:
    """What the confirm page shows per job: the verdict, whether it was checked
    in depth, and whether this gate would tailor it."""
    if not fit:
        return {"verdict": None, "checked": False, "tailors": True, "reason": ""}
    final = fit.get("final") or {}
    reason = _reason(fit)
    return {"verdict": final.get("verdict"), "score": final.get("score"),
            "checked": (fit.get("verification") or {}).get("status") == "verified",
            "tailors": reason is None, "reason": reason or ""}
