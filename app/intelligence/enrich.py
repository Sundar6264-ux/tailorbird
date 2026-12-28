"""Helpers shared by fit verification: the push back to Job Portal, and the
estimate shown before a run. The verification itself is verify.py (engine v2:
batched, budgeted, compact structured corrections)."""

from __future__ import annotations

import logging

from app.intelligence import budget, config

_log = logging.getLogger("tailorbird.intelligence.enrich")

# Measured with the fast model on real postings and a real 142 line resume in the
# sandbox, evidence kept whole (2026-09-22, docs/fit-intelligence.md): 2,496
# input and 158 output tokens a job, batched. The small labelled set measured
# 427 and 89; real postings carry many more requirement lines. Used only for
# the estimate shown BEFORE a run; the charge recorded afterwards is the
# response's real usage.
EST_INPUT_TOKENS_PER_JOB = 2500
EST_OUTPUT_TOKENS_PER_JOB = 160


def estimated_cost() -> float:
    """Estimated cost of verifying one job, batched, at the configured model's full price."""
    return budget.cost(config.model(), EST_INPUT_TOKENS_PER_JOB, EST_OUTPUT_TOKENS_PER_JOB)


def max_cost_per_job() -> float:
    """The most one job's verification can cost: a full batch's reservation share,
    times the paid attempts allowed."""
    per_call = budget.cost(config.model(), config.max_input_tokens(), config.max_output_tokens())
    return per_call * config.max_attempts()


def _push(row: dict, status: str, fit: dict | None) -> None:
    """Tell Job Portal, when the verification was for one of its postings."""
    if row.get("source") != "jobportal" or not row.get("jp_user") or not str(row.get("source_ref") or "").isdigit():
        return
    try:
        from app.identity import backchannel
        backchannel.notify_jobportal("fit_enrichment", {
            "user": row["jp_user"], "posting": int(row["source_ref"]), "resume_version": row["resume_version"],
            "job_hash": row["job_hash"], "status": status, "fit": fit})
    except Exception:  # noqa: BLE001
        _log.warning("fit verification push failed", exc_info=True)
